import { useEffect, useRef, useState } from 'react';
import { ApiError, newIdempotencyKey } from '../api';
import { CommandNotice, friendlyError, useCommand } from '../components/CabinetData';
import { operatorApi } from '../services';
import { checkedPreview, exclusionReceipt, exclusionRequest, rowView, type Exclusion, type InputRow } from './inputRows';

type Preview = NonNullable<ReturnType<typeof checkedPreview>>;
const reasons:Record<string,string>={
  missing_part:'Немає Part #',
  missing_value:'Немає Part #',
  unreadable_character:'У Part # є невидимий символ',
  unreadable_part:'Не вдалося прочитати Part #',
};

// Disabled or removed controls leave focus on the document. Respect the
// operator's new position if they moved while waiting for a reply.
function focusIfLost(node:HTMLElement|null) {
  if(document.activeElement===document.body)node?.focus();
}

export function useInputRows(projectId:string,path:string,workflow:unknown,blocked:boolean,dirty:boolean,reload:()=>void,columnHint:string|null) {
  const view=rowView(workflow,projectId);
  const hasRows=!!workflow && typeof workflow==='object' && ('rows' in workflow || 'selection' in workflow);
  const applyUrl=path+'/selection/apply';
  const noticeRef=useRef<HTMLParagraphElement>(null);
  const retryRef=useRef<HTMLDivElement>(null);
  function rejected(error:ApiError) {
    if(error.code==='APPLIED_CONTEXT_REQUIRED'){
      setNotice('Застосуйте контекст перед відбором. Перевірте призначення колонок.');
    }else if(error.status===409){
      setNotice('Відбір змінився. Звірте оновлені рядки ще раз.');
      reload();
    }else if(error.status===422 || error.status===400){
      setNotice('Відбір відхилено. Оновіть дані та перевірте вибраний рядок.');
      reload();
    }else setNotice(friendlyError(error));
  }
  const command=useCommand(projectId+':input-rows',{
    durableRequest:request=>exclusionRequest(request,applyUrl),
    validateResponse:(data,sent)=>exclusionReceipt(data,sent,projectId),
    onRefused:rejected,
  });
  const [notice,setNotice]=useState('');
  const [review,setReview]=useState<{preview:Preview;row:InputRow;basis:unknown}|null>(null);
  const cancelRef=useRef<HTMLButtonElement>(null);
  useEffect(()=>{
    if(notice)focusIfLost(noticeRef.current);
    else if(command.error && !command.busy)
      focusIfLost(retryRef.current?.querySelector('button') ?? retryRef.current);
  },[notice,command.error,command.busy]);
  const [reading,setReading]=useState(false);
  const inFlight=useRef(false);
  const trigger=useRef<HTMLButtonElement|null>(null);
  const current=useRef(workflow);
  current.current=workflow;
  const active=review?.basis===workflow ? review : null;
  useEffect(()=>{if(active)focusIfLost(cancelRef.current);},[active]);
  const locked=reading || !!active || command.busy || command.uncertain;
  const invalid=hasRows && !view;
  const cannotPrepare=invalid || locked || (view!==null && !view.selection.inputSelectionReady);

  async function preview(row:InputRow,button:HTMLButtonElement) {
    if(!view || blocked || dirty || locked || inFlight.current)return;
    inFlight.current=true;
    trigger.current=button;
    setNotice('');setReading(true);
    const intent:Exclusion={requestId:newIdempotencyKey(),expected:view.expected,
      command:{action:'INPUT_EXCLUDE',scopeRowIds:[row.rowId]}};
    try {
      if(!operatorApi.connected)await operatorApi.connect();
      const result=await operatorApi.post(path+'/selection/preview',{...intent});
      if(current.current!==workflow)return;
      const checked=checkedPreview(result,view,intent);
      if(!checked){
        setNotice('Показаний відбір не відповідає запиту. Звірте оновлені дані.');
        reload();
      }else setReview({row,basis:workflow,preview:checked});
    }catch(error){
      if(current.current!==workflow)return;
      if(error instanceof ApiError && error.status>=400 && error.status<500 && error.status!==408)rejected(error);
      else setNotice('Не вдалося перевірити відбір. Зміни не надсилалися. Спробуйте ще раз.');
    }finally{inFlight.current=false;setReading(false);}
  }

  async function submit(retry:boolean) {
    if(command.busy || blocked || dirty || inFlight.current || (!retry && (!active || command.uncertain)))return;
    inFlight.current=true;
    setNotice('');
    try {
      const result=retry ? await command.retry() : await command.run(applyUrl,active!.preview.body);
      setReview(null);
      if(result){
        setNotice('Відбір підтверджено. Звірте актуальний список перед підготовкою товарів.');
        reload();
      }
    }finally{inFlight.current=false;}
  }

  const selection=view?.selection;
  const excluded=new Set(selection?.excludedRowIds);
  const problems=new Map<string,Set<string>>();
  for(const b of selection?.rowBlockers ?? []){
    const labels=problems.get(b.rowId) ?? new Set<string>();
    const cell=typeof b.coordinate==='string' && /^[A-Z]{1,3}[1-9][0-9]*$/.test(b.coordinate)?b.coordinate:null;
    const reason=Object.hasOwn(reasons,b.code)?reasons[b.code]!:'Перевірте обов’язкові дані рядка';
    labels.add(cell?reason+' ('+cell+')':reason);
    problems.set(b.rowId,labels);
  }
  const problemRows=view?.rows.filter(r=>problems.has(r.rowId)) ?? [];
  const displayed=view?.rows.filter(row=>!excluded.has(row.rowId) && row.rowId!==active?.row.rowId) ?? [];
  const list=<div className="settings-table-wrap" tabIndex={0} role="region" aria-label="Рядки таблиці">
    <table className="settings-table" aria-label={active?'Рядки після застосування':'Відібрані рядки'}>
      <thead><tr><th scope="col">Рядок таблиці</th><th scope="col">Part #</th><th scope="col">Стан</th></tr></thead>
      <tbody>{displayed.map(row=><tr key={row.rowId}>
        <th scope="row">{row.sourceRow}</th><td>{row.partText || '—'}</td>
        <td>{problems.has(row.rowId)?'Потребує рішення':'У відборі'}</td>
      </tr>)}</tbody>
    </table>
  </div>;
  const firstLoad=!view && !invalid && !command.uncertain && !notice;
  const panel=firstLoad ? null : <section className="cabinet-card input-rows" aria-label="Вхідні рядки">
    <h2>Вхідні рядки</h2>
    {command.error&&<div tabIndex={-1} ref={retryRef}><CommandNotice command={command} onRetry={()=>void submit(true)}/></div>}
    {notice&&<p ref={noticeRef} tabIndex={-1} role="status" className="note">{notice}</p>}
    {invalid&&<p role="alert" className="note note-error">Не вдалося звірити рядки зі знімком. <button className="btn btn-secondary btn-sm" onClick={reload}>Оновити відбір</button></p>}
    {view&&selection&&<>
      <p>Зараз у відборі <strong>{selection.keptRowIds.length}</strong> з {view.rows.length}. Виключено <strong>{excluded.size}</strong>.</p>
      {!selection.structuralReady&&!columnHint&&<p className="note">Спочатку виправте структуру вхідної таблиці.</p>}
      {selection.unresolvedGroups.length>0&&<p className="note">Групи рядків, які потребують окремого рішення, — {selection.unresolvedGroups.length}.</p>}
      {dirty&&problemRows.length>0&&<p className="note">Застосуйте зміни контексту перед відбором.</p>}
      {problemRows.map(row=><div key={row.rowId} className="input-row-problem">
        <p><strong>Рядок {row.sourceRow}</strong> · {[...problems.get(row.rowId)!].join(' · ')}</p>
        <button className="btn btn-secondary btn-sm" disabled={locked||blocked||dirty||!selection.structuralReady}
          onClick={e=>void preview(row,e.currentTarget)}>Не обробляти рядок {row.sourceRow}</button>
      </div>)}
      {reading&&<p role="status">Перевіряємо майбутній відбір…</p>}
      {active&&<fieldset className="input-row-preview" disabled={command.busy||blocked||dirty}>
        <legend>Перевірте відбір</legend>
        <p id="exclusion-row">Рядок <strong>{active.row.sourceRow}</strong> залишиться у вихідній таблиці. До обробки він не потрапить.</p>
        <p id="exclusion-count">Залишиться у відборі <strong>{active.preview.count}</strong> з {view.rows.length}.
          {!active.preview.ready&&' Для підготовки товарів ще потрібні інші рішення.'}</p>
        {list}
        <div className="actions">
          <button type="button" ref={cancelRef} className="btn btn-secondary" onClick={()=>{
            setReview(null);requestAnimationFrame(()=>focusIfLost(trigger.current));
          }}>Повернутися до вибору</button>
          <button type="button" className="btn btn-primary" aria-describedby="exclusion-row exclusion-count" onClick={()=>void submit(false)}>Застосувати відбір</button>
        </div>
      </fieldset>}
      {excluded.size>0&&<div aria-label="Виключені рядки" role="group">
        {view.rows.filter(r=>excluded.has(r.rowId)).map(row=><p key={row.rowId}><strong>Рядок {row.sourceRow}</strong> · <span>{
          selection.exclusionReasons[row.rowId]==='operator_input_exclusion'?'Виключено оператором':
          selection.exclusionReasons[row.rowId]==='duplicate_full_match'?'Повна копія іншого рядка':'Виключено під час відбору дублів'
        }</span></p>)}
      </div>}
      <details className="details" hidden={!!active}>
        <summary>Список відібраних рядків ({selection.keptRowIds.length})</summary>
        {!active&&list}
      </details>
    </>}
  </section>;
  return {panel,locked,cannotPrepare};
}
