import { useState } from 'react';
import type { Project } from './projectListing';
import { useSummaryPreparation } from './IntakeContextSummary';
import { initializationAlreadyExists } from './summaryPreparation';
import { pendingIntake, PROJECT_LIST_URL } from './projectListing';
import { useInputRows } from './InputRowsPanel';
import { manufacturerConfirmation } from './manufacturerConfirmation';
import { newIdempotencyKey } from '../api';
import { routeHref } from '../router';
import { domainHome, mappingAdvice, safeSite } from './intakeSummary';
import { CommandNotice, LoadNotice, useCommand, useLoad } from '../components/CabinetData';
import { readLocal, writeLocal } from '../storage';
interface Workflow {projectId?:string;selection?:{structuralBlockers?:unknown};activeTask?:unknown;activation?:{canPrepare:boolean;blockers:Array<{code:string;message:string}>};expected:Record<string,unknown>;contextDraft:{questions?:string[];inputSummary?:{manufacturers?:Record<string,string[]>};fields:Record<string,{value:unknown}>;columns:Array<{columnIndex:number;rawHeader:string;canonicalField:string|null;effectiveRole:string}>};}
interface BrandDraft {context:string;revision:number;aliases?:string;guards?:string;reason?:string;}
interface BrandRules {contextSha256:string;active:{revision:number;aliases?:string[];guardedNames?:string[]};fixedGuards?:string[];}
interface ContextDraft {basis:string;changes:Record<string,unknown>;texts:Record<string,string>;}
function restoreContextDraft(key:string,basis:string):ContextDraft|null {
 try {
  const draft=JSON.parse(readLocal(key)??'null') as ContextDraft|null;
  if(!draft||draft.basis!==basis||!draft.changes||!draft.texts)return null;
  const {manufacturerResolution: _confirmation, ...changes}=draft.changes;
  return {...draft,changes};
 } catch {return null;}
}
const names:Record<string,string>={manufacturer:'Виробник',targetMarket:'Ринок',sourceUrls:'Офіційні посилання'};
const protectedNames=['Part #','Category','Keywords','Product Code','First Model # (Different)','Comment','Price','Cost','MSRP','Stock','Inventory','Email','Phone','Contact'];
const choices=['Name','Description','Google Product Category','Manuf Link','Unit of Measure','Image','Length','Width','Height','Weight','Brand','Brand Name','Model #','Specification','Images','Datasheets','Box Qty','Accessories','Attributes','Variants'];
const protectedColumn=(value:string)=>protectedNames.some(name=>name.toLowerCase()===value.trim().replace(/\s+/g,' ').toLowerCase());
export function SettingsScreen({projectId}:{projectId:string}) {
 const [session,reopen]=useState(0);
 return <ProjectSettings key={projectId+':'+session} projectId={projectId} onConfirmed={()=>reopen(n=>n+1)}/>;
}
function PrepareSettings({command,pending,current,localId,disabled,error,reload,onConfirmed}:{
 command:ReturnType<typeof useSummaryPreparation>;pending:Project|null;current?:unknown;localId:string|null;
 disabled:boolean;error:string;reload:()=>void;onConfirmed:()=>void;
}) {
 const [,redraw]=useState(0);
 const id=pending?.pendingSnapshotId??current;
 if(typeof id!=='string')return <LoadNotice error={error} reload={reload}/>;
 const {projectId}=command;
 const capture={projectId,snapshot:{snapshotId:id}};
 const blocked=command.blockedReason(capture);
 const replay=command.pending;
 const submit=async()=>{
  const operation=command.execute(capture,replay);
  redraw(n=>n+1);
  try {await operation;onConfirmed();}
  catch(reason) {
   if(initializationAlreadyExists(reason))onConfirmed();
   else redraw(n=>n+1);
  }
 };
 return <div className="cabinet-form">
  <p>{current?'Налаштування вже є. Перевірте, чи завершилася попередня дія.':'Підготуйте налаштування для прочитаної таблиці.'}</p>
  {!blocked&&localId&&localId!==id&&<p role="status" className="note">Збережено іншу версію таблиці. Налаштування буде створено за останнім читанням.</p>}
  {pending&&<p className="subtle">Збережена таблиця проєкту {projectId}. Рядків із даними: {pending.validatedRowCount}. Повторне читання не потрібне.</p>}
  {(blocked||command.error)?<p role="alert" className="note note-error">{blocked||command.error}</p>:
    replay&&<p role="status" className="note">Є незавершений запит підготовки цієї таблиці.</p>}
  {!blocked&&<button className="btn btn-primary" disabled={disabled||command.busy} onClick={submit}>
   {replay?'Повторити незавершений запит':'Підготувати налаштування'}
  </button>}
 </div>;
}
function ProjectSettings({projectId,onConfirmed}:{projectId:string;onConfirmed:()=>void}) {
 const preparation=useSummaryPreparation(projectId);
 const path=`/v1/operator/intake/${encodeURIComponent(projectId)}/workflow`;
 const workflow=useLoad<Workflow>(path);
 // A saved input can precede both the workflow and brand settings. Legacy projects still use their own rules.
 // Discard the returned draft when a different workflow read replaces the one we edited.
 const [partial,setPartial]=useState<{from:Workflow;current:Workflow}>();
 const view=partial&&partial.from===workflow.data?partial.current:workflow.data;
 const missing=workflow.status===404;
 const listing=useLoad<unknown>(missing?PROJECT_LIST_URL:null);
 const checking=missing&&listing.data===null&&!listing.error;
 const pending=missing?pendingIntake(listing.data,projectId):null;
 const awaitingTask=!!pending||(view?.projectId===projectId&&view.activeTask===null&&view.expected?.activeTaskId===null);
 const readBrands=!checking&&!awaitingTask&&(view!==null||!!workflow.error);
 const brands=useLoad<BrandRules>(readBrands?`/v1/operator/projects/${encodeURIComponent(projectId)}/text-brand-rules`:null);
 const contextKey=`cabinet.settings.context.${projectId}`;
 const basis=view?JSON.stringify(view.expected):'';
 const [contextDraft,setContextDraft]=useState<ContextDraft|null>(null);
 const [storageWarning,setStorageWarning]=useState(false);
 const [saved,setSaved]=useState('');
 const draft=basis?(contextDraft?.basis===basis?contextDraft:restoreContextDraft(contextKey,basis)):null;
 const changes=draft?.changes??{};
 const textDrafts=draft?.texts??{};
 const [brandDraft,setBrandDraft]=useState<BrandDraft|null>(null);
 // A refresh may return rules for a different context or a later revision.
 const currentDraft=brandDraft&&brands.data&&brandDraft.context===brands.data.contextSha256
  &&brandDraft.revision===brands.data.active.revision?brandDraft:null;
 const {aliases,guards,reason=''}=currentDraft??{};
 function editBrand(field:'aliases'|'guards'|'reason',value:string){
  if(!readBrands||!brands.data)return;
  setSaved('');
  setBrandDraft({...currentDraft,context:brands.data.contextSha256,revision:brands.data.active.revision,[field]:value});
 }
 const command=useCommand(`${projectId}:settings`);
 const columnHint=mappingAdvice(view?.selection?.structuralBlockers);
 const input=useInputRows(projectId,path,view,command.busy||command.uncertain,Object.keys(changes).length>0,workflow.reload,columnHint);
 const confirmation=manufacturerConfirmation(view?.contextDraft,changes);
 let inputId:string|null=null;try{const saved=JSON.parse(sessionStorage.getItem('cabinet.newProject')||'null');if(saved?.projectId===projectId&&typeof saved.snapshot?.snapshotId==='string')inputId=saved.snapshot.snapshotId;}catch{}
 const brandsUrl=`/v1/operator/projects/${encodeURIComponent(projectId)}/text-brand-rules`;
 const clearContext=()=>{setContextDraft(null);setStorageWarning(!writeLocal(contextKey,null));};
 const update=(field:string,value:unknown,raw?:string)=>{
  setSaved('');
  const next={basis,changes:{...changes,[field]:value},texts:raw===undefined?textDrafts:{...textDrafts,[field]:raw}};
  // Typing the saved value back is no longer a change, so it must not keep row commands locked.
  const same=(x:unknown)=>JSON.stringify(Array.isArray(x)&&!x.length?null:x??null);
  const entries=(x:unknown)=>JSON.stringify(Object.entries(x??{}).sort(([a],[b])=>a<b?-1:1));
  const saved=view?.contextDraft.fields[field]?.value;
  if(raw!==undefined?same(value)===same(saved):field==='roleOverrides'&&entries(value)===entries(saved))delete next.changes[field];
  setContextDraft(next);
  const {manufacturerResolution: _confirmation, ...durableChanges}=next.changes;
  setStorageWarning(!writeLocal(contextKey,Object.keys(durableChanges).length?JSON.stringify({...next,changes:durableChanges}):null));
 };
 const lines=(value:string)=>value.split('\n').map(s=>s.trim()).filter(Boolean);
 const sites=changes.sourceUrls??view?.contextDraft.fields.sourceUrls?.value;
 const home='sourceUrls' in changes?domainHome(sites):null;
 const unclear=!home&&Array.isArray(sites)&&sites.some(site=>typeof site!=='string'||!safeSite(site));
 const start=<PrepareSettings command={preparation} pending={pending} localId={inputId}
  current={view?.projectId===projectId?view.expected?.snapshotId:undefined}
  error={checking?'':listing.error||workflow.error||(view?'Не вдалося підтвердити версію підготовки.':'')} reload={workflow.reload}
  disabled={!preparation.restoring&&(input.locked||command.busy||command.uncertain)} onConfirmed={onConfirmed}/>;
 // A workflow read cannot confirm the outstanding command from either screen.
 if(preparation.restoring)return <div className="page cabinet-page settings-page"><h1>Налаштування</h1>{start}</div>;
 return <div className="page cabinet-page settings-page"><h1>Налаштування</h1><p className="subtle">Контекст визначає пошук. Погодження характеристик виконується в перевірці товарів.</p>
 {input.panel}
 <section className="cabinet-card"><h2>Контекст і колонки</h2>{!view?workflow.status===404?
  start
  :<LoadNotice error={workflow.error} reload={workflow.reload}/>:<form className="cabinet-form" onSubmit={async e=>{
   e.preventDefault();
   if(input.locked||command.busy||command.uncertain||(confirmation.required&&!confirmation.confirmed))return;
   let current=view;
   const edited=Object.keys(changes).length>0;
   if(edited){
    const result=await command.run<{workflow:Workflow}>(path+'/context/draft',{requestId:newIdempotencyKey(),expected:view.expected,changes:home?{...changes,sourceUrls:[home]}:changes});
    if(!result)return;
    current=result.workflow;
   }
   // A saved draft already advanced the revision, even if it cannot be applied yet.
   const questions=current.contextDraft.questions;
   if(questions?.length){
    if(edited){
     if(!workflow.data||current.projectId!==projectId||!current.expected.snapshotId||current.expected.snapshotId!==view.expected.snapshotId){
      setSaved('Не вдалося звірити версію чернетки. Оновіть сторінку й перевірте налаштування.');
      return;
     }
     setPartial({from:workflow.data,current});
     clearContext();
    }
    const guidance=questions.includes('MANUFACTURER_REQUIRED')?'Укажіть виробника й застосуйте контекст.':'Перевірте налаштування й застосуйте контекст.';
    setSaved((edited?'Чернетку збережено. ':'')+guidance);
    return;
   }
   const applied=await command.run(path+'/context/apply',{requestId:newIdempotencyKey(),expected:current.expected});
   if(applied){setPartial(undefined);clearContext();setSaved('Контекст застосовано.');workflow.reload();}
  }}>
 {storageWarning&&<p className="note note-error" role="alert">Чернетка не збережена в браузері. Скопіюйте введене перед виходом.</p>}
 <fieldset disabled={input.locked || command.busy || command.uncertain}><div className="context-grid">{Object.entries(names).map(([field,label])=>{const value=field in changes?changes[field]:view.contextDraft.fields[field]?.value;return <label key={field}>{label}<textarea aria-label={label} aria-describedby={field==='sourceUrls'?'site-hint':undefined} rows={field==='sourceUrls'?2:1} value={textDrafts[field]??(Array.isArray(value)?value.join('\n'):typeof value==='string'?value:'')} onChange={e=>{const raw=e.target.value;update(field,field==='sourceUrls'?lines(raw):raw.trim()||null,raw);}}/></label>;})}</div>
 <p id="site-hint" className={unclear?'note':'subtle'}>{home?'Збережемо '+home:unclear?'Для пошуку потрібна повна адреса з https:// без логіна та пароля. Перевірте посилання виробника.':'Достатньо домену виробника. Кілька повних HTTPS-посилань вкажіть по одному в рядку.'}</p>
  {!columnHint&&Boolean(view.contextDraft.questions?.length)&&<p className="note">Потрібно уточнити налаштування за вхідною таблицею. Перевірте виробника та призначення колонок.</p>}
 {confirmation.required&&<div className="note"><p>Введений виробник: {confirmation.manufacturer || 'не вказано'}. Значення джерела: {confirmation.originals.join(', ') || 'не вказано'}. Підтвердження застосує введеного виробника до цих товарів.</p><label className="export-confirm"><input type="checkbox" disabled={input.locked} checked={confirmation.confirmed} onChange={e=>update('manufacturerResolution',e.target.checked?{manufacturer:confirmation.manufacturer,observedManufacturers:confirmation.observed}:null)}/>Підтверджую виробника для цих товарів: {confirmation.manufacturer || 'не вказано'}</label></div>}
 {columnHint&&<p className="note">{columnHint}{Boolean(view.contextDraft.questions?.length)&&' Перевірте також виробника.'}</p>}
 <details className="details"><summary>Колонки та правила заповнення</summary><div className="settings-table-wrap"><table className="settings-table"><thead><tr><th>Колонка</th><th>Призначення</th><th>Заповнення</th></tr></thead><tbody>{view.contextDraft.columns.map(column=>{const index=String(column.columnIndex);const mappings=(changes.columnMappings||view.contextDraft.fields.columnMappings?.value||{}) as Record<string,unknown>;const roles=(changes.roleOverrides||view.contextDraft.fields.roleOverrides?.value||{}) as Record<string,unknown>;const selected=index in mappings?String(mappings[index]||''):column.canonicalField||'';const locked=input.locked||protectedColumn(column.canonicalField||'')||protectedColumn(column.rawHeader);return <tr key={index}><th>{column.rawHeader||'Без заголовка'}</th><td><select aria-label={`Призначення колонки ${index}`} value={selected} disabled={locked} onChange={e=>update('columnMappings',{...mappings,[index]:e.target.value||null})}><option value="">Не обробляти</option>{[...new Set([...choices,selected])].filter(Boolean).map(value=><option key={value}>{value}</option>)}</select></td><td><select aria-label={`Заповнення колонки ${index}`} value={String(roles[index]||'')} disabled={locked || !selected || selected==='Manufacturer' || protectedColumn(selected)} onChange={e=>{const next={...roles};if(e.target.value)next[index]=e.target.value;else delete next[index];update('roleOverrides',next);}}><option value="">За правилами проєкту</option><option value="REQUIRED">Обов’язково</option><option value="OPTIONAL">За наявності</option><option value="PRESERVE_ONLY">Зберігати без обробки</option></select></td></tr>;})}</tbody></table></div></details></fieldset>
 <button className="btn btn-primary" disabled={input.locked || command.busy || command.uncertain || (confirmation.required&&!confirmation.confirmed)}>{command.uncertain?'Повторити той самий запит':'Застосувати контекст'}</button></form>}<div className="actions">{view&&<button className="btn btn-secondary" aria-disabled={input.cannotPrepare || command.busy || command.uncertain || !view.activation?.canPrepare || Object.keys(changes).length>0 || undefined} onClick={async()=>{if(input.cannotPrepare || command.busy || command.uncertain || !view.activation?.canPrepare || Object.keys(changes).length)return;const result=await command.run(path+'/activate',{requestId:newIdempotencyKey(),expected:view.expected});if(result){setSaved('Товари підготовлено. Поверніться до зведення та почніть пошук.');workflow.reload();}}}>Підготувати товари</button>}<a href={routeHref({name:'new',projectId})}>До зведення</a></div></section>
 <section className="cabinet-card"><h2>Правила брендів</h2>
 {awaitingTask?<p className="note">Правила брендів з’являться після підготовки товарів.</p>
 :!readBrands?<p role="status">Завантажуємо дані…</p>
 :!brands.data?brands.status===404?<p className="note">Правила брендів стануть доступні після погодження контексту цього проєкту.</p>:<LoadNotice error={brands.error} reload={brands.reload}/>:<form className="cabinet-form" onSubmit={async e=>{e.preventDefault();if(input.locked)return;const data=brands.data!;const result=await command.run(brandsUrl,{idempotency_key:newIdempotencyKey(),expected_revision:data.active.revision,expected_context_sha256:data.contextSha256,reviewer:'LOCAL_OPERATOR',reason:reason.trim(),aliases:lines(aliases??data.active.aliases?.join('\n')??''),additional_guarded_names:lines(guards??data.active.guardedNames?.filter(name=>!data.fixedGuards?.includes(name)).join('\n')??'')});if(result){setBrandDraft(null);setSaved('Правила брендів збережено.');brands.reload();}}}>
 {brandDraft&&!currentDraft&&<p role="status" className="note">Правила оновлено. Перевірте нові значення перед редагуванням.</p>}
 <fieldset disabled={input.locked || command.busy || command.uncertain}><div className="context-grid"><label>Варіанти назви виробника<textarea aria-label="Варіанти назви виробника" rows={2} value={aliases??brands.data.active.aliases?.join('\n')??''} onChange={e=>editBrand('aliases',e.target.value)}/></label><label>Назви, які потрібно зберігати<textarea aria-label="Назви, які потрібно зберігати" rows={2} value={guards??brands.data.active.guardedNames?.filter(name=>!brands.data!.fixedGuards?.includes(name)).join('\n')??''} onChange={e=>editBrand('guards',e.target.value)}/></label></div><p className="subtle">Одна назва в рядку. Захищені назви: {brands.data.fixedGuards?.join(', ')||'визначені правилами проєкту'}.</p><label>Причина зміни<input aria-label="Причина зміни" required maxLength={2000} value={reason} onChange={e=>editBrand('reason',e.target.value)}/></label></fieldset><button className="btn btn-secondary" disabled={input.locked || command.busy || command.uncertain || (confirmation.required&&!confirmation.confirmed)}>{command.uncertain?'Повторити той самий запит':'Зберегти правила брендів'}</button></form>}</section><CommandNotice command={command} onRetry={async()=>{const brandsOnly=command.pendingFor(brandsUrl)!==null;const result=await command.retry();if(result){if(brandsOnly)setBrandDraft(null);else clearContext();workflow.reload();brands.reload();setSaved('Попередню дію підтверджено. Перевірте налаштування.');}}}/>{saved&&<p className="note" role="status">{saved}</p>}</div>;
}
