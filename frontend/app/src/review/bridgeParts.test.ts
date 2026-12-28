import { expect, test } from 'vitest';
import { parseCatalogue, sameSelection, selectedPart, partQuery, validatePreparation, exactFinal, serverBlocksNew, reconciliationSelection } from './bridgeParts';
const selection={groupRef:'g',scopeHash:'s',partRef:'a',runtimeRunId:'P-runtime-9007199254740993',number:1,count:1,rowCount:1};
const catalogue=()=>({projectId:'P',asOf:'2026-11-06',groupRef:'g',scopeHash:'s',selectedRowCount:1,partCount:1,parts:[{selection:{...selection},firstSourceRow:2,lastSourceRow:2,status:'SUCCEEDED',result:{state:'EMPTY_VERIFIED'}}],coverage:{verifiedPartNumbers:[1],writtenPartNumbers:[],emptyVerifiedPartNumbers:[1],unwrittenPartNumbers:[],unresolved:[]}});
test('opaque canonical runtime and exact echo',()=>{expect(selectedPart(parseCatalogue(catalogue(),'P'),undefined)?.selection).toEqual(selection);expect(partQuery(selection.runtimeRunId)).toContain('9007199254740993');expect(sameSelection(selection,{...selection,rowCount:2})).toBe(false);expect(()=>parseCatalogue({...catalogue(),projectId:'X'},'P')).toThrow();});
test('coverage partition, state and complete catalogue fail closed',()=>{for(const mutate of [(c:any)=>c.coverage.writtenPartNumbers=[1],(c:any)=>c.parts[0].result.state='SUCCESS',(c:any)=>c.parts[0].selection.count=2,(c:any)=>c.selectedRowCount=2,(c:any)=>c.parts[0].selection.runtimeRunId='P-runtime-01']){const c=catalogue();mutate(c);expect(()=>parseCatalogue(c,'P')).toThrow();}});
test('exact explicit selection and D5 preparation',()=>{expect(selectedPart(parseCatalogue(catalogue(),'P'),'P-runtime-2')).toBeNull();expect(validatePreparation({selection,preparation:{runtimeRunId:selection.runtimeRunId,selection,finalVersionRef:null}},selection)).toBe(true);expect(validatePreparation({selection,preparation:{runtimeRunId:'P-runtime-2',selection,finalVersionRef:null}},selection)).toBe(false);});

test('unavailable write target retains exact unapproved preparation; export head is independent of transport',()=>{
 const target={available:false,finalVersionRef:null,reasonCode:'UNRESOLVED_FINAL_GATES',selection,preparation:{runtimeRunId:selection.runtimeRunId,selection,finalVersionRef:'exact-head'}};
 expect(validatePreparation(target,selection)).toBe(true);
 expect(exactFinal({...target,reasonCode:'WRITEBACK_TRANSPORT_NOT_CONFIGURED'},selection,'exact-head')).toBe('exact-head');
 expect(exactFinal(target,selection,'old-head')).toBeNull();
 expect(exactFinal({...target,preparation:{...target.preparation,finalVersionRef:null}},selection)).toBeNull();
 expect(validatePreparation({...target,available:true,finalVersionRef:'foreign'},selection)).toBe(false);
});

test('multipart selection has no default and coverage UNKNOWN does not reconstruct a command',()=>{
 const c=catalogue();c.partCount=2;c.selectedRowCount=2;c.parts[0]!.selection.count=2;
 c.parts.push({...structuredClone(c.parts[0]!),selection:{...selection,count:2,number:2,partRef:'b',runtimeRunId:'P-runtime-2'},firstSourceRow:3,lastSourceRow:3});
 c.coverage.verifiedPartNumbers=[1,2];c.coverage.emptyVerifiedPartNumbers=[1,2];
 const parsed=parseCatalogue(c,'P');expect(selectedPart(parsed)).toBeNull();expect(selectedPart(parsed,'P-runtime-2')?.selection.number).toBe(2);
 parsed.coverage.unresolved.push({runtimeRunId:'P-runtime-9',finalVersionRef:'old-final',requestId:'old-id',reasonCode:'UNKNOWN',historical:true});
 expect(serverBlocksNew(parsed)).toBe(true);
 parsed.coverage.unresolved[0]!.reasonCode='PLANNED';expect(serverBlocksNew(parsed)).toBe(false);
});

test('old command metadata binds only an exact unique current final; origin survives cohort and head changes',()=>{
 const c=parseCatalogue(catalogue(),'P');c.parts[0]!.result.finalVersionRef='saved-final';
 expect(reconciliationSelection(c,'saved-final')).toEqual(selection);
 expect(reconciliationSelection(c,'other-final')).toBeNull();
 expect(reconciliationSelection(c,'saved-final',{...selection,groupRef:'old-group'})).toBeNull();
 c.parts.push(structuredClone(c.parts[0]!));expect(reconciliationSelection(c,'saved-final')).toBeNull();
});
