// Selection metadata is an exact server echo, never a client authority grant.
export interface PartSelection {groupRef:string;scopeHash:string;partRef:string;runtimeRunId:string;number:number;count:number;rowCount:number;}
export const resultStates=['NO_CURRENT_FINAL','NEEDS_REVIEW','READY_UNWRITTEN','WRITE_PENDING','UNKNOWN','PARTIAL_CONFLICTS','BLOCKED_STRUCTURE','NOT_APPLIED','VERIFIED','EMPTY_VERIFIED','UNAVAILABLE'] as const;
export interface BridgePart {selection:PartSelection;firstSourceRow:number;lastSourceRow:number;status:string;result:{state:typeof resultStates[number];finalVersionRef?:string;reasonCode?:string};}
export interface PartCatalogue {projectId:string;asOf:string;groupRef:string;scopeHash:string;selectedRowCount:number;finishedWithError?:number;partCount:number;parts:BridgePart[];coverage:{verifiedPartNumbers:number[];writtenPartNumbers:number[];emptyVerifiedPartNumbers:number[];unwrittenPartNumbers:number[];unresolved:{runtimeRunId:string;finalVersionRef:string;requestId:string;reasonCode:string;historical:boolean}[]};}
const obj=(x:unknown):x is Record<string,unknown>=>typeof x==='object'&&x!==null&&!Array.isArray(x);
const text=(x:unknown):x is string=>typeof x==='string'&&x.trim().length>0;
const positive=(x:unknown):x is number=>Number.isSafeInteger(x)&&Number(x)>0;
export function canonicalRuntime(id:unknown,projectId:string):id is string {return typeof id==='string'&&id.startsWith(projectId+'-runtime-')&&/^[1-9][0-9]*$/.test(id.slice(projectId.length+9));}
export function validSelection(x:unknown):x is PartSelection {return obj(x)&&['groupRef','scopeHash','partRef','runtimeRunId'].every(k=>text(x[k]))&&positive(x.number)&&positive(x.count)&&x.number<=x.count&&positive(x.rowCount)&&x.rowCount<=30;}
export function sameSelection(a:unknown,b:unknown):boolean {return validSelection(a)&&validSelection(b)&&(['groupRef','scopeHash','partRef','runtimeRunId','number','count','rowCount'] as const).every(k=>a[k]===b[k]);}
export function partQuery(runtimeRunId?:string):string {return runtimeRunId?'?'+new URLSearchParams({runtimeRunId}):'';}
export function parseCatalogue(value:unknown,projectId:string):PartCatalogue {
 const fail=():never=>{throw new Error('BRIDGE_PART_CATALOGUE_INVALID');};
 if(!obj(value)||value.projectId!==projectId||!text(value.asOf)||!text(value.groupRef)||!text(value.scopeHash)||!positive(value.selectedRowCount)||!positive(value.partCount)||!Array.isArray(value.parts)||value.parts.length!==value.partCount||!obj(value.coverage))return fail();
 const refs=new Set(),runs=new Set();let total=0;
 for(let i=0;i<value.parts.length;i++){const p=value.parts[i];if(!obj(p)||!validSelection(p.selection)||p.selection.groupRef!==value.groupRef||p.selection.scopeHash!==value.scopeHash||p.selection.number!==i+1||p.selection.count!==value.partCount||!canonicalRuntime(p.selection.runtimeRunId,projectId)||refs.has(p.selection.partRef)||runs.has(p.selection.runtimeRunId)||!positive(p.firstSourceRow)||!positive(p.lastSourceRow)||p.lastSourceRow<p.firstSourceRow||!text(p.status)||!obj(p.result)||!resultStates.includes(p.result.state as never)||(p.result.finalVersionRef!==undefined&&!text(p.result.finalVersionRef))||(p.result.reasonCode!==undefined&&!text(p.result.reasonCode)))return fail();refs.add(p.selection.partRef);runs.add(p.selection.runtimeRunId);total+=p.selection.rowCount;}
 if(total!==value.selectedRowCount)return fail();
 const c=value.coverage;
 for(const key of ['verifiedPartNumbers','writtenPartNumbers','emptyVerifiedPartNumbers','unwrittenPartNumbers']){const a=c[key];if(!Array.isArray(a)||a.some(n=>!positive(n)||n>Number(value.partCount))||new Set(a).size!==a.length)return fail();}
 const v=c.verifiedPartNumbers as number[],w=c.writtenPartNumbers as number[],e=c.emptyVerifiedPartNumbers as number[],u=c.unwrittenPartNumbers as number[];
 for(let n=1;n<=Number(value.partCount);n++){const state=value.parts[n-1].result.state;if(v.includes(n)!==(w.includes(n)||e.includes(n))||w.includes(n)&&e.includes(n)||u.includes(n)===v.includes(n)||w.includes(n)!==(state==='VERIFIED')||e.includes(n)!==(state==='EMPTY_VERIFIED'))return fail();}
 if(!Array.isArray(c.unresolved)||c.unresolved.some(x=>!obj(x)||!canonicalRuntime(x.runtimeRunId,projectId)||!text(x.finalVersionRef)||!text(x.requestId)||!text(x.reasonCode)||typeof x.historical!=='boolean'))return fail();
 return structuredClone(value) as unknown as PartCatalogue;
}
export function selectedPart(c:PartCatalogue,id?:string):BridgePart|null {return id!==undefined?c.parts.find(p=>p.selection.runtimeRunId===id)??null:c.partCount===1?c.parts[0]??null:null;}
export function validatePreparation(value:unknown,s:PartSelection):boolean {if(!obj(value)||!sameSelection(value.selection,s)||!obj(value.preparation))return false;const p=value.preparation;return p.runtimeRunId===s.runtimeRunId&&sameSelection(p.selection,s)&&(p.finalVersionRef===null||text(p.finalVersionRef))&&(value.available===true?text(value.finalVersionRef)&&value.finalVersionRef===p.finalVersionRef:value.finalVersionRef===undefined||value.finalVersionRef===null||value.finalVersionRef===p.finalVersionRef);}
export function serverBlocksNew(c:PartCatalogue):boolean {return c.coverage.unresolved.some(x=>x.reasonCode==='UNKNOWN')||c.parts.some(p=>p.result.state==='UNKNOWN'||p.result.reasonCode==='WRITEBACK_COVERAGE_INTEGRITY_FAILED');}
export function exactFinal(value:unknown,s:PartSelection,partFinal?:string):string|null {if(!validatePreparation(value,s)||!obj(value)||!obj(value.preparation))return null;const id=value.preparation.finalVersionRef;return text(id)&&(partFinal===undefined||partFinal===id)?id:null;}
export function reconciliationSelection(c:PartCatalogue,finalVersionRef:string,origin?:PartSelection):PartSelection|null {
 const matches=c.parts.filter(p=>p.result.finalVersionRef===finalVersionRef&&(!origin||sameSelection(p.selection,origin)));
 return matches.length===1?structuredClone(matches[0]!.selection):null;
}

