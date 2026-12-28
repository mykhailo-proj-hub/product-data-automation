import { describe,it,expect } from 'vitest';
import { availableFinalChoices,canPrepareFinalField,currentFinalDraft,finalChoiceBinding,finalDraftChoices,imageChoiceLabel,manualTextChoice,restoreFinalDraft } from './finalPreparationLogic';
import type { FinalRun } from './finalPreparationLogic';

function run():FinalRun{return {runId:'P-runtime-1',projectId:'P',reviewRevision:'a'.repeat(64),rows:[{rowId:'r'}],
 inputColumns:[{fieldName:'Weight',selection:'yes',canPropose:true,automation:'A'},
 {fieldName:'Name',selection:'yes',canPropose:true,automation:'S'},
 {fieldName:'Category',selection:'service',canPropose:false,automation:'PRESERVE'}],
 physicalFinalChoices:[{rowId:'r',field:'Weight',kind:'PHYSICAL'},{rowId:'r',field:'Category',kind:'SOURCE'}],
 finalSourceOptions:{r:{facts:{f:{name:'Voltage',value:'24 V'}}}}};}
describe('explicit M05 preparation',()=>{
 it('offers only server supplied writable choices and never constructs new physical values',()=>{
  expect(availableFinalChoices(run())).toEqual([{rowId:'r',field:'Weight',kind:'PHYSICAL'}]);
  const blocked=run();blocked.inputColumns![0]!.canPropose=false;
  expect(availableFinalChoices(blocked)).toEqual([]);
 });
 it('binds a physical estimate to its current server proof without putting the estimate value in the choice',()=>{
  const current=run();const requestId='al30-estimate:'+('a'.repeat(64));
  const choice={rowId:'r',field:'Weight',kind:'ESTIMATE',requestId};
  current.physicalFinalChoices=[choice];
  expect(finalChoiceBinding(current,choice)).toBe('');
  current.rows[0]!.physicalEstimateOptions={[requestId]:{kind:'ESTIMATE',sourceVerified:false,basis:'Reviewed range',
   interval:['2','4'],unit:'lb',value:'3'}};
  const bound=finalChoiceBinding(current,choice);
  expect(availableFinalChoices(current)).toEqual([choice]);
  expect(bound).toContain('Reviewed range');
  current.rows[0]!.physicalEstimateOptions[requestId]!.basis='New basis';
  expect(finalChoiceBinding(current,choice)).not.toBe(bound);
 });
 it('manual text requires writable field and selected current fact references',()=>{
  expect(manualTextChoice(run(),'r','Name','Valve',[])).toBeNull();
  expect(manualTextChoice(run(),'r','Name','Valve',['unknown'])).toBeNull();
  expect(manualTextChoice(run(),'r','Name','Valve',['f'])).toEqual({rowId:'r',field:'Name',kind:'TEXT',value:'Valve',refs:['f']});
  expect(manualTextChoice(run(),'r','Description','Valve',['f'])).toBeNull();
 });
});

