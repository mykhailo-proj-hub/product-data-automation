import { useProjectParts } from '../components/ProjectParts';
import { useCallback, useContext, useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import { ApiError, newIdempotencyKey } from '../api';
import { ActionBar } from '../components/ActionBar';
import { CommandNotice, useCommand } from '../components/CabinetData';
import { DataTable, copyOriginalTarget } from '../components/DataTable';
import { EmptyState } from '../components/EmptyState';
import { SidePanel } from '../components/SidePanel';
import { useToast } from '../components/Toast';
import { useShortcuts } from '../keys';
import { currentPanelDetail } from './panelKeyboard';
import { adjacentDecision, firstDecision, knownRowState, resultNavigationBlockedReason, sameCell, unknownResultState, type CellRef } from '../review/navigation';
import { confirmedReviewCommand, reviewCommand } from '../review/httpSource';
import { loadCell, loadDraft, loadFilter, loadQuery, saveCell, saveDraft, saveFilter, saveQuery } from '../review/position';
import type { CellAction, CellDetail, CorrectionInput, Filter, Row, TablePage } from '../review/types';
import { isPhotoAction } from '../review/types';
import { routeHref } from '../router';
import { ReviewResultBlockContext, reviewSourceFor, useSetProjectTitle } from '../services';

import { LEFT_EMPTY_CONFIRMATION, canLeaveEmpty, leaveEmptyCommand, hasPendingLeaveEmpty, finishLeaveEmpty } from '../review/leaveEmptyCommand';
import { notFoundCommand, hasPendingNotFound, finishNotFound } from '../review/notFoundCommand';

const message = (error: unknown) => (error instanceof Error ? error.message : 'Невідома помилка.');

// Main working view (US1): products × fields table with the decision panel beside it.
export function ReviewScreen({ projectId }: { projectId: string }) {
  const parts=useProjectParts();const selection=parts.selection;const runtimeRunId=selection?.runtimeRunId;
  const positionScope=selection?JSON.stringify([projectId,runtimeRunId]):projectId;
  const live=useRef(true);const tableRequest=useRef(0);
  const pendingCatalogue = useRef<(() => Promise<void>) | null>(null);
  const startPendingCatalogue = useCallback(() => {
    const start = pendingCatalogue.current;
    pendingCatalogue.current = null;
    if (start) void start();
  }, []);
  useEffect(() => {
    live.current = true;
    return () => {
      live.current = false;
      selectionIntent.current += 1;
      tableRequest.current += 1;
      startPendingCatalogue();
    };
  }, [startPendingCatalogue]);
  const source = reviewSourceFor(projectId);
  const toast = useToast();
  const setTitle = useSetProjectTitle();
  const searchId = useId();
  const searchRef = useRef<HTMLInputElement>(null);
  const tableRef = useRef<HTMLDivElement>(null);
  const originalScope = JSON.stringify([projectId, selection ?? null]);
  const pendingOriginal = useRef<{ rowId: string; page: number; scope: string } | null>(null);
  const headingRef = useRef<HTMLHeadingElement>(null);
  const detailRequest = useRef(0);

  const [filter, setFilter] = useState<Filter>(() => loadFilter(positionScope));
  const [q, setQ] = useState(() => loadQuery(positionScope).q);
  const [pageNo, setPageNo] = useState(() => loadQuery(positionScope).page);
  const [page, setPage] = useState<TablePage | null>(null);
  const [tableStale, setTableStale] = useState(false);
  const staleTable = useRef(false);
  const tableQuery = JSON.stringify([originalScope, pageNo, filter, q]);
  const currentTableQuery = useRef(tableQuery);
  currentTableQuery.current = tableQuery;
  const [tableError, setTableError] = useState<ApiError | Error | null>(null);
  const [selected, setSelected] = useState<CellRef | null>(() => loadCell(positionScope));
  const [focusSelected, setFocusSelected] = useState(false);
  const [detail, setDetail] = useState<CellDetail | null>(null);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [detailReady, setDetailReady] = useState(false);
  const [detailEpoch, setDetailEpoch] = useState(0);
  const [settledDetail, setSettledDetail] = useState<{ref: CellRef; epoch: number} | null>(null);
  const [busy, setBusy] = useState(false);
  const [draftWarning, setDraftWarning] = useState(false);
  const refused = useRef<ApiError | null>(null);
  const command = useCommand(`${projectId}:review-cell`, {
    durableRequest: ({url, body}) => /^\/v1\/operator\/runs\/[^/]+\/(decisions|review-queue)$/.test(url)
      && typeof body.idempotency_key === 'string' && body.idempotency_key.length > 0
      && typeof body.target_key === 'string' && typeof body.expected_revision === 'string'
      && /^[0-9a-f]{64}$/.test(body.expected_revision),
    validateResponse: confirmedReviewCommand,
    onRefused: error => { refused.current = error; },
  });
  const pauseReadiness = useRef(parts.pauseReadiness);
  pauseReadiness.current = parts.pauseReadiness;
  useEffect(() => (command.busy ? pauseReadiness.current() : undefined), [command.busy]);
  const setResultBlock = useContext(ReviewResultBlockContext);
  const pendingResultBlock = command.uncertain || command.busy ? 'Спочатку перевірте попереднє рішення.' : undefined;
  const reviewResultBlock = pendingResultBlock ?? (page && !source.demo ? unknownResultState(page) : undefined);
  useLayoutEffect(() => {
    setResultBlock(reviewResultBlock);
    return () => setResultBlock(undefined);
  }, [reviewResultBlock, setResultBlock]);
  const [notFoundBusy,setNotFoundBusy]=useState<string|null>(null);
  const notFoundInFlight=useRef(new Set<string>());
  const [leaveEmptyBusy,setLeaveEmptyBusy]=useState<string|null>(null);
  const leaveEmptyInFlight=useRef(new Set<string>());
  const selectedRef = useRef(selected);
  const selectionIntent = useRef(0);
  selectedRef.current = selected;
  const currentDetail = currentPanelDetail(detail,selected);
  const selectedInPage = selected !== null && page?.rows.some(row => row.rowId === selected.rowId
    && row.cells.some(cell => cell.field === selected.field));

  // An explicit selection (including close or returning to the same cell) owns navigation.
  const selectCell = (next: CellRef | null, focus = false) => {
    pendingOriginal.current = null;
    selectionIntent.current += 1;
    selectedRef.current = next;
    setFocusSelected(focus);
    setSelected(next);
  };

  const loadTable = useCallback(async () => {
    if (!live.current || tableQuery !== currentTableQuery.current) return null;
    const request = ++tableRequest.current;
    const current = () => live.current && request === tableRequest.current && tableQuery === currentTableQuery.current;
    if (staleTable.current) setTableError(null);
    try {
      const next = await source.table(projectId, { page: pageNo, filter, q, runtimeRunId, selection, readiness: 'none' });
      if (!current()) return null;
      const lastPage = Math.max(1, Math.ceil(next.total / next.pageSize));
      if (pageNo > lastPage) { setPageNo(lastPage); return null; }
      if (staleTable.current) {
        detailRequest.current += 1;
        setDetailReady(false);
        setDetailEpoch(epoch => epoch + 1);
        staleTable.current = false;
        setTableStale(false);
      }
      setPage(next);
      setTableError(null);
      setTitle(source.demo ? `${next.projectName} · демо` : next.projectName);
      return next;
    } catch (error) {
      if (!current()) return null;
      pendingOriginal.current = null;
      if (!staleTable.current) { setPage(null);setDetail(null); }
      setTableError(error instanceof Error ? error : new Error(message(error)));
      return null;
    }
  }, [source, projectId, pageNo, filter, q, setTitle, runtimeRunId, selection, tableQuery]);

  const latestTableLoad = useRef(loadTable);
  latestTableLoad.current = loadTable;

  function refreshAfterDecision(confirmed = true) {
    // A completed command still invalidates Result if Review has been left.
    if (!live.current || !confirmed) {
      pendingCatalogue.current = null;
      void parts.refresh();
      if (!live.current) return Promise.resolve(null);
    } else {
      pendingCatalogue.current = parts.deferRefresh();
    }
    staleTable.current = true;
    detailRequest.current += 1;
    setDetailError(null);
    setTableStale(true);
    return latestTableLoad.current();
  }

  useEffect(() => { void loadTable(); }, [loadTable]);
  useEffect(() => {
    if (page || tableError) parts.tableSettled?.();
  }, [page, tableError, parts.tableSettled]);
  useEffect(() => () => setTitle(undefined), [setTitle]);

  const openCopyOriginal = (row: Row) => {
    const target = copyOriginalTarget(row);
    if (!target || !page?.rows.some(current => current.rowId === row.rowId && current.rowState === 'excludedCopy')) return;
    selectCell(null);
    setDetail(null);setDetailError(null);
    pendingOriginal.current = { ...target, scope: originalScope };
    // Invalidate an older query before changing filters. Runtime/selection stay
    // in loadTable's existing bound request and HttpReviewSource echo check.
    tableRequest.current += 1;
    const current = page.rows.find(original => original.rowId === target.rowId && original.rowState !== 'excludedCopy');
    if (q === '' && filter === 'all' && page.page === target.page && pageNo === target.page && current) {
      const element = document.getElementById(`product-row-${encodeURIComponent(target.rowId)}`);
      if (element && tableRef.current?.contains(element)) {
        element.scrollIntoView({ block: 'nearest' });
        element.focus({ preventScroll: true });
      }
      pendingOriginal.current = null;
      return;
    }
    setPage(null);
    setQ('');setFilter('all');setPageNo(target.page);
    // When query state was already exact, explicitly refresh instead of waiting
    // for a state change. Never issue a request for another selected part.
    if (q === '' && filter === 'all' && pageNo === target.page) void loadTable();
  };

  useEffect(() => {
    const target = pendingOriginal.current;
    if (!target) return;
    if (target.scope !== originalScope) { pendingOriginal.current = null; return; }
    if (!page || q !== '' || filter !== 'all' || page.page !== target.page || pageNo !== target.page) return;
    const original = page.rows.find(row => row.rowId === target.rowId && row.rowState !== 'excludedCopy');
    pendingOriginal.current = null;
    if (!original) return;
    const element = document.getElementById(`product-row-${encodeURIComponent(original.rowId)}`);
    if (element && tableRef.current?.contains(element)) {
      element.scrollIntoView({ block: 'nearest' });
      element.focus({ preventScroll: true });
    }
  }, [page, pageNo, q, filter, originalScope]);

  // Open the remembered cell, or the first decision, so work starts without extra clicks (SC-003).
  // Runs only when a new table arrives; `selected` is read, not tracked.
  useEffect(() => {
    if (!page) return;
    if (!selected && selectionIntent.current > 0) return;
    const inPage = (ref: CellRef | null) => ref !== null && page.rows.some(r => r.rowId === ref.rowId && r.cells.some(c => c.field === ref.field));
    if (!inPage(selected)) setSelected(adjacentDecision(page, null, 1, true) ?? firstDecision(page));
  }, [page]);

  useEffect(() => { saveCell(positionScope, selected); }, [projectId, selected]);
  useEffect(() => { saveFilter(positionScope, filter); }, [projectId, filter]);
  useEffect(() => { saveQuery(positionScope, pageNo, q); }, [positionScope, pageNo, q]);

  const loadDetail = useCallback(async (ref: CellRef) => {
    if(!sameCell(ref,selectedRef.current))return;
    const request=++detailRequest.current;
    setDetailReady(false);setDetailError(null);
    try {
      const next=await source.cell(projectId,ref.rowId,ref.field,runtimeRunId,selection);
      if(!live.current||request!==detailRequest.current||!sameCell(ref,selectedRef.current))return;
      setDetail(currentPanelDetail(next,ref));
      setDetailReady(true);
      setSettledDetail({ref, epoch: detailEpoch});
    } catch (error) {
      if(!live.current||request!==detailRequest.current||!sameCell(ref,selectedRef.current))return;
      setDetail(null);setDetailError(message(error));
      setSettledDetail({ref, epoch: detailEpoch});
    }
  }, [source, projectId, runtimeRunId, selection, detailEpoch]);

  useEffect(() => {
    if (selected && selectedInPage) void loadDetail(selected);
    else { setDetail(null);setDetailReady(false); }
    return()=>{detailRequest.current+=1;};
  }, [selected, selectedInPage, loadDetail]);

  useEffect(() => {
    if (tableStale) {
      if (tableError) startPendingCatalogue();
      return;
    }
    if (!selected || (settledDetail?.epoch === detailEpoch && sameCell(settledDetail.ref, selected))) {
      startPendingCatalogue();
    }
  }, [tableStale, tableError, selected, settledDetail, detailEpoch, startPendingCatalogue]);

  const move = (direction: 1 | -1) => {
    if (!page) return;
    const next = adjacentDecision(page, selected, direction);
    if (next) selectCell(next, true);
  };

  useShortcuts({
    j: () => move(1),
    k: () => move(-1),
    Escape: () => selectCell(null),
    '/': () => searchRef.current?.focus(),
    F6: () => {
      const heading=headingRef.current;
      if(!currentDetail||!heading||busy)return;
      const active=document.activeElement;
      if(heading.closest('.panel')?.contains(active)){
        tableRef.current?.querySelector<HTMLButtonElement>('button[aria-current="true"]')?.focus({preventScroll:true});
      }else if(tableRef.current?.contains(active)){heading.focus({preventScroll:true});}
    },
  });

  const runAction = async (action: CellAction, manualValue?: string, correction?: CorrectionInput) => {
    if (staleTable.current || !detailReady || !selected || busy || command.uncertain || !currentDetail?.actions.includes(action)) return;
    const at = selected;
    const intent = selectionIntent.current;
    const stillSelected = () => live.current && intent === selectionIntent.current && sameCell(at, selectedRef.current);
    setBusy(true);
    try {
      const input = { action, manualValue, correction, idempotencyKey: newIdempotencyKey(), runtimeRunId, selection };
      if (source.demo) await source.run(projectId, at.rowId, at.field, input);
      else {
        const {url, body} = reviewCommand(at.field, input);
        refused.current = null;
        if (!await command.run(url, body)) {
          const error = refused.current as ApiError | null;
          if (error?.status === 409) {
            await refreshAfterDecision(false);
            if (stillSelected()) setDetailError('Дані змінилися. Перегляньте свіжу клітинку.');
          } else if (error && stillSelected()) setDetailError('Рішення не збережено. Оновіть клітинку.');
          return;
        }
      }
      const refreshed = refreshAfterDecision();
      if(!live.current)return;
      if (correction) saveDraft(positionScope, at, null);
      const outcome = action.actionType === 'DEFER' ? 'Відкладено'
        : action.actionType === 'EXCLUDE' ? 'Фото не включено у фінальну версію'
        : action.actionType === 'RESTORE' ? 'Фото повернуто до вибору'
        : correction ? 'Записано пропозицію виправлення'
        : action.actionType === 'RESUME' ? 'Повернуто до перевірки' : 'Збережено';
      toast(`${outcome}: ${at.rowId} · ${at.field}`);
      const next = await refreshed;
      if (!next || !stillSelected()) return;
      const target = next && action.actionType !== 'RESUME' && !correction && !isPhotoAction(action.actionType)
        ? adjacentDecision(next, at, 1, action.actionType === 'DEFER' && !source.demo) : null;
      setFocusSelected(true);
      if (target && !sameCell(target, at)) setSelected(target);
    } catch (error) {
      if (error instanceof ApiError && error.code === 'REVISION_CHANGED') {
        void refreshAfterDecision(false);
      }
      if(stillSelected())setDetailError(message(error));
    } finally {
      setBusy(false);
    }
  };

  const retryDecision = async () => {
    refused.current = null;
    const receipt = await command.retry();
    if (receipt) {
      void refreshAfterDecision();
      toast('Попереднє рішення збережено.');
    } else if ((refused.current as ApiError | null)?.status === 409) {
      void refreshAfterDecision(false);
      toast('Дані змінилися. Перегляньте свіжу клітинку.');
    }
  };

  const markNotFound = async (row:Row) => {
    if (command.uncertain || command.busy || !knownRowState(row)) return;
    if (staleTable.current && !hasPendingNotFound(projectId,row.rowId)) return;
    if(notFoundInFlight.current.has(row.rowId)||leaveEmptyInFlight.current.has(row.rowId))return;
    notFoundInFlight.current.add(row.rowId);setNotFoundBusy(row.rowId);
    try{
      const body=notFoundCommand(projectId,row);
      await source.markNotFound(projectId,row.rowId,body);
      finishNotFound(projectId,row.rowId);
      void refreshAfterDecision();
      if(!live.current)return;
      toast('Збережено рішення: не знайдено на сайті виробника.');
    }catch(error){
      if(error instanceof ApiError&&error.status>=400&&error.status<500){
        if(live.current)finishNotFound(projectId,row.rowId);
        void refreshAfterDecision(false);
      }
      if(!live.current)return;
      toast(error instanceof ApiError&&error.status===409
        ? `Рішення не збережено: ${error.code??'дані змінилися'}. Перегляньте оновлену таблицю.`
        : 'Результат запиту невідомий. Повторіть збережене рішення.');
    }finally{notFoundInFlight.current.delete(row.rowId);setNotFoundBusy(null);}
  };

  const leaveEmpty = async (row:Row) => {
    if (command.uncertain || command.busy || !knownRowState(row)) return;
    if(leaveEmptyInFlight.current.has(row.rowId)||notFoundInFlight.current.has(row.rowId))return;
    // A retry reconciles the saved action. A new action requires fresh explicit confirmation.
    const pending=hasPendingLeaveEmpty(projectId,row.rowId);
    if(!pending&&(staleTable.current||!canLeaveEmpty(row)||!window.confirm(LEFT_EMPTY_CONFIRMATION)))return;
    leaveEmptyInFlight.current.add(row.rowId);setLeaveEmptyBusy(row.rowId);
    try{
      const body=leaveEmptyCommand(projectId,row);
      await source.leaveEmpty(projectId,row.rowId,body);
      finishLeaveEmpty(projectId,row.rowId);
      void refreshAfterDecision();
      if(!live.current)return;
      toast('Збережено рішення: рядок лишено порожнім.');
    }catch(error){
      const refused=error instanceof ApiError&&error.status===409
        &&['REVISION_CHANGED','ROW_LEAVE_EMPTY_NOT_ALLOWED','ROW_LEAVE_EMPTY_REQUEST_REUSED'].includes(error.code??'');
      if(refused){
        if(live.current)finishLeaveEmpty(projectId,row.rowId);
        void refreshAfterDecision(false);
      }
      if(!live.current)return;
      if(refused){
        toast('Рішення не збережено. Дані змінилися або дія недоступна. Перегляньте оновлену таблицю та прийміть нове рішення.');
      }else{
        toast('Результат запиту невідомий. Перевірте збережене рішення.');
      }
    }finally{leaveEmptyInFlight.current.delete(row.rowId);setLeaveEmptyBusy(null);}
  };

  if (tableError && !page) {
    const notReady = !source.demo;
    if(selection)return <div className="page"><p role="alert">Не вдалося підтвердити дані частини. Дії закрито.</p><button className="btn btn-secondary" onClick={parts.reload}>Оновити частини</button></div>;
    return (
      <div className="page">
        <h1>Перевірка</h1>
        <EmptyState title={notReady ? 'Таблиця цього проєкту ще недоступна в новому кабінеті' : 'Не вдалося відкрити таблицю'}
          action={<span className="actions">
            <button type="button" className="btn btn-secondary" onClick={() => void loadTable()}>Оновити</button>
            <a className="btn btn-secondary" href="/operator-legacy">Попередній кабінет</a>
            <a className="btn btn-ghost" href={routeHref({ name: 'project', projectId: 'demo', tab: 'review' })}>Демонстраційний проєкт</a>
          </span>}>
          {notReady ? 'Сервер ще не віддає таблицю проєкту. Поки працюйте в попередньому кабінеті або перегляньте демонстраційний проєкт.' : message(tableError)}
        </EmptyState>
      </div>
    );
  }
  if (!page) return <div className="page"><p className="note">Завантажую таблицю…</p></div>;

  const done = page.decisionsTotal - page.decisionsLeft;
  const resultBlockedReason = pendingResultBlock ?? (tableStale ? 'Дочекайтеся оновлення таблиці.' : resultNavigationBlockedReason(page));
  const resultStatus = tableStale ? 'Таблиця оновлюється' : resultBlockedReason ? `Результат заблоковано: ${resultBlockedReason}.`
    : page.result.canCreate ? 'Результат можна створити.' : 'Готовність результату ще не перевірено.';
  const isBlocked = (row: Row) => Boolean(row.blocker) || row.examination?.status === 'BLOCKED'
    || row.cells.some(cell => cell.state === 'conflict');
  const readyRows = page.rows.filter(row => row.rowState === 'ready' && !isBlocked(row)).length;
  const blockedRows = page.rows.filter(isBlocked).length;
  const percent = page.decisionsTotal === 0 ? 100 : Math.round((done / page.decisionsTotal) * 100);
  const pages = Math.max(1, Math.ceil(page.total / page.pageSize));
  const queue = page.rows.flatMap(row => row.cells.filter(cell => cell.questionState).map(cell => ({ row, cell })));
  const openQuestions = queue.filter(({ cell }) => cell.questionState === 'ACTIVE');
  const deferredQuestions = queue.filter(({ cell }) => cell.questionState === 'DEFERRED' || cell.hasDeferredQuestion);
  const nextQuestion = adjacentDecision(page, selected, 1, true);
  const questionList = (entries: typeof queue, showReason: boolean) => (
    <ul>{entries.map(({ row, cell }) => (
      <li key={JSON.stringify([row.rowId, cell.field])}>
        <button type="button" className="btn btn-ghost btn-sm"
          onClick={() => selectCell({ rowId: row.rowId, field: cell.field }, true)}>{row.part} · {cell.field}</button>
        {showReason && <span className="subtle">{cell.state === 'conflict' ? ' · Суперечливі дані' : ' · Потрібне рішення'}</span>}
      </li>
    ))}</ul>
  );

  return (
    <div className="review">
      <h1 className="vh">Перевірка</h1>
      <div className="review-bar">
        <div className="progress">
          <span className="progress-text">Рішень лишилось: <b className="num">{page.decisionsLeft}</b> з <span className="num">{page.decisionsTotal}</span></span>
          <span className="bar" role="progressbar" aria-label="Виконано рішень" aria-valuemin={0} aria-valuemax={100} aria-valuenow={percent}>
            <span className="bar-fill" style={{ width: `${percent}%` }} />
          </span>
        </div>
        <div className="search">
          <label htmlFor={searchId} className="vh">Пошук за Part #</label>
          <input id={searchId} ref={searchRef} type="search" placeholder="Пошук Part #" maxLength={200} value={q}
            onChange={e => { pendingOriginal.current = null; setQ(e.target.value); setPageNo(1); }}
            onKeyDown={e => { if (e.key === 'Escape') { pendingOriginal.current = null; setQ(''); setPageNo(1); e.currentTarget.blur(); } }} />
        </div>
        <label className="switch">
          <input type="checkbox" checked={filter === 'needsDecision'}
            onChange={e => { pendingOriginal.current = null; setFilter(e.target.checked ? 'needsDecision' : 'all'); setPageNo(1); }} />
          <span className="switch-track" aria-hidden="true"><span className="switch-knob" /></span>
          Лише потрібні рішення
        </label>
        <button className="btn btn-secondary btn-sm" type="button" aria-pressed={filter === 'blocked'}
          onClick={() => { pendingOriginal.current = null; setFilter(filter === 'blocked' ? 'all' : 'blocked'); setPageNo(1); }}>
          Конфлікти й блокування
        </button>
        {source.demo && <span className="demo-badge">Демонстраційні дані</span>}
        <div className="review-end">
          <button type="button" className="btn btn-secondary btn-sm" onClick={() => void loadTable()}>Оновити</button>
          <ActionBar actions={[{
            label: 'Створити результат', kind: 'primary',
            onRun: () => { window.location.hash = routeHref({ name: 'project', projectId, tab: 'result', runtimeRunId }); },
            ...(resultBlockedReason ? { blockedReason: resultBlockedReason } : {}),
          }]} />
        </div>
      </div>

      {queue.length > 0 && (
        <section className="review-questions" aria-label="Питання на цій сторінці">
          <div className="actions">
            <details>
              <summary>Відкриті питання на цій сторінці ({openQuestions.length})</summary>
              {questionList(openQuestions, true)}
            </details>
            <button type="button" className="btn btn-secondary btn-sm"
              disabled={!nextQuestion || sameCell(nextQuestion, selected)}
              onClick={() => { if (nextQuestion) selectCell(nextQuestion, true); }}>Наступне питання →</button>
            <details>
              <summary>Відкладені питання на цій сторінці ({deferredQuestions.length})</summary>
              {questionList(deferredQuestions, false)}
            </details>
          </div>
        </section>
      )}
      <div className="review-main">
        <div className="table-wrap" ref={tableRef}>
          <div role="status" aria-label="Стан перевірки">
            {tableStale && tableError
              ? <p className="note note-error" role="alert">Не вдалося оновити таблицю. {tableError.message}{' '}
                  <button type="button" className="btn btn-secondary btn-sm" onClick={() => void loadTable()}>Повторити</button></p>
              : <p className="note">{resultStatus}</p>}
            {!tableStale && page.rows.length > 0 && <p className="subtle">{`На цій сторінці: готові — ${readyRows}, заблоковані або з конфліктом — ${blockedRows}.`}</p>}
          </div>
          {!source.demo && <CommandNotice command={command} onRetry={() => void retryDecision()} />}
          {draftWarning && <p className="note note-error" role="alert">Чернетка не збережена в браузері. Скопіюйте введене перед виходом.</p>}
          {page.rows.length === 0
            ? <p className="note table-empty">{filter === 'blocked'
                ? 'За цим фільтром немає конфліктів і блокувань.'
                : q ? `Немає товарів з Part # «${q}».` : 'Рішень не лишилось.'}</p>
            : <DataTable page={page} selected={selected} focusSelected={focusSelected}
                onNotFound={row=>void markNotFound(row)} notFoundBusy={notFoundBusy??leaveEmptyBusy}
                onLeaveEmpty={row=>void leaveEmpty(row)} leaveEmptyBusy={leaveEmptyBusy} rowActionsLocked={tableStale}
                pendingCellCommand={command.uncertain || command.busy}
                onCopyOriginal={openCopyOriginal} onSelect={ref => selectCell(ref)} />}
          {pages > 1 && (
            <nav className="pager" aria-label="Сторінки таблиці">
              <button type="button" className="btn btn-sm btn-secondary" aria-disabled={pageNo <= 1 || undefined}
                onClick={() => { pendingOriginal.current = null; if (pageNo > 1) setPageNo(pageNo - 1); }}>Попередня</button>
              <span className="num">Сторінка {pageNo} з {pages}</span>
              <button type="button" className="btn btn-sm btn-secondary" aria-disabled={pageNo >= pages || undefined}
                onClick={() => { pendingOriginal.current = null; if (pageNo < pages) setPageNo(pageNo + 1); }}>Наступна</button>
            </nav>
          )}
        </div>
        {selected && (
          <SidePanel headingRef={headingRef} detail={currentDetail} loading={currentDetail === null && detailError === null} error={detailError}
            demo={source.demo} busy={busy || tableStale || !detailReady || command.uncertain}
            readOnlyReason={command.uncertain ? 'Спочатку перевірте попереднє рішення.' : tableStale ? 'Дочекайтеся оновлення таблиці.' : !detailReady ? 'Клітинка оновлюється.' : undefined}
            draft={loadDraft(positionScope, selected)}
            onDraft={value => setDraftWarning(!saveDraft(positionScope, selected, value))}
            onAction={runAction}
            onClose={() => selectCell(null)} />
        )}
      </div>
    </div>
  );
}
