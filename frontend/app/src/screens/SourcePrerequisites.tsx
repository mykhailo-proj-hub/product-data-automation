import { useEffect,useState } from 'react';
import { newIdempotencyKey } from '../api';
import { CommandNotice,useCommand } from '../components/CabinetData';
import type { FinalRun,RetainedSourceFact } from './finalPreparationLogic';
import { canApprovePrerequisite,prerequisiteRows,sourceDecision,validSourceProof,validateSourceDecisionResponse } from './sourcePrerequisitesLogic';
import type { SourceProof } from './sourcePrerequisitesLogic';
import { agentApprovalLabel } from '../review/decisionAttribution';

const emptyProof=():SourceProof=>({exact_item_confirmed:false,locator:'',explanation:''});
const valueText=(value:unknown)=>typeof value==='string'?value:JSON.stringify(value);
function RetainedEvidence({facts}:{facts:RetainedSourceFact[]}){
 return <>{facts.map((fact,index)=><div key={index} className="cabinet-form">
  {fact.sourceUrl&&<p className="subtle">Збережене джерело: {fact.sourceUrl}</p>}
  {fact.excerpt&&<blockquote style={{whiteSpace:'pre-wrap',overflowWrap:'anywhere'}}>{fact.excerpt}</blockquote>}
  {fact.method&&<details><summary>Технічні подробиці доказу</summary><p className="subtle">Збережений запис способу отримання: {fact.method}</p></details>}
  {(['page','table','row','column'] as const).filter(key=>fact[key]!==undefined&&fact[key]!==null).map(key=><p key={key} className="subtle">{({page:'Сторінка',table:'Таблиця',row:'Рядок',column:'Колонка'})[key]}: {valueText(fact[key])}</p>)}
 </div>)}</>;
}
export function SourcePrerequisites({projectId,runId,run,onChange,onRefresh=onChange,commandsEnabled=true}:{projectId:string;runId:string;run:FinalRun|null;onChange:()=>void;onRefresh?:()=>void;commandsEnabled?:boolean}){
 const command=useCommand(`${runId}:source-prerequisites`,{validateResponse:(result,saved)=>validateSourceDecisionResponse(result,saved,runId)});
 const [identityChecks,setIdentityChecks]=useState<Record<string,boolean>>({});
 const [proofs,setProofs]=useState<Record<string,SourceProof>>({});
 const [notice,setNotice]=useState('');
 const rows=prerequisiteRows(run,projectId,runId);
 const locked=!commandsEnabled||command.busy||command.uncertain;
 useEffect(()=>{setIdentityChecks({});setProofs({});},[run]);
 useEffect(()=>{
  if(command.error&&!command.uncertain&&!command.busy){
   setIdentityChecks({});setProofs({});
   setNotice(command.error.startsWith('Дані змінилися.')?'Дані змінилися. Перегляньте докази ще раз.':'Сервер відхилив запит. Перегляньте докази та виправте підтвердження.');
   onRefresh();
  }
  // A terminal response resets proof once. Parent callbacks may change on reload.
 },[command.error,command.uncertain,command.busy]);
 async function accepted(result:unknown){
  if(result){setIdentityChecks({});setProofs({});setNotice('Рішення збережено. Перечитуємо поточні докази.');onChange();}
 }
 async function approve(targetKey:string,proof?:SourceProof){
  if(!run||locked)return;
  const body=sourceDecision(run,projectId,runId,targetKey,newIdempotencyKey(),proof);
  if(!body)return;
  setNotice('');await accepted(await command.run(`/v1/operator/runs/${encodeURIComponent(runId)}/decisions`,body));
 }
 function updateProof(targetKey:string,change:Partial<SourceProof>){
  if(locked)return;
  setProofs(old=>({...old,[targetKey]:{...(old[targetKey]??emptyProof()),...change}}));
 }
 return <section className="cabinet-form" aria-label="Перевірка товару та джерел"><h3>Перевірка товару та джерел</h3>
  <p>Перегляньте збережені докази точного товару. Відповідність джерела та кожен факт погоджуються окремо; фінальні значення потребують окремого погодження.</p>
  {/* Always mounted: an uncertain request remains recoverable without its old target. */}
  <CommandNotice command={command} onRetry={commandsEnabled?()=>{if(commandsEnabled&&!command.busy)void command.retry().then(accepted);}:undefined}/>
  {notice&&<p className="note" role="status">{notice}</p>}
  {!run||run.projectId!==projectId||run.runId!==runId?<p className="note">Поточні докази цього запуску недоступні.</p>:rows.map(({row,identity,sources})=><section key={row.rowId} className="cabinet-form" aria-label={`Докази ${row.partNumber??row.rowId}`}>
   <h4>{row.partNumber??row.rowId}</h4>
   {identity&&<div className="cabinet-form"><p><strong>Точний артикул / варіант:</strong> {valueText(identity.target.value)}</p>
    <RetainedEvidence facts={identity.evidence}/>
    {identity.approved?<p>{agentApprovalLabel(run.currentDecisions?.[identity.targetKey])||'Точний товар підтверджено.'}</p>:canApprovePrerequisite(run,identity)?<fieldset disabled={locked}>
     <legend>Підтвердження товару</legend><label><input type="checkbox" checked={identityChecks[identity.targetKey]??false} onChange={event=>setIdentityChecks(old=>({...old,[identity.targetKey]:event.target.checked}))}/>Я звірив точний артикул і варіант товару</label>
     <button className="btn btn-secondary btn-sm" disabled={!identityChecks[identity.targetKey]} onClick={()=>void approve(identity.targetKey)}>Підтвердити точний товар</button>
    </fieldset>:<p className="note">Підтвердження товару зараз недоступне.</p>}
   </div>}
   {sources.map(source=>{
    const proof=proofs[source.targetKey]??emptyProof();
    const canApproveSource=canApprovePrerequisite(run,source);
    return <div key={source.targetKey} className="cabinet-form"><p><strong>Відповідність джерела:</strong> {valueText(source.target.value)}</p>
     <RetainedEvidence facts={source.evidence}/>
     {source.approved?<p>{agentApprovalLabel(run.currentDecisions?.[source.targetKey])||'Відповідність джерела погоджено.'}</p>:canApproveSource?<fieldset disabled={locked}>
      <legend>Перевірка відповідності джерела</legend>
      <label><input type="checkbox" checked={proof.exact_item_confirmed} onChange={event=>updateProof(source.targetKey,{exact_item_confirmed:event.target.checked})}/>Я звірив точний артикул і варіант у цьому джерелі</label>
      <label>Місце в збереженому джерелі<textarea value={proof.locator} maxLength={2000} onChange={event=>updateProof(source.targetKey,{locator:event.target.value})}/></label>
      <p className="subtle">Введіть фрагмент показаного збереженого уривка або способу отримання: від 8 до 2000 символів.</p>
      <label>Пояснення відповідності<textarea value={proof.explanation} maxLength={2000} onChange={event=>updateProof(source.targetKey,{explanation:event.target.value})}/></label>
      <p className="subtle">Поясніть відповідність точному артикулу та варіанту: від 8 до 2000 символів.</p>
      <button className="btn btn-secondary btn-sm" disabled={!validSourceProof(proof)} onClick={()=>void approve(source.targetKey,proof)}>Підтвердити відповідність джерела</button>
     </fieldset>:<p className="note">Погодження джерела зараз недоступне.</p>}
     {source.facts.map(fact=><div key={fact.targetKey} className="cabinet-form"><p><strong>{fact.target.label}</strong>: {valueText(fact.target.value)}</p><RetainedEvidence facts={fact.evidence}/>
      {fact.approved?<p>{agentApprovalLabel(run.currentDecisions?.[fact.targetKey])||'Факт погоджено.'}</p>:canApprovePrerequisite(run,fact)?<button className="btn btn-secondary btn-sm" disabled={locked} onClick={()=>void approve(fact.targetKey)}>Погодити факт</button>:<p className="note">Погодження факту недоступне. Спочатку перевірте відповідність джерела.</p>}
     </div>)}
     {!source.facts.length&&<p className="note">Немає доступних фактів із точними збереженими доказами.</p>}
    </div>;
   })}
   {!identity&&!sources.length&&<p className="note">Дії перевірки товару та джерел для цього рядка недоступні.</p>}
  </section>)}
 </section>;
}
