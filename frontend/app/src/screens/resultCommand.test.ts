import { expect, test, vi } from 'vitest';
import { WritebackCommand, validateReceipt, type Receipt } from './resultCommand';
import { renderToStaticMarkup } from 'react-dom/server';
import { ResultSummary } from './Result';
import { EmptySourceSummaryView } from './FinalPreparation';
const binding={finalVersionRef:'final-1',spreadsheetId:'test-copy',sheetId:0};
const receipt=(status='VERIFIED')=>({status,written:1,conflicts:[],blocked:null,changedAfterWrite:[],receiptRef:'receipt'});
test('empty-source receipt preserves the validated count/reasons and existing summary UI without approval controls',()=>{
 const summary={total:1,byField:{'Unit of Measure':1},byReason:{SOLD_UNIT_SOURCE_REQUIRED:1},
   cells:[{rowId:'r',field:'Unit of Measure',reasonCode:'SOLD_UNIT_SOURCE_REQUIRED',columnIndex:22}]};
 const value={...receipt(),emptySourceSummary:summary};expect(validateReceipt(value)?.emptySourceSummary).toEqual(summary);
 for(const invalid of [{...summary,total:2},{...summary,byField:{Weight:1}},
   {...summary,cells:[...summary.cells,...summary.cells],total:2}])expect(validateReceipt({...value,emptySourceSummary:invalid})).toBeNull();
 for(const html of [renderToStaticMarkup(EmptySourceSummaryView({summary})),renderToStaticMarkup(ResultSummary({receipt:value}))]){
   expect(html).toContain('Не підтверджено джерелом');expect(html).toContain('Unit of Measure');
   expect(html).toContain('Одиницю продажу не підтверджено');expect(html).not.toContain('SOLD_UNIT_SOURCE_REQUIRED');expect(html).not.toContain('<button');
 }
});
test('validated inference and unread-document notices survive receipt and render without private references or actions',()=>{
 const notices=[{noticeCode:'REJECTED_SINGLE_PRODUCT_INFERENCE',rejectedInferenceCount:1},
   {noticeCode:'DOCUMENT_NOT_READ_ROW_LIMIT',unreadDocumentCount:1}];
 const summary={total:1,byField:{'Unit of Measure':1},byReason:{SOLD_UNIT_SOURCE_REQUIRED:1},
   cells:[{rowId:'r',field:'Unit of Measure',reasonCode:'SOLD_UNIT_SOURCE_REQUIRED',notices}]};
 const value={...receipt(),emptySourceSummary:summary};expect(validateReceipt(value)?.emptySourceSummary).toEqual(summary);
 for(const html of [renderToStaticMarkup(EmptySourceSummaryView({summary})),renderToStaticMarkup(ResultSummary({receipt:value}))]){
   expect(html).toContain('Було лише припущення');expect(html).toContain('1 документ не прочитано через ліміт документів.');
   expect(html).not.toContain('DOCUMENT_NOT_READ_ROW_LIMIT');expect(html).not.toContain('<button');
 }
 for(const malformed of [null,'bad',[null],[{noticeCode:'UNKNOWN'}],
   [{noticeCode:'DOCUMENT_NOT_READ_ROW_LIMIT',unreadDocumentCount:-1}],
   [{noticeCode:'DOCUMENT_NOT_READ_ROW_LIMIT',unreadDocumentCount:1,evidenceRefs:['private']}]] ){
   const changed={...summary,cells:[{...summary.cells[0]!,notices:malformed}]};
   expect(validateReceipt({...value,emptySourceSummary:changed})).toBeNull();
 }
 const partial={...summary,cells:[{...summary.cells[0]!,notices:[{noticeCode:'DOCUMENT_NOT_READ_ROW_LIMIT',unreadDocumentReferenceCount:3}]}]};
 expect(validateReceipt({...value,emptySourceSummary:partial})).not.toBeNull();
 expect(renderToStaticMarkup(EmptySourceSummaryView({summary:partial}))).toContain('Частину посилань на документи');
});
function memory(){const data=new Map<string,string>();return {getItem:(key:string)=>data.get(key)??null,setItem:(key:string,value:string)=>{data.set(key,value);},data};}
test('UNKNOWN survives reload and retry uses the exact persisted command',async()=>{
 const storage=memory();const bodies:unknown[]=[];
 const send=vi.fn(async(_url:string,body:unknown)=>{bodies.push(body);return receipt(bodies.length===1?'UNKNOWN':'APPLIED');});
 await new WritebackCommand('p',storage,send,()=> '11111111-1111-4111-8111-111111111111').execute(binding,true);
 const restored=new WritebackCommand('p',storage,send,()=> '22222222-2222-4222-8222-222222222222');
 expect(restored.pending).toBe(true);await restored.execute(binding,true);expect(bodies[1]).toEqual(bodies[0]);expect(restored.pending).toBe(false);
});
test('gate or changed binding blocks unresolved writes without replacing identity',async()=>{
 const send=vi.fn(async()=>receipt('UNKNOWN'));const command=new WritebackCommand('p',memory(),send,()=> '11111111-1111-4111-8111-111111111111');
 await command.execute(binding,true);await command.execute(binding,false);await command.execute({...binding,finalVersionRef:'other'},true);await command.execute(null,true);
 expect(send).toHaveBeenCalledTimes(1);await command.execute(binding,true);expect(send).toHaveBeenCalledTimes(2);expect(send.mock.calls[1]).toEqual(send.mock.calls[0]);
});
test('malformed saved state and failed persistence cannot authorize a fresh POST',async()=>{
 const storage=memory();storage.data.set('cabinet.writeback.p','broken');const send=vi.fn();
 await new WritebackCommand('p',storage,send).execute(binding,true);expect(send).not.toHaveBeenCalled();
 const broken={getItem:()=>null,setItem:()=>{throw new Error('blocked');}};
 await new WritebackCommand('p',broken,send).execute(binding,true);expect(send).not.toHaveBeenCalled();
});
test('unknown, malformed responses and later HTTP errors keep the old identity',async()=>{
 const storage=memory();const send=vi.fn().mockResolvedValueOnce(receipt('UNKNOWN')).mockRejectedValueOnce(new Error('HTTP409')).mockResolvedValueOnce({status:'VERIFIED'}).mockResolvedValueOnce(receipt());
 const command=new WritebackCommand('p',storage,send,()=> '11111111-1111-4111-8111-111111111111');
 for(let i=0;i<4;i++)await command.execute(binding,true);
 expect(send.mock.calls.every(call=>JSON.stringify(call)===JSON.stringify(send.mock.calls[0]))).toBe(true);expect(command.pending).toBe(false);
});
test('terminal receipts require validated shape including typed B cell values',()=>{
 for(const status of ['VERIFIED','APPLIED','PARTIAL_CONFLICTS','BLOCKED_STRUCTURE'])expect(validateReceipt({...receipt(status),blocked:status==='BLOCKED_STRUCTURE'?'BLOCKED_STRUCTURE':null})).not.toBeNull();
 expect(validateReceipt({...receipt(),conflicts:[{row:7,column:'Weight',current:{numberValue:2.1},planned:{stringValue:'2.10'}}]})).not.toBeNull();
 for(const value of [{status:'VERIFIED'},{...receipt(),status:'UNEXPECTED'},{...receipt(),written:-1},{...receipt(),conflicts:[{}]}])expect(validateReceipt(value)).toBeNull();
});

