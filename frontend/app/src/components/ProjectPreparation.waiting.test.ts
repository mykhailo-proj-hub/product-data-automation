import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach,beforeEach,describe,expect,it,vi } from 'vitest';

// Hook-level lifecycle tests, not browser/native acceptance. No DOM dependency.
const driver=vi.hoisted(()=>({
 state:[] as unknown[],deps:[] as unknown[][],stateIndex:0,effectIndex:0,
 effects:[] as (()=>void)[],cleanups:[] as ((()=>void)|undefined)[],
 get:vi.fn(),post:vi.fn(),
}));
vi.mock('react',async()=>{
 const actual=await vi.importActual<typeof import('react')>('react');
 return {...actual,useState:(initial:unknown)=>{
  const index=driver.stateIndex++;if(!(index in driver.state))driver.state[index]=initial;
  return [driver.state[index],(next:unknown)=>{driver.state[index]=typeof next==='function'?next(driver.state[index]):next;}];
 },useEffect:(effect:()=>void|(()=>void),deps:unknown[])=>{
  const index=driver.effectIndex++;const previous=driver.deps[index];
  if(!previous||deps.some((value,i)=>!Object.is(value,previous[i])))driver.effects.push(()=>{
   driver.cleanups[index]?.();const cleanup=effect();driver.cleanups[index]=typeof cleanup==='function'?cleanup:undefined;
  });
  driver.deps[index]=deps;
 }};
});
vi.mock('../services',()=>({operatorApi:{get:driver.get,post:driver.post}}));
import { ApiError } from '../api';
import { ProjectProgress, CollectionStart } from './ProjectPreparation';

const denied='SOURCE_ACCESS_DENIED';
function waiting(manufacturer:string|null='Synthetic Maker Two',reasonCode=denied) {
 return {currentStatus:{manufacturer,waitingReasons:[{reasonCode,workCount:2}]}};
}
const notReady=()=>new ApiError(409,'PROJECT_NOT_READY',{progress:{collected:0,total:1}},'Not ready');
function render(projectId='P') {
 driver.stateIndex=0;driver.effectIndex=0;
 const tree=ProjectProgress({projectId});
 driver.effects.splice(0).forEach(effect=>effect());
 return renderToStaticMarkup(tree);
}
async function flush() {for(let i=0;i<6;i++)await Promise.resolve();}

beforeEach(()=>{
 vi.useFakeTimers();driver.state=[];driver.deps=[];driver.effects=[];driver.cleanups=[];
 driver.stateIndex=0;driver.effectIndex=0;driver.get.mockReset();driver.post.mockReset();
 driver.get.mockImplementation(async(url:string)=>{
  if(url.endsWith('/bridge-parts'))throw notReady();
  if(url.endsWith('/collection'))return waiting();
  throw Error('Unexpected read');
 });
});
afterEach(()=>{
 driver.cleanups.forEach(cleanup=>cleanup?.());vi.useRealTimers();
});

