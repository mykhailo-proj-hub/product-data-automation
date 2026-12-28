import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { expect,it,vi } from 'vitest';

const driver=vi.hoisted(()=>({decision:{action:'APPROVE'} as Record<string,unknown>}));
vi.mock('../components/CabinetData',async()=>{
 const actual=await vi.importActual<typeof import('../components/CabinetData')>('../components/CabinetData');
 return {...actual,useLoad:(url:string)=>({data:url.endsWith('/final')?
  {projectId:'P',runId:'final',reportKind:'FINAL_REVIEW',reviewTargets:{name:{kind:'FINAL_FIELD',label:'Name',value:'Reviewed name',canApprove:true}},currentDecisions:{name:driver.decision}}:
  {projectId:'P',runId:'runtime',reviewRevision:'a'.repeat(64),rows:[],reviewTargets:{},currentDecisions:{}},error:'',reload:vi.fn()})};
});
import { FinalPreparation } from './FinalPreparation';
const render=()=>renderToStaticMarkup(createElement(FinalPreparation,{projectId:'P',preparation:{runtimeRunId:'runtime',finalVersionRef:'final'},onChange:()=>{}}));

it('identifies an agent-approved final value and safely renders its actor ID',()=>{
 driver.decision={action:'APPROVE',actorKind:'AI_AGENT',actorId:'local <worker>'};
 const html=render();
 expect(html).toContain('схвалено агентом');
 expect(html).toContain('local &lt;worker&gt;');
 expect(html).not.toContain('local <worker>');
});
it.each(['HUMAN',undefined])('preserves %s approval text without inferring authority from reviewer',actorKind=>{
 driver.decision={action:'APPROVE',actorKind,reviewer:'AI_AGENT'};
 const html=render();
 expect(html).toContain('Значення погоджено.');
 expect(html).not.toContain('схвалено агентом');
});
it('does not describe an agent rejection as agent approval',()=>{
 driver.decision={action:'REJECT',actorKind:'AI_AGENT',actorId:'worker'};
 expect(render()).not.toContain('схвалено агентом');
});