test('legacy migration persists new ledger before cleanup and cannot select conflicting bodies',async()=>{
 const storage=memory();const body={...binding,requestId:'11111111-1111-4111-8111-111111111111'};
 storage.data.set('cabinet.command.p:writeback',JSON.stringify({url:'/v1/operator/projects/p/writeback',body}));
 const calls:string[]=[];const migrated={...storage,setItem:(key:string,value:string)=>{calls.push('save');storage.setItem(key,value);},removeItem:(key:string)=>{calls.push('remove');storage.data.delete(key);}};
 const send=vi.fn(async()=>receipt());await new WritebackCommand('p',migrated,send).execute(binding,true);
 expect(calls.slice(0,2)).toEqual(['save','remove']);expect(send).toHaveBeenCalledTimes(1);
 const saved=JSON.parse(storage.data.get('cabinet.writeback.p')!);saved.body.requestId='22222222-2222-4222-8222-222222222222';
 storage.data.set('cabinet.writeback.p',JSON.stringify(saved));storage.data.set('cabinet.command.p:writeback',JSON.stringify({url:'/v1/operator/projects/p/writeback',body}));
 const blocked=vi.fn();await new WritebackCommand('p',storage,blocked).execute(binding,true);expect(blocked).not.toHaveBeenCalled();
});
test('same old/new command with failed cleanup has only one in-flight send',async()=>{
 const storage=memory();const body={...binding,requestId:'11111111-1111-4111-8111-111111111111'};
 storage.data.set('cabinet.command.p:writeback',JSON.stringify({url:'/v1/operator/projects/p/writeback',body}));
 storage.data.set('cabinet.writeback.p',JSON.stringify({version:1,projectId:'p',body,receipt:receipt('UNKNOWN')}));
 let finish!:(value:unknown)=>void;const send=vi.fn(()=>new Promise(resolve=>{finish=resolve;}));
 const command=new WritebackCommand('p',{...storage,removeItem:()=>{throw new Error('blocked cleanup');}},send);
 const a=command.execute(binding,true),b=command.execute(binding,true);expect(a).toBe(b);
 await Promise.resolve();expect(send).toHaveBeenCalledTimes(1);finish(receipt('APPLIED'));await a;
});