describe('collection waiting diagnostics in actual ProjectProgress',()=>{
 it('shows the bound manufacturer in the exact approved denial sentence without a write',async()=>{
  render();await flush();const html=render();
  expect(html).toContain('Немає дозволу на збір із джерел для виробника Synthetic Maker Two. Зверніться до адміністратора встановлення.');
  expect(html).toContain('Код: SOURCE_ACCESS_DENIED');expect(html).toContain('Завдань: 2');
  expect(html).toContain('<details class="details"><summary>Подробиці</summary><p>Код: SOURCE_ACCESS_DENIED');
  expect(html).not.toContain('<button');expect(driver.post).not.toHaveBeenCalled();
 });
 it('shows pending-reader work as informational without calling it a blocker',async()=>{
  driver.get.mockImplementation(async(url:string)=>{
   if(url.endsWith('/bridge-parts'))throw notReady();
   return waiting('Bound Manufacturer','MATERIAL_READER_PENDING');
  });
  render();await flush();const html=render();
  expect(html).toContain('Частина завдань очікує опрацювання.');
  expect(html).not.toContain('Збір очікує усунення блокування.');
  expect(html).toContain('Код: MATERIAL_READER_PENDING');
  expect(html).not.toContain('Немає дозволу на збір');
 });
 it('escapes manufacturer markup and does not substitute another project manufacturer',async()=>{
  driver.get.mockImplementation(async(url:string)=>{
   if(url.endsWith('/bridge-parts'))throw notReady();
   return waiting('<img src=x onerror=alert(1)>');
  });
  render();await flush();const html=render();
  expect(html).toContain('&lt;img src=x onerror=alert(1)&gt;');
  expect(html).not.toContain('<img');
 });
 it('clears the notice when waiting reasons drain and keeps polling',async()=>{
  let drained=false;
  driver.get.mockImplementation(async(url:string)=>{
   if(url.endsWith('/bridge-parts'))throw notReady();
   return drained?{currentStatus:{manufacturer:'Synthetic Maker Two',waitingReasons:[]}}:waiting();
  });
  render();await flush();expect(render()).toContain('SOURCE_ACCESS_DENIED');
  drained=true;await vi.advanceTimersByTimeAsync(2500);await flush();
  expect(render()).not.toContain('SOURCE_ACCESS_DENIED');
  const before=driver.get.mock.calls.length;await vi.advanceTimersByTimeAsync(2500);
  expect(driver.get.mock.calls.length).toBeGreaterThan(before);expect(driver.post).not.toHaveBeenCalled();
 });
 it('clears stale diagnostics on read failure and tolerates older status responses',async()=>{
  let mode='blocked';
  driver.get.mockImplementation(async(url:string)=>{
   if(url.endsWith('/bridge-parts'))throw notReady();
   if(mode==='failed')throw Error('Synthetic unavailable');
   return mode==='older'?{currentStatus:{executionState:'WAITING_DEPENDENCY'}}:waiting();
  });
  render();await flush();expect(render()).toContain('SOURCE_ACCESS_DENIED');
  mode='failed';await vi.advanceTimersByTimeAsync(2500);await flush();
  expect(render()).not.toContain('SOURCE_ACCESS_DENIED');
  mode='older';await vi.advanceTimersByTimeAsync(2500);await flush();
  expect(render()).not.toContain('SOURCE_ACCESS_DENIED');expect(driver.post).not.toHaveBeenCalled();
 });
 it('clears the notice when the existing readiness path succeeds',async()=>{
  let ready=false;
  driver.get.mockImplementation(async(url:string)=>{
   if(url.endsWith('/bridge-parts'))throw ready
    ?new ApiError(409,'M01_PROJECT_REQUIRED',null,'Legacy project'):notReady();
   if(url.endsWith('/table'))return {projectId:'P',total:1};
   return waiting();
  });
  render();await flush();expect(render()).toContain('SOURCE_ACCESS_DENIED');
  ready=true;await vi.advanceTimersByTimeAsync(2500);await flush();
  const html=render();expect(html).not.toContain('SOURCE_ACCESS_DENIED');
  expect(html).toContain('Дані готові до перевірки');expect(driver.post).not.toHaveBeenCalled();
 });
 it('shows the server-confirmed row count of every part when a multi-part project becomes ready',async()=>{
  driver.get.mockResolvedValue(multipartCatalogue());
  render();await flush();const html=render();
  expect(html).toContain('Частин: 2');
  expect(html).toContain('Частина 1 · Рядків: 30');
  expect(html).toContain('Частина 2 · Рядків: 1');
  expect(html).toContain('Опрацьовано 31 з 31');
  expect(driver.get).toHaveBeenCalledTimes(1);expect(driver.post).not.toHaveBeenCalled();
 });
 it('does not show a part breakdown from a previous project or an invalid catalogue',async()=>{
  driver.get.mockResolvedValue(multipartCatalogue());
  render();await flush();expect(render()).toContain('Частин: 2');
  driver.get.mockResolvedValue({...multipartCatalogue(),projectId:'Q',selectedRowCount:32});
  expect(render('Q')).not.toContain('Частин: 2');
  await flush();expect(render('Q')).not.toContain('Частин: 2');
  expect(driver.post).not.toHaveBeenCalled();
 });
 it('ignores a late collection response belonging to the previous project',async()=>{
  let resolveOld!:(value:unknown)=>void;
  const old=new Promise<unknown>(resolve=>{resolveOld=resolve;});
  driver.get.mockImplementation(async(url:string)=>{
   if(url.endsWith('/bridge-parts'))throw notReady();
   return url.includes('/P/')?old:waiting('Current Manufacturer');
  });
  render('P');await flush();render('Q');await flush();
  expect(render('Q')).toContain('Current Manufacturer');
  resolveOld(waiting('Previous Manufacturer'));await flush();
  const html=render('Q');expect(html).toContain('Current Manufacturer');
  expect(html).not.toContain('Previous Manufacturer');expect(driver.post).not.toHaveBeenCalled();
 });
});


