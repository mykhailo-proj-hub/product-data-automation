import { useProjectParts, partContentKey, MemberLifecycle } from '../components/ProjectParts';
import { partQuery, sameSelection, validatePreparation, serverBlocksNew, exactFinal, type PartSelection } from '../review/bridgeParts';
import { useEffect, useState } from 'react';
import { operatorApi } from '../services';
import { WritebackCommand, validateReceipt, displayCell } from './resultCommand';
import type { Receipt, WritebackBinding } from './resultCommand';
export type { Receipt, WritebackBinding } from './resultCommand';
import { LoadNotice, useLoad } from '../components/CabinetData';
import type { TablePage } from '../review/types';
import { routeHref } from '../router';
import { FinalPreparation, EmptySourceSummaryView } from './FinalPreparation';
import { ReceiptCells } from '../components/ReceiptCells';
import { exportIssueLabel } from './exportIssues';
import { ExportReadiness } from './ExportReadiness';
interface WritebackTarget extends Partial<WritebackBinding> {available:boolean;sheetTitle:string|null;snapshotRef:string|null;reasonCode:string|null;zipOnlyFields?:Record<string,number>;selection?:PartSelection;preparation?:{runtimeRunId:string;finalVersionRef:string|null;selection?:PartSelection};}
type ResultProps={projectId:string;initialReceipt?:Receipt|null};
function setupMessage(code:string|null):string|null {
 switch(code){
  case 'WRITEBACK_SNAPSHOT_BINDING_REQUIRED':return 'Не вдалося звірити результат із вхідним знімком. Перевірте версію таблиці, порядок колонок і типи заголовків. Непорожні заголовки мають бути текстовими.';
  case 'WRITE_TARGET_NOT_ALLOWED':return 'Запис у цю таблицю не дозволено. Попросіть власника проєкту перевірити, чи вибрано погоджену тестову копію.';
  case 'WRITE_SCOPE_MISSING':return 'Не підтверджено право на запис у Google Таблиці. Зверніться до власника проєкту.';
  case 'WRITEBACK_TRANSPORT_NOT_CONFIGURED':return 'Запис у таблицю не налаштовано. Зверніться до адміністратора.';
  default:return null;
 }
}
export function ResultScreen(props:ResultProps) {
 return <ProjectResult key={props.projectId} {...props}/>;
}
function ProjectResult({projectId,initialReceipt=null}:ResultProps) {
 const parts=useProjectParts();const selection=parts.selection;const suffix=partQuery(selection?.runtimeRunId);
 const [authorityReadStarted,setAuthorityReadStarted]=useState(!parts.readinessPending);
 useEffect(()=>{if(!parts.readinessPending)setAuthorityReadStarted(true);},[parts.readinessPending]);
 const readAuthority=authorityReadStarted||!parts.readinessPending;
 const table=useLoad<TablePage>(readAuthority?`/v1/operator/projects/${encodeURIComponent(projectId)}/table${suffix}`:null);
 const target=useLoad<WritebackTarget>(readAuthority?`/v1/operator/projects/${encodeURIComponent(projectId)}/writeback-target${suffix}`:null);
 const headMatches=target.data?.preparation?.finalVersionRef===(parts.part?.result.finalVersionRef??null);
 const echoes=!parts.readinessPending&&(parts.legacy||!!selection&&headMatches&&table.data?.projectId===projectId&&sameSelection(table.data.selection,selection)&&validatePreparation(target.data,selection));
 const [displayPreparation,setDisplayPreparation]=useState<WritebackTarget['preparation']|null>(null);
 const [refreshFence,setRefreshFence]=useState<{previous:WritebackTarget|null}|null>(null);
 const [revalidationEpoch,setRevalidationEpoch]=useState(0);
 const [exportEpoch,setExportEpoch]=useState(0);
 // Kept only in this exact part's mounted view. This is a request to recheck, never permission to export.
 const [exportIntent,setExportIntent]=useState<{runId:string;planToken:string}|null>(null);
 const livePreparation=typeof target.data?.preparation?.runtimeRunId==='string'&&target.data.preparation.runtimeRunId.length>0
  &&(target.data.preparation.finalVersionRef===null||typeof target.data.preparation.finalVersionRef==='string')?target.data.preparation:null;
 // Retain only display identity. Commands never use a retained target response.
 useEffect(()=>{if(!parts.readinessPending&&target.data)setDisplayPreparation(livePreparation?{runtimeRunId:livePreparation.runtimeRunId,finalVersionRef:livePreparation.finalVersionRef}:null);},[target.data,parts.readinessPending]);
 useEffect(()=>{if(target.data&&refreshFence&&target.data!==refreshFence.previous)setRefreshFence(null);},[target.data,refreshFence]);
 const preparation=target.data&&!parts.readinessPending?livePreparation:displayPreparation;
 const authorityFresh=!parts.readinessPending&&Boolean(target.data&&(!refreshFence||target.data!==refreshFence.previous));
 const preparationAuthority=echoes&&authorityFresh&&Boolean(livePreparation&&preparation&&livePreparation.runtimeRunId===preparation.runtimeRunId);
 function refreshAuthority(){setExportIntent(null);setExportEpoch(n=>n+1);setRefreshFence({previous:target.data});target.reload();table.reload();}
 const [prepared,setPrepared]=useState<{runtimeRunId:string;finalVersionRef:string;awaitingExportHead:boolean}|null>(null);
 const runtime=target.data?.preparation?.runtimeRunId;
 // A confirmed new proposal invalidates an older target immediately. Only a
 // fresh target for its final (or a genuinely new runtime) can restore binding.
 const finalFence=!prepared||typeof runtime==='string'&&(runtime!==prepared.runtimeRunId||target.data?.finalVersionRef===prepared.finalVersionRef);
 const binding:WritebackBinding|null=echoes&&authorityFresh&&finalFence&&target.data?.available===true&&typeof target.data.finalVersionRef==='string'
  &&typeof target.data.spreadsheetId==='string'&&typeof target.data.sheetId==='number'&&Number.isSafeInteger(target.data.sheetId)&&target.data.sheetId>=0
  ?{finalVersionRef:target.data.finalVersionRef,spreadsheetId:target.data.spreadsheetId,sheetId:target.data.sheetId}:null;
 const [localCommand]=useState(()=>parts.command??new WritebackCommand(projectId,{
   getItem:key=>window.sessionStorage.getItem(key),setItem:(key,value)=>window.sessionStorage.setItem(key,value),removeItem:key=>window.sessionStorage.removeItem(key),
 },async(url,body)=>{if(!operatorApi.connected)await operatorApi.connect();return operatorApi.post<unknown>(url,body);}));
 const command=parts.command??localCommand;
 const [,redraw]=useState(0);
 const [lifecycle]=useState(()=>new MemberLifecycle());
 lifecycle.bind(partContentKey(selection)+String(target.data?.preparation?.finalVersionRef));
 useEffect(()=>{lifecycle.activate();return()=>lifecycle.dispose();},[lifecycle]);
 const complete=lifecycle.completion(()=>{redraw(n=>n+1);refreshAuthority();},()=>{void parts.refresh();});
 const initial=validateReceipt(initialReceipt);
 const currentHead=selection&&echoes?exactFinal(target.data,selection,parts.part?.result.finalVersionRef):null;
 // A newly prepared version supersedes the old export even before its first read returns.
 // Release this export-only fence once the catalogue and target confirm that version.
 // A later version still needs its own manual check. The write fence stays independent.
 const awaitingHead=prepared?.awaitingExportHead&&prepared.runtimeRunId===runtime;
 const exportHead=awaitingHead&&prepared.finalVersionRef!==currentHead?null:currentHead;
 useEffect(()=>{
  if(awaitingHead&&authorityFresh&&exportHead){
   setPrepared(value=>value===prepared?{...value,awaitingExportHead:false}:value);
  }
 },[awaitingHead,authorityFresh,exportHead,prepared]);
 const receipt=(!selection||sameSelection(command.originSelection,selection)&&command.body?.finalVersionRef===currentHead?command.receipt:null)??(parts.legacy?initial:null);
 const currentWriteUnknown=parts.part?.result.state==='UNKNOWN'||receipt?.status==='UNKNOWN';
 useEffect(()=>{
  if(parts.readinessFailed||currentWriteUnknown||(!parts.readinessPending&&(!authorityFresh||exportIntent?.runId!==exportHead))){
   setExportIntent(null);
  }
 },[parts.readinessFailed,parts.readinessPending,currentWriteUnknown,authorityFresh,exportHead,exportIntent]);
 const missingIdentity=initial!==null&&!command.hasCommand;
 const gate=echoes&&table.data?.projectId===projectId&&table.data.result?.canCreate===true;
 const globalBlocked=!!parts.catalogue&&serverBlocksNew(parts.catalogue);
 const reason=parts.readinessPending?'Готовність перевіряється':globalBlocked&&!command.pending?'Є непідтверджений запис проєкту. Новий запис недоступний.':missingIdentity?(initial!.status==='UNKNOWN'?'Для попереднього запису немає збереженого запиту. Не починайте новий запис.':'Запис уже завершено.'):command.pending&&parts.command?'Перевірте попередній запис у повідомленні проєкту.':command.blockedReason(binding,gate);
 const allowed=reason===null;
 // Server diagnostics describe a fresh refusal only. A pending write or a failed read takes priority.
 const setupIssue=target.data?.available===false?setupMessage(target.data.reasonCode):null;
 const explainSetup=setupIssue&&gate&&authorityFresh&&!target.error&&!parts.readinessFailed
  &&!globalBlocked&&!missingIdentity&&!currentWriteUnknown&&!command.pending&&!command.error&&!receipt
  &&(!prepared||runtime!==prepared.runtimeRunId||livePreparation?.finalVersionRef===prepared.finalVersionRef);
 const testSheet = binding && /^[A-Za-z0-9_-]+$/.test(binding.spreadsheetId)
  ? `https://docs.google.com/spreadsheets/d/${binding.spreadsheetId}/edit#gid=${binding.sheetId}` : null;
 async function create(){
  if(missingIdentity||reason!==null)return;
  const result=command.execute(binding,gate,selection);
  redraw(n=>n+1);parts.changed();await result;parts.changed();complete();
 }
 return <div className="page cabinet-page"><h1>Результат</h1><button className="btn btn-secondary" onClick={()=>{setRevalidationEpoch(n=>n+1);complete();}}>Оновити стан</button>{command.pending&&<p className="note" role="status">Є незавершений запис. Потрібно перевірити його результат.</p>}
  {target.error&&<p className="note note-error" role="alert">Не вдалося перевірити цільову таблицю. Оновіть стан.</p>}
  {!parts.readinessPending&&target.data?.available===false&&!setupIssue&&<p className="note">{target.data.reasonCode==='FINAL_VERSION_REQUIRED'?'Спочатку підготуйте фінальні значення та погодьте їх у перевірці.':target.data.reasonCode==='UNRESOLVED_FINAL_GATES'?'Фінальні значення ще потребують перевірки.':'Запис у таблицю поки недоступний. Перевірте налаштування та оновіть стан.'}</p>}
  {preparation&&(parts.legacy||selection)&&<FinalPreparation key={partContentKey(selection)+preparation.runtimeRunId} projectId={projectId} preparation={preparation} commandsEnabled={preparationAuthority} revalidationEpoch={revalidationEpoch} onPrepared={(runtimeRunId,finalVersionRef)=>setPrepared({runtimeRunId,finalVersionRef,awaitingExportHead:true})} onChange={complete}/>}
  {!parts.readinessPending&&parts.legacy&&!currentWriteUnknown?<ExportFiles projectId={projectId} epoch={exportEpoch}/>:(!parts.readinessPending&&(parts.legacy||selection&&echoes))?
   <section className="cabinet-card cabinet-form" aria-label="Готовність експорту"><h2>Готовність експорту</h2>
    {currentWriteUnknown?<p role="status">Створення ZIP призупинено, доки не підтверджено попередній запис.</p>
     :exportHead&&authorityFresh?<ExportReadiness key={partContentKey(selection)+exportHead+':'+exportEpoch} runId={exportHead}
       previousToken={exportIntent?.runId===exportHead?exportIntent.planToken:undefined} onIntent={setExportIntent}/>
     :<p>Перевірка експорту стане доступною після створення кінцевої версії цієї частини.</p>}
   </section>:null}
  {!table.data?<LoadNotice error={table.error} reload={table.reload}/>:<section className="cabinet-card cabinet-form"><h2>Запис у таблицю</h2><InputAbsenceInformation information={table.data.result.information}/><p>Товарів: {table.data.total} · Відкритих питань у перевірці товарів: {table.data.decisionsLeft}</p>
   {binding&&target.data?.sheetTitle&&<p>Ціль запису: {target.data.sheetTitle}.</p>}
   <WriteLimits zipOnly={target.data?.zipOnlyFields} packaged={table.data.result.package}/>
   {binding&&testSheet&&allowed&&!target.error&&!table.error&&!parts.readinessFailed&&!command.pending&&
    <details className="details" key={JSON.stringify(binding)}>
     <summary>Звірити таблицю й версію</summary>
     <p className="note">В адресі Google Таблиць звірте код після /d/ і номер аркуша після gid=.</p>
     <dl>
      <dt>Код таблиці</dt><dd dir="ltr">{binding.spreadsheetId}</dd>
      <dt>Номер аркуша (gid)</dt><dd dir="ltr">{binding.sheetId}</dd>
      <dt>Кінцева версія</dt><dd dir="ltr">{binding.finalVersionRef}</dd>
     </dl>
    </details>}
   <button className="btn btn-primary" aria-disabled={!allowed||undefined} disabled={command.busy} aria-describedby={!allowed?'result-reason':undefined} onClick={create}>{command.pending?'Перевірити попередній запис':'Створити результат'}</button>
   {!allowed&&<p className="note" id="result-reason">{explainSetup?setupIssue:reason}</p>}
   {receipt&&testSheet&&<a href={testSheet} target="_blank" rel="noopener noreferrer">Відкрити таблицю для звірки</a>}
   <a href={routeHref({name:'project',projectId,tab:'review',runtimeRunId:selection?.runtimeRunId})}>До перевірки товарів</a>
  </section>}
  {receipt&&<ResultSummary receipt={receipt}/>}{command.error&&<p className="note note-error" role="alert">{command.error}</p>}
 </div>;
}

