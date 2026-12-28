import { createElement,isValidElement } from 'react';
import type { ReactNode } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { beforeEach,expect,it,vi } from 'vitest';
import type { FinalRun } from './finalPreparationLogic';

// A small hook driver exercises explicit UI choices without adding a DOM dependency.
const driver=vi.hoisted(()=>({state:[] as unknown[],deps:[] as unknown[][],stateIndex:0,effectIndex:0,effects:[] as (()=>void)[],
 command:{busy:false,uncertain:false,error:'',run:vi.fn(),retry:vi.fn()}}));
vi.mock('react',async()=>{
 const actual=await vi.importActual<typeof import('react')>('react');
 return {...actual,useState:(initial:unknown)=>{
  const index=driver.stateIndex++;if(!(index in driver.state))driver.state[index]=initial;
  return [driver.state[index],(next:unknown)=>{driver.state[index]=typeof next==='function'?next(driver.state[index]):next;}];
 },useEffect:(effect:()=>void,deps:unknown[])=>{
  const index=driver.effectIndex++;const previous=driver.deps[index];
  if(!previous||deps.some((value,i)=>!Object.is(value,previous[i])))driver.effects.push(effect);
  driver.deps[index]=deps;
 }};
});
vi.mock('../components/CabinetData',async()=>({...await vi.importActual<typeof import('../components/CabinetData')>('../components/CabinetData'),useCommand:()=>driver.command}));
import { SourcePrerequisites } from './SourcePrerequisites';
const sha='a'.repeat(64),revision='b'.repeat(64);
function report():FinalRun {
 const evidence={ref:'evidence',name:'Name',value:'Valve',sourceSha256:sha,excerpt:'Retained SKU-A valve',method:'HTML'};
 return {projectId:'P',runId:'runtime',reviewRevision:revision,rows:[{rowId:'r',partNumber:'SKU-A',sourceReview:{sources:[{targetKey:'source',facts:[]}]}}],
  reviewTargets:{source:{kind:'SOURCE_APPLICABILITY',rowId:'r',label:'source',value:'Retained source',sourceSha256:sha,evidenceRef:'evidence',revisionSha256:revision,canApprove:true,requiresOperatorApproval:true}},
  currentDecisions:{},correctionEvidenceOptions:{r:[evidence]}};
}
type ElementProps={children?:ReactNode;onChange?:(event:{target:{checked?:boolean;value?:string}})=>void;onClick?:()=>void;disabled?:boolean;};
function find(node:ReactNode,type:string):ElementProps[]{
 if(Array.isArray(node))return node.flatMap(child=>find(child,type));
 if(!isValidElement<ElementProps>(node))return [];
 return [...(node.type===type?[node.props]:[]),...find(node.props.children,type)];
}
function setup(){
 const props={projectId:'P',runId:'runtime',run:report() as FinalRun|null,onChange:vi.fn(),onRefresh:vi.fn()};
 function render(){driver.stateIndex=0;driver.effectIndex=0;const tree=SourcePrerequisites(props);const effects=driver.effects.splice(0);effects.forEach(effect=>effect());return tree;}
 render();return {props,render};
}
beforeEach(()=>{
 driver.state=[];driver.deps=[];driver.effects=[];driver.stateIndex=0;driver.effectIndex=0;
 driver.command.busy=false;driver.command.uncertain=false;driver.command.error='';driver.command.run.mockReset();driver.command.retry.mockReset();
});
it('submits only explicit checkbox and user text; 409 clears all proof and requires fresh choices',async()=>{
 const {render,props}=setup();let tree=render();
 expect(driver.command.run).not.toHaveBeenCalled();expect(find(tree,'button').at(-1)!.disabled).toBe(true);
 find(tree,'input')[0]!.onChange!({target:{checked:true}});tree=render();
 find(tree,'textarea')[0]!.onChange!({target:{value:'Retained SKU-A'}});tree=render();
 find(tree,'textarea')[1]!.onChange!({target:{value:'Exact SKU-A variant'}});tree=render();
 expect(find(tree,'button').at(-1)!.disabled).toBe(false);
 driver.command.run.mockImplementation(async()=>{driver.command.error='Дані змінилися. Оновіть сторінку та перевірте налаштування.';return null;});
 find(tree,'button').at(-1)!.onClick!();await Promise.resolve();await Promise.resolve();render();tree=render();
 expect(driver.command.run).toHaveBeenCalledTimes(1);
 const body=driver.command.run.mock.calls[0]![1];
 expect(body.source_applicability).toEqual({exact_item_confirmed:true,locator:'Retained SKU-A',explanation:'Exact SKU-A variant'});
 expect(props.onRefresh).toHaveBeenCalledTimes(1);expect(props.onChange).not.toHaveBeenCalled();
 const html=renderToStaticMarkup(tree);expect(html).toContain('Дані змінилися. Перегляньте докази ще раз.');
 expect(html).not.toContain('checked=""');expect(html).toContain('<textarea maxLength="2000"></textarea>');
 expect(find(tree,'button').at(-1)!.disabled).toBe(true);
 find(tree,'button').at(-1)!.onClick!();expect(driver.command.run).toHaveBeenCalledTimes(1);
});
it('disables proof edits during uncertainty and retries saved command after all targets disappear',async()=>{
 const {render,props}=setup();driver.command.uncertain=true;driver.command.error='Невідомий результат';
 let tree=render();expect(find(tree,'fieldset')[0]!.disabled).toBe(true);
 find(tree,'input')[0]!.onChange!({target:{checked:true}});tree=render();
 expect(renderToStaticMarkup(tree)).not.toContain('checked=""');
 props.run=null;tree=render();
 // CommandNotice lives outside every conditional row/source rendering branch.
 const html=renderToStaticMarkup(tree);expect(html).toContain('Повторити незавершений запит');
 const notice=find(tree,'section')[0]!.children;
 const elements=Array.isArray(notice)?notice:[];
 const commandNotice=elements.find(element=>isValidElement<{onRetry?:()=>void}>(element)&&typeof element.props.onRetry==='function');
 expect(isValidElement(commandNotice)).toBe(true);
 if(isValidElement<{onRetry:()=>void}>(commandNotice)){
  driver.command.retry.mockResolvedValue({decisionId:9});commandNotice.props.onRetry();await Promise.resolve();await Promise.resolve();
 }
 expect(driver.command.retry).toHaveBeenCalledTimes(1);expect(driver.command.run).not.toHaveBeenCalled();expect(props.onChange).toHaveBeenCalledTimes(1);
});