export interface BridgeSelection {projectId:string;parts:PartSelection[];}
export function parseBridgeSelection(value:unknown,projectId:string):BridgeSelection {
 const fail=():never=>{throw new Error('BRIDGE_SELECTION_INVALID');};
 if(!obj(value)||value.projectId!==projectId||!Array.isArray(value.parts)||value.parts.length===0)return fail();
 const refs=new Set<string>(),runs=new Set<string>();let group:string|undefined,scope:string|undefined;
 for(let i=0;i<value.parts.length;i++){
  const p=value.parts[i];
  if(!validSelection(p)||!canonicalRuntime(p.runtimeRunId,projectId)||p.number!==i+1||p.count!==value.parts.length||refs.has(p.partRef)||runs.has(p.runtimeRunId)||group!==undefined&&group!==p.groupRef||scope!==undefined&&scope!==p.scopeHash)return fail();
  group=p.groupRef;scope=p.scopeHash;refs.add(p.partRef);runs.add(p.runtimeRunId);
 }
 return structuredClone(value) as unknown as BridgeSelection;
}
export function minimumSelection(value:BridgeSelection,id?:string):PartSelection|null {
 return id!==undefined?value.parts.find(p=>p.runtimeRunId===id)??null:value.parts.length===1?value.parts[0]??null:null;
}
export function matchingCatalogue(minimum:BridgeSelection|undefined,catalogue:PartCatalogue|undefined):boolean {
 return !!minimum&&!!catalogue&&minimum.projectId===catalogue.projectId&&minimum.parts.length===catalogue.parts.length&&minimum.parts.every((s,i)=>sameSelection(s,catalogue.parts[i]?.selection));
}
