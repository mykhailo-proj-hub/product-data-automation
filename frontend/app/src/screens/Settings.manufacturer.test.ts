import { beforeEach,describe,expect,it,vi } from 'vitest';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { SettingsScreen } from './Settings';
const state=vi.hoisted(()=>({view:{} as Record<string,unknown>}));
vi.mock('../components/CabinetData',()=>({
 useLoad:(url:string|null)=>({data:url?.endsWith('/workflow')?state.view:null,error:'',reload:()=>{}}),
 useCommand:()=>({busy:false,uncertain:false,error:'',run:()=>{throw Error('SSR must not send commands');}}),
 LoadNotice:()=>null,CommandNotice:()=>null,
}));
function view(manufacturer:string,resolution:unknown=null){return {
 expected:{},activation:{canPrepare:false,blockers:[]},contextDraft:{questions:manufacturer==='Synthetic Maker'?[]:['MANUFACTURER_CONFLICT'],
 fields:{manufacturer:{value:manufacturer},manufacturerResolution:{value:resolution},sourceUrls:{value:[]},targetMarket:{value:null}},
 columns:[],inputSummary:{manufacturers:{'Synthetic Maker':['row:2']}}}};}
beforeEach(()=>{state.view=view('Synthetic Maker');});
describe('manufacturer confirmation rendered by real SettingsScreen',()=>{
 it('shows both conflicting values and disables apply before explicit resolution',()=>{
  state.view=view('Synthetic Maker Two');const html=renderToStaticMarkup(createElement(SettingsScreen,{projectId:'synthetic'}));
  expect(html).toContain('Підтверджую виробника для цих товарів: Synthetic Maker Two');
  expect(html).toContain('Значення джерела: Synthetic Maker');
  expect(html).toMatch(/<button[^>]*disabled=""[^>]*>Застосувати контекст/);
 });
 it('enables apply for a saved exact explicit resolution',()=>{
  state.view=view('Synthetic Maker Two',{manufacturer:'Synthetic Maker Two',observedManufacturers:['Synthetic Maker','Synthetic Maker Two']});
  const html=renderToStaticMarkup(createElement(SettingsScreen,{projectId:'synthetic'}));
  expect(html).toContain('checked=""');
  expect(html).not.toMatch(/<button[^>]*disabled=""[^>]*>Застосувати контекст/);
 });
 it('does not show a conflict or disable apply for the same source value',()=>{
  const html=renderToStaticMarkup(createElement(SettingsScreen,{projectId:'synthetic'}));
  expect(html).not.toContain('Підтверджую виробника для цих товарів:');
  expect(html).not.toMatch(/<button[^>]*disabled=""[^>]*>Застосувати контекст/);
 });
});