const catalogueInvalid=()=>new ApiError(409,'BRIDGE_PART_CATALOGUE_INVALID',null,'Unavailable catalogue');
const catalogueFallback='Не вдалося перевірити каталог зібраних частин. Перевірте налаштування проєкту.</p><details class="details"><summary>Подробиці</summary><p>Код: BRIDGE_PART_CATALOGUE_INVALID.';
function mismatch(projectId='P',requestManufacturer='Request Maker',installationBaseManufacturer='Installed Maker',basis='ACTIVE_REQUEST') {
 return {projectId,currentStatus:{manufacturer:requestManufacturer,waitingReasons:[]},
  runtimeBaseMismatch:{reasonCode:'M01_RUNTIME_BASE_CONTEXT_MISMATCH',basis,requestManufacturer,installationBaseManufacturer}};
}
function currentCatalogue() {
 return {projectId:'P',asOf:'2026-11-08',groupRef:'g',scopeHash:'s',selectedRowCount:1,partCount:1,
  parts:[{selection:{groupRef:'g',scopeHash:'s',partRef:'part',runtimeRunId:'P-runtime-1',number:1,count:1,rowCount:1},
   firstSourceRow:2,lastSourceRow:2,status:'SUCCEEDED',result:{state:'NO_CURRENT_FINAL'}}],
  coverage:{verifiedPartNumbers:[],writtenPartNumbers:[],emptyVerifiedPartNumbers:[],unwrittenPartNumbers:[1],unresolved:[]}};
}
function multipartCatalogue() {
 const catalogue=currentCatalogue();
 const part=catalogue.parts[0]!;
 return {...catalogue,selectedRowCount:31,partCount:2,parts:[
  {...part,lastSourceRow:31,selection:{...part.selection,count:2,rowCount:30}},
  {...part,firstSourceRow:33,lastSourceRow:33,
   selection:{...part.selection,partRef:'part-2',runtimeRunId:'P-runtime-2',number:2,count:2}},
 ],coverage:{...catalogue.coverage,unwrittenPartNumbers:[1,2]}};
}
function renderStart(projectId='P') {
 driver.stateIndex=0;driver.effectIndex=0;
 const html=renderToStaticMarkup(createElement(CollectionStart,{projectId}));
 driver.effects.splice(0).forEach(effect=>effect());
 return html;
}