test('contradictory blocked status pairs never settle an UNKNOWN command',async()=>{
 for(const status of ['VERIFIED','APPLIED','PARTIAL_CONFLICTS','UNKNOWN']){
  const contradictory={...receipt(status),blocked:'BLOCKED_STRUCTURE'};
  expect(validateReceipt(contradictory)).toBeNull();
  const storage=memory();const send=vi.fn().mockResolvedValueOnce(receipt('UNKNOWN')).mockResolvedValueOnce(contradictory);
  const command=new WritebackCommand('p',storage,send);
  await command.execute(binding,true);const saved=storage.data.get(command.key);
  await command.execute(binding,true);expect(command.pending).toBe(true);expect(command.receipt).toEqual(receipt('UNKNOWN'));
  expect(storage.data.get(command.key)).toBe(saved);expect(send.mock.calls[1]).toEqual(send.mock.calls[0]);
 }
});

test('observed receipt identity is immutable across reload and terminal retries',async()=>{
 const storage=memory();const send=vi.fn().mockResolvedValueOnce(receipt('UNKNOWN'));
 await new WritebackCommand('p',storage,send).execute(binding,true);const saved=storage.data.get('cabinet.writeback.p');
 for(const status of ['APPLIED','VERIFIED']){
  send.mockResolvedValueOnce({...receipt(status),receiptRef:'different-receipt'});
  const restored=new WritebackCommand('p',storage,send);await restored.execute(binding,true);
  expect(restored.pending).toBe(true);expect(restored.receipt).toEqual(receipt('UNKNOWN'));expect(storage.data.get(restored.key)).toBe(saved);
 }
 send.mockResolvedValueOnce(receipt('APPLIED'));const restored=new WritebackCommand('p',storage,send);await restored.execute(binding,true);
 expect(restored.pending).toBe(false);expect(send.mock.calls.every(call=>JSON.stringify(call)===JSON.stringify(send.mock.calls[0]))).toBe(true);
});

test('NOT_APPLIED is terminal and a deliberate new attempt has a new requestId',async()=>{
 const storage=memory();const ids=['11111111-1111-4111-8111-111111111111','22222222-2222-4222-8222-222222222222'];
 const failed={...receipt('NOT_APPLIED'),written:0,notWritten:[{row:2,column:'Name',planned:{stringValue:'name'}}]};
 const send=vi.fn().mockResolvedValueOnce(failed).mockResolvedValueOnce({...receipt(),receiptRef:'new-receipt'});
 const command=new WritebackCommand('p',storage,send,()=>ids.shift()!);
 expect(await command.execute(binding,true)).toEqual(failed);expect(command.pending).toBe(false);
 const restored=new WritebackCommand('p',storage,send,()=>ids.shift()!);
 expect(restored.pending).toBe(false);expect(restored.blockedReason(binding,true)).toBeNull();
 expect(await restored.execute(binding,true)).toEqual({...receipt(),receiptRef:'new-receipt'});
 expect(send.mock.calls[0]![1].requestId).not.toBe(send.mock.calls[1]![1].requestId);
});

