import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach,beforeEach,describe,expect,it,vi } from 'vitest';
import { ApiError } from '../api';
import { operatorApi } from '../services';
import { CommandNotice,useCommand } from './CabinetData';
import { validateSourceDecisionResponse } from '../screens/sourcePrerequisitesLogic';

const runId='runtime';const url='/v1/operator/runs/runtime/decisions';
const scope='runtime:source-prerequisites';const storageKey=`cabinet.command.${scope}`;
const body={action:'APPROVE',target_key:'source',expected_revision:'a'.repeat(64),expected_decision_id:null,
 idempotency_key:'stable-user-key',reviewer:'LOCAL_OPERATOR',reason:'Explicit user decision',
 source_applicability:{exact_item_confirmed:true,locator:'retained SKU-A',explanation:'Exact SKU-A item'}};
const event={runId,targetKey:'source',action:'APPROVE',revisionSha256:body.expected_revision,idempotencyKey:body.idempotency_key,decisionId:17};
function mount(validate=true){
 let command!:ReturnType<typeof useCommand>;
 function Probe(){command=useCommand(scope,validate?{validateResponse:(result,saved)=>validateSourceDecisionResponse(result,saved,runId)}:{});return createElement(CommandNotice,{command,onRetry:()=>void command.retry()});}
 const html=renderToStaticMarkup(createElement(Probe));return {command,html};
}
beforeEach(()=>{
 const values=new Map<string,string>();
 vi.stubGlobal('sessionStorage',{getItem:(key:string)=>values.get(key)??null,setItem:(key:string,value:string)=>values.set(key,value),removeItem:(key:string)=>values.delete(key)});
 vi.spyOn(operatorApi,'connected','get').mockReturnValue(true);
});
afterEach(()=>{vi.restoreAllMocks();vi.unstubAllGlobals();});
describe('source decision durable command transport',()=>{
 it('retains malformed 2xx exactly, restores it after reload and replays the original proof and revision',async()=>{
  const post=vi.spyOn(operatorApi,'post').mockResolvedValueOnce({...event,targetKey:'wrong'}).mockResolvedValueOnce(event);
  expect(await mount().command.run(url,body)).toBeNull();
  const saved=sessionStorage.getItem(storageKey);expect(JSON.parse(saved!)).toEqual({url,body});
  const reloaded=mount();expect(reloaded.command.uncertain).toBe(true);expect(reloaded.html).toContain('Повторити незавершений запит');
  // No report or target is needed to retry; the persisted request is the authority.
  expect(await reloaded.command.retry()).toEqual(event);
  expect(post.mock.calls).toEqual([[url,body],[url,body]]);expect(sessionStorage.getItem(storageKey)).toBeNull();
 });
 it('serializes double clicks and preserves the body before the first POST',async()=>{
  let resolve!:(value:unknown)=>void;
  const post=vi.spyOn(operatorApi,'post').mockImplementation(()=>{
   expect(JSON.parse(sessionStorage.getItem(storageKey)!)).toEqual({url,body});
   return new Promise(value=>{resolve=value;});
  });
  const {command}=mount();const first=command.run(url,body);
  expect(await command.run(url,{...body,idempotency_key:'second'})).toBeNull();expect(post).toHaveBeenCalledTimes(1);
  resolve(event);expect(await first).toEqual(event);
 });
 it('keeps network uncertainty and cannot replace its body with a fresh command',async()=>{
  const post=vi.spyOn(operatorApi,'post').mockRejectedValueOnce(new Error('dropped response')).mockResolvedValueOnce(event);
  const {command}=mount();await command.run(url,body);
  await command.run(url,{...body,idempotency_key:'new-key',expected_revision:'new-revision'});
  expect(post.mock.calls).toEqual([[url,body],[url,body]]);
 });
 it('clears rejected 409, requires a fresh explicit action and does not retry automatically',async()=>{
  const post=vi.spyOn(operatorApi,'post').mockRejectedValueOnce(new ApiError(409,null,null,'stale'));
  const {command}=mount();expect(await command.run(url,body)).toBeNull();
  expect(sessionStorage.getItem(storageKey)).toBeNull();expect(await command.retry()).toBeNull();expect(post).toHaveBeenCalledTimes(1);
 });
 it('keeps existing callers without a validator unchanged',async()=>{
  vi.spyOn(operatorApi,'post').mockResolvedValueOnce({existing:'response'});
  expect(await mount(false).command.run(url,body)).toEqual({existing:'response'});expect(sessionStorage.getItem(storageKey)).toBeNull();
 });
});
