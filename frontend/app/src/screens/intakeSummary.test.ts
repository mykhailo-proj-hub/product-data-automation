import { expect, test, vi } from 'vitest';
import { domainHome, intakeSummary, readIntakeWorkflow } from './intakeSummary';
const capture={projectId:'summary-project',snapshot:{snapshotId:'a'.repeat(64)}};
const workflow=()=>({projectId:capture.projectId,expected:{snapshotId:capture.snapshot.snapshotId,draftVersion:'draft',appliedContextVersion:null},contextDraft:{projectId:capture.projectId,draftVersion:'draft',questions:[] as string[],fields:{manufacturer:{value:'Server Manufacturer'},sourceUrls:{value:['https://manufacturer.example/products']}},inputSummary:{analysisComplete:true,manufacturers:{'Server Manufacturer':['row:80']}}},appliedContext:null,selection:{snapshotId:capture.snapshot.snapshotId,keptRowIds:['one','three'],excludedRowIds:['two'],exclusionReasons:{two:'duplicate_full_match'},unresolvedGroups:[]}});

test('summary takes complete server draft fields and explicit full-copy exclusions',()=>{
 const result=intakeSummary(capture,workflow());
 expect(result.manufacturer).toBe('Server Manufacturer');expect(result.sites).toEqual(['https://manufacturer.example/products']);
 expect(result.fullCopies).toBe(1);expect(result.unresolvedGroups).toBe(0);expect(result.context).toBe('draft');
});
test('matching current applied context can supply manufacturer and source URLs',()=>{
 const value=workflow();Object.assign(value.expected,{appliedContextVersion:'applied'});
 Object.assign(value,{appliedContext:{state:'APPLIED_INPUT_CONTEXT',appliedVersion:'applied',manufacturer:'Applied Manufacturer',draft:value.contextDraft}});
 expect(intakeSummary(capture,value)).toMatchObject({manufacturer:'Applied Manufacturer',context:'applied'});
});
test('stale or malformed workflow cannot masquerade as the captured summary',()=>{
 for(const change of [{projectId:'other'},{expected:{snapshotId:'b'.repeat(64)}},{contextDraft:{draftVersion:'other'}},{selection:{snapshotId:'other'}}]){
  expect(intakeSummary(capture,{...workflow(),...change})).toMatchObject({manufacturer:null,sites:[],fullCopies:null,context:'unavailable'});
 }
});
test('ambiguous manufacturer and unsafe URLs remain needs-settings without inference',()=>{
 const value=workflow();value.contextDraft.questions=['MANUFACTURER_CONFLICT'];value.contextDraft.fields.sourceUrls.value=['javascript:alert(1)','https://user:password@example.test/'];
 expect(intakeSummary(capture,value)).toMatchObject({manufacturer:null,sites:[],needsSettings:true});
});
test('only explicit backend full-copy reasons count, not other exclusions',()=>{
 const value=workflow();value.selection.exclusionReasons.two='operator exclusion';
 expect(intakeSummary(capture,value).fullCopies).toBe(0);
 value.selection.excludedRowIds.push('two');expect(intakeSummary(capture,value).fullCopies).toBeNull();
});
test('read existing workflow; initialize only missing workflow during explicit summary action',async()=>{
 const get=vi.fn().mockResolvedValue(workflow()),initialize=vi.fn();
 await readIntakeWorkflow(capture,true,{get,initialize});expect(initialize).not.toHaveBeenCalled();
 get.mockRejectedValue({status:404,code:'WORKFLOW_NOT_FOUND'});initialize.mockResolvedValue({workflow:workflow()});
 expect(await readIntakeWorkflow(capture,true,{get,initialize})).toEqual(workflow());
 expect(initialize).toHaveBeenCalledWith('/v1/operator/intake/summary-project/workflow/initialize',{snapshotId:capture.snapshot.snapshotId});
 initialize.mockClear();await expect(readIntakeWorkflow(capture,false,{get,initialize})).rejects.toMatchObject({status:404});expect(initialize).not.toHaveBeenCalled();
 get.mockRejectedValue({status:503,code:'WORKFLOW_UNAVAILABLE'});await expect(readIntakeWorkflow(capture,true,{get,initialize})).rejects.toMatchObject({status:503});expect(initialize).not.toHaveBeenCalled();
});