test('NOT_APPLIED cannot mislabel unwritten cells as changed after write',()=>{
 const failed={...receipt('NOT_APPLIED'),written:0,notWritten:[{row:2,column:'Name',planned:{stringValue:'name'}}]};
 expect(validateReceipt(failed)).not.toBeNull();
 for(const malformed of [{...failed,written:1},{...failed,notWritten:[]},{...failed,notWritten:[{}]},
   {...failed,notWritten:undefined},{...failed,changedAfterWrite:[{row:2,column:'Name',current:{},planned:{stringValue:'name'}}]}]){
   expect(validateReceipt(malformed)).toBeNull();
 }
});


const emptyReport=(i=0)=>({rowId:`empty-${i}`,partNumber:`PART-${i}`,sourceRow:i+2,
 reasonCode:'DISCOVERY_INCOMPLETE',reason:'Пошук завершився не повністю.',
 rowResolutionProof:{action:'ROW_LEAVE_EMPTY',decisionId:'00000000-0000-4000-8000-000000000001'}});
test('saved receipt preserves every left-empty report row beyond the table page and reload',async()=>{
 const response={...receipt(),leftEmptyRows:Array.from({length:61},(_,i)=>emptyReport(i))};
 const storage=memory();const send=vi.fn(async()=>response);
 await new WritebackCommand('p',storage,send).execute(binding,true);
 const restored=new WritebackCommand('p',storage,send);
 expect(restored.receipt?.leftEmptyRows).toEqual(response.leftEmptyRows);
 expect(restored.receipt?.leftEmptyRows?.at(-1)?.partNumber).toBe('PART-60');
 expect(restored.pending).toBe(false);
});
test('optional left-empty receipt records fail closed when malformed or duplicated',()=>{
 expect(validateReceipt(receipt())).not.toBeNull();
 expect(validateReceipt({...receipt(),leftEmptyRows:[emptyReport()]})).not.toBeNull();
 for(const leftEmptyRows of [null,{},[{}],[{...emptyReport(),sourceRow:0}],
  [{...emptyReport(),reason:''}],[{...emptyReport(),rowResolutionProof:null}],
  [{...emptyReport(),rowResolutionProof:{action:'ROW_NOT_FOUND'}}],[emptyReport(),emptyReport()],
  [emptyReport(),{...emptyReport(1),sourceRow:2}]]){
  expect(validateReceipt({...receipt(),leftEmptyRows})).toBeNull();
 }
});


test('single-dimension terminal reason and finite notice render without private fields',()=>{
 const notices=[{noticeCode:'SINGLE_DIMENSION_RETAINED_IN_SPECIFICATION'}];
 const summary={total:3,byField:{Length:1,Width:1,Height:1},byReason:{SINGLE_DIMENSION_INSUFFICIENT:3},
   cells:['Length','Width','Height'].map(field=>({rowId:'r',field,reasonCode:'SINGLE_DIMENSION_INSUFFICIENT',notices}))};
 const value={...receipt(),emptySourceSummary:summary};expect(validateReceipt(value)?.emptySourceSummary).toEqual(summary);
 for(const html of [renderToStaticMarkup(EmptySourceSummaryView({summary})),renderToStaticMarkup(ResultSummary({receipt:value}))]){
   expect(html).toContain('Недостатньо габаритів виробу');
   expect(html).toContain('Знайдено лише один габарит виробу; він лишається у Specification.');
   expect(html).not.toContain('SINGLE_DIMENSION_');expect(html).not.toContain('<button');
 }
 const invalid={...summary,cells:summary.cells.map(cell=>({...cell,notices:[{...notices[0],value:'70.5',evidenceRefs:['private']}]}))};
 expect(validateReceipt({...value,emptySourceSummary:invalid})).toBeNull();
});