// Q8 preflight-03 source-report shape: accepted A plus unresolved manual draft.
function acceptedSpecification():FinalRun {
 const current=run();current.automaticContextCurrent=true;
 current.inputColumns!.push({fieldName:'Specification',columnIndex:14,selection:'yes',canPropose:true,automation:'A'});
 current.rows=[{rowId:'runtime-row-1',m01CellScope:{format:'M01_CELL_SCOPE_V1',rowId:'frozen-m01-row',
  goals:[{field:'Specification',columnIndex:14,operation:'FILL_EMPTY',role:'OPTIONAL'}]},
  automaticFields:{Specification:{field:'Specification',automation:'A',status:'ACCEPTED',
   value:'<table><tr><th>Product Weight</th><td>2 lb</td></tr></table>',
   proof:{method:'AUTOMATIC_FIELD',atomicFactCount:5},requiresOperatorApproval:false,readyForExport:false}},
  specificationDraft:{baseSha256:'1'.repeat(64),items:[{parameterKey:'product weight',value:'2 lb',
   status:'UNRESOLVED',refs:[],issues:['SPECIFICATION_PARAMETER_REVIEW_REQUIRED']}]}}];
 return current;
}
describe('current automatic Specification and frozen per-row write scope',()=>{
 it('offers existing AUTOMATIC for accepted current A instead of unresolved manual baseline',()=>{
  expect(availableFinalChoices(acceptedSpecification())).toEqual([{rowId:'runtime-row-1',field:'Specification',kind:'AUTOMATIC'}]);
 });
 it.each(['context','status','policy','decision-policy'] as const)('does not invent automatic eligibility without %s',change=>{
  const current=acceptedSpecification();
  if(change==='context')current.automaticContextCurrent=false;
  if(change==='status')current.rows[0]!.automaticFields!.Specification!.status='PENDING';
  if(change==='policy')current.inputColumns!.at(-1)!.automation='S';
  if(change==='decision-policy')current.rows[0]!.automaticFields!.Specification!.automation='S';
  expect(availableFinalChoices(current)).toEqual([]);
 });
 it('retains supported complete nonautomatic baseline and excludes unresolved items',()=>{
  const current=acceptedSpecification();current.inputColumns!.at(-1)!.automation='S';delete current.rows[0]!.automaticFields;
  current.rows[0]!.specificationDraft!.items=[{parameterKey:'product weight',value:'2 lb',status:'READY',refs:['spec'],issues:[]}];
  expect(availableFinalChoices(current)).toEqual([{rowId:'runtime-row-1',field:'Specification',kind:'SPECIFICATION',base_sha256:'1'.repeat(64),replacements:[]}]);
  current.rows[0]!.specificationDraft!.items=[{status:'UNRESOLVED',refs:[],issues:['REVIEW_REQUIRED']}];
  expect(availableFinalChoices(current)).toEqual([]);
 });
 it.each(['FILL_EMPTY','UPDATE_OWN_UNCHANGED'])('allows exact %s Name goal, never denied customer Description',operation=>{
  const current=run();current.inputColumns![1]!.columnIndex=3;
  current.inputColumns!.push({fieldName:'Description',columnIndex:4,selection:'yes',canPropose:true,automation:'S'});
  current.rows[0]!.m01CellScope={format:'M01_CELL_SCOPE_V1',rowId:'different-frozen-M01-identity',goals:[{field:'Name',columnIndex:3,operation}]};
  expect(manualTextChoice(current,'r','Name','Valve',['f'])).toEqual({rowId:'r',field:'Name',kind:'TEXT',value:'Valve',refs:['f']});
  expect(manualTextChoice(current,'r','Description','Replacement',['f'])).toBeNull();
 });
 it.each([null,undefined,{}, {format:'OTHER',rowId:'frozen',goals:[]},
  {format:'M01_CELL_SCOPE_V1',rowId:'frozen',goals:null},
  {format:'M01_CELL_SCOPE_V1',rowId:'frozen',goals:[{field:'Name',columnIndex:true,operation:'FILL_EMPTY'}]},
  {format:'M01_CELL_SCOPE_V1',rowId:'frozen',goals:[{field:'Name',columnIndex:9,operation:'FILL_EMPTY'}]},
  {format:'M01_CELL_SCOPE_V1',rowId:'frozen',goals:[{field:'Name',columnIndex:3,operation:'PRESERVE'}]},
  {format:'M01_CELL_SCOPE_V1',rowId:'frozen',goals:[{field:'Name',columnIndex:3,operation:'FILL_EMPTY'},{field:'Name',columnIndex:3,operation:'UPDATE_OWN_UNCHANGED'}]}])('fails closed for malformed, foreign-position or denied scope %#',scope=>{
  const current=run();current.inputColumns![1]!.columnIndex=3;current.rows[0]!.m01CellScope=scope;
  expect(manualTextChoice(current,'r','Name','Valve',['f'])).toBeNull();expect(availableFinalChoices(current)).toEqual([]);
 });
 it('filters physical, media and source offers by exact row goal',()=>{
  const current=run();current.inputColumns![0]!.columnIndex=7;
  current.inputColumns!.push({fieldName:'Image',columnIndex:11,selection:'yes',canPropose:true,automation:'S'},
   {fieldName:'Manuf Link',columnIndex:5,selection:'yes',canPropose:true,automation:'S'});
  current.mediaProposals={choices:[{rowId:'r',field:'Image',kind:'MEDIA',refs:['asset']}]};
  current.finalSourceOptions!.r!.facts!.url={name:'Manuf Link',value:'https://synthetic.example.test/product'};
  current.rows[0]!.m01CellScope={format:'M01_CELL_SCOPE_V1',rowId:'frozen',goals:[{field:'Weight',columnIndex:7,operation:'UPDATE_OWN_UNCHANGED'}]};
  expect(availableFinalChoices(current)).toEqual([{rowId:'r',field:'Weight',kind:'PHYSICAL'}]);
 });
 it('retains historical behavior only when marker absent',()=>{
  expect(manualTextChoice(run(),'r','Name','Valve',['f'])?.kind).toBe('TEXT');
  expect(availableFinalChoices(run())).toEqual([{rowId:'r',field:'Weight',kind:'PHYSICAL'}]);
 });
});

