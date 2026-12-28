import { parseCatalogue, type PartCatalogue } from '../review/bridgeParts';
import { useEffect, useState, type ReactNode } from 'react';
import { ApiError, newIdempotencyKey } from '../api';
import { operatorApi } from '../services';
import { routeHref } from '../router';
import { CommandNotice, LoadNotice, collectionError, friendlyError, runtimeContextHint, useCommand, useLoad } from './CabinetData';
import type { TablePage } from '../review/types';
interface Progress {collected:number;total:number;finishedWithError?:number;}
interface WaitingReason {reasonCode:string;workCount:number;}
interface CollectionStatus {manufacturer:string|null;waitingReasons:WaitingReason[];}
interface RuntimeBaseMismatch {reasonCode:'M01_RUNTIME_BASE_CONTEXT_MISMATCH';basis:'ACTIVE_REQUEST'|'PREPARED_TASK';requestManufacturer:string;installationBaseManufacturer:string;}
interface Collection {projectId?:string;runtimeBaseMismatch?:RuntimeBaseMismatch;currentStatus?:CollectionStatus;preparedTask:{taskId:string;taskRevision:number;manifestSha256:string}|null;expected:Record<string,unknown>;activeRequest:unknown;bridgeScopeRowCount?:number;bridgeFailure?:{reasonCode:string};capabilities:{canAdmit:boolean;canExecute:boolean;reasonCodes:string[]};}
const CATALOGUE_UNAVAILABLE_MESSAGE='Не вдалося перевірити каталог зібраних частин. Перевірте налаштування проєкту.';
const diagnostics = (code:string) => <details className="details"><summary>Подробиці</summary><p>Код: {code}.</p></details>;
function verifiedMismatch(view:Collection,projectId:string):RuntimeBaseMismatch|null {
 const value=view.runtimeBaseMismatch;
 return view.projectId===projectId&&value?.reasonCode==='M01_RUNTIME_BASE_CONTEXT_MISMATCH'
  &&['ACTIVE_REQUEST','PREPARED_TASK'].includes(value.basis)
  &&typeof value.requestManufacturer==='string'&&value.requestManufacturer.trim()!==''
  &&typeof value.installationBaseManufacturer==='string'&&value.installationBaseManufacturer.trim()!==''?value:null;
}
function RuntimeBaseNotice({value}:{value:RuntimeBaseMismatch|null}) {
 if(!value)return null;
 return <div className="note note-error" role="alert"><p>{value.basis==='ACTIVE_REQUEST'?'Виробник запиту':'Виробник підготовленого запиту'}: {value.requestManufacturer}. Виробник базового контексту встановлення: {value.installationBaseManufacturer}. Вони не збігаються. Зверніться до адміністратора встановлення для перевірки погодженого контексту.</p>{diagnostics(value.reasonCode)}</div>;
}
function bridgeFailureMessage(code:string){
 const hint=runtimeContextHint(code);
 return hint??'Не вдалося підготувати зібрані дані до перевірки. Перевірте налаштування проєкту.';
}
function waitingReasonMessage(code:string,manufacturer:string|null) {
 return code==='SOURCE_ACCESS_DENIED'
  ? `Немає дозволу на збір із джерел для виробника ${manufacturer??'не вказано у запиті'}. Зверніться до адміністратора встановлення.`
  : code==='MATERIAL_READER_PENDING' ? 'Частина завдань очікує опрацювання.'
  : 'Збір очікує усунення блокування.';
}
function CollectionWaiting({status}:{status:CollectionStatus|null}) {
 if(!status?.waitingReasons?.length)return null;
 return <div className="note" role="status"><p>Виробник: {status.manufacturer??'Не вказано у запиті'}</p><ul>{status.waitingReasons.map(reason=><li key={reason.reasonCode}>{waitingReasonMessage(reason.reasonCode,status.manufacturer)} Завдань: {reason.workCount}.{diagnostics(reason.reasonCode)}</li>)}</ul></div>;
}
export function ProjectProgress({projectId,children,onReady}:{projectId:string;children?:ReactNode;onReady?:()=>void}) {
 const [progress,setProgress]=useState<Progress>({collected:0,total:0});const [ready,setReady]=useState(false);const [error,setError]=useState('');
 const [catalogue,setCatalogue]=useState<PartCatalogue|null>(null);
 const [bridgeFailure,setBridgeFailure]=useState('');const [errorCode,setErrorCode]=useState('');
 const [collectionStatus,setCollectionStatus]=useState<CollectionStatus|null>(null);
 const [runtimeBaseMismatch,setRuntimeBaseMismatch]=useState<RuntimeBaseMismatch|null>(null);
 useEffect(()=>{let active=true;let complete=false;let sequence=0;let inFlight=false;const controller=new AbortController();
  setCollectionStatus(null);setRuntimeBaseMismatch(null);setBridgeFailure('');setError('');setErrorCode('');setReady(false);setProgress({collected:0,total:0});setCatalogue(null);
  const read=async()=>{
   if(inFlight)return;inFlight=true;
   const request=++sequence;const current=()=>active&&request===sequence;
   try{
    let total:number;let currentCatalogue:PartCatalogue|null=null;
    try{const raw=await operatorApi.get<unknown>(`/v1/operator/projects/${encodeURIComponent(projectId)}/bridge-parts`,controller.signal);currentCatalogue=parseCatalogue(raw,projectId);total=currentCatalogue.selectedRowCount;}
    catch(reason){if(!(reason instanceof ApiError)||reason.code!=='M01_PROJECT_REQUIRED')throw reason;const table=await operatorApi.get<TablePage>(`/v1/operator/projects/${encodeURIComponent(projectId)}/table`,controller.signal);if(table.projectId!==projectId)throw Error('Project echo');total=table.total;}
    if(current()){complete=true;setReady(true);setCollectionStatus(null);setRuntimeBaseMismatch(null);setBridgeFailure('');setError('');setProgress({collected:total,total,finishedWithError:currentCatalogue?.finishedWithError});setCatalogue(currentCatalogue);onReady?.();}
   }catch(reason){
    if(!current())return;
    setRuntimeBaseMismatch(null);setBridgeFailure('');setErrorCode('');
    if(reason instanceof ApiError&&['PROJECT_NOT_READY','BRIDGE_PART_CATALOGUE_INVALID'].includes(reason.code??'')){
     if(reason.code==='PROJECT_NOT_READY'){
      const detail=reason.detail as {progress?:Progress};
      if(detail.progress)setProgress(detail.progress);
     }
     setError(reason.code==='BRIDGE_PART_CATALOGUE_INVALID'?CATALOGUE_UNAVAILABLE_MESSAGE:'');
     if(reason.code==='BRIDGE_PART_CATALOGUE_INVALID')setErrorCode(reason.code);
     await operatorApi.get<Collection>(`/v1/operator/projects/${encodeURIComponent(projectId)}/collection`,controller.signal).then(view=>{
      if(!current())return;
      setCollectionStatus(view.currentStatus??null);
      const mismatch=verifiedMismatch(view,projectId);setRuntimeBaseMismatch(mismatch);
      if(mismatch){setError('');setErrorCode('');return;} // Keep polling; this is a refusal, never readiness.
      if(view.bridgeFailure){complete=true;setBridgeFailure(view.bridgeFailure.reasonCode);setError('');setErrorCode('');}
     }).catch(error=>{
      if(!current())return;
      setCollectionStatus(null);setRuntimeBaseMismatch(null);
      if(reason.code==='PROJECT_NOT_READY'){
       setError(collectionError(error)??'');
       if(error instanceof ApiError)setErrorCode(error.code??'');
      }
     });
    }else{setCollectionStatus(null);setError(friendlyError(reason));if(reason instanceof ApiError)setErrorCode(reason.code??'');}
   }finally{inFlight=false;}
  };
  void read();const timer=setInterval(()=>{if(!complete)void read();},2500);return()=>{active=false;controller.abort();clearInterval(timer);};
 },[projectId]);
 if(ready&&children)return children;
 const parts=ready&&catalogue?.projectId===projectId?catalogue.parts:[];
 return <div className="page cabinet-page"><h1>{ready?'Дані готові до перевірки':'Пошук даних'}</h1><section className="cabinet-card">
  <p className="collection-progress" role="status">Опрацьовано {progress.collected} з {progress.total}</p>
  {typeof progress.finishedWithError==='number'&&Number.isSafeInteger(progress.finishedWithError)&&
    progress.finishedWithError>0&&progress.finishedWithError<=progress.collected&&
    <p>Завершено з помилкою: {progress.finishedWithError}</p>}
  <progress value={progress.collected} max={Math.max(progress.total,1)}/>
  {parts.length>1&&<div aria-label="Частини проєкту"><p>{`Частин: ${parts.length}`}</p><ul>
   {parts.map(({selection})=><li key={selection.partRef}>{`Частина ${selection.number} · Рядків: ${selection.rowCount}`}</li>)}
  </ul></div>}
  {!ready&&<CollectionWaiting status={collectionStatus}/>}{!ready&&<RuntimeBaseNotice value={runtimeBaseMismatch}/>}
  {bridgeFailure&&<div className="note note-error" role="alert"><p>{bridgeFailureMessage(bridgeFailure)}</p>{diagnostics(bridgeFailure)}</div>}
  {error&&<div className="note note-error" role="alert"><p>{error}</p>{errorCode&&diagnostics(errorCode)}</div>}
  {ready&&<a className="btn btn-primary" href={routeHref({name:'project',projectId,tab:'review'})}>Перевірити товари</a>}
 </section></div>;
}
function admissionHint(code:string) {
 switch(code){
  case 'EXECUTOR_DISABLED':return 'Виконавець пошуку вимкнений. Зверніться до адміністратора, щоб увімкнути його для проєкту.';
  case 'COLLECTION_RUNTIME_DISABLED':return 'Пошук вимкнено для цього встановлення. Зверніться до адміністратора.';
  case 'RESTORE_NOT_READY':return 'Відновлення ще не завершено. Оновіть підготовку після відновлення.';
  case 'CONFIGURATION_UNAVAILABLE':return 'Налаштування пошуку недоступні. Зверніться до адміністратора.';
  case 'M01_NOT_CURRENT':return 'Підготовка товарів застаріла. Перевірте контекст і підготуйте товари знову.';
 }
}
function AdmissionNotice({view}:{view:Collection}) {
 const {canAdmit,canExecute,reasonCodes}=view.capabilities;
 if(canAdmit)return canExecute?null:<p className="subtle">Завдання чекатиме підключення виконавця пошуку.</p>;
 const messages=[...new Set(Array.isArray(reasonCodes)?reasonCodes:[])].map(code=>{
  if(code==='M01_NOT_CURRENT'&&!view.preparedTask)return null;
  const hint=admissionHint(code);
  return hint?<div key={code}><p>{hint}</p>{diagnostics(code)}</div>:null;
 }).filter(Boolean);
 if(messages.length)return <div role="status" className="note">{messages}</div>;
 if(!view.preparedTask)return <p className="note">Спочатку застосуйте контекст і підготуйте товари у налаштуваннях проєкту.</p>;
 return <p className="note" role="status">Почати пошук поки неможливо. Оновіть підготовку. Якщо це не допоможе, зверніться до адміністратора.</p>;
}
export function CollectionStart({projectId}:{projectId:string}) {
 const collection=useLoad<Collection>(`/v1/operator/projects/${encodeURIComponent(projectId)}/collection`);const command=useCommand(`${projectId}:collection`);const [started,setStarted]=useState(false);
 const mismatch=collection.data?verifiedMismatch(collection.data,projectId):null;
 if(mismatch)return <section className="cabinet-card"><h2>Потрібна перевірка налаштувань</h2><RuntimeBaseNotice value={mismatch}/><button className="btn btn-secondary" onClick={collection.reload}>Оновити стан</button></section>;
 if(collection.data?.bridgeFailure)return <section className="cabinet-card"><h2>Потрібна перевірка налаштувань</h2><div className="note note-error" role="alert"><p>{bridgeFailureMessage(collection.data.bridgeFailure.reasonCode)}</p>{diagnostics(collection.data.bridgeFailure.reasonCode)}</div><button className="btn btn-secondary" onClick={collection.reload}>Оновити стан</button></section>;
 if(started||collection.data?.activeRequest)return <ProjectProgress projectId={projectId}/>;
 return <section className="cabinet-form"><h2>Початок пошуку</h2>{!collection.data?<><LoadNotice error={collection.error} reload={collection.reload}/>{collection.errorCode&&diagnostics(collection.errorCode)}</>:<>
 {collection.data.preparedTask&&Number.isSafeInteger(collection.data.bridgeScopeRowCount)&&(collection.data.bridgeScopeRowCount??0)>0&&
   <p>До обробки — {collection.data.bridgeScopeRowCount}</p>}
 {(collection.data.bridgeScopeRowCount??0)>30&&<p className="note" role="status">Понад 30 рядків підготовляються окремими частинами. Кожна частина матиме свій результат.</p>}<button className="btn btn-primary" aria-disabled={!collection.data.capabilities.canAdmit||undefined} disabled={command.busy} onClick={async()=>{const view=collection.data!;if(!view.capabilities.canAdmit||!view.preparedTask)return;const result=await command.run(`/v1/operator/projects/${encodeURIComponent(projectId)}/collection/admissions`,{commandId:newIdempotencyKey(),preparedTask:view.preparedTask,expected:view.expected});if(result)setStarted(true);}}>{command.uncertain?'Повторити той самий запит':'Почати'}</button><AdmissionNotice view={collection.data}/></>}<button className="btn btn-secondary btn-sm" onClick={collection.reload}>Оновити підготовку</button><CommandNotice command={command}/></section>;
}