const origin={groupRef:'g',scopeHash:'s',partRef:'a',runtimeRunId:'p-runtime-2',number:2,count:2,rowCount:1};
test('multipart missing/foreign receipt stays pending; origin lives outside unchanged body',async()=>{
 const storage=memory();const send=vi.fn().mockResolvedValueOnce(receipt()).mockResolvedValueOnce({...receipt(),selection:{...origin,partRef:'foreign'}}).mockResolvedValueOnce({...receipt(),selection:origin});
 const cmd=new WritebackCommand('p',storage,send);
 await cmd.execute(binding,true,origin);expect(cmd.pending).toBe(true);
 await cmd.execute(binding,true,origin);expect(cmd.pending).toBe(true);
 await cmd.execute(binding,true,origin);expect(cmd.pending).toBe(false);
 const saved=JSON.parse(storage.data.get(cmd.key)!);expect(saved.originSelection).toEqual(origin);expect(Object.keys(saved.body).sort()).toEqual(['finalVersionRef','requestId','sheetId','spreadsheetId']);expect(send.mock.calls[1]).toEqual(send.mock.calls[0]);
});
test('singleton old receipt bytes accepted and terminal persistence failure latches new writes',async()=>{
 const storage=memory();let count=0;const port={...storage,setItem:(k:string,v:string)=>{if(++count===2)throw Error('storage');storage.setItem(k,v);}};
 const send=vi.fn(async()=>receipt());const cmd=new WritebackCommand('p',port,send);
 await cmd.execute(binding,true,{...origin,count:1,number:1});expect(cmd.blockedReason({...binding,finalVersionRef:'other'},true)).not.toBeNull();expect(send).toHaveBeenCalledTimes(1);
});

test('a project owner can discover an old v1 envelope but never replaces an existing identity',async()=>{
 const storage=memory();const send=vi.fn(async(_url:string,_body:unknown)=>receipt('UNKNOWN'));
 const cmd=new WritebackCommand('p',storage,send,()=> '11111111-1111-4111-8111-111111111111');
 const body={...binding,requestId:'22222222-2222-4222-8222-222222222222'};
 storage.setItem(cmd.key,JSON.stringify({version:1,projectId:'p',body,receipt:null}));cmd.restoreSaved();
 expect(cmd.body).toEqual(body);expect(cmd.originSelection).toBeUndefined();
 await cmd.execute(binding,true,origin);
 expect(cmd.originSelection).toEqual(origin);
 storage.setItem(cmd.key,JSON.stringify({version:1,projectId:'p',body:{...body,requestId:'33333333-3333-4333-8333-333333333333'},receipt:null}));
 cmd.restoreSaved();expect(cmd.body).toEqual(body);
 expect(send.mock.calls[0]![1]).toEqual(body);
});

test('storage recovery before first send retries the same retained body; multipart saved receipt proof fails closed',async()=>{
 const storage=memory();let blocked=true;const ids=vi.fn(()=> '11111111-1111-4111-8111-111111111111');
 const port={...storage,setItem:(key:string,value:string)=>{if(blocked)throw Error('blocked');storage.setItem(key,value);}};
 const send=vi.fn(async(_url:string,_body:unknown)=>({...receipt(),selection:origin}));
 const command=new WritebackCommand('p',port,send,ids);
 await command.execute(binding,true,origin);const retained=command.body;expect(send).not.toHaveBeenCalled();
 blocked=false;await command.execute(binding,true,origin);expect(send.mock.calls[0]![1]).toEqual(retained);expect(ids).toHaveBeenCalledTimes(1);
 const corrupted=JSON.parse(storage.data.get(command.key)!);delete corrupted.receipt.selection;storage.setItem(command.key,JSON.stringify(corrupted));
 const restored=new WritebackCommand('p',storage,send);expect(restored.blockedReason({...binding,finalVersionRef:'other'},true)).not.toBeNull();
});

test('whole reconciliation preflight is single flight and late retry cannot turn NOT_APPLIED into a new command',async()=>{
 const storage=memory();let release!:()=>void;const wait=new Promise<void>(resolve=>{release=resolve;});
 const notApplied={...receipt('NOT_APPLIED'),written:0,notWritten:[{row:2,column:'Name',planned:'value'}],selection:origin};
 const send=vi.fn().mockRejectedValueOnce(Error('lost')).mockResolvedValueOnce(notApplied);
 const ids=vi.fn(()=> '11111111-1111-4111-8111-111111111111');const cmd=new WritebackCommand('p',storage,send,ids);
 await cmd.execute(binding,true,origin);const captured=cmd.body!;
 const preflight=vi.fn(async()=>{await wait;return {binding,gate:true,originSelection:origin};});
 const a=cmd.reconcile(preflight),b=cmd.reconcile(preflight);expect(a).toBe(b);await Promise.resolve();expect(preflight).toHaveBeenCalledTimes(1);
 release();await a;expect(cmd.receipt?.status).toBe('NOT_APPLIED');
 await cmd.retryPending(captured,binding,true,origin);expect(send).toHaveBeenCalledTimes(2);expect(ids).toHaveBeenCalledTimes(1);
});

