import { validSelection, sameSelection, canonicalRuntime, type PartSelection } from '../review/bridgeParts';
import { newIdempotencyKey } from '../api';
import type { EmptySourceSummary } from '../review/types';
export interface WritebackBinding {finalVersionRef:string;spreadsheetId:string;sheetId:number;}
export interface WritebackBody extends WritebackBinding, Record<string,unknown> {requestId:string;}
export type CellValue=string|number|boolean|null|{stringValue?:string;numberValue?:number;boolValue?:boolean;formulaValue?:string};
export interface ConflictCell {row:number;column:string;current:CellValue;planned:CellValue;code?:string;}
export interface NotWrittenCell {row:number;column:string;planned:CellValue;}
export interface LeftEmptyRow {rowId:string;partNumber:string;sourceRow:number;reasonCode:string;reason:string;rowResolutionProof:Record<string,unknown>;}
export interface Receipt {selection?:PartSelection;status:string;written:number;conflicts:ConflictCell[];blocked:string|null;changedAfterWrite:ConflictCell[];notWritten?:NotWrittenCell[];receiptRef:string;leftEmptyRows?:LeftEmptyRow[];emptySourceSummary?:EmptySourceSummary;resolution?:{action:string;actorKind:string;structureChanged:boolean};}
interface StoragePort {getItem(key:string):string|null;setItem(key:string,value:string):void;removeItem?(key:string):void;}
interface SavedCommand {originSelection?:PartSelection;version:1;projectId:string;body:WritebackBody;receipt:Receipt|null;}
const terminal=new Set(['VERIFIED','APPLIED','PARTIAL_CONFLICTS','BLOCKED_STRUCTURE','NOT_APPLIED']);
const statuses=new Set([...terminal,'UNKNOWN']);
const object=(value:unknown):value is Record<string,unknown>=>typeof value==='object'&&value!==null&&!Array.isArray(value);
const integer=(value:unknown)=>typeof value==='number'&&Number.isSafeInteger(value)&&value>=0;
function validCell(value:unknown):boolean {
  if(value===null||typeof value==='string'||typeof value==='boolean')return true;
  if(typeof value==='number')return Number.isFinite(value);
  if(!object(value))return false;
  const keys=Object.keys(value);
  if(keys.length===0)return true;
  if(keys.length!==1)return false;
  return keys[0]==='numberValue'?typeof value.numberValue==='number'&&Number.isFinite(value.numberValue)
    :keys[0]==='boolValue'?typeof value.boolValue==='boolean'
    :(keys[0]==='stringValue'||keys[0]==='formulaValue')&&typeof value[keys[0]]==='string';
}
function validConflict(value:unknown):boolean {
  return object(value)&&integer(value.row)&&Number(value.row)>0&&typeof value.column==='string'&&Boolean(value.column)
    &&Object.hasOwn(value,'current')&&Object.hasOwn(value,'planned')&&validCell(value.current)&&validCell(value.planned);
}
function validNotWritten(value:unknown):boolean {
  return object(value)&&integer(value.row)&&Number(value.row)>0&&typeof value.column==='string'&&Boolean(value.column)
    &&Object.hasOwn(value,'planned')&&validCell(value.planned);
}
function validLeftEmptyRows(value:unknown):boolean {
  if(!Array.isArray(value))return false;
  const ids=new Set<string>(),rows=new Set<number>();
  const text=(item:unknown):item is string=>typeof item==='string'&&item.trim().length>0;
  return value.every(item=>{
    if(!object(item)||!text(item.rowId)||!text(item.partNumber)||!integer(item.sourceRow)||Number(item.sourceRow)<=0
      ||!text(item.reasonCode)||!text(item.reason)||!object(item.rowResolutionProof)
      ||item.rowResolutionProof.action!=='ROW_LEAVE_EMPTY'||ids.has(item.rowId)||rows.has(Number(item.sourceRow)))return false;
    ids.add(item.rowId);rows.add(Number(item.sourceRow));return true;
  });
}
function validEmptySourceSummary(value:unknown):boolean {
  if(!object(value)||!integer(value.total)||!Array.isArray(value.cells)||value.cells.length!==value.total
    ||!object(value.byField)||!object(value.byReason))return false;
  const seen=new Set<string>();const fields=new Map<string,number>(),reasons=new Map<string,number>();
  for(const cell of value.cells){
    if(!object(cell)||typeof cell.rowId!=='string'||!cell.rowId||typeof cell.field!=='string'||!cell.field
      ||typeof cell.reasonCode!=='string'||!cell.reasonCode||cell.columnIndex!==undefined&&(!integer(cell.columnIndex)||Number(cell.columnIndex)<1)
      ||cell.notices!==undefined&&(!Array.isArray(cell.notices)||!cell.notices.every(validEmptySourceNotice)))return false;
    const key=JSON.stringify([cell.rowId,cell.field]);if(seen.has(key))return false;seen.add(key);
    fields.set(cell.field,(fields.get(cell.field)??0)+1);reasons.set(cell.reasonCode,(reasons.get(cell.reasonCode)??0)+1);
  }
  const matches=(stored:Record<string,unknown>,actual:Map<string,number>)=>Object.keys(stored).length===actual.size
    &&Object.entries(stored).every(([key,count])=>integer(count)&&count===actual.get(key));
  return matches(value.byField,fields)&&matches(value.byReason,reasons);
}
function validEmptySourceNotice(value:unknown):boolean {
  if(!object(value))return false;
  const positive=(n:unknown)=>integer(n)&&Number(n)>0;
  if(value.noticeCode==='SINGLE_DIMENSION_RETAINED_IN_SPECIFICATION')return Object.keys(value).length===1;
  if(value.noticeCode==='REJECTED_SINGLE_PRODUCT_INFERENCE')return Object.keys(value).every(k=>['noticeCode','rejectedInferenceCount'].includes(k))
    &&(value.rejectedInferenceCount===undefined||positive(value.rejectedInferenceCount));
  if(value.noticeCode==='DOCUMENT_NOT_READ_ROW_LIMIT')return Object.keys(value).every(k=>['noticeCode','unreadDocumentCount','unreadDocumentReferenceCount'].includes(k))
    &&(value.unreadDocumentCount===undefined?positive(value.unreadDocumentReferenceCount)
      :positive(value.unreadDocumentCount)&&value.unreadDocumentReferenceCount===undefined);
  return false;
}
export function validateReceipt(value:unknown):Receipt|null {
  if(!object(value)||typeof value.status!=='string'||!statuses.has(value.status)||!integer(value.written)
    ||!Array.isArray(value.conflicts)||!value.conflicts.every(validConflict)
    ||!Array.isArray(value.changedAfterWrite)||!value.changedAfterWrite.every(validConflict)
    ||(value.blocked!==null&&value.blocked!=='BLOCKED_STRUCTURE')
    ||typeof value.receiptRef!=='string'||!value.receiptRef)return null;
  if((value.status==='BLOCKED_STRUCTURE')!==(value.blocked==='BLOCKED_STRUCTURE'))return null;
  if(value.selection!==undefined&&!validSelection(value.selection))return null;
  if(value.leftEmptyRows!==undefined&&!validLeftEmptyRows(value.leftEmptyRows))return null;
  if(value.emptySourceSummary!==undefined&&!validEmptySourceSummary(value.emptySourceSummary))return null;
  if(value.notWritten!==undefined&&(!Array.isArray(value.notWritten)||!value.notWritten.every(validNotWritten)))return null;
  if(value.status==='NOT_APPLIED'&&(value.written!==0||value.changedAfterWrite.length!==0
    ||!Array.isArray(value.notWritten)||value.notWritten.length===0))return null;
  return structuredClone(value) as unknown as Receipt;
}
function validBinding(value:unknown):value is WritebackBinding {
  return object(value)&&typeof value.finalVersionRef==='string'&&value.finalVersionRef.length>0&&value.finalVersionRef.length<=240
    &&typeof value.spreadsheetId==='string'&&value.spreadsheetId.length>0&&value.spreadsheetId.length<=200&&integer(value.sheetId);
}
function sameBinding(body:WritebackBody,binding:WritebackBinding):boolean {
  return body.finalVersionRef===binding.finalVersionRef&&body.spreadsheetId===binding.spreadsheetId&&body.sheetId===binding.sheetId;
}
function parseSaved(raw:string,projectId:string):SavedCommand {
  const saved:unknown=JSON.parse(raw);
  if(!object(saved)||saved.version!==1||saved.projectId!==projectId||!validBinding(saved.body)
    ||Object.keys(saved.body).sort().join(',')!=='finalVersionRef,requestId,sheetId,spreadsheetId'
    ||typeof (saved.body as WritebackBody).requestId!=='string'||!/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test((saved.body as WritebackBody).requestId)
    ||(saved.originSelection!==undefined&&(!validSelection(saved.originSelection)||!canonicalRuntime(saved.originSelection.runtimeRunId,projectId)))
    ||(saved.receipt!==null&&!validateReceipt(saved.receipt)))throw new Error('Invalid saved writeback command');
  const parsed=saved as unknown as SavedCommand;
  // UNKNOWN is retained historical evidence, not a confirmed receipt proof. A
  // recovered origin must never make a previously readable v1 identity unreadable.
  if(parsed.originSelection&&parsed.receipt&&parsed.receipt.status!=='UNKNOWN'&&(parsed.receipt.selection!==undefined?!sameSelection(parsed.receipt.selection,parsed.originSelection):parsed.originSelection.count>1))throw new Error('Invalid saved receipt origin');
  return parsed;
}
export function displayCell(value:CellValue):string {
  if(value===null)return '—';
  if(typeof value!=='object')return String(value);
  const entered=value.stringValue??value.numberValue??value.boolValue??value.formulaValue;
  return entered===undefined?'—':String(entered);
}

