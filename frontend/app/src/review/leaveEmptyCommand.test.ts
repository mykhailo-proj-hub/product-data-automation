import { beforeEach, describe, expect, it } from 'vitest';
import { canLeaveEmpty, leaveEmptyCommand, pendingLeaveEmpty, finishLeaveEmpty, LEFT_EMPTY_CONFIRMATION } from './leaveEmptyCommand';
import type { Row, TablePage } from './types';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { DataTable } from '../components/DataTable';
import { ResultSummary } from '../screens/Result';
const values=new Map<string,string>();
beforeEach(()=>{values.clear();Object.defineProperty(globalThis,'sessionStorage',{configurable:true,value:{
 getItem:(k:string)=>values.get(k)??null,setItem:(k:string,v:string)=>values.set(k,v),removeItem:(k:string)=>values.delete(k)}});});
const row=():Row=>({rowId:'runtime-row-2',part:'P',sourceRow:3,rowState:'needsDecision',cells:[],
 rowReason:'DISCOVERY_INCOMPLETE',canLeaveEmpty:true,runtimeRunId:7,leaveEmptyRevision:'a'.repeat(64)});
const render=(current:Row,busy:string|null=null)=>renderToStaticMarkup(createElement(DataTable,{
 page:{projectId:'p',projectName:'Fixture',columns:['Name','Weight'],rows:[current]} as unknown as TablePage,
 selected:null,focusSelected:false,onSelect:()=>{},onLeaveEmpty:()=>{},leaveEmptyBusy:busy}));
describe('explicit durable leave-empty command',()=>{
 it('requires the server capability and a valid numeric runtime and revision',()=>{
  expect(canLeaveEmpty(row())).toBe(true);
  for(const patch of [{canLeaveEmpty:false},{canLeaveEmpty:undefined},{runtimeRunId:undefined},
   {runtimeRunId:0},{runtimeRunId:1.5},{runtimeRunId:'7'},{leaveEmptyRevision:'v1'}]){
   expect(canLeaveEmpty({...row(),...patch} as Row)).toBe(false);
   expect(render({...row(),...patch} as Row)).not.toContain('Лишити рядок порожнім');
  }
  expect(render(row())).toContain('Лишити рядок порожнім');
  expect(LEFT_EMPTY_CONFIRMATION).toBe('У цей рядок нічого не запишеться. Причину буде вказано у звіті.');
 });
 it('keeps the exact body after ambiguity, reload and changed capability; fresh explicit action after finish',()=>{
  const original=leaveEmptyCommand('p',row());
  expect(Object.keys(original).sort()).toEqual(['expectedRevision','requestId','runtimeRunId']);
  expect(leaveEmptyCommand('p',{...row(),canLeaveEmpty:false,leaveEmptyRevision:'b'.repeat(64)})).toEqual(original);
  expect(pendingLeaveEmpty('p',row().rowId)).toEqual(original);
  expect(render({...row(),canLeaveEmpty:false},row().rowId)).toContain('disabled=""');
  expect(render({...row(),canLeaveEmpty:false})).toContain('Перевірити збережене рішення');
  finishLeaveEmpty('p',row().rowId);
  expect(pendingLeaveEmpty('p',row().rowId)).toBeNull();
  expect(()=>leaveEmptyCommand('p',{...row(),canLeaveEmpty:false})).toThrow();
  expect(leaveEmptyCommand('p',row()).requestId).not.toBe(original.requestId);
 });
 it('fails closed on corrupt storage and never saves a new action without capability',()=>{
  expect(()=>leaveEmptyCommand('p',{...row(),canLeaveEmpty:false})).toThrow();
  expect(values.size).toBe(0);
  values.set('cabinet.leave-empty.p.runtime-row-2','{}');
  expect(()=>pendingLeaveEmpty('p',row().rowId)).toThrow();
 });
 it('renders a human summary without selectable cells for a valid resolved row',()=>{
  const html=render({...row(),rowState:'leftEmpty',canLeaveEmpty:false,cells:[{field:'Name',display:'hidden',state:'decide',revision:'v'}]});
  expect(html).toContain('Лишено порожнім');expect(html).toContain('Пошук завершився не повністю');
  expect(html).toContain('colSpan="2"');expect(html).not.toContain('hidden');expect(html).not.toContain('type="button"');
 });
 it('renders all saved receipt report records independently of a live table page',()=>{
  const html=renderToStaticMarkup(createElement(ResultSummary,{receipt:{status:'VERIFIED',written:1,conflicts:[],blocked:null,
   changedAfterWrite:[],receiptRef:'receipt',leftEmptyRows:Array.from({length:61},(_,i)=>({rowId:`r-${i}`,partNumber:`PART-${i}`,
    sourceRow:i+2,reasonCode:'DISCOVERY_INCOMPLETE',reason:'Пошук завершився не повністю.',rowResolutionProof:{action:'ROW_LEAVE_EMPTY'}}))}}));
  expect(html).toContain('PART-0');expect(html).toContain('PART-60');expect(html).toContain('Пошук завершився не повністю.');
  expect(html).toContain('Лишено порожнім');
 });
});