it('not-found rows have no final field choices or manual text',()=>{
 const source=run();source.rows[0]!.rowNotFound={valid:true};
 expect(availableFinalChoices(source)).toEqual([]);
 expect(canPrepareFinalField(source,'r','Name')).toBe(false);
 expect(manualTextChoice(source,'r','Name','Name',['fact'])).toBeNull();
});


describe('explicit left-empty final exclusion and stale recovery',()=>{
 it('excludes valid leftEmpty from every choice but keeps stale rows on the normal M05 path',()=>{
  const current=run();
  current.rows[0]!.rowLeaveEmpty={valid:true};
  expect(canPrepareFinalField(current,'r','Name')).toBe(false);
  expect(manualTextChoice(current,'r','Name','Valve',['f'])).toBeNull();
  expect(availableFinalChoices(current)).toEqual([]);
  current.rows[0]!.rowLeaveEmpty={valid:false};
  expect(canPrepareFinalField(current,'r','Name')).toBe(true);
  expect(manualTextChoice(current,'r','Name','Valve',['f'])?.kind).toBe('TEXT');
 });
});

// Shape inspected in retained happy-04's full GET: approved asset map, ASSET event and photo availability.
function imageRun():FinalRun {
 const current=run();current.automaticContextCurrent=true;
 current.finalSourceBinding={runId:current.runId,reviewRevision:current.reviewRevision,decisionDigest:'d'.repeat(64)};
 current.inputColumns!.push({fieldName:'Image',columnIndex:11,selection:'yes',canPropose:true,automation:'S'});
 current.rows[0]!.m01CellScope={format:'M01_CELL_SCOPE_V1',rowId:'different-frozen-row',goals:[{field:'Image',columnIndex:11,operation:'FILL_EMPTY'}]};
 const asset={role:'PRIMARY_IMAGE',filename:'primary.png',sourceUrl:'https://synthetic.example.test/media/primary.png',mimeType:'image/png',sha256:'1'.repeat(64),byteSize:1421,width:320,height:240,pageCount:null,status:'PENDING',validationStatus:'VALID',reviewRequired:true,reviewReason:null};
 Object.assign(current.finalSourceOptions!.r!,{assets:{'server-image-ref':{...asset,decisionIds:[2]}}});
 current.reviewTargets={'server-image-ref':{kind:'ASSET',rowId:'r',label:'primary.png',value:asset,canApprove:true,requiresOperatorApproval:true}};
 Object.assign(current.reviewTargets['server-image-ref']!,{photoSelection:{state:'INCLUDED',expectedRevision:current.reviewRevision,queueEventId:null,explicitlyExcluded:false,excludedByTargetKeys:[],action:null}});
 current.currentDecisions={'server-image-ref':{action:'APPROVE',revisionSha256:current.reviewRevision,decisionId:2}};
 Object.assign(current.currentDecisions['server-image-ref']!,{runId:current.runId,targetKey:'server-image-ref',current:true,state:'CURRENT'});
 current.latestDecisionIds={'server-image-ref':2};
 Object.assign(current,{photoSelection:{version:'PHOTO_SELECTION_V1',excludedTargetKeys:[],currentActions:[]}});
 return current;
}
const imageOptions=(current:FinalRun)=>availableFinalChoices(current).filter(choice=>choice.field==='Image');
const imageAsset=(current:FinalRun)=>(current.finalSourceOptions!.r as unknown as {assets:Record<string,Record<string,unknown>>}).assets['server-image-ref']!;
describe('explicit Image selection from current approved server assets',()=>{
 it('offers exactly one MEDIA ref per approved image, with no default Image choice',()=>{
  const current=imageRun();expect(imageOptions(current)).toEqual([{rowId:'r',field:'Image',kind:'MEDIA',refs:['server-image-ref']}]);
  expect(imageChoiceLabel(current,imageOptions(current)[0]!)).toBe('primary.png · Основне фото');
  const draft=restoreFinalDraft(null,current.projectId,current.runId);expect(finalDraftChoices(current,draft)).toEqual([]);
 });
 it.each(['foreign-row','unapproved','stale-decision','wrong-event-run','wrong-event-target','wrong-id','non-image','invalid','excluded','stale-photo','wrong-bytes','stale-context','wrong-binding','denied-goal','not-found','left-empty','excluded-copy'] as const)('does not offer %s assets',change=>{
  const current=imageRun();const target=current.reviewTargets!['server-image-ref']!;const asset=imageAsset(current);
  if(change==='foreign-row')target.rowId='foreign';if(change==='unapproved')delete current.currentDecisions!['server-image-ref'];
  if(change==='stale-decision')current.currentDecisions!['server-image-ref']!.revisionSha256='f'.repeat(64);
  if(change==='wrong-event-run')Object.assign(current.currentDecisions!['server-image-ref']!,{runId:'foreign'});
  if(change==='wrong-event-target')Object.assign(current.currentDecisions!['server-image-ref']!,{targetKey:'foreign'});
  if(change==='wrong-id')asset.decisionIds=[9];if(change==='non-image')asset.mimeType='application/pdf';
  if(change==='invalid')asset.validationStatus='INVALID';
  if(change==='excluded')Object.assign(current,{photoSelection:{version:'PHOTO_SELECTION_V1',excludedTargetKeys:['server-image-ref'],currentActions:[]}});
  if(change==='stale-photo')Object.assign(target,{photoSelection:{state:'INCLUDED',expectedRevision:'stale'}});
  if(change==='wrong-bytes')asset.sha256='2'.repeat(64);if(change==='stale-context')current.automaticContextCurrent=false;
  if(change==='wrong-binding')current.finalSourceBinding!.runId='foreign';
  if(change==='denied-goal')current.rows[0]!.m01CellScope={format:'M01_CELL_SCOPE_V1',rowId:'frozen',goals:[]};
  if(change==='not-found')current.rows[0]!.rowNotFound={valid:true};if(change==='left-empty')current.rows[0]!.rowLeaveEmpty={valid:true};
  if(change==='excluded-copy')current.rows[0]!.excludedCopy=true;
  expect(imageOptions(current)).toEqual([]);
 });
 it('allows approved images without PRIMARY_IMAGE role and deduplicates an existing identical server recipe',()=>{
  const current=imageRun();imageAsset(current).role='GALLERY_IMAGE';(current.reviewTargets!['server-image-ref']!.value as Record<string,unknown>).role='GALLERY_IMAGE';
  const recipe={rowId:'r',field:'Image',kind:'MEDIA',refs:['server-image-ref']};current.mediaProposals={choices:[recipe]};
  expect(imageOptions(current)).toEqual([recipe]);
  expect(imageChoiceLabel(current,recipe)).toBe('primary.png · Фото галереї');
  imageAsset(current).role='OTHER';(current.reviewTargets!['server-image-ref']!.value as Record<string,unknown>).role='OTHER';
  expect(imageOptions(current)).toEqual([recipe]);
 });
 it('preserves unchanged approved Image selection but invalidates changed bytes, metadata, approval and photo proof',()=>{
  const current=imageRun();const choice={rowId:'r',field:'Image',kind:'MEDIA',refs:['server-image-ref']};
  const draft=restoreFinalDraft(null,current.projectId,current.runId);draft.selected['r:Image']=choice;draft.choiceBindings['r:Image']=finalChoiceBinding(current,choice);
  expect(finalDraftChoices(structuredClone(current),draft)).toEqual([choice]);
  const benign=structuredClone(current);benign.finalSourceBinding!.decisionDigest='e'.repeat(64);
  benign.finalSourceOptions!.r!.facts!.newFact={name:'Description',value:'A separately approved new fact'};
  expect(finalDraftChoices(benign,draft)).toEqual([choice]);
  for(const change of ['bytes','filename','approval','revision','photo'] as const){
   const changed=structuredClone(current);const asset=imageAsset(changed);const target=changed.reviewTargets!['server-image-ref']!;
   if(change==='bytes'){asset.sha256='2'.repeat(64);(target.value as Record<string,unknown>).sha256=asset.sha256;}
   if(change==='filename'){asset.filename='changed.png';(target.value as Record<string,unknown>).filename=asset.filename;}
   if(change==='approval'){asset.decisionIds=[3];changed.currentDecisions!['server-image-ref']!.decisionId=3;changed.latestDecisionIds!['server-image-ref']=3;}
   if(change==='revision'){target.revisionSha256='b'.repeat(64);changed.currentDecisions!['server-image-ref']!.revisionSha256=target.revisionSha256;target.photoSelection!.expectedRevision=target.revisionSha256;}
   if(change==='photo')Object.assign(target.photoSelection!,{queueEventId:4,action:'RESTORE'});
   expect(imageOptions(changed)).toHaveLength(1);
   expect(currentFinalDraft(changed,draft).selected).toEqual({});expect(finalDraftChoices(changed,draft)).toBeNull();
  }
 });
});