test('old v1 UNKNOWN receipt survives origin adoption, lost reply and reload with unchanged known receipt identity',async()=>{
 const storage=memory();const body={...binding,requestId:'11111111-1111-4111-8111-111111111111'};
 storage.setItem('cabinet.writeback.p',JSON.stringify({version:1,projectId:'p',body,receipt:receipt('UNKNOWN')}));
 const send=vi.fn().mockRejectedValueOnce(Error('lost')).mockResolvedValueOnce({...receipt(),selection:origin});
 const adopted=new WritebackCommand('p',storage,send);await adopted.execute(binding,true,origin);
 const envelope=JSON.parse(storage.data.get(adopted.key)!);expect(envelope.originSelection).toEqual(origin);expect(envelope.receipt).not.toHaveProperty('selection');
 const restored=new WritebackCommand('p',storage,send);expect(restored.body).toEqual(body);expect(restored.pending).toBe(true);expect(restored.receipt?.receiptRef).toBe('receipt');
 await restored.execute(binding,true,origin);expect(send.mock.calls[1]).toEqual(send.mock.calls[0]);expect(restored.pending).toBe(false);
});

test('a lost request is adopted from the server, closed once and never resent as a new command',async()=>{
 const id='11111111-1111-4111-8111-111111111111';const body={...binding,requestId:id};
 const values=new Map<string,string>();const storage={getItem:(k:string)=>values.get(k)??null,setItem:(k:string,v:string)=>{values.set(k,v);}};
 const calls:[string,unknown][]=[];
 const closed={...receipt('PARTIAL_CONFLICTS'),resolution:{action:'CLOSED_AFTER_REVIEW',actorKind:'HUMAN',structureChanged:false}};
 const answers:unknown[]=[{code:'WRITEBACK_CLOSE_TOO_EARLY'},closed];
 const command=new WritebackCommand('p',storage,async(url,sent)=>{calls.push([url,sent]);const next=answers.shift();if(next!==closed)throw next;return next;});
 for(const bad of [null,{},{status:'UNKNOWN',request:{...body,extra:1}},{status:'VERIFIED',request:body},{status:'UNKNOWN',request:{...body,requestId:'x'}}])expect(command.adopt(bad)).toBe(false);
 expect(command.hasCommand).toBe(false);
 expect(command.adopt({status:'UNKNOWN',request:body,cells:2})).toBe(true);
 expect(command.pending).toBe(true);expect(new WritebackCommand('p',storage,async()=>null).body).toEqual(body);
 expect(command.adopt({status:'UNKNOWN',request:{...body,requestId:'22222222-2222-4222-8222-222222222222'}})).toBe(false);
 expect(await command.closeUnresolved()).toBeNull();expect(command.error).toContain('хвилин');expect(command.pending).toBe(true);
 expect((await command.closeUnresolved())?.status).toBe('PARTIAL_CONFLICTS');
 expect(command.pending).toBe(false);expect(await command.closeUnresolved()).toBeNull();
 expect(calls).toEqual([['/v1/operator/projects/p/writeback-unresolved/close',body],['/v1/operator/projects/p/writeback-unresolved/close',body]]);
});
test('a value removed from the final is shown as work for a person',()=>{
 const value={...receipt('PARTIAL_CONFLICTS'),conflicts:[{row:2,column:'Name',current:{stringValue:'old'},planned:{},code:'OWN_VALUE_REMOVED_FROM_FINAL'}]};
 const parsed=validateReceipt(value);expect(parsed).not.toBeNull();
 const html=renderToStaticMarkup(ResultSummary({receipt:parsed!}));
 expect(html).toContain('Приберіть його в таблиці вручну');expect(html).not.toContain('OWN_VALUE_REMOVED_FROM_FINAL');
});
test('a closed attempt lists every cell that nobody confirmed',()=>{
 const value={...receipt('PARTIAL_CONFLICTS'),written:0,notWritten:[{row:5,column:'Weight',planned:{numberValue:2.1}}],
  resolution:{action:'CLOSED_AFTER_REVIEW',actorKind:'HUMAN',structureChanged:true}};
 const html=renderToStaticMarkup(ResultSummary({receipt:validateReceipt(value)!}));
 expect(html).toContain('Не підтверджено, перевірте в таблиці');expect(html).toContain('<td>5</td><td>Weight</td><td>2.1</td>');expect(html).toContain('Перечитайте вхідні дані');
});
