import { ApiError, newIdempotencyKey } from '../api';
import type { CapturedIntake } from './intakeSummary';
interface Body extends Record<string,unknown> {requestId:string;snapshotId:string;}
interface Pending {url:string;body:Body;}
interface StoragePort {getItem(key:string):string|null;setItem(key:string,value:string):void;removeItem(key:string):void;}
const object=(value:unknown):value is Record<string,unknown>=>typeof value==='object'&&value!==null&&!Array.isArray(value);
const sha=(value:unknown)=>typeof value==='string'&&/^[a-f0-9]{64}$/.test(value);
const uuid=(value:unknown)=>typeof value==='string'&&/^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i.test(value);
export function initializationAlreadyExists(error:unknown):boolean {
 return error instanceof ApiError&&error.status===409&&error.code==='WORKFLOW_ALREADY_INITIALIZED';
}
// Keep the existing generic pending schema/key so no older unresolved request is hidden.
export class SummaryPreparation {
 private saved:Pending|null=null;
 private corrupt=false;
 private flight:Promise<unknown>|null=null;
 readonly restoring:boolean=false;
 readonly key:string;
 readonly url:string;
 busy=false;
 error='';
 constructor(readonly projectId:string,private storage:StoragePort,private send:(url:string,body:Body)=>Promise<unknown>,private makeId=newIdempotencyKey){
  this.key=`cabinet.command.${projectId}:intake-summary`;
  this.url=`/v1/operator/intake/${encodeURIComponent(projectId)}/workflow/initialize`;
  try {
   let raw=storage.getItem(this.key);
   this.restoring=raw!==null;
   // Before the two screens shared this command, Settings persisted initialize in its own slot.
   const settingsKey=`cabinet.command.${projectId}:settings`;
   const prior=storage.getItem(settingsKey);
   if(prior!==null){
    const old:unknown=JSON.parse(prior);
    if(object(old)&&typeof old.url==='string'&&old.url.endsWith('/initialize')){
     this.restoring=true;
     if(raw!==null)throw new Error('Two pending preparations');
     this.key=settingsKey;raw=prior;
    }
   }
   if(raw!==null){
    const value:unknown=JSON.parse(raw);
    if(!object(value)||Object.keys(value).sort().join(',')!=='body,url'||value.url!==this.url||!object(value.body)
     ||Object.keys(value.body).sort().join(',')!=='requestId,snapshotId'||!uuid(value.body.requestId)||!sha(value.body.snapshotId))throw new Error('Invalid pending preparation');
    this.saved=value as unknown as Pending;
   }
  }catch{this.corrupt=true;this.error='Не вдалося прочитати незавершену підготовку. Не починайте іншу підготовку; потрібна перевірка попередньої дії.';}
 }
 get pending():boolean{return this.saved!==null;}
 blockedReason(capture:CapturedIntake):string|null {
  if(this.corrupt)return this.error;
  if(capture.projectId!==this.projectId||!sha(capture.snapshot.snapshotId))return 'Не вдалося підтвердити прочитану таблицю. Прочитайте її знову.';
  if(this.saved&&this.saved.body.snapshotId!==capture.snapshot.snapshotId)return 'Є незавершена підготовка для іншої таблиці. Поверніться до початкової таблиці перед повтором.';
  return null;
 }
 execute(capture:CapturedIntake,replay:boolean):Promise<unknown> {
  const reason=this.blockedReason(capture)||(!replay&&this.saved?'Повторіть незавершений запит окремою дією.':replay&&!this.saved?'Немає збереженого запиту для повтору.':null);
  if(reason){this.error=reason;return Promise.reject(new Error(reason));}
  if(this.flight)return this.flight;
  this.error='';this.saved??={url:this.url,body:{requestId:this.makeId(),snapshotId:capture.snapshot.snapshotId}};
  try{this.storage.setItem(this.key,JSON.stringify(this.saved));}
  catch{this.error='Не вдалося зберегти підготовку у браузері. Запит не відправлено. Дозвольте сховище перед повтором.';return Promise.reject(new Error(this.error));}
  this.busy=true;
  const pending=this.saved;
  this.flight=Promise.resolve().then(()=>this.send(pending.url,structuredClone(pending.body))).then(result=>{
   if(!object(result)||!object(result.workflow)||result.workflow.projectId!==this.projectId||!object(result.workflow.expected)
    ||result.workflow.expected.snapshotId!==pending.body.snapshotId)throw new Error('Unconfirmed preparation');
   this.storage.removeItem(this.key);this.saved=null;return result;
  }).catch(error=>{
   if(initializationAlreadyExists(error)){
    this.storage.removeItem(this.key);this.saved=null;throw error;
   }
   this.error='Не вдалося підтвердити підготовку. Повторіть незавершений запит, щоб перевірити результат.';
   throw new Error(this.error);
  })
   .finally(()=>{this.busy=false;this.flight=null;});
  return this.flight;
 }
}