export function WriteLimits({zipOnly,packaged}:{zipOnly?:Record<string,number>;packaged?:TablePage['result']['package']}) {
 const fields=Object.entries(zipOnly??{}).filter(([,count])=>Number.isSafeInteger(count)&&count>0);
 return <>
  {fields.length>0&&<p className="note">У таблицю Google не записуються: {fields.map(([name,count])=>`${name} (${count})`).join(', ')}. Ці погоджені значення є лише в ZIP.</p>}
  {packaged&&<p className="note">ZIP недоступний, запис у Google дозволено. {exportIssueLabel(packaged.reason)} Клітинки: {packaged.cells.slice(0,10).map(cell=>`${cell.sourceRow?`рядок ${cell.sourceRow}`:'заголовок'}, ${cell.field}`).join('; ')}{packaged.cells.length>10?` і ще ${packaged.cells.length-10}`:''}.</p>}
 </>;
}
export function ResultSummary({receipt}:{receipt:Receipt}) {
 const emptySummary=<EmptySourceSummaryView summary={receipt.emptySourceSummary}/>;
 return <section className="cabinet-card"><h2>Зведення запису</h2>{emptySummary}
  <p className="note">{receipt.status==='NOT_APPLIED'?'Нічого не записано.':receipt.blocked?'Структура таблиці змінилася. Потрібно перечитати вхідні дані.':receipt.status==='VERIFIED'||receipt.status==='APPLIED'?'Запис перевірено.':receipt.status==='PARTIAL_CONFLICTS'?'Запис завершено з конфліктами. Перевірте зазначені клітинки.':'Підтвердження запису ще немає. Перевірте зазначені клітинки.'}</p>
  <p>Записано: {receipt.written} · Конфліктів: {receipt.conflicts.length} · Перечитати: {receipt.changedAfterWrite.length}</p>
  {Boolean(receipt.leftEmptyRows?.length)&&<section aria-label="Рядки, лишені порожніми"><h3>Лишено порожнім</h3>
    <p className="note">У ці рядки нічого не записано. Причини збережено у звіті результату.</p>
    <table className="settings-table"><thead><tr><th>Part #</th><th>Рядок</th><th>Причина</th></tr></thead>
      <tbody>{receipt.leftEmptyRows!.map(row=><tr key={row.rowId}><td>{row.partNumber}</td><td>{row.sourceRow}</td><td>{row.reason}</td></tr>)}</tbody>
    </table>
  </section>}
  {receipt.conflicts.length>0&&<table className="settings-table"><thead><tr><th>Рядок</th><th>Колонка</th><th>У таблиці</th><th>Погоджене значення</th></tr></thead><tbody>{receipt.conflicts.map(cell=><tr key={`${cell.row}-${cell.column}`}><td>{cell.row}</td><td className="cell-conflict">{cell.column}</td><td>{displayCell(cell.current)}</td><td>{displayCell(cell.planned)}</td></tr>)}</tbody></table>}
  <ReceiptCells receipt={receipt}/>
  {receipt.status==='NOT_APPLIED'&&<><p>Не записано: {receipt.notWritten?.length??0}. Нова спроба буде окремою дією.</p><table className="settings-table"><thead><tr><th>Рядок</th><th>Колонка</th><th>Погоджене значення</th></tr></thead><tbody>{receipt.notWritten?.map(cell=><tr key={`${cell.row}-${cell.column}`}><td>{cell.row}</td><td>{cell.column}</td><td>{displayCell(cell.planned)}</td></tr>)}</tbody></table></>}
 </section>;
}
interface Run {runId:string;projectId:string;}
function ExportFiles({projectId,epoch}:{projectId:string;epoch:number}) {
 const runs=useLoad<Run[]>('/v1/operator/runs');
 const matching=runs.data?.filter(run=>run.projectId===projectId)||[];
 const [selected,setSelected]=useState('');
 const runId=matching.some(run=>run.runId===selected)?selected:matching[0]?.runId;
 return <section className="cabinet-card cabinet-form" aria-label="Готовність експорту"><h2>Готовність експорту</h2>
  {!runs.data?<LoadNotice error={runs.error} reload={runs.reload}/>:runId?<><label>Результат для завантаження<select value={runId} onChange={e=>setSelected(e.target.value)}>{matching.map((run,index)=><option key={run.runId} value={run.runId}>Результат {index+1}</option>)}</select></label><ExportReadiness key={runId+':'+epoch} runId={runId}/></>:<p>Файли стануть доступні після погодження фінального результату.</p>}
 </section>;
}


export function InputAbsenceInformation({information}:{information:TablePage['result']['information']}) {
 return <>{information?.map(item=><p className="note" key={item.canonicalField}>Колонка «{item.canonicalField}» відсутня у вхідній таблиці. {item.reason} · Рішення: {item.decisionRef}</p>)}</>;
}