test('server manufacturer resolution is displayed without choosing an observed manufacturer locally',()=>{
 const value=workflow();value.contextDraft.inputSummary.manufacturers={'Server Manufacturer':['row:80'],'Other':['row:81']} as typeof value.contextDraft.inputSummary.manufacturers;
 Object.assign(value.contextDraft.fields,{manufacturerResolution:{value:{manufacturer:'Resolved Manufacturer',observedManufacturers:['Other','Server Manufacturer']}}});
 expect(intakeSummary(capture,value)).toMatchObject({manufacturer:'Resolved Manufacturer',context:'draft'});
});

test('summary distinguishes discoverable HTTPS sites from addresses requiring correction',()=>{
 const value=workflow();
 const https='https://maker.example.test/a%20b?k=Exact&k=1#Item';
 value.contextDraft.fields.sourceUrls.value=[https,'http://other.example.test','maker.example.test','https://wrong.test:81/'];
 expect(intakeSummary(capture,value)).toMatchObject({sites:[https],needsSettings:true});
 for(const raw of ['http://maker.example.test','https:maker.example.test','https:/maker.example.test',
  'https://@maker.example.test/','https://m.local/','https://maker.example.test\\@fake.test','https://maker.example.test/a b']){
  value.contextDraft.fields.sourceUrls.value=[raw];
  expect(intakeSummary(capture,value)).toMatchObject({sites:[],needsSettings:true});
 }
 value.contextDraft.fields.sourceUrls.value=[https,https];
 expect(intakeSummary(capture,value)).toMatchObject({sites:[https],needsSettings:false});
});

test('the summary checks the supplied authority and escapes before browser URL normalization',()=>{
 const value=workflow();
 for(const raw of ['https://maker.example.test:/','https://maker.example.test:0443/',
  'https://maker.example.test/%ZZ','https://maker.example.test/?query=%0','https://%6daker.example.test']){
  value.contextDraft.fields.sourceUrls.value=[raw];
  expect(intakeSummary(capture,value),raw).toMatchObject({sites:[],needsSettings:true});
 }
 const exact='https://Maker.example.test:443/a%20b?k=1&k=2#Section%off';
 value.contextDraft.fields.sourceUrls.value=[exact];
 expect(intakeSummary(capture,value)).toMatchObject({sites:[exact],needsSettings:false});
});

test('only a single plain domain can supply the visible HTTPS suggestion',()=>{
 expect(domainHome(['Maker.example.test'])).toBe('https://maker.example.test/');
 expect(domainHome(['Maker.example.test/'])).toBe('https://maker.example.test/');
 for(const raw of [[],['x.test','y.test'],['maker.example.test/item'],['http://x.test'],['user@x.test'],
  ['https://X.test/?order=ABC'],['localhost'],['name.local'],['name.lan'],['name.internal'],['127.0.0.1'],
  ['x.test:443'],['-x.test'],['x..test'],['x'.repeat(64)+'.test'],['*.test'],[null],undefined]){
  expect(domainHome(raw)).toBeNull();
 }
});

test('offer specific column mapping advice only for a complete mapping-only issue list',async()=>{
 const {mappingAdvice}=await import('./intakeSummary');
 const mapping={severity:'BLOCKER',code:'HEADER_REQUIRES_MAPPING',columnIndex:3};
 const warnings=[{severity:'WARNING',code:'BLANK_HEADER'},{severity:'ROW_BLOCKER',code:'INVALID_PART'}];
 expect(mappingAdvice([mapping,...warnings],3)).toContain('Призначення колонки 3');
 expect(mappingAdvice([{...mapping,columnIndex:7},mapping])).toContain('3, 7');
 for(const code of ['HIDDEN_ROW','FORMULA_HEADER','PART_COLUMN_MAPPING_REQUIRED','unknown']){
  expect(mappingAdvice([mapping,{...mapping,code}])).toBeNull();
 }
 expect(mappingAdvice([mapping],2)).toBeNull();
 for(const invalid of [null,[],warnings,[{}],[null],[{...mapping,columnIndex:0}],[{...mapping,columnIndex:1.5}]]){
  expect(mappingAdvice(invalid)).toBeNull();
 }
});
