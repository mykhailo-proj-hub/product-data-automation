import { useEffect, useRef, useState } from 'react';
import { operatorApi } from '../services';
import { newIdempotencyKey } from '../api';
import { CommandNotice, LoadNotice, useCommand, useLoad } from '../components/CabinetData';
import { availableFinalChoices, canPrepareFinalField, currentFinalDraft, finalChoiceBinding, finalDraftChoices, imageChoiceLabel, restoreFinalDraft, emptySourceReasonLabel, emptySourceNoticeLabel, estimateOption, type PhysicalEstimate, type OwnerUnit } from './finalPreparationLogic';
import type { FinalChoice, FinalDraft, FinalRun } from './finalPreparationLogic';
import { SourcePrerequisites } from './SourcePrerequisites';
import { PhotoWork, type PhotoProof } from '../components/PhotoWork';
import { agentApprovalLabel } from '../review/decisionAttribution';
import type { DecisionAttribution } from '../review/decisionAttribution';

interface Preparation {runtimeRunId:string;finalVersionRef:string|null;}
const valueText=(value:unknown)=>typeof value==='string'?value:JSON.stringify(value);
// Survives authority-driven component unmounts even when browser storage is full or blocked.
const FLAWED_CHOICE='PHOTO_WITH_FLAWS_NEEDS_AN_EXPLICIT_CHOICE';
const draftMemory=new Map<string,{draft:FinalDraft;persistenceFailed:boolean}>();
export function FinalPreparation({projectId,preparation,onChange,onPrepared,commandsEnabled=true,revalidationEpoch=0}:{projectId:string;preparation:Preparation;onChange:()=>void;onPrepared?:(runtimeRunId:string,finalId:string)=>void;commandsEnabled?:boolean;revalidationEpoch?:number}){
 const source=useLoad<FinalRun>(`/v1/operator/runs/${encodeURIComponent(preparation.runtimeRunId)}`);
 const sourceEpoch=useRef(revalidationEpoch);
 const [sourceFence,setSourceFence]=useState<FinalRun|null|undefined>(undefined);
 function reloadSource(){setSourceFence(source.data);source.reload();}
 useEffect(()=>{if(sourceEpoch.current!==revalidationEpoch){sourceEpoch.current=revalidationEpoch;reloadSource();}},[revalidationEpoch]);
 useEffect(()=>{if(sourceFence!==undefined&&source.data&&source.data!==sourceFence)setSourceFence(undefined);},[source.data,sourceFence]);
 const sourceFresh=sourceEpoch.current===revalidationEpoch&&source.data!==null&&source.data!==sourceFence;
 const [sourceDecisionEpoch,setSourceDecisionEpoch]=useState(0);
 const [finalId,setFinalId]=useState(preparation.finalVersionRef);
 const awaitingInitialRead=useRef<string|null>(null);
 const mounted=useRef(true);
 useEffect(()=>{mounted.current=true;return()=>{mounted.current=false;};},[]);
 const draftKey=`cabinet.final-draft.${JSON.stringify([projectId,preparation.runtimeRunId])}`;
 const [draftState,setDraftState]=useState(()=>{
  const latest=draftMemory.get(draftKey);if(latest)return latest;
  try{return {draft:restoreFinalDraft(JSON.parse(sessionStorage.getItem(draftKey)??'null'),projectId,preparation.runtimeRunId),persistenceFailed:false};}
  catch{return {draft:restoreFinalDraft(null,projectId,preparation.runtimeRunId),persistenceFailed:true};}
 });
 const {draft,persistenceFailed}=draftState;
 const draftRef=useRef(draft);const {selected,text,refs}=draft;
 function editDraft(update:(current:FinalDraft)=>FinalDraft){
  if(draftLocked)return;
  const next=update(draftRef.current);draftRef.current=next;
  const latest={draft:next,persistenceFailed:true};draftMemory.set(draftKey,latest);
  try{sessionStorage.setItem(draftKey,JSON.stringify(next));latest.persistenceFailed=false;}catch{/* Module memory retains the latest draft across component unmounts. */}
  setDraftState(latest);
 }
 const [error,setError]=useState('');const [busy,setBusy]=useState(false);const running=useRef(false);
 const key=`cabinet.final-preparation.${preparation.runtimeRunId}`;
 const [pending,setPending]=useState<null|{source:Record<string,string>;choices:FinalChoice[]}>(()=>{
  try{const value=JSON.parse(sessionStorage.getItem(key)??'null');return value&&typeof value.source==='object'&&Array.isArray(value.choices)?value:null;}catch{return null;}
 });
 useEffect(()=>{setFinalId(preparation.finalVersionRef);},[preparation.finalVersionRef]);
 const run=source.data;
 const sourceReady=sourceFresh&&run?.projectId===projectId&&run.runId===preparation.runtimeRunId&&run.automaticContextCurrent===true&&Boolean(run.finalSourceBinding);
 const ready=commandsEnabled&&sourceReady;
 // A read-only textarea retains the cursor during background revalidation.
 // Commands and non-text controls must remain unavailable until the source is current.
 const draftLocked=!ready||busy||pending!==null;
 const currentDraft=sourceReady&&run?currentFinalDraft(run,draft):null;
 const staleDraft=currentDraft&&(JSON.stringify(currentDraft.selected)!==JSON.stringify(selected)||JSON.stringify(currentDraft.refs)!==JSON.stringify(refs));
 async function prepare(){
  if(!ready||!run?.finalSourceBinding||running.current)return;
  const choices=pending?.choices??finalDraftChoices(run,draftRef.current);
  if(choices===null){setError('Факти або вибрані значення змінилися. Перегляньте чернетку й позначте поточні факти ще раз.');return;}
  running.current=true;setBusy(true);setError('');
  try{
   const body=pending??{source:run.finalSourceBinding,choices};
   // This existing M05 endpoint identifies a proposal by its canonical content;
   // it predates the command-key API. Save the exact body before its first POST.
   sessionStorage.setItem(key,JSON.stringify(body));setPending(body);
   const session=await operatorApi.get<{csrfToken:string}>('/v1/operator/session');
   if(typeof session.csrfToken!=='string'||!session.csrfToken)throw new Error('Session unavailable');
   const response=await fetch(`/v1/operator/runs/${encodeURIComponent(run.runId)}/final-values`,{
    method:'POST',credentials:'same-origin',cache:'no-store',headers:{'Content-Type':'application/json','X-CSRF-Token':session.csrfToken},body:JSON.stringify(body)});
   if(!response.ok){if(response.status>=400&&response.status<500){sessionStorage.removeItem(key);setPending(null);}
    const detail=String((await response.json().catch(()=>null) as {detail?:unknown}|null)?.detail??'');
    throw new Error(detail.startsWith(FLAWED_CHOICE)?`На фото знайдено вади, тому їх треба вибрати вручну: ${detail.slice(FLAWED_CHOICE.length+2)}. Оберіть фото в цих полях і повторіть.`:'');}
   const result=await response.json() as {runId?:unknown};
   if(typeof result.runId!=='string'||!result.runId.startsWith(run.runId+'-release-')||!/[0-9a-f]{64}$/.test(result.runId))throw new Error('Unconfirmed preparation');
   sessionStorage.removeItem(key);setPending(null);
   if(mounted.current){awaitingInitialRead.current=result.runId;setFinalId(result.runId);onPrepared?.(run.runId,result.runId);}
  }catch(failure){setError(failure instanceof Error&&failure.message.startsWith('На фото')?failure.message:'Не вдалося підтвердити підготовку. Оновіть дані або повторіть збережений запит.');}
  finally{running.current=false;setBusy(false);}
 }
 return <section className="cabinet-card cabinet-form"><h2>Кінцеві значення</h2>
  <p>Оберіть значення з перевірених джерел. Назву й опис можна підготувати вручну з позначених фактів. Підготовка не погоджує значення.</p>
  <EmptySourceSummaryView summary={run?.emptySourceSummary}/>
  {persistenceFailed&&<p className="note note-error" role="alert">Не вдалося зберегти чернетку в браузері. Вона зберігається в пам’яті цього вікна під час оновлення даних; перед перезавантаженням або закриттям вікна скопіюйте текст.</p>}
  <SourcePrerequisites key={preparation.runtimeRunId} projectId={projectId} runId={preparation.runtimeRunId} run={run} commandsEnabled={commandsEnabled&&sourceFresh} onRefresh={reloadSource} onChange={()=>{setSourceDecisionEpoch(n=>n+1);reloadSource();onChange();}}/>
  {!run?<LoadNotice error={source.error} reload={reloadSource}/>:<>
   {!ready&&<p className="note">Спочатку завершіть перевірку джерел і контексту проєкту.</p>}
   {staleDraft&&<p className="note">Збережені вибори доказів змінилися. Текст чернетки збережено; перегляньте поточні факти. <button className="btn btn-secondary btn-sm" disabled={draftLocked} onClick={()=>{if(ready&&currentDraft){editDraft(()=>currentDraft);setError('');}}}>Прибрати застарілі вибори</button></p>}
   {run.rows.filter(row=>row.rowNotFound?.valid!==true&&row.rowLeaveEmpty?.valid!==true).map(row=><fieldset key={row.rowId} disabled={busy||pending!==null}><legend>{row.partNumber??row.rowId}</legend>
    {Array.from(new Set(availableFinalChoices(run).filter(choice=>choice.rowId===row.rowId).map(choice=>choice.field))).map(field=>{
     const options=availableFinalChoices(run).filter(choice=>choice.rowId===row.rowId&&choice.field===field);const id=`${row.rowId}:${field}`;
     return <label key={field}>{field}<select disabled={draftLocked} value={currentDraft?.selected[id]?String(options.findIndex(option=>JSON.stringify(option)===JSON.stringify(selected[id]))):''} onChange={event=>editDraft(old=>{const next={...old,selected:{...old.selected},choiceBindings:{...old.choiceBindings}};const option=options[Number(event.target.value)];if(event.target.value!==''&&option){next.selected[id]=option;next.choiceBindings[id]=finalChoiceBinding(run,option);}else{delete next.selected[id];delete next.choiceBindings[id];}return next;})}><option value="">Без окремого вибору</option>{options.map((choice,index)=><option key={index} value={index}>{choice.field==='Image'?imageChoiceLabel(run,choice):choice.kind==='SOURCE'?valueText(run.finalSourceOptions?.[row.rowId]?.facts?.[String(choice.ref)]?.value):choice.kind==='ESTIMATE'?`Оцінка — ${valueText(estimateOption(row,choice)?.value)} ${estimateOption(row,choice)?.unit??''}`:choice.kind==='OWNER_DEFAULT_UOM'?`${row.ownerUnitOption?.value??''} — за рішенням власника`:choice.kind==='AUTOMATIC'?'Автоматично перевірене значення':'Підготовлено з перевірених доказів'}</option>)}</select></label>;
    })}
    {(['Name','Description'] as const).filter(field=>canPrepareFinalField(run,row.rowId,field)).map(field=>{
     const id=`${row.rowId}:${field}`;const facts=Object.entries(run.finalSourceOptions?.[row.rowId]?.facts??{});return <div key={field}><label>{field==='Name'?'Назва товару':'Опис товару'}<textarea readOnly={draftLocked} value={text[id]??''} onChange={event=>editDraft(old=>({...old,text:{...old.text,[id]:event.target.value}}))}/></label><p className="subtle">Факти для цього тексту:</p>{facts.length===0&&<p className="note">У поточному джерелі ще немає придатних погоджених фактів для цього товару. Спочатку звірте точний товар, відповідність джерела та факти в блоці «Перевірка товару та джерел» вище. Якщо факти вже погоджені, <button type="button" className="btn btn-secondary btn-sm" disabled={draftLocked} onClick={reloadSource}>Оновити факти</button>. Позначення факту тут лише додає його до назви або опису й не погоджує значення.</p>}{facts.map(([ref,fact])=><label key={ref}><input type="checkbox" disabled={draftLocked} checked={currentDraft?.refs[id]?.includes(ref)??false} onChange={event=>editDraft(old=>({...old,refs:{...old.refs,[id]:event.target.checked?Array.from(new Set([...(old.refs[id]??[]),ref])):(old.refs[id]??[]).filter(value=>value!==ref)},factBindings:{...old.factBindings,[id]:{...old.factBindings[id],[ref]:JSON.stringify(fact)}}}))}/>{fact.name}: {valueText(fact.value)}</label>)}</div>;
    })}
   </fieldset>)}
   <button className="btn btn-secondary" disabled={!ready||busy} onClick={()=>void prepare()}>{pending?'Повторити підготовку тих самих значень':'Підготувати фінальну версію'}</button>
  </>}
  {error&&<p className="note note-error" role="alert">{error}</p>}
  {finalId&&<FinalReview key={finalId} finalId={finalId} projectId={projectId} commandsEnabled={commandsEnabled&&preparation.finalVersionRef===finalId} revalidationEpoch={`${revalidationEpoch}:${sourceDecisionEpoch}`} onChange={onChange} onInitialRead={()=>{
   if(mounted.current&&awaitingInitialRead.current===finalId){awaitingInitialRead.current=null;onChange();}
  }}/>}
 </section>;
}
export function EmptySourceSummaryView({summary}:{summary?:import('../review/types').EmptySourceSummary}) {
 return summary&&summary.total>0?<section aria-label="Порожні поля без підтвердження джерелом"><h3>Не підтверджено джерелом</h3><p>Полів: {summary.total}. Такі клітинки не змінюються під час запису в таблицю.</p><ul>{Object.entries(summary.byField).map(([field,count])=><li key={field}>{field}: {count}</li>)}</ul><ul>{Object.entries(summary.byReason).map(([reason,count])=><li key={reason}>{emptySourceReasonLabel(reason)}: {count}</li>)}</ul><ul>{summary.cells.flatMap(cell=>(Array.isArray(cell.notices)?cell.notices:[]).map((notice,i)=><li key={`${cell.rowId}-${cell.field}-${i}`}>{cell.field}: {emptySourceNoticeLabel(notice)}</li>))}</ul></section>:null;
}
interface FinalTarget {estimate?:PhysicalEstimate;ownerUnit?:OwnerUnit;kind:string;rowId?:string;position?:number;label:string;value:unknown;canApprove:boolean;revisionSha256?:string;valueNotConfirmed?:boolean;reasonText?:string;emptySource?:boolean;reasonCode?:string;notices?:import('../review/types').EmptySourceNotice[];optionalOmission?:boolean;automaticAccepted?:boolean;}
interface FinalReviewRow {
 rowId:string;
 partNumber?:string;
 fields?:Array<{name:string;value:unknown;finalProof?:PhotoProof&{
  method?:string;provenance?:string;sourceVerified?:boolean;netVerified?:boolean;conflictRetained?:boolean;
 }}>;
}
function photoProof(rows:FinalReviewRow[]|undefined,target:FinalTarget) {
 const field=rows?.find(row=>row.rowId===target.rowId)?.fields?.[target.position??-1];
 return field?.name===target.label?field.finalProof:undefined;
}
function delegatedWeight(rows:FinalReviewRow[]|undefined,target:FinalTarget) {
 const {rowId,position,value}=target;
 if(target.label!=='Weight'||!rowId||target.estimate||!Array.isArray(rows)
  ||typeof position!=='number'||!Number.isSafeInteger(position)||position<0
  ||typeof value!=='string'||!value.trim())return false;
 const [row,other]=rows.filter(item=>item.rowId===rowId);
 if(!row||other||!Array.isArray(row.fields))return false;
 const field=row.fields[position];
 const proof=field?.finalProof;
 return field?.name==='Weight'&&field.value===value&&proof?.method==='FINAL_DELEGATED_WEIGHT'
  &&proof.provenance==='DELEGATED_WEIGHT'&&proof.conflictRetained===true
  &&proof.netVerified===false&&proof.sourceVerified===false;
}
interface FinalReport {runId:string;projectId:string;reportKind:string;reviewRevision:string;reviewTargets:Record<string,FinalTarget>;currentDecisions:Record<string,DecisionAttribution>;latestDecisionIds?:Record<string,number>;rows?:FinalReviewRow[];currentAuthority?:boolean;sourceCurrent?:boolean;}
const sha256 = (value: unknown): value is string => typeof value === 'string' && /^[a-f0-9]{64}$/.test(value);
const decisionId = (value: unknown): value is number => typeof value === 'number' && Number.isSafeInteger(value) && value > 0;

