import { beforeEach, describe, expect, it } from 'vitest';
import { canMarkNotFound, notFoundCommand, pendingNotFound, finishNotFound } from './notFoundCommand';
import type { Row, TablePage } from './types';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { DataTable } from '../components/DataTable';
const values=new Map<string,string>();
beforeEach(()=>{values.clear();Object.defineProperty(globalThis,'sessionStorage',{configurable:true,value:{
 getItem:(k:string)=>values.get(k)??null,setItem:(k:string,v:string)=>values.set(k,v),removeItem:(k:string)=>values.delete(k)}});});
const row=():Row=>({rowId:'runtime-row-2',part:'P',sourceRow:3,rowState:'needsDecision',cells:[],
 canMarkNotFound:true,runtimeRunId:7,notFoundRevision:'a'.repeat(64)});
describe('explicit durable not-found command',()=>{
 it('requires explicit capability and exact numeric runtime/revision',()=>{
  for(const patch of [{canMarkNotFound:false},{canMarkNotFound:undefined},{runtimeRunId:undefined},
   {runtimeRunId:0},{runtimeRunId:1.5},{runtimeRunId:'7'},{notFoundRevision:'v1'}]){
   expect(canMarkNotFound({...row(),...patch} as Row)).toBe(false);
  }
  expect(canMarkNotFound(row())).toBe(true);
 });
 it('UNKNOWN and reload reuse the identical saved ID and body',()=>{
  const original=notFoundCommand('p',row());
  expect(notFoundCommand('p',{...row(),notFoundRevision:'b'.repeat(64)})).toEqual(original);
  expect(pendingNotFound('p',row().rowId)).toEqual(original);
  finishNotFound('p',row().rowId);expect(pendingNotFound('p',row().rowId)).toBeNull();
 });
 it('cannot save a new command without capability',()=>{
  expect(()=>notFoundCommand('p',{...row(),canMarkNotFound:false})).toThrow();expect(values.size).toBe(0);
 });
});

describe('not-found row action',()=>{
 const render=(current:Row,busy:string|null=null)=>renderToStaticMarkup(createElement(DataTable,{
  page:{projectId:'p',projectName:'Fixture',columns:[],rows:[current]} as unknown as TablePage,
  selected:null,focusSelected:false,onSelect:()=>{},onNotFound:()=>{},notFoundBusy:busy}));
 it('renders the explicit row button only with the current server capability',()=>{
  expect(render(row())).toContain('type="button"');
  for(const patch of [{canMarkNotFound:false},{canMarkNotFound:undefined},{runtimeRunId:undefined},
   {notFoundRevision:'stale'}])expect(render({...row(),...patch})).not.toContain('type="button"');
 });
 it('keeps only the saved retry when capability is lost and disables an in-flight command',()=>{
  const saved=notFoundCommand('p',row());
  expect(render({...row(),canMarkNotFound:false})).toContain('type="button"');
  expect(render({...row(),canMarkNotFound:false},row().rowId)).toContain('disabled=""');
  expect(pendingNotFound('p',row().rowId)).toEqual(saved);
  finishNotFound('p',row().rowId);
  expect(render({...row(),canMarkNotFound:false})).not.toContain('type="button"');
 });
});
