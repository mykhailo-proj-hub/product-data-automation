import { useEffect, useId, useLayoutEffect, useRef, useState, type Ref } from 'react';
import type { Candidate, CellAction, CellDetail, CorrectionDraft, CorrectionInput } from '../review/types';
import { isPhotoAction } from '../review/types';
import { ActionBar, type Action } from './ActionBar';
import { Details } from './Details';
import { Icon } from './Icon';
import { KeyHints } from './KeyHints';
import { SourcePreview } from './SourcePreview';
import { OPTIONAL_OMISSION_LABEL, StatePill } from './StatePill';
import { CorrectionForm } from './CorrectionForm';
import { letterKeysEnabled, saveLetterKeys } from '../keys';
import { rowReasonLabel } from '../review/rowReasons';

const LONG_TEXT = new Set(['Name', 'Description', 'Specification']);

interface Props {
  headingRef?: Ref<HTMLHeadingElement>;
  detail: CellDetail | null;
  loading: boolean;
  error: string | null;
  demo: boolean;
  busy: boolean;
  readOnlyReason?: string;
  draft: CorrectionDraft | null;
  onDraft: (value: CorrectionDraft | null) => void;
  onAction: (action: CellAction, manualValue?: string, proof?: CorrectionInput) => void;
  onClose: () => void;
}

function ManualForm({ field, initial, busy, onDraft, onSave, onCancel }: {
  field: string; initial: string; busy: boolean;
  onDraft: (value: string) => void; onSave: (value: string) => void; onCancel: () => void;
}) {
  const id = useId();
  const [value, setValue] = useState(initial);
  const [error, setError] = useState<string | null>(null);
  const change = (next: string) => { setValue(next); setError(null); onDraft(next); };
  const submit = () => {
    if (value.trim() === '') { setError('Введіть значення.'); return; }
    onSave(value.trim());
  };
  const props = {
    id, value, autoFocus: true, 'aria-invalid': error !== null || undefined,
    'aria-describedby': error ? `${id}-error` : undefined,
    onChange: (e: { target: { value: string } }) => change(e.target.value),
  };
  return (
    <form className="edit" onSubmit={e => { e.preventDefault(); submit(); }}>
      <label htmlFor={id}>Нове значення для {field}</label>
      {LONG_TEXT.has(field) ? <textarea rows={4} {...props} /> : <input type="text" {...props} />}
      {error && <span id={`${id}-error`} className="field-error" role="alert">{error}</span>}
      <div className="actions">
        <button type="submit" className="btn btn-primary" aria-disabled={busy || undefined}>Зберегти</button>
        <button type="button" className="btn btn-ghost" onClick={onCancel}>Скасувати</button>
      </div>
    </form>
  );
}

const approval = (action: CellAction) => action.actionType === 'APPROVE' || action.actionType === 'SELECT_CANDIDATE';
const recordsDecision = (action: CellAction) => approval(action) || action.actionType === 'REJECT';

function assetUrl(candidateId: string, asset: {runId: string; reviewRevision: string}) {
  return `/v1/operator/runs/${encodeURIComponent(asset.runId)}/assets/${encodeURIComponent(candidateId)}?revision=${encodeURIComponent(asset.reviewRevision)}`;
}

function PhotoPreview({ candidate, photo, onView }: { candidate: Candidate; photo: NonNullable<Candidate['photo']>; onView?: () => void }) {
  const [unavailable, setUnavailable] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const url = assetUrl(candidate.candidateId, photo);
  return (
    <>
      {unavailable ? <p className="note">Збережене фото недоступне для перегляду.</p>
        : <img className="review-photo" src={url} alt={candidate.value || 'Збережене фото товару'} loading="lazy"
            onLoad={() => setLoaded(true)} onError={() => setUnavailable(true)} />}
      {loaded && !unavailable && onView && photo.state === 'INCLUDED' &&
        <button type="button" className="btn btn-secondary btn-sm" onClick={onView}>Я перевірив збережене фото</button>}
      <p className="note">{photo.state === 'EXCLUDED' ? 'Не включено у фінальну версію' : 'Доступне для вибору'}</p>
      {photo.state === 'EXCLUDED' && !photo.canRestore &&
        <p className="subtle">Цю копію можна повернути до вибору з картки, де її виключили.</p>}
    </>
  );
}

