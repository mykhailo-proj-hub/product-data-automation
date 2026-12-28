import { createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode } from 'react';
import { ApiError } from '../api';
import { operatorApi } from '../services';
import { routeHref, type Route } from '../router';
import { parseCatalogue, parseBridgeSelection, minimumSelection, matchingCatalogue, type BridgeSelection, selectedPart, partQuery, sameSelection, validatePreparation, serverBlocksNew, reconciliationSelection, type PartCatalogue, type PartSelection, type BridgePart } from '../review/bridgeParts';
import { WritebackCommand, displayCell, type WritebackBinding } from '../screens/resultCommand';
import type { TablePage } from '../review/types';
import { ReceiptCells } from './ReceiptCells';
import { ProjectProgress } from './ProjectPreparation';
// Start readiness independently if the selection or the table stalls.
const INITIAL_CATALOGUE_MAX_WAIT_MS = 5_000;
type StartCatalogueRefresh = () => Promise<void>;
interface PartsContext {tableSettled?:()=>void;deferRefresh:()=>StartCatalogueRefresh;pauseReadiness:()=>()=>void;selection?:PartSelection;part?:BridgePart;catalogue?:PartCatalogue;legacy:boolean;readinessPending?:boolean;readinessFailed?:boolean;reload:()=>void;refresh:()=>Promise<void>;command?:WritebackCommand;changed:()=>void;reconcile:()=>Promise<void>;}
const Context=createContext<PartsContext>({legacy:true,reload:()=>{},refresh:async()=>{},deferRefresh:()=>async()=>{},pauseReadiness:()=>()=>{},changed:()=>{},reconcile:async()=>{}});
export const useProjectParts=()=>useContext(Context);
export function partContentKey(selection?:PartSelection):string {return selection?JSON.stringify(selection):'legacy';}
export class CatalogueEpoch {
 private generation=0;private mounted=true;
 get active(){return this.mounted;}
 begin(){return ++this.generation;}
 get token(){return this.generation;}
 current(token:number){return this.mounted&&token===this.generation;}
 invalidate(){this.generation++;}
 activate(){this.mounted=true;this.invalidate();}
 dispose(){this.mounted=false;this.invalidate();}
}
export class MemberLifecycle {
 private live=true;private binding='';private generation=0;
 bind(binding:string){if(this.binding!==binding){this.binding=binding;this.generation++;}}
 activate(){this.live=true;}
 dispose(){this.live=false;}
 completion(local:()=>void,project:()=>void){const generation=this.generation;return ()=>{if(this.live&&generation===this.generation)local();project();};}
}
const labels:Record<BridgePart['result']['state'],string>={NO_CURRENT_FINAL:'Фінальні значення ще не підготовлено',NEEDS_REVIEW:'Потрібна перевірка',READY_UNWRITTEN:'Кінцеві значення готові',WRITE_PENDING:'Запис очікує перевірки',UNKNOWN:'Результат запису невідомий',PARTIAL_CONFLICTS:'Є конфлікти',BLOCKED_STRUCTURE:'Структуру змінено',NOT_APPLIED:'Нічого не записано',VERIFIED:'Запис перевірено',EMPTY_VERIFIED:'Перевірено без запису клітинок',UNAVAILABLE:'Недоступно'};
const numbers=(items:number[])=>items.length?items.join(', '):'—';
export function CloseUnresolved({busy,onClose}:{busy:boolean;onClose:()=>void}) {
 return <details><summary>Результат лишається невідомим?</summary>
  <p>Відкрийте таблицю й перегляньте клітинки. Завершення ще раз прочитає таблицю, підтвердить лише значення, що збіглися, і нічого не запише. Решта клітинок лишиться в переліку для перевірки.</p>
  <button className="btn btn-secondary" disabled={busy} onClick={onClose}>Завершити після огляду</button></details>;
}
export function ProjectParts({route,children}:{route:Extract<Route,{name:'project'}>;children:ReactNode}) {
 const {projectId}=route;const identity=JSON.stringify([projectId,route.runtimeRunId]);const [attempt,setAttempt]=useState(0);const [storedView,setView]=useState<{identity?:string;minimum?:BridgeSelection;catalogue?:PartCatalogue;legacy?:boolean;error?:string;readinessError?:string;notReady?:boolean}>({});
 const view=storedView.identity===identity?storedView:{};const requests=useRef({selection:0,catalogue:0});
 const [epoch]=useState(()=>new CatalogueEpoch());const previousSelection=useRef(identity);
 if(previousSelection.current!==identity){epoch.invalidate();previousSelection.current=identity;}
 // A single-part review can paint from selection alone. Keep readiness pending
 // until the independent catalogue response arrives, including on tab changes.
 const initialCatalogue=useRef<(()=>void)|null>(null);
 const catalogueRead=useRef<AbortController|null>(null);
 const startInitialCatalogue=useCallback(()=>initialCatalogue.current?.(),[]);
 const refreshCurrent=useRef<()=>Promise<void>>(async()=>{});const reconciliation=useRef<Promise<void>|null>(null);
 const [command]=useState(()=>new WritebackCommand(projectId,{getItem:k=>sessionStorage.getItem(k),setItem:(k,v)=>sessionStorage.setItem(k,v),removeItem:k=>sessionStorage.removeItem(k)},async(url,body)=>{if(!operatorApi.connected)await operatorApi.connect();return operatorApi.post(url,body);}));
 const [,redraw]=useState(0);const changed=()=>{if(epoch.active)redraw(n=>n+1);};const reload=()=>{if(!epoch.active)return;epoch.invalidate();setView({});setAttempt(n=>n+1);};
 useEffect(()=>{epoch.activate();return()=>epoch.dispose();},[epoch]);
 useEffect(()=>{command.restoreSaved();changed();},[command,route.tab]);
 function acceptCatalogue(catalogue:PartCatalogue,token:number,request:number,replacement?:BridgeSelection){
  setView(previous=>{
   if(!epoch.current(token)||requests.current.catalogue!==request)return previous;
   const minimum=replacement??previous.minimum;
   for(const p of catalogue.parts){const old=minimum?.parts.find(item=>sameSelection(item,p.selection));if(old)p.selection=old;}
   return {...previous,identity,minimum,catalogue,readinessError:undefined};
  });
 }
 function acceptError(error:unknown,token:number,kind:'selection'|'catalogue',request:number){
  if(!epoch.current(token)||requests.current[kind]!==request)return;
  setView(previous=>{
   if(!epoch.current(token)||requests.current[kind]!==request)return previous;
   if(kind==='selection'&&error instanceof ApiError&&error.code==='M01_PROJECT_REQUIRED')return {identity,legacy:true};
   if(kind==='selection')return error instanceof ApiError&&error.code==='PROJECT_NOT_READY'?{identity,notReady:true}:{identity,error:'Частини проєкту недоступні. Оновіть стан; дії закрито.'};
   return {...previous,identity,catalogue:undefined,readinessError:'Не вдалося перевірити готовність. Оновіть стан.'};
  });
 }
 async function loadCatalogue(token:number,signal?:AbortSignal,previousMinimum?:BridgeSelection){
  const request=++requests.current.catalogue;
  const current=()=>epoch.current(token)&&requests.current.catalogue===request;
  const base=`/v1/operator/projects/${encodeURIComponent(projectId)}`;
  const read=catalogueRead.current=new AbortController();
  const stop=()=>read.abort();
  if(signal?.aborted)stop();else signal?.addEventListener('abort',stop,{once:true});
  try{
   const raw=await operatorApi.get<unknown>(base+'/bridge-parts',read.signal);
   if(!current())return;
   const catalogue=parseCatalogue(raw,projectId);
   let replacement:BridgeSelection|undefined;
   if(previousMinimum&&!matchingCatalogue(previousMinimum,catalogue)){
    // Revalidate the choice independently before accepting a changed cohort.
    const selection=await operatorApi.get<unknown>(base+'/bridge-selection',read.signal);
    if(!current())return;
    const fresh=parseBridgeSelection(selection,projectId);
    if(matchingCatalogue(fresh,catalogue))replacement=fresh;
   }
   acceptCatalogue(catalogue,token,request,replacement);
  }catch(error){acceptError(error,token,'catalogue',request);}
  finally{signal?.removeEventListener('abort',stop);if(catalogueRead.current===read)catalogueRead.current=null;}
 }
 useEffect(()=>{
  const token=epoch.begin();const ctrl=new AbortController();setView({identity});
  if(projectId==='demo'){setView({identity,legacy:true});return;}
  const request=++requests.current.selection;
  const ticket=++requests.current.catalogue;
  let fallback:number|undefined;
  const start=()=>{
   if(initialCatalogue.current!==start)return;
   initialCatalogue.current=null;
   window.clearTimeout(fallback);
   if(epoch.current(token)&&ticket===requests.current.catalogue)void loadCatalogue(token,ctrl.signal);
  };
  initialCatalogue.current=start;
  operatorApi.get<unknown>(`/v1/operator/projects/${encodeURIComponent(projectId)}/bridge-selection`,ctrl.signal).then(raw=>{
   if(!epoch.current(token)||requests.current.selection!==request)return;
   const minimum=parseBridgeSelection(raw,projectId);
   if(minimum.parts.length!==1||!minimumSelection(minimum,route.runtimeRunId))start();
   setView(previous=>!epoch.current(token)||requests.current.selection!==request?previous:{...previous,identity,minimum,error:undefined,notReady:undefined});
  }).catch(error=>{
   start();
   acceptError(error,token,'selection',request);
  });
  if(route.tab==='review')fallback=window.setTimeout(start,INITIAL_CATALOGUE_MAX_WAIT_MS);
  else start();
  return()=>{window.clearTimeout(fallback);initialCatalogue.current=null;ctrl.abort();};
 },[projectId,route.runtimeRunId,attempt]);
 useEffect(()=>{if(route.tab!=='review')startInitialCatalogue();},[route.tab,startInitialCatalogue]);
 const minimum=view.minimum;
 const confirmed=matchingCatalogue(minimum,view.catalogue);
 const c=confirmed?view.catalogue:undefined;
 const selection=minimum?minimumSelection(minimum,route.runtimeRunId)??undefined:undefined;
 const part=c?selectedPart(c,selection?.runtimeRunId):null;
 const readinessPending=!view.legacy&&!confirmed;
 const readinessError=view.readinessError??(minimum&&view.catalogue&&!confirmed?'Відбір частин змінився. Оновіть стан.':undefined);
 function deferRefresh():StartCatalogueRefresh{
  if(view.legacy||!epoch.active||projectId==='demo')return async()=>{};
  const token=epoch.token;
  const ticket=++requests.current.catalogue;
  catalogueRead.current?.abort();
  // Invalidate the previous result before allowing Review to delay the network read.
  setView(previous=>({...previous,catalogue:undefined,readinessError:undefined}));
  return async()=>{
   if(epoch.current(token)&&requests.current.catalogue===ticket){
    await loadCatalogue(token,undefined,view.minimum);
   }
  };
 }
 const refresh=()=>deferRefresh()();
 // Readiness and a decision slow each other on the server: stop the read while a decision is saved.
 // A saved decision takes a newer ticket through deferRefresh; otherwise the read starts again here.
 function pauseReadiness():()=>void{
  if(!epoch.active||!catalogueRead.current&&!initialCatalogue.current)return()=>{};
  const token=epoch.token;const ticket=++requests.current.catalogue;
  initialCatalogue.current=null;catalogueRead.current?.abort();
  return()=>{if(epoch.current(token)&&requests.current.catalogue===ticket)void loadCatalogue(token,undefined,view.minimum);};
 }
 refreshCurrent.current=refresh;
 function reconcile():Promise<void>{
  if(reconciliation.current)return reconciliation.current;
  if(!command.pending||!epoch.active)return Promise.resolve();
  const result=command.reconcile(async(body,savedOrigin)=>{
   if(view.legacy){
    const base=`/v1/operator/projects/${encodeURIComponent(projectId)}`;
    const [table,target]=await Promise.all([operatorApi.get<TablePage>(base+'/table'),operatorApi.get<Record<string,unknown>>(base+'/writeback-target')]);
    if(!epoch.active||table.projectId!==projectId||target.available!==true||target.finalVersionRef!==body.finalVersionRef||target.spreadsheetId!==body.spreadsheetId||target.sheetId!==body.sheetId)throw Error('authority');
    return {binding:body,gate:table.result.canCreate};
   }
   const catalogue=parseCatalogue(await operatorApi.get(`/v1/operator/projects/${encodeURIComponent(projectId)}/bridge-parts`),projectId);
   const origin=reconciliationSelection(catalogue,body.finalVersionRef,savedOrigin);
   if(!origin)throw Error('authority');
   const suffix=partQuery(origin.runtimeRunId),base=`/v1/operator/projects/${encodeURIComponent(projectId)}`;
   const [table,target]=await Promise.all([operatorApi.get<TablePage>(base+'/table'+suffix),operatorApi.get<Record<string,unknown>>(base+'/writeback-target'+suffix)]);
   if(!epoch.active||table.projectId!==projectId||!sameSelection(table.selection,origin)||!validatePreparation(target,origin)||target.available!==true||target.finalVersionRef!==body.finalVersionRef||target.spreadsheetId!==body.spreadsheetId||target.sheetId!==body.sheetId)throw Error('authority');
   const binding:WritebackBinding={finalVersionRef:body.finalVersionRef,spreadsheetId:body.spreadsheetId,sheetId:body.sheetId};
   return {binding,gate:table.result.canCreate,originSelection:origin};
  });
  changed();
  reconciliation.current=result.then(async()=>{changed();await refreshCurrent.current();}).finally(()=>{reconciliation.current=null;changed();});
  return reconciliation.current;
 }
 const [recovering,setRecovering]=useState(false);const [recoveryError,setRecoveryError]=useState('');
 const recover=async()=>{
  if(recovering||command.pending||!epoch.active)return;
  setRecovering(true);setRecoveryError('');
  try{
   const found=await operatorApi.get<{unresolved:unknown}>(`/v1/operator/projects/${encodeURIComponent(projectId)}/writeback-unresolved`);
   if(!epoch.active)return;
   if(found.unresolved===null){setRecoveryError('Сервер не має незавершеного запису, який можна відновити. Якщо стан не зміниться після оновлення, зверніться до адміністратора.');await refreshCurrent.current();}
   else command.adopt(found.unresolved);
  }catch{if(epoch.active)setRecoveryError('Не вдалося знайти попередній запис. Спробуйте ще раз.');}
  finally{if(epoch.active){setRecovering(false);changed();}}
 };
 const closeUnresolved=async()=>{const result=command.closeUnresolved();changed();await result;changed();await refreshCurrent.current();};
 const ctx:PartsContext={tableSettled:startInitialCatalogue,selection,part:part??undefined,catalogue:c,legacy:!!view.legacy,readinessPending,readinessFailed:!!readinessError,reload,refresh:()=>refreshCurrent.current(),deferRefresh,pauseReadiness,command,changed,reconcile};
 const selectedTabs=route.tab==='review'||route.tab==='result';
 const historicalReceipt=!view.legacy&&command.receipt&&(!selection||!sameSelection(command.originSelection,selection)||command.body?.finalVersionRef!==part?.result.finalVersionRef)?command.receipt:null;
 return <Context.Provider value={ctx}><div className="project-parts">
  {historicalReceipt&&<section className="page cabinet-card previous-receipt" aria-label="Попередня квитанція"><p>Попередня квитанція: {historicalReceipt.status}. Записано: {historicalReceipt.written}</p>
   {!!historicalReceipt.leftEmptyRows?.length&&<section aria-label="Рядки, лишені порожніми"><h3>Лишено порожнім у попередньому записі</h3><table className="settings-table"><thead><tr><th>Part #</th><th>Рядок</th><th>Причина</th></tr></thead><tbody>{historicalReceipt.leftEmptyRows.map(row=><tr key={row.rowId}><td>{row.partNumber}</td><td>{row.sourceRow}</td><td>{row.reason}</td></tr>)}</tbody></table></section>}
   {!historicalReceipt.resolution&&<ReceiptCells receipt={historicalReceipt}/>}
   {historicalReceipt.conflicts.length>0&&<table className="settings-table"><thead><tr><th>Рядок</th><th>Колонка</th><th>У таблиці</th><th>Погоджене значення</th></tr></thead><tbody>{historicalReceipt.conflicts.map(cell=><tr key={`${cell.row}-${cell.column}`}><td>{cell.row}</td><td>{cell.column}</td><td>{displayCell(cell.current)}</td><td>{displayCell(cell.planned)}</td></tr>)}</tbody></table>}
  </section>}
  {(command.hasCommand||command.error)&&<section className="page cabinet-card" aria-label="Попередній запис"><p role="status">{command.originSelection?`Попередній запис: Частина ${command.originSelection.number} з ${command.originSelection.count}`:'Попередній запис; частину не підтверджено'}</p>{command.receipt&&<p>{command.receipt.status} · {command.receipt.written}</p>}{command.receipt?.resolution&&<ReceiptCells receipt={command.receipt}/>}{command.pending&&<button className="btn btn-secondary" disabled={command.busy||command.reconciling||!c&&!view.legacy} onClick={()=>{void reconcile();changed();}}>Перевірити попередній запис</button>}{command.pending&&(command.receipt?.status==='UNKNOWN'||!!command.error)&&<CloseUnresolved busy={command.busy||command.reconciling} onClose={()=>void closeUnresolved()}/>}{command.error&&<p role="alert">{command.error}</p>}</section>}
  {minimum&&selectedTabs&&<section className="page cabinet-card cabinet-form" aria-label="Частини проєкту"><label>Частина<select aria-label="Частина" value={selection?.runtimeRunId??''} onChange={event=>{if(event.target.value){epoch.invalidate();window.location.hash=routeHref({...route,runtimeRunId:event.target.value});}}}><option value="">Оберіть частину</option>{minimum.parts.map(s=><option key={s.runtimeRunId} value={s.runtimeRunId}>Частина {s.number} з {s.count} · {s.rowCount} товарів{c?' · '+labels[c.parts.find(p=>sameSelection(p.selection,s))!.result.state]:''}</option>)}</select></label><p aria-live="polite">{selection?`Частина ${selection.number} з ${selection.count}`:'Оберіть частину'}</p>{c&&<><p>Перевірено: {c.coverage.verifiedPartNumbers.length} ({numbers(c.coverage.verifiedPartNumbers)}) · Із записом: {c.coverage.writtenPartNumbers.length} ({numbers(c.coverage.writtenPartNumbers)}) · Без запису: {c.coverage.emptyVerifiedPartNumbers.length} ({numbers(c.coverage.emptyVerifiedPartNumbers)}) · Ще не перевірено: {c.coverage.unwrittenPartNumbers.length} ({numbers(c.coverage.unwrittenPartNumbers)})</p>{c.coverage.unresolved.length>0&&<p className="note">Незавершені або заблоковані записи: {c.coverage.unresolved.map(x=>`${x.historical?'Попередній відбір · ':''}${x.runtimeRunId} · ${x.reasonCode}`).join('; ')}</p>}{serverBlocksNew(c)&&!command.pending&&<div><p role="status">Є непідтверджений запис проєкту. Новий запис недоступний, доки його не перевірено.</p><button className="btn btn-secondary" disabled={recovering} onClick={()=>void recover()}>Відновити попередній запис</button>{recoveryError&&<p role="alert">{recoveryError}</p>}</div>}</>}{readinessPending&&<div><p role="status">Готовність перевіряється</p>{readinessError&&<p role="alert">{readinessError}</p>}<button className="btn btn-secondary" onClick={()=>void refresh()}>Оновити готовність</button></div>}<button className="btn btn-secondary" onClick={reload}>Оновити частини</button></section>}
  {!selectedTabs?<div className="part-content">{children}</div>:view.legacy?<div className="part-content">{children}</div>:minimum?selection?<div className="part-content" key={partContentKey(selection)}>{children}</div>:<p className="page note" role="status">{route.runtimeRunId?'Обрана частина більше не є поточною. Оберіть частину.':'Оберіть частину для перевірки.'}</p>:view.notReady?<ProjectProgress projectId={projectId} onReady={reload}/>:<div className="page"><p role={view.error?'alert':'status'}>{view.error??'Завантажуємо частини…'}</p><button className="btn btn-secondary" onClick={reload}>Оновити стан</button></div>}
 </div></Context.Provider>;
}
