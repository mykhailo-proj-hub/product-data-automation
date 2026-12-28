import { isValidElement } from 'react';
import type { ReactNode } from 'react';
import { afterEach,beforeEach,expect,it,vi } from 'vitest';
import type { FinalRun } from './finalPreparationLogic';
const driver=vi.hoisted(()=>({state:[] as unknown[],refs:[] as {current:unknown}[],stateIndex:0,refIndex:0,report:null as FinalRun|null,reload:vi.fn()}));
vi.mock('react',async()=>({...await vi.importActual<typeof import('react')>('react'),
 useState:(initial:unknown)=>{const index=driver.stateIndex++;if(!(index in driver.state))driver.state[index]=typeof initial==='function'?initial():initial;
  return [driver.state[index],(next:unknown)=>{driver.state[index]=typeof next==='function'?next(driver.state[index]):next;}];},
 useRef:(initial:unknown)=>{const index=driver.refIndex++;return driver.refs[index]??= {current:initial};},useEffect:()=>{}}));
vi.mock('../components/CabinetData',async()=>({...await vi.importActual<typeof import('../components/CabinetData')>('../components/CabinetData'),
 useLoad:()=>({data:driver.report,error:'',reload:driver.reload})}));
import { FinalPreparation } from './FinalPreparation';
import { SourcePrerequisites } from './SourcePrerequisites';
import { operatorApi } from '../services';
let projectId='P';let testIndex=0;
function report():FinalRun{return {projectId,runId:'runtime',reviewRevision:'a'.repeat(64),automaticContextCurrent:true,finalSourceBinding:{runId:'runtime'},
 rows:[{rowId:'r',partNumber:'SKU-A'}],inputColumns:['Name','Description','Manuf Link'].map(fieldName=>({fieldName,selection:'yes',canPropose:true,automation:'S'})),
 finalSourceOptions:{r:{facts:{name:{name:'Name',value:'Reviewed name'},link:{name:'Manuf Link',value:'https://synthetic.example.test/product'}}}}};}
