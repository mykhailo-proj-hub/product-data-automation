import { describe,expect,it } from 'vitest';
import { manufacturerConfirmation } from './manufacturerConfirmation';
const draft={fields:{manufacturer:{value:'Synthetic Maker'},manufacturerResolution:{value:null}},inputSummary:{manufacturers:{'Synthetic Maker':['row:2']}},questions:[]};
describe('explicit manufacturer conflict confirmation',()=>{
 it('requires an explicit decision for one original and a different entered manufacturer',()=>{
  const c=manufacturerConfirmation(draft,{manufacturer:'Synthetic Maker Two'});
  expect(c.required).toBe(true);expect(c.confirmed).toBe(false);
  expect(c.originals).toEqual(['Synthetic Maker']);expect(c.observed).toEqual(['Synthetic Maker','Synthetic Maker Two']);
 });
 it('accepts only the exact explicit manufacturer and complete observed set',()=>{
  const c=manufacturerConfirmation(draft,{manufacturer:'Synthetic Maker Two',manufacturerResolution:{manufacturer:'Synthetic Maker Two',observedManufacturers:['Synthetic Maker','Synthetic Maker Two']}});
  expect(c.required).toBe(true);expect(c.confirmed).toBe(true);
 });
 it('does not invent a conflict for the existing value',()=>{
  const c=manufacturerConfirmation(draft,{manufacturer:'Synthetic Maker'});
  expect(c.required).toBe(false);expect(c.confirmed).toBe(false);
 });
 it('invalidates a previous decision when the entered manufacturer changes',()=>{
  const c=manufacturerConfirmation(draft,{manufacturer:'Third',manufacturerResolution:{manufacturer:'Synthetic Maker Two',observedManufacturers:['Synthetic Maker','Synthetic Maker Two']}});
  expect(c.required).toBe(true);expect(c.confirmed).toBe(false);
 });
 it('explicit uncheck overrides a previously saved resolution',()=>{
  const previous={...draft,fields:{manufacturer:{value:'Synthetic Maker Two'},manufacturerResolution:{value:{manufacturer:'Synthetic Maker Two',observedManufacturers:['Synthetic Maker','Synthetic Maker Two']}}}};
  expect(manufacturerConfirmation(previous,{}).confirmed).toBe(true);
  expect(manufacturerConfirmation(previous,{manufacturerResolution:null}).confirmed).toBe(false);
 });
});