// A saved body is reconciliation identity, never approval. Every send still needs matching explicit binding and gate.
export class WritebackCommand {
  private saved:SavedCommand|null=null;
  private corrupt=false;
  private persistenceFailed=false;
  private legacyPending=false;
  private flight:Promise<Receipt|null>|null=null;
  private reconciliationFlight:Promise<Receipt|null>|null=null;
  readonly key:string;
  busy=false;
  reconciling=false;
  error='';
  constructor(readonly projectId:string,private storage:StoragePort,
    private send:(url:string,body:WritebackBody)=>Promise<unknown>,private makeId= newIdempotencyKey){
    this.key=`cabinet.writeback.${projectId}`;
    try {
      const raw=storage.getItem(this.key);
      const old=storage.getItem(`cabinet.command.${projectId}:writeback`);
      if(raw!==null)this.saved=parseSaved(raw,projectId);
      if(old!==null){
        const legacy:unknown=JSON.parse(old);
        if(!object(legacy)||Object.keys(legacy).sort().join(',')!=='body,url'
          ||legacy.url!==`/v1/operator/projects/${encodeURIComponent(projectId)}/writeback`)throw new Error('Invalid legacy command');
        const migrated=parseSaved(JSON.stringify({version:1,projectId,body:legacy.body,receipt:null}),projectId);
        if(this.saved&&(!sameBinding(this.saved.body,migrated.body)||this.saved.body.requestId!==migrated.body.requestId))throw new Error('Conflicting commands');
        this.saved??=migrated;this.legacyPending=true;
      }
    }
    catch {this.corrupt=true;this.error='Не вдалося прочитати збережений запит. Не починайте новий запис; потрібна перевірка попередньої дії.';}
  }
  get originSelection():PartSelection|undefined{return this.saved?.originSelection?structuredClone(this.saved.originSelection):undefined;}
  get body():WritebackBody|null{return this.saved?structuredClone(this.saved.body):null;}
  get hasCommand():boolean{return this.saved!==null;}
  restoreSaved():void {
    if(this.saved||this.corrupt||this.persistenceFailed)return;
    try{const raw=this.storage.getItem(this.key);if(raw!==null)this.saved=parseSaved(raw,this.projectId);}
    catch{this.corrupt=true;this.error='Не вдалося прочитати збережений запит. Не починайте новий запис.';}
  }
  /** The server returned the exact identity of an attempt this browser no longer has. It approves nothing. */
  adopt(value:unknown):boolean {
    if(this.busy||this.reconciling||this.pending)return false;
    try {
      if(!object(value)||!object(value.request)||value.status!=='UNKNOWN')throw new Error('Invalid unresolved request');
      const saved=parseSaved(JSON.stringify({version:1,projectId:this.projectId,body:value.request,receipt:null,
        ...(value.selection!==undefined?{originSelection:value.selection}:{})}),this.projectId);
      this.saved=saved;this.corrupt=false;this.persistenceFailed=false;this.error='';
      return this.persist();
    } catch {this.error='Сервер не підтвердив попередній запис. Оновіть стан.';return false;}
  }
  /** Ends an unknown attempt after a person looked at the sheet. The server re-reads it and sends nothing. */
  closeUnresolved():Promise<Receipt|null> {
    if(this.flight)return this.flight;
    if(!this.pending||this.reconciling)return Promise.resolve(null);
    return this.request('/writeback-unresolved/close','Не вдалося завершити попередній запис. Стан не змінено.');
  }
  get receipt():Receipt|null{return this.saved?.receipt??null;}
  get pending():boolean{return this.saved!==null&&!terminal.has(this.saved.receipt?.status??'');}
  blockedReason(binding:WritebackBinding|null,gate:boolean):string|null {
    if(this.corrupt||this.persistenceFailed)return this.error||'Збережений запис потребує перевірки. Новий запис недоступний.';
    if(!gate)return this.pending?'Повтор попереднього запису недоступний. Оновіть стан і завершіть перевірку товарів.':'Спочатку завершіть перевірку товарів.';
    if(!validBinding(binding))return 'Запис ще не підключено до погодженої таблиці.';
    if(this.pending&&!sameBinding(this.saved!.body,binding))return 'Є незавершений запис для інших даних. Відновіть його початкову прив’язку перед повтором.';
    if(this.saved&&!this.pending&&this.saved.receipt?.status!=='NOT_APPLIED'&&sameBinding(this.saved.body,binding))return 'Запис уже завершено.';
    return null;
  }
  private persist():boolean {
    try {
      this.storage.setItem(this.key,JSON.stringify(this.saved));
      if(this.legacyPending){
        // Both keys carry exactly the same body. Failed old-key cleanup never sends a second command.
        try {this.storage.removeItem?.(`cabinet.command.${this.projectId}:writeback`);this.legacyPending=false;}catch{}
      }
      return true;
    }
    catch {this.persistenceFailed=terminal.has(this.saved?.receipt?.status??'');this.error='Не вдалося зберегти запит у браузері. Дозвольте сховище перед повтором; новий запис не відправлено.';return false;}
  }
  reconcile(authorize:(body:WritebackBody,origin?:PartSelection)=>Promise<{binding:WritebackBinding;gate:boolean;originSelection?:PartSelection}>):Promise<Receipt|null> {
    if(this.reconciliationFlight)return this.reconciliationFlight;
    const body=this.body,origin=this.originSelection;
    if(!body||!this.pending)return Promise.resolve(null);
    this.reconciling=true;
    this.reconciliationFlight=Promise.resolve().then(()=>authorize(structuredClone(body),origin))
      .then(authority=>this.retryPending(body,authority.binding,authority.gate,authority.originSelection))
      .catch(()=>{this.error='Початкову прив’язку запису не підтверджено. Збережений запит не змінено.';return null;})
      .finally(()=>{this.reconciling=false;this.reconciliationFlight=null;});
    return this.reconciliationFlight;
  }
  retryPending(body:WritebackBody,binding:WritebackBinding|null,gate:boolean,originSelection?:PartSelection):Promise<Receipt|null> {
    return this.dispatch(binding,gate,originSelection,body);
  }
  execute(binding:WritebackBinding|null,gate:boolean,originSelection?:PartSelection):Promise<Receipt|null> {
    return this.dispatch(binding,gate,originSelection);
  }
  private dispatch(binding:WritebackBinding|null,gate:boolean,originSelection?:PartSelection,pendingBody?:WritebackBody):Promise<Receipt|null> {
    // The retry path cannot enter command creation, even if a concurrent caller
    // completed the captured request as NOT_APPLIED during its awaited preflight.
    if(pendingBody&&(!this.pending||!this.saved||JSON.stringify(this.saved.body)!==JSON.stringify(pendingBody)))return Promise.resolve(null);
    if(this.flight)return this.flight;
    if(originSelection&&(!validSelection(originSelection)||!canonicalRuntime(originSelection.runtimeRunId,this.projectId))){this.error='Початкову частину запису не підтверджено.';return Promise.resolve(null);}
    const reason=this.blockedReason(binding,gate);
    if(reason){this.error=reason;return Promise.resolve(null);}
    if(this.pending&&this.saved?.originSelection&&!sameSelection(this.saved.originSelection,originSelection)){this.error='Початкову частину запису не підтверджено.';return Promise.resolve(null);}
    if(!this.pending){
      this.saved={...(originSelection?{originSelection:structuredClone(originSelection)}:{}),version:1,projectId:this.projectId,body:{requestId:this.makeId(),finalVersionRef:binding!.finalVersionRef,spreadsheetId:binding!.spreadsheetId,sheetId:binding!.sheetId},receipt:null};
    }
    if(this.pending&&!this.saved!.originSelection&&originSelection)this.saved!.originSelection=structuredClone(originSelection);
    this.error='';
    if(!this.persist())return Promise.resolve(null);
    return this.request('/writeback','Не вдалося підтвердити запис. Повторіть перевірку попереднього запиту.');
  }
  private request(path:string,failure:string):Promise<Receipt|null> {
    this.busy=true;this.error='';
    this.flight=Promise.resolve().then(()=>this.send(`/v1/operator/projects/${encodeURIComponent(this.projectId)}${path}`,structuredClone(this.saved!.body)))
      .then(value=>{
        const receipt=validateReceipt(value);
        const origin=this.saved!.originSelection;
        if(!receipt||(origin&&(receipt.selection!==undefined?!sameSelection(receipt.selection,origin):origin.count>1))||(this.saved!.receipt!==null&&receipt.receiptRef!==this.saved!.receipt.receiptRef)){this.error='Відповідь про запис не підтверджена. Перевірте попередній запит ще раз.';return null;}
        this.saved!.receipt=receipt;
        if(!this.persist())this.error='Відповідь отримано, але браузер не зміг її зберегти. Не починайте інший запис.';
        return receipt;
      }).catch(error=>{this.error=object(error)&&error.code==='WRITEBACK_CLOSE_TOO_EARLY'?'Після останньої перевірки має минути п’ять хвилин. Зачекайте й завершіть ще раз.':failure;return null;})
      .finally(()=>{this.busy=false;this.flight=null;});
    return this.flight;
  }
}