function validGroupReceipt(result: unknown, body: Record<string, unknown>, finalId: string) {
 if (!result || typeof result !== 'object' || !Array.isArray(body.items)) return false;
 const receipt = result as Record<string, unknown>;
 const keys = body.items.map((item: {target_key:string}) => item.target_key);
 return receipt.runId === finalId && receipt.rowId === body.row_id && receipt.mode === 'FINAL_FIELDS'
  && receipt.baseRevisionSha256 === body.expected_revision && receipt.idempotencyKey === body.idempotency_key
  && Array.isArray(receipt.targetKeys) && receipt.targetKeys.length === keys.length
  && keys.every((key, index) => key === (receipt.targetKeys as unknown[])[index])
  && Array.isArray(receipt.decisionIds) && receipt.decisionIds.length === keys.length
  && new Set(receipt.decisionIds).size === keys.length && receipt.decisionIds.every(decisionId);
}

function FinalReview({finalId,projectId,onChange,onInitialRead,commandsEnabled,revalidationEpoch}:{finalId:string;projectId:string;onChange:()=>void;onInitialRead:()=>void;commandsEnabled:boolean;revalidationEpoch:string}){
 const final=useLoad<FinalReport>(`/v1/operator/runs/${encodeURIComponent(finalId)}`);
 const finalEpoch=useRef(revalidationEpoch);
 const [finalFence,setFinalFence]=useState<FinalReport|null|undefined>(undefined);
 function reloadFinal(){setFinalFence(final.data);final.reload();}
 useEffect(()=>{if(finalEpoch.current!==revalidationEpoch){finalEpoch.current=revalidationEpoch;reloadFinal();}},[revalidationEpoch]);
 useEffect(()=>{if(finalFence!==undefined&&final.data&&final.data!==finalFence)setFinalFence(undefined);},[final.data,finalFence]);
 const finalFresh=finalEpoch.current===revalidationEpoch&&final.data!==null&&final.data!==finalFence;
 const report=final.data;
 const current=report?.projectId===projectId&&report.runId===finalId&&report.reportKind==='FINAL_REVIEW';
 useEffect(()=>{if(current&&finalFresh)onInitialRead();},[current,finalFresh,report,onInitialRead]);
 const command = useCommand(`${projectId}:${finalId}:final-fields`, {
  validateResponse: (result, saved) => validGroupReceipt(result, saved.body, finalId),
 });
 const [selection, setSelection] = useState<{report:FinalReport; keys:Set<string>}>();
 const selected = selection?.report === report ? selection?.keys : undefined;
 const ready = commandsEnabled && finalFresh && current && report.currentAuthority !== false && report.sourceCurrent !== false;
 const locked = !ready || command.busy || command.uncertain;
 const groups = new Map<string,Array<[string,FinalTarget]>>();
 for (const [key, target] of Object.entries(current ? report.reviewTargets : {})) {
  if (target.kind !== 'FINAL_FIELD') continue;
  const rowId = target.rowId ?? '';
  const fields = groups.get(rowId) ?? [];
  fields.push([key, target]);
  groups.set(rowId, fields);
 }
 function selectable(key: string, target: FinalTarget) {
  if (!report || !target.rowId || !sha256(key) || !sha256(report.reviewRevision)
      || !sha256(target.revisionSha256 ?? report.reviewRevision)) return false;
  const latest = report.latestDecisionIds?.[key];
  return (latest === undefined || decisionId(latest)) && target.canApprove === true
   && !target.valueNotConfirmed && !target.emptySource && !target.optionalOmission && !target.automaticAccepted
   && report.currentDecisions[key]?.action !== 'APPROVE';
 }
 function setChecked(key: string, checked: boolean) {
  if (locked || !report) return;
  setSelection(previous => {
   const keys = new Set(previous?.report === report ? previous.keys : undefined);
   if (checked) keys.add(key); else keys.delete(key);
   return {report, keys};
  });
 }
 function afterCommand(result: unknown) {
  if (!result) return;
  setSelection(undefined);
  reloadFinal();
  onChange();
 }
 useEffect(() => {
  if (command.error && !command.uncertain && !command.busy) {
   setSelection(undefined);
   reloadFinal();
  }
 }, [command.error, command.uncertain, command.busy]);
 async function approve(rowId: string, fields: Array<[string,FinalTarget]>) {
  if (locked || !report) return;
  const items = fields.filter(([key, target]) => selected?.has(key) && selectable(key, target))
   .map(([key, target]) => ({target_key:key, expected_revision:target.revisionSha256 ?? report.reviewRevision,
    expected_decision_id:report.latestDecisionIds?.[key] ?? null}));
  if (!items.length) return;
  afterCommand(await command.run(`/v1/operator/runs/${encodeURIComponent(finalId)}/review-groups`, {
   mode:'FINAL_FIELDS', row_id:rowId, expected_revision:report.reviewRevision, reviewer:'LOCAL_OPERATOR',
   reason:'Оператор перевірив і погодив позначені кінцеві значення.', idempotency_key:newIdempotencyKey(), items,
  }));
 }
 return <section aria-label="Окреме погодження фінальних значень"><h3>Окреме погодження фінальних значень</h3>
  <CommandNotice command={command} onRetry={ready ? () => { void command.retry().then(afterCommand); } : undefined}/>
  {!report?<LoadNotice error={final.error} reload={reloadFinal}/>:!current?<p className="note">Фінальні значення недоступні для цього проєкту.</p>:<>
   <p role="status">Версію для перевірки збережено. Позначте поля, значення яких ви перевірили.</p>
   {Array.from(groups, ([rowId, fields]) => {
    const part = report.rows?.find(row => row.rowId === rowId)?.partNumber || rowId;
    const canSelect = fields.some(([key,target]) => selectable(key,target));
    return <fieldset key={rowId} disabled={locked}>
     {part && <legend>{part}</legend>}
     {fields.map(([key,target])=><FinalField key={key} target={target} event={report.currentDecisions[key]}
      ownerWeight={delegatedWeight(report.rows,target)} finalId={finalId} photos={photoProof(report.rows,target)}
      selection={selectable(key,target) ? {checked:selected?.has(key) ?? false,onChange:checked=>setChecked(key,checked)} : undefined}/>)}
     {canSelect && <button type="button" className="btn btn-secondary" disabled={!fields.some(([key,target])=>selected?.has(key)&&selectable(key,target))}
      onClick={()=>void approve(rowId,fields)}>Погодити позначені кінцеві значення</button>}
    </fieldset>;
   })}
  </>}
 </section>;
}
function FinalField({target,event,selection,ownerWeight,finalId,photos}:{finalId:string;photos?:PhotoProof;target:FinalTarget;ownerWeight:boolean;event?:DecisionAttribution;selection?:{checked:boolean;onChange:(checked:boolean)=>void}}){
 return <div className="cabinet-form">
  <p><strong>{target.label}</strong>: {valueText(target.value)}</p>
  {(target.label==='Image'||target.label==='Images')&&<PhotoWork finalId={finalId} rowId={target.rowId??''} proof={photos}/>}
  {ownerWeight&&<p className="note">Вага за рішенням власника. Вагу без пакування не підтверджено.</p>}
  {target.estimate&&<p className="note">Оцінка без підтвердження джерелом. Діапазон {target.estimate.interval.join('–')} {target.estimate.unit}. {target.estimate.basis}</p>}
  {target.ownerUnit&&<p className="note">Одиниця продажу за рішенням власника від 05.12.</p>}
  {target.valueNotConfirmed&&event?<p className="note">Рішення оператора блокує пропуск поля.</p>
   :target.valueNotConfirmed?<p className="note">Значення не підтверджено. {target.reasonText} Система залишить клітинку без змін.</p>
   :target.emptySource?<p className="note">Не підтверджено джерелом: {emptySourceReasonLabel(target.reasonCode)} {(Array.isArray(target.notices)?target.notices:[]).map(emptySourceNoticeLabel).join(' ')}</p>
   :target.optionalOmission?<p className="note">Залишено порожнім.</p>
   :event?.action==='APPROVE'?<p>{agentApprovalLabel(event)||'Значення погоджено.'}</p>
   :target.automaticAccepted?<p className="note">Прийнято автоматично.</p>
   :selection?<label><input type="checkbox" checked={selection.checked}
     onChange={e=>selection.onChange(e.target.checked)}/>Я перевірив поле {target.label}</label>
   :<p className="note">Потрібно завершити перевірку доказів або виправити значення.</p>}
 </div>;
}
