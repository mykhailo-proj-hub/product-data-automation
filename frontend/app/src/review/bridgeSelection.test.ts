import { expect, test } from 'vitest';
import { parseBridgeSelection, minimumSelection, matchingCatalogue, parseCatalogue } from './bridgeParts';
const selection={groupRef:'g',scopeHash:'s',partRef:'a',runtimeRunId:'P-runtime-1',number:1,count:1,rowCount:1};
const raw=()=>({projectId:'P',parts:[{...selection}]});
const full=()=>parseCatalogue({projectId:'P',asOf:'now',groupRef:'g',scopeHash:'s',selectedRowCount:1,partCount:1,parts:[{selection:{...selection},firstSourceRow:2,lastSourceRow:2,status:'SUCCEEDED',result:{state:'READY_UNWRITTEN',finalVersionRef:'final'}}],coverage:{verifiedPartNumbers:[],writtenPartNumbers:[],emptyVerifiedPartNumbers:[],unwrittenPartNumbers:[1],unresolved:[]}},'P');
test('minimum selection validates exact project, canonical runtimes, complete cohort and every field',()=>{
 expect(minimumSelection(parseBridgeSelection(raw(),'P'))).toEqual(selection);
 for(const change of [(v:any)=>v.projectId='Q',(v:any)=>delete v.parts[0].scopeHash,(v:any)=>v.parts[0].count=2,(v:any)=>v.parts[0].runtimeRunId='P-runtime-01',(v:any)=>v.parts.push({...v.parts[0]})]){const v=raw();change(v);expect(()=>parseBridgeSelection(v,'P')).toThrow();}
});
test('multipart minimum retains explicit choice and never defaults to another runtime',()=>{
 const v=raw();v.parts[0]!.count=2;v.parts.push({...selection,count:2,number:2,partRef:'b',runtimeRunId:'P-runtime-2'});
 const parsed=parseBridgeSelection(v,'P');expect(minimumSelection(parsed)).toBeNull();expect(minimumSelection(parsed,'P-runtime-2')?.number).toBe(2);expect(minimumSelection(parsed,'P-runtime-3')).toBeNull();
});
test('READY catalogue reconciles only the complete exact minimum identity',()=>{
 const minimum=parseBridgeSelection(raw(),'P');expect(matchingCatalogue(minimum,full())).toBe(true);
 for(const key of ['groupRef','scopeHash','partRef','runtimeRunId','number','count','rowCount'] as const){const c=full();(c.parts[0]!.selection as any)[key]='changed';expect(matchingCatalogue(minimum,c)).toBe(false);}
 expect(matchingCatalogue(undefined,full())).toBe(false);expect(matchingCatalogue(minimum,undefined)).toBe(false);
 const c=full();c.projectId='Q';expect(matchingCatalogue(minimum,c)).toBe(false);
});