describe('exact current installation-base mismatch diagnostics',()=>{
 it('fetches collection after catalogue-invalid and shows both bound manufacturers without a mutation',async()=>{
  driver.get.mockImplementation(async(url:string)=>{
   if(url.endsWith('/bridge-parts'))throw catalogueInvalid();
   return mismatch();
  });
  render();await flush();const html=render();
  expect(html).toContain('Виробник запиту: Request Maker.');
  expect(html).toContain('Виробник базового контексту встановлення: Installed Maker.');
  expect(html).toContain('M01_RUNTIME_BASE_CONTEXT_MISMATCH');
  expect(html).not.toContain('Дані змінилися');expect(html).not.toContain('Дані готові до перевірки');
  expect(driver.post).not.toHaveBeenCalled();
 });
 it.each([
  ['older',{currentStatus:{executionState:'WAITING_DEPENDENCY'}}],
  ['absent',{projectId:'P'}],
  ['foreign',mismatch('OTHER')],
  ['malformed',{projectId:'P',runtimeBaseMismatch:{reasonCode:'M01_RUNTIME_BASE_CONTEXT_MISMATCH'}}],
  ['wrong-code',{...mismatch(),runtimeBaseMismatch:{...mismatch().runtimeBaseMismatch,reasonCode:'UNRECOGNIZED'}}],
 ])('keeps the honest exact catalogue fallback for %s collection data',async(_label,view)=>{
  driver.get.mockImplementation(async(url:string)=>{
   if(url.endsWith('/bridge-parts'))throw catalogueInvalid();
   return view;
  });
  render();await flush();const html=render();
  expect(html).toContain(catalogueFallback);expect(html).not.toContain('Дані змінилися');
  expect(html).not.toContain('Виробник базового контексту встановлення:');
  expect(html).not.toContain('Виробник запиту:');expect(driver.post).not.toHaveBeenCalled();
 });
 it('keeps catalogue fallback when the diagnostic read fails without exposing an exception',async()=>{
  driver.get.mockImplementation(async(url:string)=>{
   if(url.endsWith('/bridge-parts'))throw catalogueInvalid();
   throw Error('PRIVATE_CONTEXT_PATH_AND_BODY_SENTINEL');
  });
  render();await flush();const html=render();
  expect(html).toContain(catalogueFallback);expect(html).not.toContain('Дані змінилися');
  expect(html).not.toContain('PRIVATE_CONTEXT_PATH_AND_BODY_SENTINEL');expect(driver.post).not.toHaveBeenCalled();
 });
 it('escapes both manufacturer strings and labels a prepared candidate honestly',async()=>{
  driver.get.mockImplementation(async(url:string)=>{
   if(url.endsWith('/bridge-parts'))throw notReady();
   return mismatch('P','<img src=x onerror=alert(1)>','<script>installed</script>','PREPARED_TASK');
  });
  render();await flush();const html=render();
  expect(html).toContain('Виробник підготовленого запиту:');
  expect(html).toContain('&lt;img');expect(html).toContain('&lt;script&gt;installed&lt;/script&gt;');
  expect(html).not.toContain('<img');expect(html).not.toContain('<script>');expect(driver.post).not.toHaveBeenCalled();
 });
 it('keeps one diagnostic read in flight and continues polling a verified mismatch',async()=>{
  let finish!:(value:unknown)=>void;const pending=new Promise<unknown>(resolve=>{finish=resolve;});
  driver.get.mockImplementation(async(url:string)=>{
   if(url.endsWith('/bridge-parts'))throw catalogueInvalid();
   return pending;
  });
  render();await flush();await vi.advanceTimersByTimeAsync(7500);
  expect(driver.get.mock.calls.filter(([url])=>String(url).endsWith('/collection'))).toHaveLength(1);
  finish(mismatch());await flush();expect(render()).toContain('Request Maker');
  const before=driver.get.mock.calls.length;await vi.advanceTimersByTimeAsync(2500);await flush();
  expect(driver.get.mock.calls.length).toBeGreaterThan(before);expect(driver.post).not.toHaveBeenCalled();
 });
 it('clears manufacturer names only when an actual catalogue readiness response arrives',async()=>{
  let ready=false;
  driver.get.mockImplementation(async(url:string)=>{
   if(url.endsWith('/bridge-parts')){if(ready)return currentCatalogue();throw catalogueInvalid();}
   return mismatch();
  });
  render();await flush();expect(render()).toContain('Request Maker');ready=true;
  await vi.advanceTimersByTimeAsync(2500);await flush();const html=render();
  expect(html).toContain('Дані готові до перевірки');expect(html).not.toContain('Request Maker');
  expect(html).not.toContain('Installed Maker');expect(driver.post).not.toHaveBeenCalled();
 });
 it('does not adopt a late mismatch belonging to the previous project',async()=>{
  let finish!:(value:unknown)=>void;const pending=new Promise<unknown>(resolve=>{finish=resolve;});
  driver.get.mockImplementation(async(url:string)=>{
   if(url.endsWith('/bridge-parts'))throw catalogueInvalid();
   return url.includes('/P/')?pending:mismatch('Q','Current Request','Current Installed');
  });
  render('P');await flush();render('Q');await flush();expect(render('Q')).toContain('Current Request');
  finish(mismatch('P','Previous Request','Previous Installed'));await flush();const html=render('Q');
  expect(html).toContain('Current Request');expect(html).not.toContain('Previous Request');expect(driver.post).not.toHaveBeenCalled();
 });
 it('shows the pre-admission mismatch instead of Start while retaining a read-only refresh',async()=>{
  driver.get.mockResolvedValue({...mismatch('P','Prepared Maker','Installed Maker','PREPARED_TASK'),
   preparedTask:{taskId:'synthetic-task',taskRevision:1,manifestSha256:'a'.repeat(64)},
   expected:{},activeRequest:null,capabilities:{canAdmit:false,canExecute:false,reasonCodes:['M01_RUNTIME_BASE_CONTEXT_MISMATCH']}});
  renderStart();await flush();const html=renderStart();
  expect(html).toContain('Виробник підготовленого запиту: Prepared Maker.');
  expect(html).toContain('Виробник базового контексту встановлення: Installed Maker.');
  expect(html).toContain('Оновити стан');expect(html).not.toContain('Почати');expect(driver.post).not.toHaveBeenCalled();
 });
});