function DocumentDownload({ candidate, file, onView }: {
  candidate: Candidate; file: NonNullable<Candidate['archivedDocument']>; onView?: () => void;
}) {
  const url = assetUrl(candidate.candidateId, file);
  const request = useRef<AbortController | null>(null);
  const [state, setState] = useState<'idle' | 'loading' | 'error'>('idle');
  useEffect(() => () => request.current?.abort(), []);

  async function download() {
    if (request.current) return;
    const controller = new AbortController();
    request.current = controller;
    setState('loading');
    try {
      // A click can also download a 409 response. Count only the current PDF.
      const response = await fetch(url, { signal: controller.signal, mode: 'same-origin', redirect: 'error' });
      if (response.status !== 200 || response.headers.get('content-type')?.split(';')[0]?.trim() !== 'application/pdf')
        throw new Error('Document unavailable');
      const pdf = await response.blob();
      if (controller.signal.aborted) return;
      if (!pdf.size) throw new Error('Empty document');
      const link = document.createElement('a');
      link.download = candidate.value || 'document.pdf';
      link.href = URL.createObjectURL(pdf);
      try { link.click(); } finally { setTimeout(() => URL.revokeObjectURL(link.href), 0); }
      setState('idle');
      onView?.();
    } catch {
      if (!controller.signal.aborted) setState('error');
    } finally {
      request.current = null;
    }
  }

  return <>
    <a className="source-link" href={url} download={candidate.value || true} aria-disabled={state === 'loading'}
      onClick={event => { event.preventDefault(); void download(); }}>Завантажити збережений документ</a>
    {state === 'loading' && <p className="note" role="status">Завантажую документ…</p>}
    {state === 'error' && <p className="note note-error" role="alert">
      Не вдалося завантажити документ. Спробуйте ще раз або відкрийте картку заново.
    </p>}
  </>;
}

function candidateValue(candidate: Candidate) {
  return candidate.unit ? `${candidate.value} ${candidate.unit}` : candidate.value;
}

