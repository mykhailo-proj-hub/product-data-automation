export interface CapturedIntake {projectId:string;snapshot:{snapshotId:string};}
export interface IntakeSummaryView {manufacturer:string|null;sites:string[];fullCopies:number|null;unresolvedGroups:number|null;context:'draft'|'applied'|'unavailable';needsSettings:boolean;structuralReady:boolean;}
const object=(value:unknown):value is Record<string,unknown>=>typeof value==='object'&&value!==null&&!Array.isArray(value);
const text=(value:unknown):value is string=>typeof value==='string'&&value.trim().length>0;
const strings=(value:unknown):value is string[]=>Array.isArray(value)&&value.every(text);
const unavailable=():IntakeSummaryView=>({manufacturer:null,sites:[],fullCopies:null,unresolvedGroups:null,context:'unavailable',needsSettings:true,structuralReady:false});
function field(fields:unknown,key:string):unknown{return object(fields)&&object(fields[key])?fields[key].value:undefined;}
// Display and input formatting only. The server still selects the official domains and checks access.
function manufacturerHost(host:string):boolean {
 return host.length<=253 && /^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$/i.test(host)
  && !/\.(?:localhost|local|internal|lan)$/i.test(host);
}
export function domainHome(values:unknown):string|null {
 if(!strings(values)||values.length!==1)return null;
 const host=values[0]!.replace(/\/$/,'');
 return manufacturerHost(host)?'https://'+host.toLowerCase()+'/':null;
}
export function safeSite(value:string):boolean {
 const authority=/^https:\/\/([^/?#]+)/i.exec(value)?.[1];
 if(!authority||!/^[^:@%]+(?::443)?$/.test(authority)||/[\s\\\x00-\x1f\x7f]/.test(value))return false;
 if(/%(?![\da-f]{2})/i.test(value.split('#',1)[0]!))return false;
 try {const url=new URL(value);return !url.port&&manufacturerHost(url.hostname);}catch{return false;}
}
// This is a display projection of M01 authority, never a context approval or duplicate decision.
export function intakeSummary(capture:CapturedIntake,value:unknown):IntakeSummaryView {
 if(!object(value)||value.projectId!==capture.projectId||!object(value.expected)||value.expected.snapshotId!==capture.snapshot.snapshotId
  ||!object(value.contextDraft)||value.contextDraft.projectId!==capture.projectId||!text(value.expected.draftVersion)
  ||value.contextDraft.draftVersion!==value.expected.draftVersion||!object(value.selection)||value.selection.snapshotId!==capture.snapshot.snapshotId)return unavailable();
 const draft=value.contextDraft;
 const applied=object(value.appliedContext)&&value.appliedContext.state==='APPLIED_INPUT_CONTEXT'
  &&text(value.expected.appliedContextVersion)&&value.appliedContext.appliedVersion===value.expected.appliedContextVersion
  &&object(value.appliedContext.draft)&&value.appliedContext.draft.projectId===capture.projectId
  &&value.appliedContext.draft.draftVersion===value.expected.draftVersion?value.appliedContext:null;
 const selected=applied&&object(applied.draft)?applied.draft:draft;
 if(!strings(selected.questions))return unavailable();
 const questions=selected.questions;
 const complete=object(selected.inputSummary)&&selected.inputSummary.analysisComplete===true;
 const resolution=field(selected.fields,'manufacturerResolution');
 const observed=object(selected.inputSummary)&&object(selected.inputSummary.manufacturers)?Object.keys(selected.inputSummary.manufacturers):[];
 const fieldManufacturer=field(selected.fields,'manufacturer');
 const expectedObserved=[...new Set([...observed,...(text(fieldManufacturer)?[fieldManufacturer]:[])])].sort();
 const resolved=object(resolution)&&text(resolution.manufacturer)&&strings(resolution.observedManufacturers)
  &&JSON.stringify([...new Set(resolution.observedManufacturers)].sort())===JSON.stringify(expectedObserved)?resolution.manufacturer:null;
 const ambiguous=questions.some(question=>question.startsWith('MANUFACTURER_'))||(observed.length>1&&!resolved);
 const rawManufacturer=applied?applied.manufacturer:resolved??fieldManufacturer;
 const manufacturer=complete&&!ambiguous&&text(rawManufacturer)?rawManufacturer.trim():null;
 const rawSites=field(selected.fields,'sourceUrls');
 const verifiedFormat=strings(rawSites)?rawSites.filter(safeSite):[];
 const sites=[...new Set(verifiedFormat)];
 const selection=value.selection;
 const excluded=strings(selection.excludedRowIds)&&new Set(selection.excludedRowIds).size===selection.excludedRowIds.length?selection.excludedRowIds:null;
 const reasons=selection.exclusionReasons;
 const fullCopies=excluded&&object(reasons)&&excluded.every(row=>text(reasons[row]))
  ?excluded.filter(row=>reasons[row]==='duplicate_full_match').length:null;
 const unresolvedGroups=Array.isArray(selection.unresolvedGroups)?selection.unresolvedGroups.length:null;
 return {manufacturer,sites,fullCopies,unresolvedGroups,context:applied?'applied':'draft',structuralReady:selection.structuralReady===true,
  needsSettings:!manufacturer||!strings(rawSites)||verifiedFormat.length!==rawSites.length||sites.length===0||fullCopies===null||unresolvedGroups===null||questions.length>0};
}
interface WorkflowPort {get:(url:string)=>Promise<unknown>;initialize:(url:string,body:{snapshotId:string})=>Promise<unknown>;}
export async function readIntakeWorkflow(capture:CapturedIntake,allowInitialize:boolean,port:WorkflowPort):Promise<unknown> {
 const path=`/v1/operator/intake/${encodeURIComponent(capture.projectId)}/workflow`;
 try {return await port.get(path);}catch(error){
  if(!allowInitialize||!object(error)||error.status!==404||error.code!=='WORKFLOW_NOT_FOUND')throw error;
  const result=await port.initialize(path+'/initialize',{snapshotId:capture.snapshot.snapshotId});
  if(!object(result)||!object(result.workflow))throw new Error('Unconfirmed summary preparation');
  return result.workflow;
 }
}

// The intake summary may truncate issues. Only identify a mapping-only problem from a complete list.
export function mappingAdvice(issues:unknown,issueCount?:number):string|null {
 if(!Array.isArray(issues)||(issueCount!==undefined&&issues.length!==issueCount))return null;
 const columns=new Set<number>();
 for(const item of issues){
  if(!object(item))return null;
  if(item.severity==='WARNING'||item.severity==='ROW_BLOCKER')continue;
  const index=item.columnIndex;
  if(item.severity!=='BLOCKER'||item.code!=='HEADER_REQUIRES_MAPPING'||
     typeof index!=='number'||!Number.isSafeInteger(index)||index<1)return null;
  columns.add(index);
 }
 if(!columns.size)return null;
 const numbers=[...columns].sort((a,b)=>a-b).join(', ');
 const label=columns.size===1?'Призначення колонки':'Призначення колонок';
 return label+' '+numbers+' потрібно вказати вручну. Відкрийте «Колонки та правила заповнення» в налаштуваннях. Для запису в Google Таблиці потрібен новий знімок тестової копії з текстовими заголовками.';
}