describe('guidance before the first collection for a new manufacturer',()=>{
 const unavailable=()=>new ApiError(503,'COLLECTION_UNAVAILABLE',{path:'PRIVATE_SENTINEL'},'PRIVATE_SENTINEL');
 it('keeps a failed status read distinct from a proved refusal',async()=>{
  driver.get.mockRejectedValue(unavailable());
  renderStart();await flush();const html=renderStart();
  expect(html).toContain('Повторити читання');expect(html).toContain('адміністратора');
  expect(html).toContain('стан служби');expect(html).toContain('налаштування виробника');
  expect(html).not.toContain('Немає дозволу');expect(html).not.toContain('M01_RUNTIME_BASE_CONTEXT_REQUIRED');
  expect(html).not.toContain('PRIVATE_SENTINEL');expect(html).not.toContain('>Почати<');
  expect(driver.post).not.toHaveBeenCalled();
 });
 it('reports a failed secondary status read while waiting and clears the hint when reading recovers',async()=>{
  driver.get.mockRejectedValueOnce(notReady()).mockRejectedValueOnce(unavailable());
  render();await flush();const html=render();
  expect(html).toContain('стан служби');expect(html).not.toContain('PRIVATE_SENTINEL');
  expect(html).not.toContain('Дані готові до перевірки');
  await vi.advanceTimersByTimeAsync(2500);await flush();const next=render();
  expect(next).not.toContain('стан служби');expect(next).toContain(denied);expect(driver.post).not.toHaveBeenCalled();
 });
 it.each([
  ['M01_RUNTIME_BASE_CONTEXT_REQUIRED','погоджений базовий контекст'],
  ['M01_RUNTIME_CONTEXT_WIDENING','Box Qty'],
 ])('explains %s only when the service has specified it',async(code,tip)=>{
  driver.get.mockRejectedValue(new ApiError(503,code,null,'PRIVATE_SENTINEL'));
  renderStart();await flush();const html=renderStart();
  expect(html).toContain(tip);expect(html).toContain(code);expect(html).toContain('адміністратора');
  expect(html).not.toContain('PRIVATE_SENTINEL');expect(driver.post).not.toHaveBeenCalled();
 });
 it.each(['start','progress'])('offers concrete settings for the reported bridge scope on %s',async(screen)=>{
  const code='BRIDGE_M01_RUNTIME_CONTEXT_WIDENING';
  driver.get.mockImplementation(async(url:string)=>{
   if(url.endsWith('/bridge-parts'))throw catalogueInvalid();
   if(url.includes('/P/'))return {projectId:'P',bridgeFailure:{reasonCode:code}};
   throw catalogueInvalid();
  });
  const draw=screen==='start'?renderStart:render;
  draw();await flush();const html=draw();
  expect(html).toContain(code);expect(html).toContain('бренд');expect(html).toContain('джерел');
  expect(html).toContain('Box Qty');expect(html).toContain('адміністратора');
  draw('Q');await flush();const next=draw('Q');
  expect(next).not.toContain('Box Qty');expect(next).not.toContain(code);
  if(screen==='progress')expect(next).toContain(catalogueFallback);
  expect(driver.post).not.toHaveBeenCalled();
 });
 it('keeps the catalogue error when there is no diagnostic proof',async()=>{
  driver.get.mockRejectedValueOnce(catalogueInvalid()).mockRejectedValueOnce(unavailable());
  render();await flush();const html=render();
  expect(html).toContain(catalogueFallback);expect(html).not.toContain('PRIVATE_SENTINEL');
  expect(html).not.toContain('Box Qty');expect(driver.post).not.toHaveBeenCalled();
 });
});