function reportWithImage():FinalRun {
 const current=report();current.finalSourceBinding={runId:current.runId,reviewRevision:current.reviewRevision,decisionDigest:'d'.repeat(64)};
 current.inputColumns!.push({fieldName:'Image',columnIndex:11,selection:'yes',canPropose:true,automation:'S'});
 const asset={filename:'primary.png',role:'PRIMARY_IMAGE',mimeType:'image/png',sha256:'1'.repeat(64),byteSize:1421,validationStatus:'VALID'};
 current.finalSourceOptions!.r!.assets={'server-image-ref':{...asset,decisionIds:[2]}};
 current.reviewTargets={'server-image-ref':{kind:'ASSET',rowId:'r',label:'primary.png',value:asset,canApprove:true,
  photoSelection:{state:'INCLUDED',expectedRevision:current.reviewRevision,excludedByTargetKeys:[],explicitlyExcluded:false}}};
 current.currentDecisions={'server-image-ref':{action:'APPROVE',revisionSha256:current.reviewRevision,decisionId:2,runId:current.runId,targetKey:'server-image-ref'}};
 current.latestDecisionIds={'server-image-ref':2};current.photoSelection={version:'PHOTO_SELECTION_V1',excludedTargetKeys:[],currentActions:[]};return current;
}
type Props={children?:ReactNode;value?:unknown;checked?:boolean;disabled?:boolean;onChange?:(event:{target:{value?:string;checked?:boolean}})=>void;onClick?:()=>void;};
function find(node:ReactNode,type:unknown):Props[]{
 if(Array.isArray(node))return node.flatMap(child=>find(child,type));if(!isValidElement<Props>(node))return [];
 return [...(node.type===type?[node.props]:[]),...find(node.props.children,type)];
}
function freshMount(){driver.state=[];driver.refs=[];driver.stateIndex=0;driver.refIndex=0;}
function setup(){
 const parentReload=vi.fn(()=>{driver.report=null;freshMount();});
 const props={projectId,preparation:{runtimeRunId:'runtime',finalVersionRef:null},onChange:parentReload};
 const render=()=>{driver.stateIndex=0;driver.refIndex=0;return FinalPreparation(props);};
 return {render,parentReload,props};
}
beforeEach(()=>{
 projectId=`P-${++testIndex}`;freshMount();driver.report=report();driver.reload.mockReset();
 const values=new Map<string,string>();vi.stubGlobal('sessionStorage',{getItem:(key:string)=>values.get(key)??null,setItem:(key:string,value:string)=>values.set(key,value),removeItem:(key:string)=>values.delete(key)});
 vi.stubGlobal('fetch',vi.fn());
});
afterEach(()=>{vi.restoreAllMocks();vi.unstubAllGlobals();});
it('preserves user text, checked fact refs and selected values after another prerequisite succeeds and both reports reload',async()=>{
 const {render,parentReload}=setup();let tree=render();
 find(tree,'textarea')[0]!.onChange!({target:{value:'My human Name draft'}});tree=render();
 find(tree,'input')[0]!.onChange!({target:{checked:true}});tree=render();
 find(tree,'select')[0]!.onChange!({target:{value:'0'}});tree=render();
 expect(find(tree,'textarea')[0]!.value).toBe('My human Name draft');expect(find(tree,'input')[0]!.checked).toBe(true);
 // A different source fact approval invokes the real FinalPreparation success callback.
 find(tree,SourcePrerequisites)[0]!.onChange!({target:{}});
 expect(driver.reload).toHaveBeenCalledTimes(1);expect(parentReload).toHaveBeenCalledTimes(1);
 tree=render();expect(find(tree,'button')).toEqual([]);expect(find(tree,'textarea')).toEqual([]);
 driver.report=report();driver.report.finalSourceOptions!.r!.facts!.description={name:'Description',value:'Newly reviewed description fact'};tree=render();
 expect(find(tree,'textarea')[0]!.value).toBe('My human Name draft');expect(find(tree,'input')[0]!.checked).toBe(true);
 expect(find(tree,'select')[0]!.value).toBe('0');
 vi.spyOn(operatorApi,'get').mockResolvedValue({csrfToken:'test-csrf'});
 vi.mocked(fetch).mockResolvedValue(new Response(JSON.stringify({runId:`runtime-release-${'b'.repeat(64)}`})));
 find(tree,'button').at(-1)!.onClick!();await vi.waitFor(()=>expect(fetch).toHaveBeenCalledTimes(1));
 const sent=JSON.parse(String(vi.mocked(fetch).mock.calls[0]![1]!.body));
 expect(sent.choices).toContainEqual({rowId:'r',field:'Name',kind:'TEXT',value:'My human Name draft',refs:['name']});
 expect(sent.choices).toContainEqual({rowId:'r',field:'Manuf Link',kind:'SOURCE',ref:'link'});
});
it.each(['missing','changed'] as const)('keeps text but rejects %s fact refs without remapping or POST',async change=>{
 const {render}=setup();let tree=render();
 find(tree,'textarea')[0]!.onChange!({target:{value:'My human Name draft'}});tree=render();
 find(tree,'input')[0]!.onChange!({target:{checked:true}});tree=render();
 find(tree,SourcePrerequisites)[0]!.onChange!({target:{}});driver.report=report();
 if(change==='missing')delete driver.report.finalSourceOptions!.r!.facts!.name;
 else driver.report.finalSourceOptions!.r!.facts!.name!.value='Changed reviewed fact';
 tree=render();expect(find(tree,'textarea')[0]!.value).toBe('My human Name draft');
 expect(find(tree,'input').every(input=>!input.checked)).toBe(true);
 find(tree,'button').at(-1)!.onClick!();await Promise.resolve();tree=render();
 expect(fetch).not.toHaveBeenCalled();expect(JSON.stringify(tree)).toContain('Факти або вибрані значення змінилися.');
 expect(JSON.stringify(tree)).toContain('Прибрати застарілі вибори');
});
it('does not restore a draft into a different project or runtime',()=>{
 const {render,props}=setup();let tree=render();find(tree,'textarea')[0]!.onChange!({target:{value:'Scoped human draft'}});
 freshMount();props.projectId='other-project';driver.report={...report(),projectId:'other-project'};tree=render();
 expect(find(tree,'textarea')[0]!.value).toBe('');
 freshMount();props.projectId=projectId;props.preparation.runtimeRunId='other-runtime';driver.report={...report(),runId:'other-runtime'};tree=render();
 expect(find(tree,'textarea')[0]!.value).toBe('');
});
it('explicitly removes obsolete references while preserving text and unchanged selected references',()=>{
 const {render}=setup();let tree=render();
 find(tree,'textarea')[0]!.onChange!({target:{value:'My human Name draft'}});tree=render();
 find(tree,'input')[0]!.onChange!({target:{checked:true}});tree=render();
 find(tree,'input')[1]!.onChange!({target:{checked:true}});tree=render();
 find(tree,'select')[0]!.onChange!({target:{value:'0'}});tree=render();
 find(tree,SourcePrerequisites)[0]!.onChange!({target:{}});driver.report=report();delete driver.report.finalSourceOptions!.r!.facts!.name;tree=render();
 expect(find(tree,'input')[0]!.checked).toBe(true);
 find(tree,'button').find(button=>button.children==='Прибрати застарілі вибори')!.onClick!();tree=render();
 expect(find(tree,'textarea')[0]!.value).toBe('My human Name draft');expect(find(tree,'input')[0]!.checked).toBe(true);
 expect(find(tree,'select')[0]!.value).toBe('0');expect(JSON.stringify(tree)).not.toContain('Прибрати застарілі вибори');
});
it('does not reuse a source selection when the same opaque reference now has different reviewed content',async()=>{
 const {render}=setup();let tree=render();find(tree,'select')[0]!.onChange!({target:{value:'0'}});tree=render();
 find(tree,SourcePrerequisites)[0]!.onChange!({target:{}});driver.report=report();driver.report.finalSourceOptions!.r!.facts!.link!.value='Changed retained link';tree=render();
 expect(find(tree,'select')[0]!.value).toBe('');find(tree,'button').at(-1)!.onClick!();await Promise.resolve();
 expect(fetch).not.toHaveBeenCalled();
});
it.each(['empty','older'] as const)('preserves latest memory over %s stored draft with a visible warning when writes fail before approval remounts preparation',stored=>{
 const {render}=setup();let tree=render();
 if(stored==='older'){find(tree,'textarea')[0]!.onChange!({target:{value:'Older stored draft'}});tree=render();}
 vi.spyOn(sessionStorage,'setItem').mockImplementation(()=>{throw new Error('storage full');});
 find(tree,'textarea')[0]!.onChange!({target:{value:'Latest memory draft'}});tree=render();
 find(tree,'input')[0]!.onChange!({target:{checked:true}});tree=render();
 expect(JSON.stringify(tree)).toContain('Не вдалося зберегти чернетку в браузері.');
 find(tree,SourcePrerequisites)[0]!.onChange!({target:{}});driver.report=report();tree=render();
 expect(find(tree,'textarea')[0]!.value).toBe('Latest memory draft');expect(find(tree,'input')[0]!.checked).toBe(true);
 expect(JSON.stringify(tree)).toContain('Не вдалося зберегти чернетку в браузері.');
 expect(fetch).not.toHaveBeenCalled();
});
it.each(['value','proof','missing'] as const)('invalidates an unchanged PHYSICAL selector when actual row preview %s changes',async change=>{
 const physical=()=>{
  const current=report();current.inputColumns!.push({fieldName:'Weight',selection:'yes',canPropose:true,automation:'S'});
  current.physicalFinalChoices=[{rowId:'r',field:'Weight',kind:'PHYSICAL'}];
  Object.assign(current.rows[0]!,{physicalFinalPreview:{status:'REVIEW',values:{Weight:{value:'2',unit:'lb',method:'SOURCE_DECLARED'}},blockingIssues:[],derivation:null,weightDecision:{status:'AUTO_PROPOSED',method:'SOURCE_DECLARED'}},
   physicalMeasurements:{bundleSha256:'a'.repeat(64),proofs:{weight:[{evidenceId:'source-1'}]}}});return current;
 };
 driver.report=physical();const {render}=setup();let tree=render();
 find(tree,'select').at(-1)!.onChange!({target:{value:'0'}});tree=render();expect(find(tree,'select').at(-1)!.value).toBe('0');
 find(tree,SourcePrerequisites)[0]!.onChange!({target:{}});driver.report=physical();
 const row=driver.report.rows[0]! as typeof driver.report.rows[0]&{physicalFinalPreview:{values:{Weight:{value:string}}};physicalMeasurements:{bundleSha256:string}};
 if(change==='value')row.physicalFinalPreview.values.Weight.value='3';else if(change==='proof')row.physicalMeasurements.bundleSha256='b'.repeat(64);
 else delete driver.report.rows[0]!.physicalFinalPreview;
 tree=render();expect(find(tree,'select').at(-1)!.value).toBe('');
 find(tree,'button').at(-1)!.onClick!();await Promise.resolve();expect(fetch).not.toHaveBeenCalled();
});
it('retains a PHYSICAL selection when the actual preview and retained proof remain unchanged',()=>{
 const current=report();current.inputColumns!.push({fieldName:'Weight',selection:'yes',canPropose:true,automation:'S'});
 current.physicalFinalChoices=[{rowId:'r',field:'Weight',kind:'PHYSICAL'}];
 current.rows[0]!.physicalFinalPreview={status:'REVIEW',values:{Weight:{value:'2',unit:'lb',method:'SOURCE_DECLARED'}},blockingIssues:[],derivation:null,weightDecision:{status:'AUTO_PROPOSED'}};
 current.rows[0]!.physicalMeasurements={bundleSha256:'a'.repeat(64),proofs:{weight:[{evidenceId:'source-1'}]}};
 driver.report=current;const {render}=setup();let tree=render();find(tree,'select').at(-1)!.onChange!({target:{value:'0'}});tree=render();
 find(tree,SourcePrerequisites)[0]!.onChange!({target:{}});driver.report=structuredClone(current);tree=render();
 expect(find(tree,'select').at(-1)!.value).toBe('0');expect(JSON.stringify(tree)).not.toContain('Прибрати застарілі вибори');
});
it('shows recognizable Image filenames, starts unselected and sends only the explicitly selected server ref',async()=>{
 driver.report=reportWithImage();const {render}=setup();let tree=render();
 expect(find(tree,'select').at(-1)!.value).toBe('');expect(JSON.stringify(tree)).toContain('primary.png · Основне фото');expect(find(tree,'img')).toEqual([]);
 find(tree,'select').at(-1)!.onChange!({target:{value:'0'}});tree=render();
 vi.spyOn(operatorApi,'get').mockResolvedValue({csrfToken:'test-csrf'});vi.mocked(fetch).mockResolvedValue(new Response(JSON.stringify({runId:`runtime-release-${'b'.repeat(64)}`})));
 find(tree,'button').at(-1)!.onClick!();await vi.waitFor(()=>expect(fetch).toHaveBeenCalledTimes(1));
 expect(JSON.parse(String(vi.mocked(fetch).mock.calls[0]![1]!.body)).choices).toEqual([{rowId:'r',field:'Image',kind:'MEDIA',refs:['server-image-ref']}]);
});
it('preserves unchanged Image drafts but requires explicit re-choice after approved asset metadata changes',()=>{
 driver.report=reportWithImage();const {render}=setup();let tree=render();find(tree,'select').at(-1)!.onChange!({target:{value:'0'}});tree=render();
 find(tree,SourcePrerequisites)[0]!.onChange!({target:{}});driver.report=reportWithImage();tree=render();expect(find(tree,'select').at(-1)!.value).toBe('0');
 find(tree,SourcePrerequisites)[0]!.onChange!({target:{}});driver.report=reportWithImage();driver.report.finalSourceOptions!.r!.assets!['server-image-ref']!.filename='changed.png';
 (driver.report.reviewTargets!['server-image-ref']!.value as Record<string,unknown>).filename='changed.png';tree=render();
 expect(find(tree,'select').at(-1)!.value).toBe('');expect(JSON.stringify(tree)).toContain('Прибрати застарілі вибори');expect(fetch).not.toHaveBeenCalled();
});
it('retries an uncertain final-values body unchanged after current Image approval and bytes change',async()=>{
 driver.report=reportWithImage();const {render}=setup();let tree=render();find(tree,'select').at(-1)!.onChange!({target:{value:'0'}});tree=render();
 vi.spyOn(operatorApi,'get').mockResolvedValue({csrfToken:'test-csrf'});vi.mocked(fetch).mockRejectedValueOnce(new Error('response dropped'));
 find(tree,'button').at(-1)!.onClick!();await vi.waitFor(()=>{expect(fetch).toHaveBeenCalledTimes(1);expect(find(render(),'button').at(-1)!.disabled).toBe(false);});
 const original=vi.mocked(fetch).mock.calls[0]![1]!.body;
 freshMount();driver.report=reportWithImage();driver.report.reviewRevision='b'.repeat(64);driver.report.finalSourceBinding={runId:'runtime',reviewRevision:driver.report.reviewRevision,decisionDigest:'e'.repeat(64)};
 const asset=driver.report.finalSourceOptions!.r!.assets!['server-image-ref']!;asset.sha256='f'.repeat(64);asset.decisionIds=[3];
 const target=driver.report.reviewTargets!['server-image-ref']!;(target.value as Record<string,unknown>).sha256=asset.sha256;target.photoSelection!.expectedRevision=driver.report.reviewRevision;
 driver.report.currentDecisions!['server-image-ref']!.revisionSha256=driver.report.reviewRevision;driver.report.currentDecisions!['server-image-ref']!.decisionId=3;driver.report.latestDecisionIds!['server-image-ref']=3;
 tree=render();vi.mocked(fetch).mockResolvedValue(new Response(JSON.stringify({runId:`runtime-release-${'c'.repeat(64)}`})));
 expect(find(tree,'button').at(-1)!.children).toBe('Повторити підготовку тих самих значень');find(tree,'button').at(-1)!.onClick!();
 await vi.waitFor(()=>expect(fetch).toHaveBeenCalledTimes(2));expect(vi.mocked(fetch).mock.calls[1]![1]!.body).toBe(original);
});