function DecisionConfirmation({ action, candidate, cell, busy, onCancel, onConfirm }: {
  action: CellAction; candidate?: Candidate; cell: CellDetail['cell']; busy: boolean;
  onCancel: () => void; onConfirm: () => void;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const title = useId();
  // A layout effect closes the dialog while it is still in the page, so the browser returns focus to the opener.
  useLayoutEffect(() => {
    const dialog = ref.current;
    dialog?.showModal();
    return () => { dialog?.close(); };
  }, []);
  return (
    <dialog ref={ref} aria-labelledby={title} className="decision-dialog" onCancel={e => { e.preventDefault(); onCancel(); }}>
      <h3 id={title}>{approval(action) ? 'Погодити значення' : 'Відхилити значення'}</h3>
      <p>{cell.part} · {cell.field}</p>
      <p className="valtext">{(candidate ? candidateValue(candidate) : cell.display) || 'Порожнє значення'}</p>
      <div className="actions">
        <button type="button" className="btn btn-ghost" autoFocus onClick={onCancel}>Скасувати</button>
        <button type="button" className="btn btn-primary" disabled={busy} onClick={onConfirm}>Записати рішення</button>
      </div>
    </dialog>
  );
}

function PanelKeys() {
  const [letterKeys, setLetterKeys] = useState(letterKeysEnabled);
  return (
    <>
      <KeyHints hints={[[['F6'], 'клітинка ↔ панель'], [['←', '↑', '→', '↓'], 'між клітинками'],
        ...(letterKeys ? [[['J'], 'наступне рішення'], [['K'], 'попереднє']] as Array<[string[], string]> : []), [['Esc'], 'закрити']]} />
      <label className="key-toggle">
        <input type="checkbox" checked={letterKeys}
          onChange={event => { saveLetterKeys(event.target.checked); setLetterKeys(event.target.checked); }} />
        Клавіші J, K і /
      </label>
    </>
  );
}

// Decision panel next to the table (FR-002, FR-003): value, its source, and only the allowed actions.
export function SidePanel({ headingRef, detail, loading, error, demo, busy, readOnlyReason, draft, onDraft, onAction, onClose }: Props) {
  const [editing, setEditing] = useState(draft !== null);
  const [pendingQueueAction, setPendingQueueAction] = useState<CellAction | null>(null);
  const [pendingDecision, setPendingDecision] = useState<CellAction | null>(null);
  const [viewedSources, setViewedSources] = useState<ReadonlySet<Candidate>>(() => new Set());
  const cellKey = detail ? `${detail.cell.rowId}|${detail.cell.field}|${detail.cell.revision}` : '';
  // Reset the editor when another cell (or a new revision of it) opens; a saved draft reopens it.
  useEffect(() => { setEditing(draft !== null); }, [detail]);
  useEffect(() => {
    setPendingQueueAction(null);
    setPendingDecision(null);
    setViewedSources(new Set());
  }, [detail]);

  if (!detail) {
    return (
      <aside className="panel" aria-label="Рішення по клітинці">
        <div className="panel-body"><p className="note">{error ?? (loading ? 'Завантажую…' : 'Оберіть клітинку в таблиці.')}</p></div>
      </aside>
    );
  }

  const { cell, candidates, actions } = detail;
  const run = (action: CellAction, manualValue?: string, proof?: CorrectionInput) => {
    if (!busy) onAction(action, manualValue, proof);
  };
  const manual = actions.find(a => a.actionType === 'MANUAL_VALUE');
  const correctionSources = detail.correctionSources ?? [];
  const candidateFor = (action: CellAction) => action.candidateId
    ? candidates.find(candidate => candidate.candidateId === action.candidateId)
    : candidates.length === 1 ? candidates[0] : undefined;
  const sourceNotReviewed = (action: CellAction) => {
    const candidate = candidateFor(action);
    return approval(action) && candidate && (candidate.photo || candidate.archivedDocument || candidate.source.url || candidate.source.excerpt)
      && !viewedSources.has(candidate);
  };
  const markViewed = (candidate: Candidate) => setViewedSources(seen => new Set(seen).add(candidate));
  const preview = (candidate: Candidate) => {
    const onView = actions.some(action => approval(action) && candidateFor(action) === candidate)
      ? () => markViewed(candidate) : undefined;
    return (
    <>
      {candidate.photo && <PhotoPreview key={candidate.photo.reviewRevision} candidate={candidate} photo={candidate.photo}
        onView={onView} />}
      {candidate.archivedDocument && <DocumentDownload key={assetUrl(candidate.candidateId, candidate.archivedDocument)}
        candidate={candidate} file={candidate.archivedDocument} onView={onView} />}
      {candidate.decision && <p className="note">{candidate.decision === 'REJECT' ? 'Відхилено' : 'Погоджено'}</p>}
      {candidate.correction && <>
        <p className="note">Пропозиція виправлення</p>
        <p className="note">Початкове значення: {candidate.correction.originalValue || 'порожнє'}</p>
      </>}
      <SourcePreview source={candidate.source} demo={demo}
        onView={onView} />
    </>
    );
  };
  const queueLabel = (action: CellAction) => action.actionType === 'DEFER' ? 'Відкласти питання'
    : action.actionType === 'RESUME' ? 'Повернути до перевірки' : undefined;
  const confirmation = pendingQueueAction && actions.includes(pendingQueueAction) ? pendingQueueAction : null;
  const decision = pendingDecision && actions.includes(pendingDecision) ? pendingDecision : null;
  const onCandidate = (a: CellAction) => (isPhotoAction(a.actionType) || (candidates.length > 1 && recordsDecision(a)))
    && candidateFor(a) !== undefined;
  const button = (a: CellAction): Action => ({
      label: queueLabel(a) ? `${queueLabel(a)}…`
        : a.actionType === 'MANUAL_VALUE' && !demo && correctionSources.length ? 'Виправити' : a.label,
      kind: a.actionType === 'APPROVE' ? 'primary' : a.actionType === 'DEFER' || a.actionType === 'REJECT' ? 'ghost' : 'secondary',
      blockedReason: readOnlyReason ?? (sourceNotReviewed(a) ? 'Спочатку перегляньте джерело цього значення.'
        : a.actionType === 'MANUAL_VALUE' && !demo && !correctionSources.length
          ? 'Немає придатного збереженого доказу для виправлення цього поля.' : undefined),
      onRun: a.actionType === 'MANUAL_VALUE' ? () => setEditing(true)
        : isPhotoAction(a.actionType) ? () => run(a)
        : queueLabel(a) ? () => setPendingQueueAction(a) : () => { if (!busy) setPendingDecision(a); },
  });
  const bar = actions.filter(a => !onCandidate(a)).map(button);

  return (
    <aside className="panel" aria-label="Рішення по клітинці" aria-busy={loading || busy}>
      <header className="panel-head">
        <div className="panel-top">
          <span className="eyebrow"><span className="mono">{cell.part}</span> · рядок {cell.sourceRow}</span>
          <button type="button" className="icon-btn" aria-label="Закрити панель" onClick={onClose}><Icon name="close" /></button>
        </div>
        <h2 className="field-name" tabIndex={-1} ref={headingRef}>{cell.field}</h2>
        <StatePill state={cell.optionalOmission ? 'empty' : cell.state}
          label={cell.optionalOmission ? OPTIONAL_OMISSION_LABEL : undefined} />
      </header>

      <div className="panel-body">
        {cell.optionalOmission ? <p className="note">Для цього необов’язкового поля дозволено порожнє значення.</p>
          : detail.note && <p className="note">{detail.note}</p>}
        {detail.rowState === 'needsDecision' && <p className="note">{rowReasonLabel(detail.rowReason)}</p>}
        {detail.examination && <p className="note">{detail.examination.label}</p>}
        {cell.state === 'conflict' && <div className="note">
          <p><strong>Джерела суперечать одне одному.</strong></p>
          <p>Звірте значення й точний артикул у збережених джерелах. Якщо розбіжність не вдалося пояснити, залиште поле на перевірці.</p>
        </div>}
        {detail.blocker === 'EVIDENCE_CONFLICT' && cell.state !== 'conflict' &&
          <p className="note">У цього товару є суперечливі докази. Перевірте поля зі статусом «Джерела різні».</p>}
        {detail.blocker === 'ROW_BLOCKED' && <p className="note">{detail.examination || detail.rowReason
          ? 'З’ясуйте причину блокування перед погодженням даних.'
          : 'Перевірку товару призупинено. Звірте відповідність товару та наявні докази.'}</p>}
        {detail.documentCoverageStatus && <p className="note">{detail.documentCoverageStatus.label}</p>}
        {error && <p className="note note-error" role="alert">{error}</p>}

        {candidates.length > 1 ? (
          <div className="cands">
            {candidates.map(c => {
              const candidateActions = actions.filter(action => onCandidate(action) && candidateFor(action) === c);
              return (
                <section key={c.candidateId} className="cand" aria-label={`Варіант: ${c.source.label}`}>
                  <span className="cand-v num">{candidateValue(c)}</span>
                  {preview(c)}
                  {candidateActions.length > 0 && <ActionBar actions={candidateActions.map(button)} />}
                </section>
              );
            })}
          </div>
        ) : candidates.length === 1 ? (
          <div className="valbox">
            <p className="valtext">{candidates[0]!.value}</p>
            {preview(candidates[0]!)}
            {actions.some(onCandidate) && <ActionBar actions={actions.filter(onCandidate).map(button)} />}
          </div>
        ) : cell.display && cell.display !== '—' ? (
          <div className="valbox"><p className="valtext">{cell.display}</p></div>
        ) : null}

        {editing && manual && !demo && correctionSources.length > 0 ? (
          <CorrectionForm key={cellKey} field={cell.field} initial={draft} sources={correctionSources} busy={busy}
            onDraft={onDraft} onSave={(value, proof) => run(manual, value, proof)}
            onCancel={() => { onDraft(null); setEditing(false); }} />
        ) : editing && manual && demo ? (
          <ManualForm field={cell.field} initial={draft?.value ?? (cell.display === '—' ? '' : cell.display)} busy={busy}
            onDraft={value => onDraft({value, parameter: '', reference: ''})}
            onSave={value => { onDraft(null); run(manual, value); }}
            onCancel={() => { onDraft(null); setEditing(false); }} />
        ) : confirmation ? (
          <div className="actions">
            <button type="button" className="btn btn-secondary" disabled={busy} onClick={() => {
              setPendingQueueAction(null);
              run(confirmation);
            }}>{queueLabel(confirmation)}</button>
            <button type="button" className="btn btn-ghost" onClick={() => setPendingQueueAction(null)}>Скасувати</button>
          </div>
        ) : bar.length > 0 && <ActionBar actions={bar} />}

        <Details items={detail.details} />
      </div>

      <footer className="panel-foot">
        <PanelKeys />
      </footer>
      {decision && <DecisionConfirmation action={decision} candidate={candidateFor(decision)} cell={cell} busy={busy}
        onCancel={() => setPendingDecision(null)}
        onConfirm={() => {
          if (sourceNotReviewed(decision)) return;
          setPendingDecision(null);
          run(decision);
        }} />}
    </aside>
  );
}
