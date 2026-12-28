import { afterEach,beforeEach,describe,expect,it,vi } from 'vitest';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { DataTable, copyOriginalTarget } from './DataTable';
import type { TablePage } from '../review/types';
const page:TablePage={selection:{groupRef:'g',scopeHash:'s',partRef:'part',runtimeRunId:'synthetic-runtime-1',number:1,count:1,rowCount:1},projectId:'synthetic',projectName:'Контрольний проєкт',asOf:'test',columns:['Name'],decisionsLeft:0,decisionsTotal:0,page:1,pageSize:50,total:2,result:{canCreate:false,reason:'UNVERIFIED'},rows:[
 {rowId:'keeper',sourceRow:2,part:'TEST-001',rowState:'ready',cells:[]},
 {rowId:'copy',sourceRow:3,part:'TEST-001',rowState:'excludedCopy',cells:[],canMarkNotFound:false,canLeaveEmpty:false,copyOfSourceRow:2,copyOfRowId:'keeper',copyOfPage:1}]};
beforeEach(()=>vi.stubGlobal('sessionStorage',{getItem:()=>null}));
afterEach(()=>vi.unstubAllGlobals());
describe('excluded full copy is a read-only row',()=>{
 it('renders the original row link and no value or approval buttons in the copy',()=>{
  const select=vi.fn();const command=vi.fn();
  const html=renderToStaticMarkup(createElement(DataTable,{page,selected:null,focusSelected:false,onSelect:select,onNotFound:command,onLeaveEmpty:command}));
  const copy=html.slice(html.indexOf('id="product-row-copy"'));
  expect(copy).toContain('href="#product-row-keeper"');expect(copy).toContain('рядка 2');
  expect(copy).not.toContain('<button');expect(copy).not.toContain('class="cell ');
  expect(select).not.toHaveBeenCalled();expect(command).not.toHaveBeenCalled();
 });
 // Requirement131: the kept-original link also works when pagination hides its row.
 it('retains the original number and navigation link on a copy-only second page',()=>{
  const later={...page,page:2,total:62,rows:[{...page.rows[1]!,sourceRow:52}]};
  const navigate=vi.fn();
  const html=renderToStaticMarkup(createElement(DataTable,{page:later,selected:null,focusSelected:false,
   onSelect:()=>{},onCopyOriginal:navigate}));
  expect(html).toContain('href="#product-row-keeper"');
  expect(html).toContain('рядка 2');
  expect(html).not.toContain('повна копія іншого рядка');
  expect(html).not.toContain('<button');
  expect(copyOriginalTarget(later.rows[0]!)).toEqual({rowId:'keeper',page:1});
  expect(later.selection).toEqual(page.selection);
 });
 it('accepts only a physical original row and a positive exact page hint',()=>{
  const copy=page.rows[1]!;
  for(const changed of [{copyOfPage:undefined},{copyOfPage:0},{copyOfPage:1.5},
   {copyOfPage:Number.MAX_SAFE_INTEGER+1},{copyOfSourceRow:0},{copyOfRowId:copy.rowId},{rowState:'ready' as const}]){
   expect(copyOriginalTarget({...copy,...changed})).toBeNull();
  }
 });
});
