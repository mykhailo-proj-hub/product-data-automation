import { useEffect, useState, type ReactNode } from 'react';
import { operatorApi } from '../services';
import { friendlyError } from '../components/CabinetData';
import { SummaryPreparation, initializationAlreadyExists } from './summaryPreparation';
import { intakeSummary, readIntakeWorkflow } from './intakeSummary';
import type { CapturedIntake, IntakeSummaryView } from './intakeSummary';
// One saved initialize command per project, shared with Settings across navigation.
export function useSummaryPreparation(projectId:string) {
 const [command]=useState(()=>new SummaryPreparation(projectId,{getItem:key=>sessionStorage.getItem(key),setItem:(key,value)=>sessionStorage.setItem(key,value),removeItem:key=>sessionStorage.removeItem(key)},async(url,body)=>{if(!operatorApi.connected)await operatorApi.connect();return operatorApi.post(url,body);}));
 return command;
}
export function IntakeContextSummary({capture,prepare=false,afterSummary}:{capture:CapturedIntake;prepare?:boolean;afterSummary?:(isReady:boolean)=>ReactNode}) {
 const [view,setView]=useState<IntakeSummaryView|null>(null);const [error,setError]=useState('');
 const [attempt,setAttempt]=useState(0);const [explicit,setExplicit]=useState(prepare);const [missing,setMissing]=useState(false);
 const command=useSummaryPreparation(capture.projectId);
 const [,redraw]=useState(0);
 useEffect(()=>{let active=true;setView(null);setError('');setMissing(false);
  void readIntakeWorkflow(capture,explicit,{get:url=>operatorApi.get(url),initialize:()=>command.execute(capture,false)})
   .catch(reason=>{
    if(!initializationAlreadyExists(reason))throw reason;
    return readIntakeWorkflow(capture,false,{get:url=>operatorApi.get(url),initialize:()=>command.execute(capture,false)});
   })
   .then(value=>{if(active)setView(intakeSummary(capture,value));})
   .catch(reason=>{if(active){setMissing(Boolean(reason&&typeof reason==='object'&&'status' in reason&&reason.status===404));setError(friendlyError(reason));}});
  return()=>{active=false;};
 },[capture.projectId,capture.snapshot.snapshotId,attempt]);
 return <><div className="cabinet-form">{view?<>
  <dl className="summary-list"><dt>Виробник</dt><dd>{view.manufacturer||'Потрібно уточнити виробника'}</dd><dt>Сайт із налаштувань</dt><dd>{view.sites.length?view.sites.map(site=><p key={site}><a href={site} target="_blank" rel="noopener noreferrer">{site}</a></p>):'Потрібно уточнити сайт'}</dd><dt>Повні копії, вилучені з обробки</dt><dd data-summary="full-copies">{view.fullCopies??'Ще не підтверджено'}</dd><dt>Групи повторів, які потребують рішення</dt><dd data-summary="unresolved-groups">{view.unresolvedGroups??'Ще не підтверджено'}</dd></dl>
  {view.needsSettings&&<p className="note" role="status">Потрібно перевірити налаштування зведення.</p>}
  <p className="subtle">{view.context==='applied'?'Показано застосовані налаштування.':view.context==='draft'?'Показано чернетку налаштувань. Перевірте її перед початком.':'Налаштування не відповідають прочитаній таблиці. Перевірте їх у проєкті.'} Сайт із налаштувань ще не є підтвердженим джерелом характеристик.</p>
 </>:error?<p className="note note-error" role="alert">{error}</p>:<p role="status">Готуємо зведення…</p>}
 <button className="btn btn-secondary" disabled={command.busy} onClick={()=>{setExplicit(true);setAttempt(n=>n+1);}}>{missing?'Підготувати зведення':'Оновити зведення'}</button>
 <p className="note note-error" role={command.error?"alert":undefined}>{command.blockedReason(capture)||command.error}</p>
 {command.pending&&<><p className="note" role="status">Є незавершений запит підготовки. Читання зведення не підтверджує його завершення.</p><button className="btn btn-secondary" disabled={command.busy||Boolean(command.blockedReason(capture))} onClick={async()=>{const result=command.execute(capture,true);redraw(n=>n+1);try{await result;}catch{}finally{setExplicit(false);setAttempt(n=>n+1);}}}>Повторити незавершений запит</button></>}
 </div>{afterSummary?.(view?.structuralReady===true)}</>;
}
