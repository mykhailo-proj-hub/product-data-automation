
'use strict';

let csrf: string | null = null;

let sessionState = 'idle';

// The template owns these IDs; assertions preserve its existing null/error behavior.
const $=<K extends CabinetElementId>(id: K)=>document.getElementById(id) as CabinetElementById<K>;

const state: CabinetState={
  view:'home',
  projects:[],
  runs:[],
  activity:[],
  run:null,
  rowId:null,
  selectedKey:null,
  tab:'fields',
  search:'',
  exceptions:false,
  maxRows:1,
  projectId:null,
  loadEpoch:0,
  overviewEpoch:0,
  viewEpoch:0,
  decisionInFlight:false,
  launchInFlight:false,
  finalInFlight:false,
  editorChoices:new Map(),
  preparedEmptyGalleries:new Map(),
  editorBinding:null,
  reviewBlockBinding:null,
  openReviewBlocks:new Set()
};

function node<K extends keyof HTMLElementTagNameMap>(tag: K,text?: unknown,cls?: string){
  const el=document.createElement(tag);
  if(text!==undefined)el.textContent=String(text);
  if(cls)el.className=cls;
  return el;
}

function valueText(value: unknown){
  return value && typeof value==='object'?JSON.stringify(value,null,2):String(value??'—');
}

function clear<T extends HTMLElement>(el: T){
  el.replaceChildren();
  return el;
}

function button(text: unknown,handler: (event: MouseEvent) => unknown,cls=''){
  const b=node('button',text,cls);
  b.type='button';
  b.onclick=handler;
  return b;
}

function sourceLink(url: string,label='Відкрити джерело ↗'){
  try{
    const parsed=new URL(url);
    if(parsed.protocol!=='https:' || parsed.username || parsed.password)return null;
    const a=node('a',label);
    a.href=parsed.href;
    a.target='_blank';
    a.rel='noopener noreferrer';
    return a;
  }
  catch{
    return null;
  }
}

const statusNames: Record<string, string>={
  WAITING_FOR_APPROVAL:'Очікує перевірки',
  RUNNING:'Обробка триває',
  QUEUED:'У черзі',
  SUCCEEDED:'Оброблено',
  FAILED:'Помилка обробки',
  REVIEW:'Потрібна перевірка',
  OMITTED:'Залишено порожнім',
  HOLD:'Конфлікт / блокування',
  PASS:'Перевірки пройдені',
  READY:'Готово',
  ACCEPTED:'Автоматично прийнято',
  EXCLUDED:'Не включено у фінальну версію',
  SUPPORTED_CURRENT:'Поточний доказ',
  CONFLICT:'Суперечливі докази',
  MISSING:'Підтверджувальних даних не знайдено',
  STOPPED:'Зупинено',
  CANCELLED:'Скасовано',
  CURRENT:'Чинне рішення',
  STALE_EVIDENCE:'Застарілі докази',
  SUPERSEDED:'Замінено',
  VALID:'Файл перевірено',
  ELIGIBLE:'Перевірки експорту пройдені',
  PREPARED:'Готовий до запуску',
  EXACT:'Точний збіг Part #',
  RESOLVED:'Докази узгоджено',
  PRESERVED:'Значення збережено'
};

const actionNames: Record<string, string>={
  APPROVE:'Погодити',
  REJECT:'Відхилити дані',
  CORRECT:'Запропонувати виправлення',
  STOP:'Заборонити використання',
  FAMILY_ONLY:'Лише серія'
};

function badge(status: string){
  const good=['PASS','ACCEPTED','SUPPORTED_CURRENT','SUCCEEDED','VALID','ELIGIBLE','PREPARED','READY','APPROVE'].includes(status),bad=['HOLD','CONFLICT','FAILED','STOPPED','REJECT','STOP'].includes(status);
  return node('span',statusNames[status]||actionNames[status]||status||'Невідомо','badge '+(['OMITTED','EXCLUDED'].includes(status)?'':good?'good':bad?'bad':'warn'));
}

const reasonNames: Record<string, string>={
  SOURCE_ACCESS_DENIED:'Немає дозволу на читання цього ресурсу',

  OPERATOR_REVIEW_REQUIRED:'Потрібне рішення оператора',
  EVIDENCE_REQUIRES_RESOLUTION:'Потрібно уточнити докази',
  STALE_CONTEXT:'Правила проєкту змінилися — потрібен новий запуск',
  UNRESOLVED_EVIDENCE_CONFLICT:'Джерела суперечать одне одному',
  FINAL_APPROVAL_REQUIRED:'Потрібне окреме погодження кінцевого значення',
  NO_SOURCE:'Немає придатного джерела',
  MISSING_EVIDENCE:'Немає достатніх доказів',
  IDENTITY_REVIEW_REQUIRED:'Потрібно підтвердити точний товар',
  DIRECT_NET_NO_FALLBACK:'Є придатна вага товару; оцінка не потрібна',
  WEIGHT_BASIS_UNVERIFIED:'Уточніть: вага товару чи пакування',
  ESTIMATE_EXCEEDS_OR_OVERLAPS_GROSS:'Оцінка перетинає або перевищує вагу з пакуванням',
  SOLD_UNIT_UNRESOLVED:'Одиницю продажу ще не визначено',
  INFERRED_SINGLE_PRODUCT:'Одиницю продажу визначено як один товар (Each)',
  INFERRED_COMMERCIAL_FORM:'Одиницю продажу визначено за формою продажу в джерелах',
  SOURCE_BACKED_PROPOSAL:'Одиницю продажу визначено за даними джерела',
  POSITIONAL_GROUP_PROOF_REQUIRED:'Потрібен груповий доказ і зіставлення колонок',
  ACCESSORIES_CANONICAL_PROOF_REQUIRED:'Потрібні повні перевірені докази комплектності та аксесуарів',
  BOX_QTY_PRESERVE_SCOPE:'Кількість у коробці зберігається з входу',
  PHYSICAL_SOURCE_CONFLICT:'Суперечність джерел ваги або габаритів',
  LEGACY_HTML_TEXT_BOUNDARY_UNSAFE:'У старому джерелі могли зникнути межі значень; зберіть джерело повторно',
  HTML_BOUNDARY_PROOF_INVALID:'Неможливо перевірити старе джерело; зберіть його повторно',
  AUTOMATIC_ACCEPTED:'Автоматично прийняте значення',
  AUTOMATIC_VALIDATED_VALUE:'Значення перевірено за правилами проєкту',
  VALID_OPTIONAL_ABSENCE:'Для цього необов’язкового поля дозволено порожнє значення',
  INPUT_PRESERVED:'Значення замовника збережено',
  PROJECT_FIELD_EXCLUDED:'Параметр виключено правилами проєкту; погодження не потрібне',
  NO_SAFE_CANDIDATES:'Немає безпечних кандидатів',
  PROJECT_CONTEXT_UNAVAILABLE:'Погоджений контекст недоступний',
  INPUT_NOT_VALIDATED:'Вхідні рядки не перевірені',
  CONTEXT_NOT_APPROVED:'Контекст проєкту не погоджений',
  RUNTIME_DISABLED:'Запуск у цьому середовищі вимкнений'
};

const scopeNames: Record<string, string>={
  EXACT_VARIANT:'Точний товар і варіант',
  EXACT_PRODUCT:'Точний товар',
  FAMILY:'Лише сімейство',
  FAMILY_SERIES:'Дані для серії товарів; відповідність саме цьому варіанту не підтверджена',
  SERIES:'Лише серія',
  FAMILY_ONLY:'Лише серія',
  UNKNOWN:'Застосовність не визначено',
  EXACT:'Точний збіг Part #'
};

const kindNames: Record<string, string>={
  SOURCE_APPLICABILITY:'Відповідність офіційного документа',
  SOURCE_FACT:'Характеристика зі збереженого документа',
  CORRECTION:'Пропозиція виправлення',
  FIELD:'Поле джерела',
  FINAL_FIELD:'Кінцеве значення',
  ASSET:'Фото або документ',
  PDF_CELL:'Клітинка PDF',
  PDF_SOURCE:'Застосовність PDF',
  IDENTITY:'Ідентифікація товару',
  RUN:'Весь запуск',
  ROW:'Товар',
  ACCESSORIES:'Аксесуари',
  VARIANT_FIELD:'Групування варіантів'
};

function reasonLabel(value?: string | null){
  if(!value)return '';
  return reasonNames[value]||(/^[A-Z][A-Z0-9_,]+$/.test(value)?'Потрібна перевірка — деталі у діагностиці.':value);
}

function scopeLabel(value: string){
  return scopeNames[value]||value;
}

function kindLabel(value: string){
  return kindNames[value]||value;
}

const assetRoleNames: Record<string, string>={
  PRIMARY_IMAGE:'Головне фото',
  ADDITIONAL_IMAGE:'Додаткове фото',
  GALLERY_IMAGE:'Фото галереї',
  IMAGE:'Фото',
  PDF:'PDF-документ',
  DATASHEET:'Технічний PDF',
  SpecificationSheet:'Специфікація',
  ManualsTutorials:'Інструкція / посібник'
};

function assetRoleLabel(value: string){
  return assetRoleNames[value]||value;
}

function diagnostic(label: string,data: unknown){
  const d=node('details');
  d.append(node('summary',label),node('pre',JSON.stringify(data,null,2)));
  return d;
}

function notice(text: unknown,type=''){
  return node('div',text,'notice '+type);
}

function message(text: string,type=''){
  clear($('message'));
  if(text)$('message').append(node('div',text,'notice message '+type));
}

function readStored<K extends keyof PendingRequests>(key: K): PendingRequests[K] | null{
  try{
    // Storage is a replay snapshot, not newly validated input.
    return JSON.parse(sessionStorage.getItem('operator-'+key)||'null') as PendingRequests[K] | null;
  }
  catch{
    return null;
  }
}

function storePending(key: keyof PendingRequests,value: unknown){
  if(value)sessionStorage.setItem('operator-'+key,JSON.stringify(value));
  else sessionStorage.removeItem('operator-'+key);
}

let pendingDecision=readStored('decision'),pendingLaunch=readStored('launch'),pendingFinal=readStored('final');

let pendingBrandRules=readStored('brand-rules'),brandRulesInFlight=false;

const brandRulesEditors=new Map<string, BrandRulesEditor>();

function uuid(){
  if(crypto.randomUUID)return crypto.randomUUID();
  const bytes=crypto.getRandomValues(new Uint8Array(16));
  bytes[6]=(bytes[6]&15)|64;
  bytes[8]=(bytes[8]&63)|128;
  const h=[...bytes].map(x=>x.toString(16).padStart(2,'0')).join('');
  return `${h.slice(0,8)}-${h.slice(8,12)}-${h.slice(12,16)}-${h.slice(16,20)}-${h.slice(20)}`;
}

function decisionId(){
  return 'ui-'+uuid();
}

class ApiError extends Error{
  declare status: number;
  constructor(status: number,text: string){
    super(text);
    this.status=status;
  }
}

// Caller-selected read-model assertions do not add runtime validation.
async function api<T = unknown>(url: string,options: RequestInit = {
}){
  const response=await fetch(url,{
    credentials:'same-origin',
    ...options
  }
  );
  if(!response.ok){
    let text: unknown=await response.text();
    try{
      text=(JSON.parse(text as string) as { detail?: unknown }).detail||text;
    }
    catch{
    }
    throw new ApiError(response.status,typeof text==='string'?text:JSON.stringify(text) as string);
  }
  return response.json() as Promise<T>;
}

function post<T = unknown>(url: string,body: unknown){
  if(sessionState!=='ready'||!csrf)return Promise.reject(new ApiError(503,'Сесію ще не підключено. Повторіть підключення.'));
  return api<T>(url,{
    method:'POST',
    headers:{
      'Content-Type':'application/json',
      'X-CSRF-Token':csrf
    },
    body:JSON.stringify(body)
  }
  ).catch(error=>{
    if(error instanceof ApiError&&[401,403].includes(error.status)){
      csrf=null;
      sessionState='error';
      state.projects=[];
      $('decision-dialog').close();
      render();
    }
    throw error;
  }
  );
}

function hasMutation(){
  return state.decisionInFlight||state.launchInFlight||state.finalInFlight||brandRulesInFlight||workflowBusy();
}

function pendingBanner(container: HTMLElement){
  if(pendingDecision){
    const n=notice('Результат попереднього рішення ще не підтверджено. Повтор надішле збережені дію, значення, причину й оператора для звіту '+pendingDecision.runId+'. Зміни у формі не входять до повтору.','warn');
    n.append(node('div',undefined,'actions'));
    (n.lastChild as HTMLElement).append(button('Повторити те саме рішення',()=>retryDecision(),'small'));
    container.append(n);
  }
  if(pendingFinal){
    const n=notice('Збереження кінцевої версії не підтверджене. Збережено точний склад попереднього запиту.','warn');
    n.append(button('Повторити збереження',()=>saveFinal(true),'small'));
    container.append(n);
  }
}

function head(title: string,subtitle: string){
  const h=node('div',undefined,'page-head');
  const t=node('div');
  t.append(node('div','PRODUCT DATA / ЛОКАЛЬНИЙ ПІЛОТ','eyebrow'),node('h1',title),node('p',subtitle,'muted'));
  h.append(t);
  return h;
}

let currentRoute=CabinetNavigation.parse(location.hash);
let navigationEpoch=0;
let lastLocation='';
const workingDrafts=new Set<string>();
let finalDraftDirty=false;
let decisionDraftDirty=false;

function routeFromState(): CabinetRoute {
  return CabinetNavigation.normalize({view:state.view,run:currentRoute.run,row:state.rowId||null,key:state.selectedKey,field:currentRoute.field,tab:state.tab,q:state.search,exceptions:state.exceptions});
}

function writeRoute(route: CabinetRoute,mode: 'push'|'replace'){
  const hash=CabinetNavigation.serialize(route);
  lastLocation=hash;
  if(location.hash!==hash)history[mode==='push'?'pushState':'replaceState'](null,'',hash);
}

function syncRoute(){
  if(state.view==='review'&&state.run?.runId===currentRoute.run){
    currentRoute=routeFromState();
    writeRoute(currentRoute,'replace');
  }
  renderBreadcrumbs();
}

function renderBreadcrumbs(){
  const crumb=clear($('crumb')),items: Array<[string,Partial<CabinetRoute>|null]>=[];
  items.push(['Робочий простір',{view:'home'}]);
  const labels: Record<string,string>={home:'Огляд проєктів',activity:'Активність',review:'Перевірка товарів',context:'Контекст і правила'};
  if(state.view!=='review'||!state.run){items.push([labels[state.view]||labels.home,null]);}
  else{
    const run=state.run;
    items.push(['Активність',{view:'activity'}]);
    if(run.reportKind==='FINAL_REVIEW'&&run.sourceBinding?.runId)items.push(['Джерела · '+run.sourceBinding.runId,{view:'review',run:run.sourceBinding.runId,tab:'fields',row:null,key:null,field:null}]);
    items.push([(run.reportKind==='FINAL_REVIEW'?'Кінцева версія · ':'Запуск · ')+run.runId,{view:'review',run:run.runId,tab:'fields',row:null,key:null,field:null}]);
    const row=run.rows.find(r=>r.rowId===state.rowId);
    if(row)items.push([row.partNumber||row.rowId,{...routeFromState(),tab:'fields',key:null,field:null}]);
    const tabNames: Record<string,string>={final:'Кінцеві значення',history:'Історія рішень',export:'Готовність експорту'};
    const target=state.selectedKey&&run.reviewTargets[state.selectedKey];
    items.push([tabNames[state.tab]||(currentRoute.field?fieldLabel(currentRoute.field):target?target.label:'Поля та докази'),null]);
  }
  const list=node('ol');
  for(const [i,[label,route]] of items.entries()){
    const li=node('li');
    if(route&&i<items.length-1){
      const link=node('a',label);link.href=CabinetNavigation.serialize(route);
      link.onclick=e=>{if(e.button!==0||e.ctrlKey||e.metaKey||e.shiftKey||e.altKey)return;e.preventDefault();void navigate(route);};
      li.append(link);
    }else{const span=node('span',label);span.setAttribute('aria-current','page');li.append(span);}
    list.append(li);
  }
  crumb.append(list);
}

function showDraftStorageWarning(){
  const host=document.getElementById('draft-storage-warning');
  if(host&&CabinetDrafts.storageFailed()){
    host.textContent='Чернетки не вдалося зберегти у сховищі цієї вкладки. Зміни утримуються в пам’яті; закриття або оновлення сторінки може їх втратити.';
    host.className='notice warn';
  }
}

async function navigate(patch: Partial<CabinetRoute>,mode: 'push'|'replace'|'history'='push',refresh=false){
  captureDecisionDraft();
  if($('decision-dialog').open&&!state.decisionInFlight)$('decision-dialog').close();
  const route=CabinetNavigation.normalize({...currentRoute,...patch});
  const previousRun=state.run?.runId===route.run?state.run:null;
  const epoch=++navigationEpoch;
  ++state.loadEpoch;
  state.viewEpoch++;
  currentRoute=route;
  writeRoute(route,mode==='push'?'push':'replace');
  state.view=route.view;state.tab=route.tab;state.rowId=route.row;state.selectedKey=route.key;state.search=route.q;state.exceptions=route.exceptions;
  for(const b of document.querySelectorAll<HTMLElement>('[data-view]'))b.classList.toggle('active',b.dataset.view===route.view);
  if(route.view!=='review'){render();return;}
  if(!route.run){state.run=null;render();return;}
  if(!refresh&&state.run?.runId===route.run){validateRouteSelection();render();return;}
  state.run=null;
  state.editorBinding=null;
  finalDraftDirty=false;
  renderBreadcrumbs();
  $('content').replaceChildren(node('div','Завантажую товари та докази…','load-skeleton'));
  try{
    const run=await api<CabinetRun>('/v1/operator/runs/'+encodeURIComponent(route.run));
    if(epoch!==navigationEpoch||state.view!=='review')return;
    state.run=run;
    if(refresh&&mode!=='history'&&previousRun&&previousRun.reviewRevision!==run.reviewRevision){
      state.selectedKey=null;currentRoute.field=null;
      state.reviewBlockBinding=null;state.reviewBlockInitialized=undefined;state.openReviewBlocks=new Set();
      message('Докази змінилися. Відкрито перше доступне поле; перевірте актуальні дані ще раз.','warn');
    }
    validateRouteSelection();
    render();
  }catch(error){
    if(epoch!==navigationEpoch)return;
    state.run=null;
    render();
    message('Звіт недоступний: '+(error as Error).message,'bad');
  }
}

function selectReviewField(key: string|null,field: string){
  captureDecisionDraft();
  ++navigationEpoch;++state.loadEpoch;++state.viewEpoch;
  state.selectedKey=key;
  currentRoute=CabinetNavigation.normalize({...currentRoute,key,field});
  writeRoute(currentRoute,'push');
  renderBreadcrumbs();
}

function validateRouteSelection(){
  const run=state.run!;
  let missing=false;
  if(!run.rows.some(r=>r.rowId===state.rowId)){missing=!!state.rowId;state.rowId=run.rows[0]?.rowId||null;}
  const row=run.rows.find(r=>r.rowId===state.rowId);
  const blocks=row?reviewBlocks(run,row):[];
  if(currentRoute.field&&!blocks.some(b=>b.name===currentRoute.field)){missing=true;currentRoute.field=null;}
  const entries=blocks.flatMap(b=>b.entries);
  const active=blocks.find(b=>b.name===currentRoute.field);
  if(active&&!state.selectedKey)state.selectedKey=active.entries[0]?.[0]||null;
  if(!(active&&!active.entries.length)&&!entries.some(([key])=>key===state.selectedKey)){
    missing=missing||!!state.selectedKey;
    state.selectedKey=entries.find(([,t])=>!['RUN','ROW'].includes(t.kind))?.[0]||entries[0]?.[0]||null;
  }
  const targetBlock=blocks.find(b=>b.entries.some(([key])=>key===state.selectedKey));
  if(targetBlock)currentRoute.field=targetBlock.name;
  if(missing)message('Збережений товар або поле вже недоступні. Показано доступний товар і поле; шлях оновлено.','warn');
}

function draftDescription(record: CabinetDraftRecord){
  const run=state.run?.runId===record.owner?state.run:null;
  if(record.kind==='brand')return 'Правила брендування · проєкт '+record.owner;
  if(record.kind==='decision'){
    const id=record.identity as ReturnType<typeof decisionIdentity>,target=run?.reviewTargets[id.targetKey];
    const row=run?.rows.find(r=>r.rowId===target?.rowId),scope=(record.data as {scope?:Record<string,unknown>}).scope;
    return ['Рішення',typeof scope?.partNumber==='string'?scope.partNumber:row?.partNumber||target?.rowId||record.owner,typeof scope?.field==='string'?scope.field:target?fieldLabel(target.fieldName||target.label)||target.label:id.targetKey,actionNames[id.action]||id.action].join(' · ');
  }
  const data=record.data as {choices?: FinalChoice[]},rows=[...new Set((Array.isArray(data.choices)?data.choices:[]).filter(c=>c&&typeof c==='object').map(c=>run?.rows.find(r=>r.rowId===c.rowId)?.partNumber||c.rowId))];
  return 'Кінцеві значення · '+record.owner+' · '+rows.join(', ');
}
function readableDraftPreview(record: CabinetDraftRecord){
  const preview=node('details',undefined,'draft-preview');preview.append(node('summary','Переглянути зміст чернетки'));
  if(record.kind==='final'){
    const data=record.data as {choices?: FinalChoice[]};
    if(Array.isArray(data.choices))for(const choice of data.choices){
      if(!choice||typeof choice!=='object')continue;
      const run=state.run?.runId===record.owner?state.run:null,row=run?.rows.find(r=>r.rowId===choice.rowId);
      const facts={...run?.finalSourceOptions?.[choice.rowId]?.facts,...run?.finalSourceOptions?.[choice.rowId]?.corrections},assets=run?.finalSourceOptions?.[choice.rowId]?.assets||{};
      const value=choice.value??choice.reason??(choice.ref?facts[choice.ref]?.value:undefined)??(Array.isArray(choice.refs)?choice.refs.map(ref=>assets[ref]?.filename||facts[ref]?.value||'Обране джерело').join('; '):undefined)??choice.kind;
      preview.append(node('p',(row?.partNumber||choice.rowId)+' · '+fieldLabel(choice.field),'draft-label'),renderReviewValue(choice.field,value));
    }
  }else{
    const data=record.data as Record<string,unknown>,labels: Record<string,string>=record.kind==='brand'?{aliasesText:'Назви для очищення',guardsText:'Назви для перевірки',reviewer:'Оператор',reason:'Пояснення'}:{reviewer:'Оператор',reason:'Причина рішення',correction:'Пропоноване значення',pdfUnit:'Одиниця PDF'};
    for(const [key,label]of Object.entries(labels))if(typeof data[key]==='string'&&data[key])preview.append(node('p',label,'draft-label'),node('div',data[key],'draft-value'));
    const correction=data.correctionForm as CorrectionFormDraft|null;
    if(correction?.parameter)preview.append(node('p','Параметр характеристики','draft-label'),node('div',correction.parameter,'draft-value'));
    const mapping=data.pdfMapping as {fieldName?:string;columnIndex?:number}|null;
    if(record.kind==='decision'&&mapping)preview.append(node('p','Зіставлення PDF','draft-label'),node('div',fieldLabel(mapping.fieldName||'')+' · колонка '+mapping.columnIndex,'draft-value'));
  }
  return preview;
}

function draftPanel(container: HTMLElement,record: CabinetDraftRecord,status: 'available'|'working'|'stale',restore: ()=>unknown,discard: ()=>unknown,locked=false){
  const panel=notice(status==='stale'?'Чернетка застаріла: звіт, рішення або контекст змінилися. Вона доступна для читання; застосувати її до поточних даних не можна.':status==='working'?'Незбережені зміни утримуються у цій вкладці й переживають оновлення сторінки. Це локальна чернетка, не постійно збережена версія.':'Є локальна чернетка цієї вкладки. Відновіть її після перевірки актуальних даних або відкиньте. Вона переживає оновлення сторінки, але не є постійно збереженою версією.','warn');
  panel.append(node('p','Чернетка зберігається лише у цій вкладці; закриття вкладки видалить її.','tiny draft-retention'));
  panel.dataset.draftKind=record.kind;panel.dataset.draftStatus=status;
  const title=node('strong',draftDescription(record),'draft-title');panel.prepend(title);
  if(record.updatedAt&&Number.isFinite(Date.parse(record.updatedAt)))panel.append(node('p','Оновлено у цій вкладці: '+new Date(record.updatedAt).toLocaleString('uk-UA'),'tiny muted'));
  panel.append(readableDraftPreview(record));
  if(status==='available'){
    const b=button('Відновити чернетку',restore,'small');b.dataset.action='restore-draft';b.disabled=locked;panel.append(b);
  }
  const discardButton=button('Відкинути чернетку',discard,'small');discardButton.dataset.action='discard-draft';discardButton.disabled=locked;panel.append(discardButton);
  panel.append(diagnostic('Технічні дані чернетки',record.data));
  container.append(panel);
}

function finalDraftIdentity(run: CabinetRun){return structuredClone(run.finalSourceBinding);}
function unresolvedFinalDraft(run: CabinetRun){
  const record=CabinetDrafts.get('final',run.runId,finalDraftIdentity(run));
  return !!record&&!workingDrafts.has(CabinetDrafts.key(record))&&validFinalDraft(record,run);
}
function markFinalDraft(){
  const run=state.run;
  if(!run?.finalSourceBinding||pendingFinal||unresolvedFinalDraft(run))return;
  for(const [key,marker] of state.preparedEmptyGalleries)if(JSON.stringify(state.editorChoices.get(key))!==marker)state.preparedEmptyGalleries.delete(key);
  const record: CabinetDraftRecord={kind:'final',owner:run.runId,identity:finalDraftIdentity(run),data:{choices:[...state.editorChoices.values()],preparedEmptyGalleries:[...state.preparedEmptyGalleries]}};
  finalDraftDirty=true;
  workingDrafts.add(CabinetDrafts.key(record));
  CabinetDrafts.put(record);
  const host=document.getElementById('final-drafts');if(host){clear(host);renderFinalDrafts(host,run);}
  showDraftStorageWarning();
}
function validFinalDraft(record: CabinetDraftRecord,run: CabinetRun){
  if(CabinetDrafts.canonical(record.identity)!==CabinetDrafts.canonical(run.finalSourceBinding))return false;
  const data=record.data as {choices?: FinalChoice[];preparedEmptyGalleries?: Array<[string,string]>};
  if(!data||!Array.isArray(data.choices)||!Array.isArray(data.preparedEmptyGalleries))return false;
  const trusted=new Map(initialChoices(run).map(c=>[c.rowId+'|'+c.field,c]));
  const seen=new Set<string>();
  for(const c of data.choices){
    if(!c||typeof c.rowId!=='string'||typeof c.field!=='string'||typeof c.kind!=='string')return false;
    const row=run.rows.find(r=>r.rowId===c.rowId),key=c.rowId+'|'+c.field;
    if(!row||seen.has(key)||!editableFields(run,row).includes(c.field))return false;
    seen.add(key);
    if(!['SOURCE','TEXT','MEDIA','TAXONOMY','EMPTY','MISSING_PHOTO','PHYSICAL','ACCESSORIES','AUTOMATIC','BRAND','CORRECTION','SPECIFICATION'].includes(c.kind)&&CabinetDrafts.canonical(c)!==CabinetDrafts.canonical(trusted.get(key)))return false;
    const opts=run.finalSourceOptions?.[c.rowId],facts=opts?.facts||{},assets=opts?.assets||{},corrections=opts?.corrections||{};
    if(c.kind==='SPECIFICATION'&&(c.field!=='Specification'||c.base_sha256!==row.specificationDraft?.baseSha256||!Array.isArray(c.replacements)||c.replacements.some(r=>!row.specificationDraft?.items.some(i=>i.parameterKey===r.parameter_key)||corrections[r.correction_ref]?.name!=='Specification')))return false;
    if(c.kind==='SOURCE'&&c.ref&&facts[c.ref]?.name!==c.field)return false;
    if(c.kind==='CORRECTION'&&c.ref&&corrections[c.ref]?.name!==c.field)return false;
    if(photoChoiceUnavailable(run,c))return false;
    if(c.refs&&(!Array.isArray(c.refs)||c.refs.some(ref=>typeof ref!=='string'||!(c.kind==='MEDIA'?assets[ref]:facts[ref]||corrections[ref]))))return false;
    for(const prop of ['draftTransformation','mediaPreparation'] as const)if(c[prop]!==undefined&&CabinetDrafts.canonical(c[prop])!==CabinetDrafts.canonical(trusted.get(key)?.[prop]))return false;
    for(const prop of ['value','catalogId','reason','ref'] as const)if(c[prop]!==undefined&&typeof c[prop]!=='string')return false;
    if(c.roles!==undefined&&(!Array.isArray(c.roles)||c.roles.some(x=>!['SpecificationSheet','ManualsTutorials'].includes(x))))return false;
    if(c.searchComplete!==undefined&&typeof c.searchComplete!=='boolean')return false;
  }
  const markerKeys=new Set<string>();
  for(const entry of data.preparedEmptyGalleries){
    if(!Array.isArray(entry)||entry.length!==2||typeof entry[0]!=='string'||typeof entry[1]!=='string'||markerKeys.has(entry[0]))return false;
    markerKeys.add(entry[0]);
    const c=data.choices.find(c=>c.rowId+'|'+c.field===entry[0]);
    if(!c||JSON.stringify(c)!==entry[1]||JSON.stringify(trusted.get(entry[0]))!==entry[1]||c.kind!=='MEDIA'||c.field!=='Images'||c.refs?.length!==0||run.automaticFieldPolicies?.Images?.requirement!=='CONDITIONAL'||!c.mediaPreparation?.inputRefs?.length)return false;
  }
  return true;
}
function applyFinalDraft(record: CabinetDraftRecord,run: CabinetRun){
  if(!validFinalDraft(record,run))return false;
  const data=record.data as {choices: FinalChoice[];preparedEmptyGalleries: Array<[string,string]>};
  state.editorChoices=new Map(data.choices.map(c=>[c.rowId+'|'+c.field,structuredClone(c)]));
  state.preparedEmptyGalleries=new Map(data.preparedEmptyGalleries);
  finalDraftDirty=true;
  workingDrafts.add(CabinetDrafts.key(record));
  return true;
}
function renderFinalDrafts(container: HTMLElement,run: CabinetRun){
  if(pendingFinal)return;
  for(const record of CabinetDrafts.list('final',run.runId)){
    const valid=validFinalDraft(record,run),working=valid&&workingDrafts.has(CabinetDrafts.key(record));
    draftPanel(container,record,!valid?'stale':working?'working':'available',async()=>{
      const epoch=navigationEpoch+1;
      await loadRun(run.runId);
      if(epoch!==navigationEpoch)return;
      const fresh=state.run;
      if(fresh?.runId===run.runId&&state.view==='review'){
        initEditor(fresh);
        if(!pendingFinal&&!pendingDecision&&!pendingLaunch&&applyFinalDraft(record,fresh))render();
        else{render();message('Чернетку не відновлено: перевірте актуальність звіту та попередніх запитів.','warn');}
      }
    },()=>{
      CabinetDrafts.remove(record);workingDrafts.delete(CabinetDrafts.key(record));
      if(valid){state.editorBinding=null;finalDraftDirty=false;initEditor(run);}
      render();
    },hasMutation()||!!pendingFinal||!!pendingDecision||!!pendingLaunch);
  }
}
function clearFinalDraft(pending: PendingFinal){
  const record=CabinetDrafts.get('final',pending.runId,pending.body.source);
  if(record){CabinetDrafts.remove(record);workingDrafts.delete(CabinetDrafts.key(record));}
  finalDraftDirty=false;
}

function decisionIdentity(d: DialogContext){return {runId:d.runId,reviewRevision:d.revision,targetKey:d.key,action:d.action,latestDecisionId:d.latestId};}
function validDecisionDraft(record: CabinetDraftRecord,d: DialogContext){
  const data=record.data as {reviewer?:unknown;reason?:unknown;correction?:unknown;correctionForm?:CorrectionFormDraft|null;pdfMapping?:{fieldName?:unknown;columnIndex?:unknown}|null;pdfUnit?:unknown};
  if(CabinetDrafts.canonical(record.identity)!==CabinetDrafts.canonical(decisionIdentity(d))||!targetActions(d.target).some(([action])=>action===d.action)||!data||!['reviewer','reason','correction','pdfUnit'].every(k=>typeof (data as Record<string,unknown>)[k]==='string'))return false;
  if(data.correctionForm&&!['parameter','evidenceRef','support','applicability','locator'].every(key=>typeof (data.correctionForm as unknown as Record<string,unknown>)[key]==='string'))return false;
  if(data.pdfMapping&&!d.target.mappingOptions?.some(o=>o.fieldName===data.pdfMapping!.fieldName&&o.columnIndex===data.pdfMapping!.columnIndex))return false;
  const field=data.pdfMapping?.fieldName,units=field==='Weight'?['lb','kg','g']:['Length','Width','Height'].includes(String(field))?['in','cm','mm']:[];
  return data.pdfUnit===''||units.includes(String(data.pdfUnit));
}
function unresolvedDecisionDraft(){
  if(!dialogContext||decisionDraftDirty)return false;
  const record=CabinetDrafts.get('decision',dialogContext.runId,decisionIdentity(dialogContext));
  return !!record&&validDecisionDraft(record,dialogContext);
}
function captureDecisionDraft(){
  if(!decisionDraftDirty||!dialogContext||pendingDecision)return;
  const d=dialogContext,option=d.target.mappingOptions?.[Number($('pdf-field').value)];
  const row=state.run?.runId===d.runId?state.run.rows.find(r=>r.rowId===d.target.rowId):null;
  const scope={partNumber:row?.partNumber||d.target.rowId||'Увесь запуск',field:fieldLabel(d.target.fieldName||d.target.label)||kindLabel(d.target.kind)};
  CabinetDrafts.put({kind:'decision',owner:d.runId,identity:decisionIdentity(d),data:{scope,reviewer:localOperator,reason:operatorActionReason(d.action),correction:$('corrected-value').value,pdfMapping:option?{fieldName:option.fieldName,columnIndex:option.columnIndex}:null,pdfUnit:$('pdf-unit').value,correctionForm:correctionFormDraft()}});
  renderDecisionDrafts();
  showDraftStorageWarning();
}
function decisionDraftsFor(d: DialogContext){return CabinetDrafts.list('decision',d.runId).filter(record=>{
  const id=record.identity as ReturnType<typeof decisionIdentity>;
  return id.targetKey===d.key&&id.action===d.action;
});}
function renderDecisionDrafts(){
  const container=document.getElementById('decision-draft');if(!container||!dialogContext)return;
  clear(container);
  const d=dialogContext;
  for(const record of decisionDraftsFor(d)){
    const data=record.data as {reviewer: string;reason: string;correction: string;pdfMapping?: {fieldName: string;columnIndex: number}|null;pdfUnit: string};
    const valid=validDecisionDraft(record,d);
    draftPanel(container,record,!valid?'stale':decisionDraftDirty?'working':'available',()=>restoreDecisionDraft(record),()=>{CabinetDrafts.remove(record);decisionDraftDirty=false;openDecision(d.key,d.action);},hasMutation()||!!pendingDecision||!!pendingFinal||!!pendingLaunch);
  }
}
async function restoreDecisionDraft(record: CabinetDraftRecord){
  if(hasMutation()||pendingDecision||pendingFinal||pendingLaunch)return;
  const id=record.identity as ReturnType<typeof decisionIdentity>,data=record.data as {reviewer:string;reason:string;correction:string;pdfMapping?:{fieldName:string;columnIndex:number}|null;pdfUnit:string;correctionForm?:CorrectionFormDraft};
  decisionDraftDirty=false;
  const epoch=navigationEpoch+1;
  await loadRun(record.owner);
  if(epoch!==navigationEpoch||state.view!=='review')return;
  if(state.run?.runId!==record.owner||!state.run.reviewTargets[id.targetKey])return;
  if(!targetActions(state.run.reviewTargets[id.targetKey]).some(([action])=>action===id.action))return;
  openDecision(id.targetKey,id.action);
  const d=dialogContext;
  if(!d||!validDecisionDraft(record,d))return;
  if(data.pdfMapping){
    const index=d.target.mappingOptions?.findIndex(o=>o.fieldName===data.pdfMapping!.fieldName&&o.columnIndex===data.pdfMapping!.columnIndex);
    if(index===undefined||index<0)return;
    $('pdf-field').value=String(index);
  }
  $('corrected-value').value=data.correction;
  updatePdfUnit();
  if([...$('pdf-unit').options].some(o=>o.value===data.pdfUnit&&!o.disabled))$('pdf-unit').value=data.pdfUnit;
  $('exact-confirm').checked=false;
  restoreCorrectionForm(data.correctionForm);
  decisionDraftDirty=true;
  syncDecisionPresentation();
  const container=document.getElementById('decision-draft');
  if(container){clear(container);draftPanel(container,record,'working',()=>{},()=>{CabinetDrafts.remove(record);decisionDraftDirty=false;openDecision(id.targetKey,id.action);});}
}
function renderRunDecisionDrafts(container: HTMLElement,run: CabinetRun){
  if(pendingDecision||$('decision-dialog').open)return;
  for(const record of CabinetDrafts.list('decision',run.runId)){
    const id=record.identity as ReturnType<typeof decisionIdentity>;
    const target=run.reviewTargets[id.targetKey];
    const valid=!!target&&validDecisionDraft(record,{runId:run.runId,revision:targetRevision(run,target),key:id.targetKey,action:id.action,latestId:run.latestDecisionIds?.[id.targetKey]??null,target});
    draftPanel(container,record,valid?'available':'stale',()=>restoreDecisionDraft(record),()=>{CabinetDrafts.remove(record);render();},hasMutation()||!!pendingDecision||!!pendingFinal||!!pendingLaunch);
  }
}
function clearDecisionDraft(pending: PendingDecision){
  const identity={runId:pending.runId,reviewRevision:pending.body.expected_revision,targetKey:pending.body.target_key,action:pending.body.action,latestDecisionId:pending.body.expected_decision_id};
  const record=CabinetDrafts.get('decision',pending.runId,identity);
  if(record)CabinetDrafts.remove(record);
  decisionDraftDirty=false;
}

function brandIdentity(projectId: string,e: BrandRulesEditor){return {projectId,revision:e.data!.active.revision,contextSha256:e.data!.contextSha256};}
function validBrandDraft(record: CabinetDraftRecord,projectId: string,e: BrandRulesEditor){
  const data=record.data as Record<string,unknown>;
  return CabinetDrafts.canonical(record.identity)===CabinetDrafts.canonical(brandIdentity(projectId,e))&&!!data&&['aliasesText','guardsText','reviewer','reason'].every(k=>typeof data[k]==='string');
}
function unresolvedBrandDraft(projectId: string,e: BrandRulesEditor){
  const record=CabinetDrafts.get('brand',projectId,brandIdentity(projectId,e));
  return !!record&&!workingDrafts.has(CabinetDrafts.key(record))&&validBrandDraft(record,projectId,e);
}
function markBrandDraft(projectId: string,e: BrandRulesEditor){
  if(!e.data||pendingBrandRules||unresolvedBrandDraft(projectId,e))return;
  e.dirty=true;
  const record: CabinetDraftRecord={kind:'brand',owner:projectId,identity:brandIdentity(projectId,e),data:{aliasesText:e.aliasesText,guardsText:e.guardsText,reviewer:e.reviewer,reason:e.reason}};
  workingDrafts.add(CabinetDrafts.key(record));CabinetDrafts.put(record);
  const host=document.getElementById('brand-drafts-'+projectId);if(host){clear(host);renderBrandDrafts(host,projectId,e);}
  showDraftStorageWarning();
}
function applyBrandDraft(record: CabinetDraftRecord,projectId: string,e: BrandRulesEditor){
  const data=record.data as Record<string,unknown>;
  if(!validBrandDraft(record,projectId,e))return false;
  e.aliasesText=data.aliasesText as string;e.guardsText=data.guardsText as string;e.reviewer=data.reviewer as string;e.reason=data.reason as string;e.confirmed=false;e.dirty=true;
  workingDrafts.add(CabinetDrafts.key(record));return true;
}
function renderBrandDrafts(container: HTMLElement,projectId: string,e: BrandRulesEditor){
  for(const record of CabinetDrafts.list('brand',projectId)){
    const valid=validBrandDraft(record,projectId,e);
    draftPanel(container,record,!valid?'stale':workingDrafts.has(CabinetDrafts.key(record))?'working':'available',async()=>{
      e.reloadConfirmed=true;
      const epoch=navigationEpoch;
      await loadBrandRules(projectId);
      if(epoch!==navigationEpoch||state.view!=='context')return;
      const fresh=brandRulesEditors.get(projectId);
      if(fresh?.data&&!pendingBrandRules){applyBrandDraft(record,projectId,fresh);render();}
    },()=>{
      CabinetDrafts.remove(record);workingDrafts.delete(CabinetDrafts.key(record));
      if(valid){e.reloadConfirmed=true;void loadBrandRules(projectId);}else render();
    },hasMutation()||!!pendingBrandRules);
  }
}
function clearBrandDraft(pending: PendingBrandRules){
  const record=CabinetDrafts.get('brand',pending.projectId,{projectId:pending.projectId,revision:pending.body.expected_revision,contextSha256:pending.body.expected_context_sha256});
  if(record){CabinetDrafts.remove(record);workingDrafts.delete(CabinetDrafts.key(record));}
}

function setView(view: string){void navigate({view});}
document.querySelectorAll<HTMLElement>('[data-view]').forEach(b=>b.onclick=()=>setView(b.dataset.view!));
async function applyLocation(mode: 'replace'|'history'){
  const issue=CabinetNavigation.problem(location.hash),route=CabinetNavigation.parse(location.hash),epoch=navigationEpoch+1;
  await navigate(route,mode,true);
  if(issue&&epoch===navigationEpoch)message(issue,'warn');
}
function restoreLocation(){
  if(sessionState!=='ready')return;
  if(location.hash===lastLocation)return;
  void applyLocation('history');
}
window.addEventListener('popstate',restoreLocation);
window.addEventListener('hashchange',restoreLocation);
window.addEventListener('beforeunload',event=>{
  captureDecisionDraft();
  if(CabinetDrafts.hasDrafts()){event.preventDefault();event.returnValue='';}
});

function render(){
  const scrollX=window.scrollX,scrollY=window.scrollY;
  showDraftStorageWarning();
  const content=clear($('content'));
  if(sessionState!=='ready'){
    renderSession(content);
    return;
  }
  if(state.view==='home')renderHome(content);
  else if(state.view==='activity')renderActivity(content);
  else if(state.view==='context')renderContext(content);
  else renderReview(content);
  syncRoute();
  window.scrollTo({left:scrollX,top:scrollY,behavior:'instant'});
}

async function refreshOverview(){
  if(sessionState!=='ready')return;
  const epoch=state.viewEpoch,requestEpoch=++state.overviewEpoch;
  // Each endpoint owns its read-model contract; this preserves the existing array-only guard.
  const results=await Promise.allSettled([api<CabinetProject[]>('/v1/operator/projects'),api<CabinetRunSummary[]>('/v1/operator/runs'),api<CabinetActivity[]>('/v1/operator/activity')]);
  if(requestEpoch!==state.overviewEpoch)return;
  const keys: Array<'projects' | 'runs' | 'activity'>=['projects','runs','activity'];
  let errors: string[]=[];
  results.forEach((r,i)=>{
    if(r.status==='fulfilled')(state as Record<typeof keys[number], Array<CabinetProject | CabinetRunSummary | CabinetActivity>>)[keys[i]]=Array.isArray(r.value)?r.value:[];
    else{
      (state as Record<typeof keys[number], Array<CabinetProject | CabinetRunSummary | CabinetActivity>>)[keys[i]]=[];
      errors.push(keys[i]);
    }
  }
  );
  if(!state.projectId&&state.projects.length)state.projectId=state.projects[0].projectId;
  if(epoch===state.viewEpoch&&state.view!=='review')render();
  if(errors.length)message('Частина даних недоступна: '+errors.join(', ')+'. Недоступні дії не означають готовності проєкту.','warn');
}

function renderHome(content: HTMLElement){
  const waiting=state.activity.filter(a=>a.status==='WAITING_FOR_APPROVAL');
  const h=head('Усе для перевірки — в одному місці',waiting.length?'Є результати, які очікують перевірки. Відкрийте потрібний звіт, щоб продовжити роботу.':'Оберіть підготовлений проєкт, запустіть збір доказів і перевірте результат.');
  h.append(button('Оновити',()=>refreshOverview().catch(e=>message((e as Error).message,'bad'))));
  content.append(h);
  CabinetIntake.mount(content,{post,get:<T>(url:string)=>api<T>(url,{headers:csrf?{'X-CSRF-Token':csrf}:{}})});
  if(waiting.length){
    const continuation=node('section',undefined,'card stack review-continuation');
    continuation.append(node('h2','Продовжити перевірку'),node('p','Оберіть збережений результат. Новий запуск для цього не потрібен.','muted'));
    for(const a of waiting){
      const open=button('Відкрити перевірку · '+(a.projectId||'Проєкт')+' · '+a.runId,()=>loadRun(a.runId),'small');
      open.dataset.action='continue-review';
      open.dataset.runId=a.runId;
      continuation.append(open);
    }
    content.append(continuation);
  }
  const metrics=node('div',undefined,'metric-grid');
  for(const [label,count,note]of [['Підготовлені проєкти',state.projects.filter(p=>p.ready).length,'Контекст і вхідні дані перевірені'],['Очікують перевірки',state.activity.filter(a=>a.status==='WAITING_FOR_APPROVAL').length,'Погодження лише вручну'],['Звіти запусків',state.runs.length,'Збережені результати та версії']]){
    const m=node('div',undefined,'card metric');
    m.append(node('div',label,'tiny muted'),node('strong',count),node('span',note));
    metrics.append(m);
  }
  content.append(metrics);
  const grid=node('div',undefined,'grid-two'),left=node('section',undefined,'card stack'),right=node('section',undefined,'card');
  left.append(node('h2','Підготовлений проєкт'),node('p','Нині доступний пілот на 1–30 рядків. Довільний імпорт файлів ще не підключено.','tiny muted'));
  if(!state.projects.length)left.append(empty('Немає доступного проєкту','Перевірте підготовку входу та затверджений контекст.'));
  for(const p of state.projects){
    const pc=node('div',undefined,'project-card'+(p.projectId===state.projectId?' selected':''));
    const b=button('',()=>{
      state.projectId=p.projectId;
      render();
    },'project-button');
    b.append(node('div',p.projectId+' · '+(p.manufacturer||'Виробник не вказаний')),badge(p.ready?'PREPARED':'HOLD'));
    pc.append(b,node('p',p.contextSummary||'Погоджений контекст недоступний.','muted'));
    if(!p.ready)pc.append(node('p','Запуск недоступний · '+reasonLabel(p.reasonCode||'Підготовку не підтверджено'),'tiny'));
    left.append(pc);
  }
  const p=state.projects.find(p=>p.projectId===state.projectId);
  const limit=node('input');
  limit.type='number';
  limit.min='1';
  limit.max=String(Math.min(30,p?.maxRows||30));
  limit.value=String(state.maxRows);
  limit.id='launch-count';
  limit.oninput=()=>state.maxRows=Number(limit.value);
  const lab=node('label','Скільки рядків обробити?');
  lab.htmlFor=limit.id;
  left.append(lab,limit,node('p',p?'Перевірено вхідних рядків: '+p.validatedRowCount+' · максимум пілота: '+Math.min(30,p.maxRows||30):'Запуск недоступний без підготовленого проєкту.','tiny muted'));
  const launch=button('Почати новий запуск',()=>launchRun(false),'primary');
  launch.disabled=!p?.ready||!!pendingLaunch||hasMutation();
  left.append(launch);
  if(pendingLaunch){
    const n=notice('Попередній запуск: '+pendingLaunch.body.projectId+' · '+pendingLaunch.body.maxRows+' ряд. Результат ще не підтверджено.','warn');
    n.append(node('div',undefined,'actions'));
    (n.lastChild as HTMLElement).append(button('Повторити той самий запуск',()=>launchRun(true),'small'));
    left.append(n);
  }
  left.append(node('p','Новий запуск збирає докази. Він не погоджує джерела, кінцеві значення чи експорт.','tiny muted'));
  right.append(node('h2','Як проходить робота'));
  const steps=node('ol',undefined,'step-list');
  for(const [i,title,body]of [[1,'Зібрати докази','Лише підготовлений вхід і чинний погоджений контекст.'],[2,'Перевірити джерела','Точний SKU, характеристики, фото та PDF — кожен об’єкт окремо.'],[3,'Сформувати кінцеву версію','Оберіть факти та файли у формі, потім погодьте нову версію.'],[4,'Перевірити готовність експорту','Пакет не створюється автоматично після натискання «Погодити».']]){
    const li=node('li');
    const t=node('div');
    t.append(node('strong',title),node('p',body));
    li.append(node('span',i,'step-index'),t);
    steps.append(li);
  }
  right.append(steps,notice('Цей маршрут збирає докази без AI. Жодних платних запитів, змін Google Sheets або автоматичних погоджень.'));
  grid.append(left,right);
  content.append(grid);
  const recent=node('section',undefined,'card top-gap');
  recent.append(node('div',undefined,'row spread'));
  (recent.firstChild as HTMLElement).append(node('h2','Останні запуски'),button('Уся активність →',()=>setView('activity'),'link'));
  renderActivityItems(recent,state.activity.slice(0,3));
  content.append(recent);
}

function empty(title: string,body: string){
  const el=node('div',undefined,'empty');
  el.append(node('strong',title),node('p',body));
  return el;
}

async function launchRun(retry: boolean){
  if(state.launchInFlight)return;
  if(pendingDecision||pendingFinal){
    message('Спочатку з’ясуйте результат попереднього збереження.','warn');
    return;
  }
  try{
    if(!retry){
      if(pendingLaunch)throw new Error('Повторіть попередній запуск.');
      const p=state.projects.find(p=>p.projectId===state.projectId);
      const maxRows=Number($('launch-count')?.value);
      if(!p?.ready||!Number.isInteger(maxRows)||maxRows<1||maxRows>Math.min(30,p.maxRows||30,p.validatedRowCount||0))throw new Error('Оберіть ціле число рядків у межах доступного пілота.');
      const next={
        body:{
          projectId:p.projectId,
          maxRows,
          requestId:uuid()
        }
      }
      ;
      storePending('launch',next);
      pendingLaunch=next;
    }
    if(!pendingLaunch)return;
    state.launchInFlight=true;
    render();
    const result=await post<LaunchResult>('/v1/operator/launch',pendingLaunch.body);
    storePending('launch',null);
    pendingLaunch=null;
    message('Запуск прийнято'+(result.replayed?' · повтор повернув наявний запуск.':'.')+' Погодження оператора ще потрібне.');
    await refreshOverview();
    setView('activity');
  }
  catch(e){
    if(e instanceof ApiError&&e.status<500&&![401,403].includes(e.status)){
      storePending('launch',null);
      pendingLaunch=null;
    }
    message('Запуск не підтверджено: '+(e as Error).message+(pendingLaunch?' Повторіть той самий збережений запит.':''),'bad');
  }
  finally{
    state.launchInFlight=false;
    render();
  }
}

function renderActivity(content: HTMLElement){
  const h=head('Активність запусків','Результати зберігаються між перезапусками. Зупинка перевірки стану не скасовує збір доказів.');
  h.append(button('Оновити',()=>refreshOverview().catch(e=>message((e as Error).message,'bad'))));
  content.append(h);
  const card=node('section',undefined,'card');
  renderActivityItems(card,state.activity);
  content.append(card);
  const reports=node('section',undefined,'card top-gap');
  reports.append(node('h2','Збережені звіти та кінцеві версії'));
  for(const r of state.runs){
    const line=node('div',undefined,'activity-item');
    const text=node('div');
    text.append(node('strong',r.projectId+' · '+r.runId),node('p',(r.rowCount??'?')+' ряд. · '+(r.gate||'Перевірка'),'muted'),badge(r.status));
    line.append(text,button('Відкрити перевірку',()=>loadRun(r.runId),'small'));
    reports.append(line);
  }
  if(!state.runs.length)reports.append(empty('Звітів ще немає','Вони з’являться після завершення збору доказів.'));
  content.append(reports);
}

function renderActivityItems(container: HTMLElement,items: CabinetActivity[]){
  if(!items.length){
    container.append(empty('Активних запусків немає','Почніть із підготовленого проєкту або оновіть дані.'));
    return;
  }
  for(const a of items){
    const item=node('div',undefined,'activity-item');
    const text=node('div');
    text.append(node('strong',(a.projectId||'Проєкт')+' · '+(a.runId||'Створюється звіт')),node('p',reasonLabel(a.reasonCode||a.errorCode)||'Збір доказів і перевірка стану','muted'),badge(a.status));
    const counts=node('div',undefined,'runtime-counts');
    for(const [key,label]of [['SUCCEEDED','Оброблено'],['FAILED','Помилок'],['RUNNING','У роботі'],['QUEUED','У черзі'],['CANCELLED','Скасовано']]){
      const count=a.rowCounts?.[key]??a.rowCounts?.[key.toLowerCase()];
      if(count!==undefined)counts.append(node('span',label+': '+count));
    }
    text.append(counts);
    item.append(text);
    const acts=node('div',undefined,'stack');
    if(a.runId&&a.status==='WAITING_FOR_APPROVAL'||state.runs.some(r=>r.runId===a.runId))acts.append(button('Перевірити товари',()=>loadRun(a.runId),'small'));
    acts.append(button('Оновити стан',async()=>{
      try{
        const fresh=await api<CabinetActivity>('/v1/operator/runtime/'+encodeURIComponent(a.adapterRunId));
        const i=state.activity.findIndex(x=>x.adapterRunId===a.adapterRunId);
        if(i>=0)state.activity[i]=fresh;
        if(['activity','home'].includes(state.view))render();
      }
      catch(e){
        message((e as Error).message,'bad');
      }
    },'small'));
    item.append(acts);
    container.append(item);
  }
}

function renderContext(content: HTMLElement){

  const h=head('Контекст і правила','Налаштуйте очищення текстів один раз для всіх рядків проєкту. Технічні факти та погоджений контекст не змінюються.');

  h.append(button('Оновити список проєктів',()=>loadBrandProjects()));
  content.append(h);

  const projects=state.brandProjects||state.projects;

  if(!projects.length)content.append(empty('Немає підготовленого проєкту','Спочатку потрібен погоджений контекст проєкту.'));

  for(const p of projects){
    const c=node('section',undefined,'card top-gap');
    c.append(node('h2',p.projectId+' · '+(p.manufacturer||'Виробник не вказаний')),node('p',p.contextSummary||'Погоджений контекст проєкту','context-card top-gap'));
    const e=brandRulesEditors.get(p.projectId);
    if(e)renderBrandRules(c,p,e);
    else{
      c.append(button('Налаштувати брендування текстів',()=>loadBrandRules(p.projectId),'primary top-gap'));
      if(CabinetDrafts.list('brand',p.projectId).length){
        const epoch=navigationEpoch;
        void Promise.resolve().then(()=>{
          if(epoch===navigationEpoch&&state.view==='context'&&!brandRulesEditors.has(p.projectId))void loadBrandRules(p.projectId);
        });
      }
    }
    content.append(c);
  }

  content.append(notice('Ці правила не редагують Brand Name, Brand, Manuf Link, Keywords, фото або PDF. Погодження списку назв не погоджує товарні факти чи експорт.','warn'));

  content.append(node('p','Загальний погоджений контекст проєкту залишається лише для читання. Редактор вище змінює тільки правила очищення текстів.','tiny muted top-gap'));
  const contextReadOnly=button('Редагування контексту недоступне',()=>{
  }
  );
  contextReadOnly.disabled=true;
  content.append(contextReadOnly);

}

async function loadBrandProjects(){
  try{
    const projects=await api<CabinetProject[]>('/v1/operator/text-brand-projects');
    state.brandProjects=projects;
    if(state.view==='context')render();
  }
  catch(e){
    message('Не вдалося оновити проєкти: '+(e as Error).message,'bad');
  }
}

function brandRulesUrl(projectId: string){
  return '/v1/operator/projects/'+encodeURIComponent(projectId)+'/text-brand-rules';
}

function splitBrandLines(value: unknown){
  return [...new Set(String(value).split(/\r?\n/).map(x=>x.trim()).filter(Boolean))];
}

async function loadBrandRules(projectId: string){

  const previous=brandRulesEditors.get(projectId);
  if(previous?.loading||brandRulesInFlight)return;

  if(previous?.dirty&&!previous.reloadConfirmed){
    previous.showReloadConfirm=true;
    if(state.view==='context')render();
    return;
  }

  const entry={
    loading:true
  } as BrandRulesEditor
  ;
  brandRulesEditors.set(projectId,entry);
  if(state.view==='context')render();

  try{
    const data=await api<BrandRulesData>(brandRulesUrl(projectId));
    if(brandRulesEditors.get(projectId)!==entry)return;
    const extra=(data.active.guardedNames||[]).filter(x=>!(data.fixedGuards||[]).includes(x));
    Object.assign(entry,{
      loading:false,
      data,
      aliasesText:(data.active.aliases||[]).join('\n'),
      guardsText:extra.join('\n'),
      reviewer:'operator',
      reason:'',
      confirmed:false,
      dirty:false,
      error:null
    }
    );
    const working=CabinetDrafts.get('brand',projectId,brandIdentity(projectId,entry));
    if(working&&workingDrafts.has(CabinetDrafts.key(working)))applyBrandDraft(working,projectId,entry);
  }

  catch(e){
    entry.loading=false;
    entry.error='Не вдалося завантажити правила: '+(e as Error).message;
  }

  if(state.view==='context')render();

}

function addBrandCandidate(projectId: string,name: string,guarded: boolean){
  const e=brandRulesEditors.get(projectId);
  if(!e?.data||brandRulesInFlight)return;
  const key=guarded?'guardsText':'aliasesText';
  const values=splitBrandLines(e[key]);
  if(!values.some(v=>v.toLocaleLowerCase()===name.toLocaleLowerCase()))values.push(name);
  e[key]=values.join('\n');
  e.dirty=true;
  e.confirmed=false;
  markBrandDraft(projectId,e);
  if(state.view==='context')render();
}

function renderBrandRules(container: HTMLElement,p: CabinetProject,e: BrandRulesEditor){

  if(e.loading){
    container.append(notice('Завантаження правил і знайдених назв…'));
    return;
  }

  if(!e.data){
    container.append(notice(e.error||'Правила недоступні','bad'),button('Спробувати ще раз',()=>loadBrandRules(p.projectId),'small top-gap'));
    return;
  }

  const d=e.data,locked=brandRulesInFlight||!!pendingBrandRules||unresolvedBrandDraft(p.projectId,e);
  const drafts=node('div');drafts.id='brand-drafts-'+p.projectId;container.append(drafts);renderBrandDrafts(drafts,p.projectId,e);

  const title={
    LEGACY_P025:'Попередні правила проєкту — можна перенести у власні налаштування',
    OPERATOR_CONFIRMED:'Список підтверджений оператором',
    UNCONFIGURED:'Список ще не підтверджено'
  }
  [d.active.provenance]||'Стан правил потребує перевірки';

  container.append(node('h3','Брендування текстів'),node('p',title+' · версія '+d.active.revision,'tiny muted top-gap'));

  if(d.active.contextCurrent===false)container.append(notice('Контекст проєкту змінився. Збережений список тимчасово не застосовується: перевірте його й підтвердьте для нового контексту.','warn'));

  if(e.error)container.append(notice(e.error,'bad'));

  const grid=node('div',undefined,'grid-two top-gap'),left=node('div',undefined,'stack'),right=node('div',undefined,'stack');

  grid.style.alignItems='start';
  right.style.maxHeight='640px';
  right.style.overflowY='auto';
  right.style.paddingRight='8px';
  right.tabIndex=0;
  right.setAttribute('aria-label','Знайдені назви: прокрутіть для перегляду всіх');

  const aliases=node('textarea');
  aliases.id='brand-aliases-'+p.projectId;
  aliases.rows=6;
  aliases.value=e.aliasesText;
  aliases.disabled=locked;
  aliases.maxLength=12000;
  aliases.oninput=()=>{
    e.aliasesText=aliases.value;
    e.dirty=true;
    e.confirmed=false;
    const c=$('brand-confirm-'+p.projectId as `brand-confirm-${string}`);
    if(c)c.checked=false;
  }
  ;

  const al=node('label','Прибирати з Name, Description і Specification');
  al.htmlFor=aliases.id;
  left.append(al,aliases,node('p','Одна назва в рядку. Додавайте лише перевірені назви виробника або торгові марки, не характеристики, моделі чи матеріали.','tiny muted'));

  const guards=node('textarea');
  guards.id='brand-guards-'+p.projectId;
  guards.rows=4;
  guards.value=e.guardsText;
  guards.disabled=locked;
  guards.maxLength=12000;
  guards.oninput=()=>{
    e.guardsText=guards.value;
    e.dirty=true;
    e.confirmed=false;
    const c=$('brand-confirm-'+p.projectId as `brand-confirm-${string}`);
    if(c)c.checked=false;
  }
  ;

  const gl=node('label','Додаткові назви, які потребують перевірки');
  gl.htmlFor=guards.id;
  left.append(gl,guards,node('p','Ці назви не видалятимуться автоматично. Зіставлення торгових назв матеріалів із технічними назвами тут не задається.','tiny muted'),node('p','Постійний захист матеріалів: '+(d.fixedGuards||[]).join(', '),'tiny muted'));

  right.append(node('h3','Знайдені назви — ще не погоджені'),node('p','Додайте потрібні назви до списку ліворуч, перевірте його та підтвердьте збереження.','tiny muted'));

  const cov=d.coverage||{
  }
  ;
  right.append(node('p','Переглянуто запусків: '+(cov.runs??0)+' · рядків: '+(cov.rows??0)+(cov.truncated?' · перегляд обмежений; це не повний перелік':''),'tiny muted'));

  for(const note of cov.notes||[])right.append(node('p',note,'tiny muted'));

  if(!(d.candidates||[]).length)right.append(notice('Нових назв не знайдено. Після збору джерел оновіть список або додайте перевірену назву вручну.'));

  for(const candidate of d.candidates||[]){
    const card=node('div',undefined,'project-card');
    card.append(node('strong',candidate.name));
    const examples=node('details');
    examples.append(node('summary','Де знайдено'));
    for(const x of candidate.examples||[]){
      examples.append(node('p',x.text,'source-excerpt'),node('p',[x.runId,x.rowId,x.field].filter(Boolean).join(' · '),'tiny muted'));
    }
    card.append(examples);
    const actions=node('div',undefined,'actions');
    if(candidate.removable){
      const add=button('Додати до видалення',()=>addBrandCandidate(p.projectId,candidate.name,false),'small');
      add.disabled=locked;
      actions.append(add);
    }
    else card.append(node('p','Не видаляти автоматично: може позначати матеріал або потребувати уточнення.','tiny muted'));
    const guard=button('Залишити на перевірці',()=>addBrandCandidate(p.projectId,candidate.name,true),'small');
    guard.disabled=(locked||d.fixedGuards?.includes(candidate.name)) as boolean;
    actions.append(guard);
    card.append(actions);
    right.append(card);
  }

  left.addEventListener('input',()=>markBrandDraft(p.projectId,e));
  grid.append(left,right);
  container.append(grid);

  const confirm=node('input');
  confirm.type='checkbox';
  confirm.id='brand-confirm-'+p.projectId;
  confirm.checked=e.confirmed;
  confirm.disabled=locked;
  confirm.onchange=()=>e.confirmed=confirm.checked;
  const cl=node('label',undefined,'checkbox-line top-gap');
  cl.append(confirm,node('span','Я перевірив список. Застосувати його до всіх рядків цього проєкту; це не погодження товарних фактів.'));

  container.append(cl,notice('Зміна правил робить залежні чернетки й кінцеві версії застарілими. Оригінали та перевірки вихідних фактів зберігаються.','warn'));

  const actions=node('div',undefined,'actions top-gap');
  const save=button(brandRulesInFlight?'Зберігаємо…':'Підтвердити та застосувати до проєкту',()=>saveBrandRules(p.projectId,false),'primary');
  save.disabled=locked||hasMutation();
  const reload=button('Оновити правила та знайдені назви',()=>loadBrandRules(p.projectId),'small');
  reload.disabled=locked;
  actions.append(save,reload);
  container.append(actions);

  if(e.showReloadConfirm){
    const n=notice('Є незбережені зміни. Відкинути їх і завантажити чинний список?','warn');
    n.append(button('Відкинути незбережені зміни',()=>{
      for(const record of CabinetDrafts.list('brand',p.projectId))if(CabinetDrafts.canonical(record.identity)===CabinetDrafts.canonical(brandIdentity(p.projectId,e))){CabinetDrafts.remove(record);workingDrafts.delete(CabinetDrafts.key(record));}
      e.reloadConfirmed=true;
      loadBrandRules(p.projectId);
    },'small'));
    container.append(n);
  }

  if(pendingBrandRules){
    const n=notice('Результат попереднього збереження правил для '+pendingBrandRules.projectId+' ще не підтверджено. Повтор не створить зайвої версії.','warn');
    const retry=button('Перевірити / повторити те саме збереження',()=>saveBrandRules(pendingBrandRules!.projectId,true),'small');
    retry.disabled=hasMutation();
    n.append(retry);
    container.append(n);
  }

  const history=node('details',undefined,'top-gap');
  history.append(node('summary','Історія змін правил'));
  for(const item of d.history||[])history.append(node('p','Версія '+item.revision+' · '+item.reviewer+' · '+item.createdAt+' · '+item.reason,'tiny'));
  container.append(history);

}

async function saveBrandRules(projectId: string,retry: boolean){

  if(hasMutation())return;

  try{

    if(!retry){
      if(pendingBrandRules||pendingDecision||pendingFinal||pendingLaunch)throw new Error('Спочатку з’ясуйте результат попереднього збереження або запуску.');
      const e=brandRulesEditors.get(projectId);
      if(!e?.data||!e.confirmed)throw new Error('Підтвердьте, що ви перевірили список.');
      const next={
        projectId,
        body:{
          expected_revision:e.data.active.revision,
          expected_context_sha256:e.data.contextSha256,
          idempotency_key:decisionId(),
          reviewer:localOperator,
          reason:operatorActionReason('BRAND_RULES'),
          aliases:splitBrandLines(e.aliasesText),
          additional_guarded_names:splitBrandLines(e.guardsText)
        }
      }
      ;
      storePending('brand-rules',next);
      pendingBrandRules=next;
    }

    if(!pendingBrandRules)return;

    brandRulesInFlight=true;
    if(state.view==='context')render();

    const saved=await post<BrandRulesSaveResult>(brandRulesUrl(pendingBrandRules.projectId),pendingBrandRules.body);
    const id=pendingBrandRules.projectId;
    storePending('brand-rules',null);
    clearBrandDraft(pendingBrandRules);
    pendingBrandRules=null;
    brandRulesInFlight=false;
    brandRulesEditors.delete(id);
    await loadBrandRules(id);
    message('Правила збережено для всього проєкту '+id+' · версія '+saved.revision+'. Товарні факти не погоджено.');

  }
  catch(error){
    const entry=brandRulesEditors.get(projectId);
    if(error instanceof ApiError&&error.status<500&&![401,403].includes(error.status)){
      storePending('brand-rules',null);
      pendingBrandRules=null;
      if(entry)entry.confirmed=false;
    }
    if(entry)entry.error=error instanceof ApiError&&error.status===409?'Правила або контекст змінилися. Оновіть список і перевірте зміни ще раз.':(error as Error).message;
    message('Правила не підтверджено: '+(error as Error).message+(pendingBrandRules?' Повторіть той самий збережений запит.':''),'bad');
  }

  finally{
    brandRulesInFlight=false;
    if(state.view==='context')render();
  }

}

async function loadRun(id: string){
  const same=currentRoute.run===id;
  await navigate(same?{view:'review',run:id}:{view:'review',run:id,row:null,key:null,field:null,tab:'fields',q:'',exceptions:false},same?'replace':'push',true);
}

// Review helpers run after renderReview selects an active report.
function rowException(row: CabinetRow){
  return !['READY','PASS'].includes(row.status)||Object.entries(state.run!.reviewTargets||{
  }
  ).some(([key,t])=>t.rowId===row.rowId&&!t.optionalOmission&&!t.automaticAccepted&&state.run!.currentDecisions?.[key]?.action!=='APPROVE');
}

function renderReview(content: HTMLElement){

  const run=state.run!;
  if(!run){
    content.append(head('Перевірка товарів','Оберіть збережений запуск із розділу активності.'),empty('Запуск не обрано','Значення, джерела та рішення з’являться тут.'),button('Перейти до активності',()=>setView('activity'),'primary top-gap'));
    return;
  }

  const final=run.reportKind==='FINAL_REVIEW',h=head(final?'Перевірка кінцевої версії':'Перевірка джерел і товарів',run.projectId+' · '+run.runId);
  h.append(button('Оновити докази',()=>loadRun(run.runId)));
  content.append(h);
  pendingBanner(content);
  renderRunDecisionDrafts(content,run);

  const intro=node('div',undefined,'row spread');
  intro.append(badge(run.status),node('span',final?'Ця версія погоджується окремо від джерел.':'Прийняте поле не означає, що весь товар готовий до експорту.','tiny muted'));
  content.append(intro);
  renderReviewStages(content,run);
  renderWorkflowRetry(content,run);

  const tabs=node('div',undefined,'tabs');
  for(const [id,label]of [['fields',final?'Кінцеві значення':'Поля та докази'],['final',final?'Збережена версія':'Редактор кінцевої версії'],['history','Історія рішень'],['export','Готовність експорту']]){
    const tab=button(label,()=>{void navigate({tab:id});},state.tab===id?'active':'');
    tab.setAttribute('aria-pressed',String(state.tab===id));
    tabs.append(tab);
  }
  content.append(tabs);

  if(state.tab==='final'){
    renderFinal(content);
    return;
  }
  if(state.tab==='history'){
    renderHistory(content);
    return;
  }
  if(state.tab==='export'){
    renderExport(content);
    return;
  }
  renderReviewQueue(content,run);

  const layout=node('div',undefined,'review-layout'),sku=node('aside',undefined,'card sku-panel');
  sku.append(node('h3','Товари'),node('p',(run.rows||[]).length+' ряд. у цьому звіті','tiny muted'));

  const search=node('input');
  search.type='search';
  search.maxLength=500;
  search.placeholder='Знайти Part #';
  search.setAttribute('aria-label','Пошук товару за Part #');
  search.value=state.search;
  search.oninput=()=>{
    currentRoute={...currentRoute,q:search.value};
    state.search=search.value;
    writeRoute(currentRoute,'replace');
    renderSkuList(skuList);
  }
  ;

  const filter=node('label',undefined,'checkbox-line'),check=node('input');
  check.type='checkbox';
  check.checked=state.exceptions;
  check.onchange=()=>{
    void navigate({exceptions:check.checked});
  }
  ;
  filter.append(check,node('span','Лише винятки / непогоджені'));
  sku.append(search,filter);

  const skuList=node('div',undefined,'sku-items');
  renderSkuList(skuList);
  sku.append(skuList);

  const center=node('section');
  center.id='field-content';
  const drawer=node('aside',undefined,'card drawer');
  drawer.id='evidence-drawer';
  layout.append(sku,center);
  content.append(layout);
  renderRow(center,drawer);

}

function openReviewStage(stage: string){
  void navigate({tab:stage==='source'?'fields':stage});
}

function reviewStageButton(label: string,stage: string){
  const b=button(label,()=>openReviewStage(stage),'small');
  b.dataset.action='open-review-stage';
  b.dataset.stage=stage;
  return b;
}

function renderReviewStages(content: HTMLElement,run: CabinetRun){
  const final=run.reportKind==='FINAL_REVIEW',guide=node('section',undefined,'review-stage-guide');
  guide.setAttribute('aria-label','Етапи перевірки');
  guide.append(node('strong',final?'Збережена версія → Рішення щодо кожного значення → Перевірка експорту':'Джерела → Вибір кінцевих значень → Окрема перевірка версії'));
  guide.append(node('p',final?'Відкрийте кінцеві значення й перевірте кожне потрібне поле. Потім перевірте причини, які ще заважають експорту.':'Після перевірки джерел перейдіть до редактора й оберіть значення для нової версії. Саме збереження не надає погодження.','tiny muted'));
  const actions=node('div',undefined,'actions');
  if(final)actions.append(reviewStageButton('Перевірити кінцеві значення','source'),reviewStageButton('Перевірити готовність експорту','export'));
  else{
    actions.append(reviewStageButton('До вибору кінцевих значень','final'));
    for(const [index,version]of (run.finalVersions||[]).entries()){const b=button('Відкрити версію '+(index+1),()=>loadRun(version),'small');b.title=version;actions.append(b);}
  }
  guide.append(actions);
  content.append(guide);
}

function renderSkuList(container: HTMLElement){
  clear(container);
  const run=state.run!;
  const rows=(run.rows||[]).filter(r=>(r.partNumber||r.rowId).toLowerCase().includes(state.search.toLowerCase())&&(!state.exceptions||rowException(r)));
  for(const r of rows){
    const b=button('',()=>{
      void navigate({row:r.rowId,key:null,field:null});
    },'sku-button'+(state.rowId===r.rowId?' selected':''));
    b.append(node('strong',r.partNumber||r.rowId),badge(r.status),node('small',(r.fields||[]).length+' полів · '+(r.assets||[]).length+' файлів'));
    container.append(b);
  }
  if(!rows.length)container.append(node('p','Нічого не знайдено.','tiny muted'));
}

function targetEvidence(target: ReviewTarget,row: CabinetRow): Evidence{
  if(target.kind==='SOURCE_FACT')return row.fields?.[target.position]||{};
  if(target.kind==='CORRECTION')return target.sources?.[0]||{};
  if(['FIELD','FINAL_FIELD'].includes(target.kind))return row.fields?.[target.position]||{
  }
  ;
  if(target.kind==='ASSET')return row.assets?.[target.position]||{
  }
  ;
  if(target.kind==='PDF_CELL')return {
    ...target.sourceCell,
    sourceUrl:row.fallback?.sourceUrl,
    excerpt:target.sourceCell?.value
  }
  ;
  if(target.kind==='PDF_SOURCE')return row.fallback||{
  }
  ;
  if(target.kind==='IDENTITY')return {
    sourceUrl:row.sourceUrl,
    excerpt:row.partNumber,
    claimScope:row.identityStatus
  }
  ;
  return {
  }
  ;
}

const fieldNames: Record<string, string>={
  'Name':'Назва',
  'Description':'Опис',
  'Specification':'Характеристики',
  'Official source applies to this exact item':'Відповідність офіційного документа товару',
  'Exact Part # / variant':'Точний артикул і варіант товару',
  'Part #':'Артикул',
  'Model #':'Модель',
  'Brand Name':'Виробник',
  'Brand':'Код бренду',
  'Manuf Link':'Сторінка виробника',
  'Category':'Категорія',
  'Google Product Category':'Категорія Google',
  'Keywords':'Ключові слова замовника',
  'Weight':'Вага',
  'Length':'Довжина',
  'Width':'Ширина',
  'Height':'Висота',
  'Unit of Measure':'Одиниця продажу',
  'Box Qty':'Кількість у коробці',
  'Accessories':'Комплектність та аксесуари',
  'Variants':'Варіанти товару',
  'Image':'Головне фото',
  'Images':'Додаткові фото',
  'Datasheets':'PDF та технічні документи',
  'Attributes':'Атрибути',
  'Comment':'Коментар',
  '@identity':'Точний товар / варіант',
  '@row':'Керування товаром',
  '@run':'Керування запуском',
  '@pdf-cells':'Клітинки PDF · обрати поле'
};

function fieldLabel(name: string){
  return fieldNames[name]||(name.startsWith('Attr:')?'Атрибут · '+name.slice(5).trim():name);
}

function targetField(t: ReviewTarget,row: CabinetRow){

  if(['FIELD','FINAL_FIELD','CORRECTION'].includes(t.kind))return t.kind==='CORRECTION'?t.fieldName||t.label:targetEvidence(t,row).name||t.label||t.kind;

  if(t.kind==='ASSET'){
    const a=targetEvidence(t,row);
    return a.mimeType==='application/pdf'?'Datasheets':a.role==='PRIMARY_IMAGE'?'Image':a.role==='ADDITIONAL_IMAGE'||a.role==='GALLERY_IMAGE'?'Images':a.mimeType?.startsWith('image/')?'Images':'Медіафайли';
  }

  if(t.kind==='PDF_SOURCE')return 'Datasheets';

  if(t.kind==='PDF_CELL'){
    const fields=[...new Set((t.mappingOptions||[]).map(o=>o.fieldName).filter(Boolean))];
    return fields.length===1?fields[0]:'@pdf-cells';
  }

  if(t.kind==='ACCESSORIES')return 'Accessories';

  if(t.kind==='VARIANT_FIELD')return t.fieldName||t.label||'Variants';

  if(['IDENTITY','ROW','RUN'].includes(t.kind))return '@'+t.kind.toLowerCase();

  return t.fieldName||t.label||t.kind||'Інші докази';

}

function reviewBlocks(run: CabinetRun,row: CabinetRow){

  const blocks=new Map<string, ReviewBlock>(),add=(name: string)=>{
    if(!blocks.has(name))blocks.set(name,{
      name,
      entries:[]
    }
    );
    return blocks.get(name)!;
  }
  ;

  for(const [key,t]of Object.entries(run.reviewTargets||{
  }
  ))if((t.rowId===row.rowId||t.kind==='RUN')&&!representedSourceField(run,row,t))add(targetField(t,row)).entries.push([key,t]);

  for(const name of Object.keys(row.optionalOmissions||{}))add(name);
  if(row.unitOfMeasure)add('Unit of Measure');

  if(row.physicalMeasurements)for(const name of new Set(['Weight','Length','Width','Height',...Object.keys(row.physicalMeasurements.values||{
  }
  )]))add(name);

  if(row.accessoriesResolution)add('Accessories');
  if(row.specificationPreview)add('Specification');

  if(run.variantResolution||run.variantGroupProofs)add('Variants');
  if(row.boxQtyInputReview)add('Box Qty');

  const order=['Name','Description','Specification','Model #','Brand Name','Brand','Manuf Link','Category','Google Product Category','Unit of Measure','Weight','Length','Width','Height','Box Qty','Accessories','Variants','Image','Images','Datasheets'];

  const rank=(name: string)=>name.startsWith('@')?(name==='@pdf-cells'?80:90):order.includes(name)?order.indexOf(name):70;

  return [...blocks.values()].sort((a,b)=>rank(a.name)-rank(b.name));

}

function targetView(run: CabinetRun,row: CabinetRow,key: string,t: ReviewTarget){
  const e=targetEvidence(t,row),current=run.currentDecisions?.[key],auto=row.automaticFields?.[t.label];
  if(t.optionalOmission)return {e,current,value:'',status:'OMITTED',reason:undefined};
  let value=t.kind!=='CORRECTION'&&auto?.status==='ACCEPTED'?auto.value:t.value;
  if(t.kind==='ASSET')value=e.filename||t.label;
  if(['ROW','RUN'].includes(t.kind))value='Лише керування / відхилення; масове погодження недоступне.';
  return {
    e,
    current,
    value,
    status:t.photoSelection?.state==='EXCLUDED'||t.compositionExcluded===true?'EXCLUDED':t.automaticAccepted?'ACCEPTED':current?.action||evidencePresentation(e).status,
    reason:current?.reason||evidencePresentation(e).explanation||e.reviewReason||auto?.reason||t.approvalBlockReason
  }
  ;
}

function fieldSpecialist(row: CabinetRow,name: string){
  if(name==='Unit of Measure')return row.unitOfMeasure;
  if(['Weight','Length','Width','Height'].includes(name))return row.physicalMeasurements;
  if(name==='Accessories')return row.accessoriesResolution;
  if(name==='Specification')return row.specificationPreview;
  if(name==='Variants')return state.run!.variantResolution||state.run!.variantGroupProofs;
  if(name==='Box Qty')return row.boxQtyInputReview;
  return null;
}

function blockOverview(run: CabinetRun,row: CabinetRow,block: ReviewBlock){
  if(row.optionalOmissions?.[block.name]||block.entries.length>0&&block.entries.every(([,t])=>t.optionalOmission))return {status:'OMITTED',value:'Даних немає',bad:false,warning:'',count:block.entries.length};

  const views=block.entries.map(([key,t])=>({
    ...targetView(run,row,key,t),
    target:t
  }
  )),special=fieldSpecialist(row,block.name),p=row.physicalMeasurements,physical=p?.values?.[block.name],isPhysical=['Weight','Length','Width','Height'].includes(block.name);

  // A sibling missing dimension cannot invalidate a displayed accepted Weight.
  // Independent raw conflicts/blocked targets still remain visible in this block.
  const specialStatus=isPhysical?(p?.missingFields?.includes(block.name)?'REVIEW':physical?.status||row.automaticFields?.[block.name]?.status||views[0]?.status||special?.status):special?.status;

  const bad=views.some(v=>['HOLD','CONFLICT','FAILED','STOPPED','REJECT','STOP'].includes(v.status)||['HOLD','CONFLICT'].includes(v.e.claimStatus!))||['HOLD','CONFLICT'].includes(specialStatus!);

  const automatic=views.length>0&&views.every(v=>v.target.automaticAccepted||v.target.compositionExcluded);
  const blocked=views.filter(v=>v.target.approvalBlockReason&&!v.target.automaticAccepted&&!v.target.compositionExcluded),needsReview=views.some(v=>!v.target.compositionExcluded&&(['REVIEW','MISSING'].includes(v.status)||v.e.reviewRequired&&!v.target.automaticAccepted&&v.current?.action!=='APPROVE'))||specialStatus&&(!automatic||isPhysical&&p?.missingFields?.includes(block.name))&&!['PASS','ACCEPTED','RESOLVED','PRESERVED','SUPPORTED_CURRENT','APPROVE'].includes(specialStatus!);

  let status=bad?'HOLD':blocked.length||needsReview?'REVIEW':views[0]?.status||specialStatus||'REVIEW';
  let value=views[0]?.value;

  if(block.name==='Unit of Measure')value=row.unitOfMeasure?.value??value;

  if(['Weight','Length','Width','Height'].includes(block.name)&&physical)value=physical.value;

  if(block.name==='Accessories'&&special)value=special.value??'Список ще не підтверджений';

  if(block.name==='Specification'&&special)value=special.text||value;

  let warning=bad?'Конфлікт / блокування — перевірте докази.':blocked.length?'Погодження недоступне: '+reasonLabel(blocked[0].target.approvalBlockReason):'';

  if(special?.reason&&!isPhysical&&reasonLabel(special.reason)!==(statusNames[status]||status))warning+=(warning?' ':'')+reasonLabel(special.reason);

  if(['Weight','Length','Width','Height'].includes(block.name)&&p?.missingFields?.includes(block.name))warning+=(warning?' ':'')+'Немає повного доказу цього параметра.';

  if(block.name==='Accessories'&&special?.inputValue!==null&&special?.inputValue!==undefined&&special.inputValue!=='')warning+=(warning?' ':'')+'Значення замовника зберігається.';

  if(isPhysical&&physical&&['DERIVED_BY_RULE','ENGINEERING_ESTIMATE'].includes(physical.method))warning+=(warning?' ':'')+'Розрахункове значення, не вимір виробника.';

  return {
    status,
    bad,
    warning,
    value:compactReviewValue(block.name,value),
    count:views.length
  }
  ;

}

function compactValue(value: unknown){
  const text=valueText(value).replace(/\s+/g,' ').trim();
  return text.length>160?text.slice(0,157)+'…':text;
}

function renderRow(center: HTMLElement,drawer: HTMLElement){

  const run=state.run!,row=run.rows.find(r=>r.rowId===state.rowId);
  if(!row){
    center.append(empty('У звіті немає рядків','Дані товарів поки недоступні.'));
    return;
  }

  const blocks=reviewBlocks(run,row),binding=JSON.stringify([run.runId,run.reviewRevision,row.rowId]);

  if(state.reviewBlockBinding!==binding){
    state.reviewBlockBinding=binding;
    state.openReviewBlocks=new Set();
  }

  const entries=blocks.flatMap(b=>b.entries);
  if(!blocks.some(b=>b.name===currentRoute.field&&!b.entries.length)&&!entries.some(([k])=>k===state.selectedKey))state.selectedKey=entries.find(([,t])=>!['RUN','ROW'].includes(t.kind))?.[0]||entries[0]?.[0]||null;

  const selectedBlock=blocks.find(b=>b.name===currentRoute.field)||blocks.find(b=>b.entries.some(([k])=>k===state.selectedKey))||blocks[0];
  if(selectedBlock)state.openReviewBlocks.add(selectedBlock.name);
  if(!state.openReviewBlocks.size&&state.reviewBlockInitialized!==binding){
    if(selectedBlock)state.openReviewBlocks.add(selectedBlock.name);
    state.reviewBlockInitialized=binding;
  }

  const jumpbar=node('nav',undefined,'review-jumpbar');
  jumpbar.setAttribute('aria-label','Навігація полями поточного товару');
  const jumpProduct=node('strong',row.partNumber||row.rowId,'review-jump-product');
  jumpProduct.title=row.partNumber||row.rowId;
  const jumpLabel=node('label','Перейти до поля');
  jumpLabel.htmlFor='review-field-select';
  const jumpSelect=node('select',undefined,'review-field-select');
  jumpSelect.id=jumpLabel.htmlFor;
  for(const block of blocks){
    const option=node('option',fieldLabel(block.name));
    option.value=block.name;
    jumpSelect.append(option);
  }
  jumpSelect.value=selectedBlock?.name||'';
  jumpbar.append(jumpProduct,jumpLabel,jumpSelect);
  center.append(jumpbar);

  const heading=node('div',undefined,'row spread');
  heading.append(node('h2',row.partNumber||row.rowId),badge(row.status));
  center.append(heading);
  if(row.examination?.label)center.append(notice(row.examination.label,'warn'));
  if(row.documentCoverageStatus?.label)center.append(notice(row.documentCoverageStatus.label,'warn'));
  if(row.pageFilesStatus?.label)center.append(notice(row.pageFilesStatus.label,'warn'));
  if(run.reportKind==='FINAL_REVIEW')renderFinalGroup(center,run,row);
  else renderSourceWorkflow(center,run,row);
  const guide=node('section',undefined,'review-guide');
  guide.append(node('h3','Як перевірити товар'));
  if(run.reportKind==='FINAL_REVIEW'){
    guide.append(node('p','Перевірте кожне кінцеве значення та джерела, на яких воно ґрунтується.'));
  }
  else{
    const steps=node('ol');
    for(const step of ['Оберіть поле товару.','Відкрийте джерело та звірте дані з цим товаром.','Запишіть рішення для кожного потрібного джерела.'])steps.append(node('li',step));
    guide.append(steps,node('p','Погодження джерела не завершує перевірку товару. Кінцеву версію та готовність експорту перевіряють окремо.','muted'));
  }
  center.append(guide);

  const nav=node('nav',undefined,'field-index');
  nav.setAttribute('aria-label','Поля обраного товару');
  const hosts=new Map<string, { block: HTMLDetailsElement; body: HTMLElement; summary: HTMLElement }>(),buttons=new Map<string, HTMLButtonElement>(),cards=new Map<string, HTMLElement>();

  const setActive=(name: string)=>{
    for(const [field,b]of buttons)b.setAttribute('aria-current',String(field===name));
    jumpSelect.value=name;
  }
  ;

  const choose=(key: string|null,name: string)=>{
    selectReviewField(key,name);
    const host=hosts.get(name)!;
    host.block.open=true;
    state.openReviewBlocks.add(name);
    document.querySelectorAll<HTMLElement>('.field-card').forEach(c=>c.classList.toggle('selected',c.dataset.key===key));
    if(key){cards.get(key)!.after(drawer);renderDrawerWithActor(drawer,key,row);}
    else drawer.remove();
    setActive(name);
  };

  const jumpToField=(block: ReviewBlock)=>{
    const host=hosts.get(block.name)!;
    const key=block.entries.find(([k])=>k===state.selectedKey)?.[0]||block.entries[0]?.[0]||null;
    choose(key,block.name);
    host.summary.focus();
    host.block.scrollIntoView({block:'start',behavior:'auto'});
  };
  jumpSelect.onchange=()=>{
    const block=blocks.find(b=>b.name===jumpSelect.value);
    if(block)jumpToField(block);
  };

  for(const [i,block]of blocks.entries()){

    const info=blockOverview(run,row,block),details=node('details',undefined,'field-block');
    details.id='review-field-'+i;
    details.dataset.fieldBlock=block.name;
    details.open=state.openReviewBlocks.has(block.name);

    const summary=node('summary'),title=node('span',undefined,'block-title');
    title.append(node('strong',fieldLabel(block.name)),badge(info.status));
    summary.append(title,node('span',info.value+(info.count>1?' · '+info.count+' окремих об’єктів':''),'block-value'));
    if(info.warning)summary.append(node('span',info.warning,'block-warning'+(info.bad?' bad':'')));
    summary.onclick=event=>{if(!details.open){event.preventDefault();jumpToField(block);}};
    details.append(summary);

    const body=node('div',undefined,'block-body');
    hosts.set(block.name,{
      block:details,
      body,
      summary
    }
    );

    details.ontoggle=()=>{
      if(state.reviewBlockBinding!==binding)return;
      if(details.open){
        state.openReviewBlocks.add(block.name);
      }
      else state.openReviewBlocks.delete(block.name);
    }
    ;

    const excludedPhotos=node('details',undefined,'excluded-photo-cards');excludedPhotos.append(node('summary','Не включені фото'));
    for(const [key,t]of block.entries){
      const v=targetView(run,row,key,t),card=node('div',undefined,'field-card'+(key===state.selectedKey?' selected':''));
      card.dataset.key=key;
      cards.set(key,card);
      card.tabIndex=0;
      card.setAttribute('role','button');
      const label=['FIELD','FINAL_FIELD'].includes(t.kind)?fieldLabel(t.label||t.fieldName||'')||kindLabel(t.kind):fieldLabel(t.label||kindLabel(t.kind));
      card.setAttribute('aria-label','Перевірка: '+label);
      const select=()=>choose(key,block.name);
      card.onclick=select;
      card.onkeydown=e=>{
        if(e.target===card&&(e.key==='Enter'||e.key===' ')){
          e.preventDefault();
          select();
        }
      }
      ;
      const title=node('div',undefined,'row spread');
      title.append(node('h4',label),badge(v.status));
      card.append(title,node('p',kindLabel(t.kind)+(Number.isInteger(t.position)?' · об’єкт '+(t.position+1):''),'tiny muted'),renderReviewValue(t.label||t.fieldName||'',v.value));
      if(v.e.claimScope)card.append(node('p',scopeLabel(v.e.claimScope),'tiny muted'));
      if(v.reason)card.append(node('p',reasonLabel(v.reason),'reason'));
      const actions=node('div',undefined,'actions');
      actions.append(button(t.optionalOmission?'Переглянути, чому поле залишено порожнім →':run.reportKind==='FINAL_REVIEW'?'Переглянути значення й записати рішення →':'Переглянути джерело й записати рішення →',event=>{
        event.stopPropagation();
        choose(key,block.name);
        drawer.querySelector<HTMLElement>('#evidence-heading')?.focus({preventScroll:true});
        drawer.scrollIntoView({block:'nearest',behavior:'auto'});
      },'link tiny'));
      card.append(actions);
      if(t.photoSelection?.state==='EXCLUDED'){excludedPhotos.append(card);if(key===state.selectedKey)excludedPhotos.open=true;}
      else body.append(card);
    }
    if(excludedPhotos.childElementCount>1)body.append(excludedPhotos);

    if(row.documentCoverageStatus?.affectedFields.includes(block.name))body.append(notice(row.documentCoverageStatus.label,'warn'));
    renderFieldSummary(body,row,block.name);
    if(!block.entries.length)body.append(node('p','Це підсумок доказів, а не окрема ціль погодження.','tiny muted top-gap'));
    details.append(body);
    center.append(details);

    const jump=button('',()=>jumpToField(block),'');
    jump.dataset.fieldNav=block.name;
    jump.setAttribute('aria-controls',details.id);
    jump.setAttribute('aria-current',String(block===selectedBlock));
    jump.append(node('span',fieldLabel(block.name)),badge(info.status));
    buttons.set(block.name,jump);
    nav.append(jump);

  }

  const sku=document.querySelector('.sku-panel');
  if(sku)sku.append(node('h3','Поля товару','top-gap'),nav);

  center.append(diagnostic('Технічна діагностика рядка',row));

  if(selectedBlock&&state.selectedKey){
    cards.get(state.selectedKey)!.after(drawer);
    renderDrawerWithActor(drawer,state.selectedKey,row);
  }
  else{
    drawer.remove?.();
  }

}

function renderFieldSummary(container: HTMLElement,row: CabinetRow,name: string){
  const omission=row.optionalOmissions?.[name];
  if(omission){container.append(notice('Необов’язкове поле — даних немає, залишено порожнім.'),diagnostic('Чому поле залишено порожнім',omission));return;}

  const data=fieldSpecialist(row,name);
  if(!data)return;
  const c=node('section',undefined,'specialist-summary');

  if(name==='Unit of Measure')c.append(node('h3','Одиниця продажу'),notice((data.value||'не визначено')+' · '+reasonLabel(data.reason||data.status)+'. Кількість у коробці — окремі дані.'),diagnostic('Доказ одиниці продажу',data));

  else if(['Weight','Length','Width','Height'].includes(name)){
    const v=data.values?.[name],block=reviewBlocks(state.run!,row).find(b=>b.name===name)||{
      name,
      entries:[]
    },status=blockOverview(state.run!,row,block).status;
    c.append(node('h3',fieldLabel(name)+' · товар без пакування'),badge(status),node('p',v?valueText(v.value):'Доказу немає','field-value'));
    if(data.missingFields?.includes(name))c.append(notice('Потрібно уточнити '+fieldLabel(name).toLowerCase()+'.','warn'));
    if(name==='Weight'&&data.weightDecision?.comment)c.append(notice('Коментар після погодження ваги: '+data.weightDecision.comment,'warn'));
    renderMeasurementDetails(c,row,name,data);
  }

  else if(name==='Accessories'){
    c.append(node('h3','Комплектність та аксесуари'),badge(data.status),node('p',data.value===null?'Список ще не підтверджений: '+reasonLabel(data.reason):data.value||'Підтверджено відсутність аксесуарів.','field-value'));
    if(data.inputValue!==null&&data.inputValue!==undefined&&data.inputValue!=='')c.append(notice('Значення замовника зберігається: '+valueText(data.inputValue)+'. Погодження пропозиції не дозволяє його замінити.','warn'));
    for(const item of data.ledger||[]){
      const claim=(item.relation_decisions||[])[0]?.claim||{
      }
      ;
      c.append(node('p',(claim.candidate_part||'—')+' · '+reasonLabel(item.classification)+' · '+reasonLabel(item.reason),'tiny top-gap'));
    }
    c.append(node('p','Окремий кандидат не підтверджує повноту списку. Accessories потребує вашого погодження.','tiny muted'),diagnostic('Комплектність і невирішені питання джерел',data));
  }

  else if(name==='Specification')renderSpecificationSummary(c,data);

  else if(name==='Variants')c.append(node('h3','Варіанти · груповий доказ'),badge(data.status),node('p','Груповий доказ не означає READY. Відхилення учасника блокує всю групу.','tiny muted top-gap'),diagnostic('Групи, учасники та прогалини',{
    variants:data,
    inputs:state.run!.variantInputs
  }
  ));

  else if(name==='Box Qty'){
    c.append(node('h3','Кількість у коробці'),badge(data.status));
    if(data.status!=='PRESERVED')c.append(notice(reasonLabel(data.reason||'Потрібна перевірка'),'warn'));
    c.append(diagnostic('Перевірка кількості у коробці',data));
  }

  container.append(c);

}

function localAssetUrl(run: CabinetRun,key: string){
  return '/v1/operator/runs/'+encodeURIComponent(run.runId)+'/assets/'+encodeURIComponent(key)+'?revision='+encodeURIComponent(run.reviewRevision);
}

function preparedTextEntry(row: CabinetRow,t: ReviewTarget){

  if(t.kind!=='FIELD')return null;

  return (row.preparedTextFields?.entries||[]).find(x=>x.position===t.position&&x.field===t.label)||null;

}

function renderPreparedText(drawer: HTMLElement,prepared: PreparedTextEntry){

  const panel=node('section',undefined,'specialist-summary source-pane source-prepared');
  panel.dataset.preparedText='true';

  panel.setAttribute('aria-label','Підготовлений кандидат');
  panel.append(node('div','ЩЕ НЕ ПОГОДЖЕНО','eyebrow'),node('h3','Підготовлений текст'));

  if(prepared.preparationStatus==='BLOCKED'||prepared.value===null||prepared.value===undefined){

    panel.append(notice('Не вдалося безпечно підготувати текст. Потрібна перевірка; характеристики не замінено припущеннями.','warn'));

  }
  else{

    panel.append(renderReviewValue(prepared.field,prepared.value),node('p',prepared.preparationStatus==='CLEANED'?'Текст оброблено за правилами проєкту. Перевірте, чи збережено зміст і характеристики.':'Текст не потребував змін за правилами проєкту.','tiny muted'));

  }

  panel.append(node('p','Це пропозиція для кінцевої версії. Нижче ви приймаєте рішення щодо джерела, а не погоджуєте цей текст.','tiny muted top-gap'));

  if((prepared.issues||[]).length)panel.append(notice('Потрібна перевірка: '+prepared.issues.map(reasonLabel).join('; '),'warn'));

  panel.append(diagnostic('Правила очищення та прив’язка до джерела',prepared));
  drawer.append(panel);

}

function renderDrawerWithActor(drawer: HTMLElement,key: string,row: CabinetRow){
  renderDrawer(drawer,key,row);
  const target=state.run?.reviewTargets?.[key],photos=target?.kind==='FINAL_FIELD'?renderPhotoWork(state.run!,row.rowId,targetEvidence(target,row)):null;
  if(photos)drawer.querySelector('.source-comparison')?.after(photos);
  const attribution=agentApprovalLabel(state.run?.currentDecisions?.[key]);
  if(attribution)drawer.append(node('p',attribution,'tiny top-gap'));
}

function renderDrawer(drawer: HTMLElement,key: string,row: CabinetRow){

  clear(drawer);
  const run=state.run!,t=run.reviewTargets?.[key];

  if(!t){
    drawer.append(empty('Оберіть поле','Тут будуть пов’язані докази та рішення.'));
    return;
  }

  if(!t.optionalOmission&&t.kind==='CORRECTION'){renderCorrectionDrawer(drawer,key,t,row);return;}
  if(!t.optionalOmission&&['SOURCE_APPLICABILITY','SOURCE_FACT'].includes(t.kind)){renderSourceTargetDrawer(drawer,run,row,key,t);return;}
  const e=targetEvidence(t,row),current=run.currentDecisions?.[key];
  const retainedRef=evidenceRefForTarget(run,row,key);

  const field=['FIELD','FINAL_FIELD'].includes(t.kind),label=field?fieldLabel(t.label||t.fieldName||'')||kindLabel(t.kind):fieldLabel(t.label||kindLabel(t.kind));
  const heading=node('h2',label,'drawer-heading');
  heading.id='evidence-heading';
  heading.tabIndex=-1;
  drawer.setAttribute('role','region');
  drawer.setAttribute('aria-labelledby',heading.id);
  drawer.append(node('div',field?'ПЕРЕВІРКА ПОЛЯ':'ПЕРЕВІРКА ДЖЕРЕЛА','eyebrow'),heading,node('p',kindLabel(t.kind)+' · '+(t.rowId?(row.partNumber||'Обраний товар'):'Весь запуск'),'tiny muted top-gap'));

  if(t.optionalOmission){
    drawer.append(badge('OMITTED'),notice('Необов’язкове поле — даних немає, залишено порожнім.'),diagnostic('Чому поле залишено порожнім',row.optionalOmissions?.[targetField(t,row)]||t));
    return;
  }
  const prepared=preparedTextEntry(row,t),comparison=node('div',undefined,'source-comparison'+(prepared?' has-prepared':''));
  const original=node('section',undefined,'source-pane source-original');
  original.setAttribute('aria-label',run.reportKind==='FINAL_REVIEW'?'Збережене кінцеве значення':'Оригінал джерела');
  original.append(node('div',run.reportKind==='FINAL_REVIEW'?'ЗБЕРЕЖЕНА ВЕРСІЯ':'ДЖЕРЕЛО','eyebrow'),node('h3',run.reportKind==='FINAL_REVIEW'?'Збережене кінцеве значення':'Як у джерелі'),renderReviewValue(t.label||t.fieldName||'',t.kind==='ASSET'?e.filename:t.value));
  if(field&&run.reportKind!=='FINAL_REVIEW')original.append(node('p','Текст із джерела збережено без змін.','tiny muted top-gap'));
  comparison.append(original);
  if(prepared)renderPreparedText(comparison,prepared);
  drawer.append(comparison);
  if(retainedRef)renderRetainedEvidence(comparison,run,retainedRef);

  drawer.append(node('div',undefined,'divider'),node('h3','Чим підтверджено ці дані'));

  const link=sourceLink((e.sourceUrl||e.url||(t.kind==='PDF_SOURCE'?t.value:null)) as string);

  if(link){
    const p=node('p',undefined,'tiny top-gap');
    p.append(link);
    drawer.append(p);
  }
  else drawer.append(node('p','Безпечного посилання на джерело немає.','tiny muted top-gap'));

  if(e.excerpt||e.sourceExcerpt){
    const excerpt=renderEvidenceExcerpt(t,e);
    excerpt.tabIndex=0;
    excerpt.setAttribute('role','region');
    excerpt.setAttribute('aria-label','Уривок джерела · повний текст із прокручуванням');
    drawer.append(excerpt);
  }

  if(e.claimStatus)drawer.append(badge(evidencePresentation(e).status));
  if(evidencePresentation(e).explanation)drawer.append(notice(evidencePresentation(e).explanation,'warn'));
  if(e.claimScope)drawer.append(node('p','Застосовність: '+scopeLabel(e.claimScope),'tiny top-gap'));

  if(e.kind)drawer.append(node('p','Тип: '+assetRoleLabel(e.kind),'tiny top-gap'));

  if(e.role)drawer.append(node('p','Роль: '+assetRoleLabel(e.role),'tiny top-gap'));

  if(t.kind==='PDF_CELL'){
    const c=t.sourceCell||{
    }
    ;
    drawer.append(node('p','Сторінка '+c.page+' · таблиця '+c.table+' · рядок '+c.row+' · колонка '+c.column,'tiny top-gap'));
  }

  if(t.kind==='ASSET'&&['image/png','image/jpeg','image/gif','image/webp'].includes(e.mimeType!)){

    const preview=button('Показати збережене фото',()=>{
      const img=node('img');
      img.src=localAssetUrl(run,key);
      img.alt=e.filename||'Кандидат фото';
      img.className='preview';
      img.loading='lazy';
      img.referrerPolicy='no-referrer';
      img.onerror=()=>img.replaceWith(node('p','Локальний перегляд недоступний. Перевірте архів і джерело окремо.','tiny muted'));
      preview.replaceWith(img);
    },'small top-gap');
    drawer.append(preview);

  }
  else if(t.kind==='ASSET'&&e.mimeType==='application/pdf'){

    const pdf=node('a','Відкрити збережений PDF ↗');
    pdf.href=localAssetUrl(run,key);
    pdf.target='_blank';
    pdf.rel='noopener noreferrer';
    drawer.append(pdf);

  }

  if(e.reviewReason)drawer.append(notice(reasonLabel(e.reviewReason),'warn'));

  drawer.append(node('div',undefined,'divider'),node('h3',run.reportKind==='FINAL_REVIEW'?'Рішення щодо кінцевого значення':'Рішення щодо джерела'));

  if(current)drawer.append(badge(current.action),node('p',current.reason,'tiny top-gap'));
  renderCorrectionNextStep(drawer,key,current);

  if(t.automaticAccepted)drawer.append(notice('Значення прийняте автоматично за правилами проєкту. Перевірка всього товару триває окремо.'));

  if(t.approvalBlockReason)drawer.append(node('p',t.approvalBlockReason==='STALE_CONTEXT'?'Правила змінилися. Поверніться до огляду проєктів і перевірте можливість нового запуску.':t.approvalBlockReason==='FINAL_APPROVAL_REQUIRED'?'Для цього значення потрібне окреме рішення у збереженій версії.':'Погодження недоступне. Звірте наведені докази та застосовність до точного товару перед рішенням.','tiny muted top-gap'));

  if(t.correctionBlockReason)drawer.append(notice(correctionBlockText(t.correctionBlockReason),'warn'));
  renderPhotoSelectionControl(drawer,run,key,t);
  const acts=node('div',undefined,'actions');
  for(const [action,label]of targetActions(t)){
    // Legacy STOP drafts and retries remain valid; new decisions use REJECT.
    if(action==='STOP')continue;
    const b=button(decisionActionLabel(action,label),()=>openDecision(key,action),action==='APPROVE'?'primary small':action==='STOP'?'danger small':'small');
    b.disabled=hasMutation();
    appendDecisionAction(acts,b,action);
  }

  drawer.append(acts,node('p','Виправлення — пропозиція. Рішення не створює клієнтський експорт.','tiny muted top-gap'),diagnostic('Технічні докази та прив’язка',{
    target:t,
    evidence:e,
    current
  }
  ));

}

let decisionActionDescriptionId=0;
function decisionActionLabel(action: string,fallback: string){
  return ({REJECT:'Відхилити дані',STOP:'Заборонити використання',CORRECT:'Запропонувати виправлення'} as Record<string,string>)[action]||fallback;
}
function decisionTargetScope(){
  const target=state.run?.reviewTargets[state.selectedKey||''];
  if(target?.kind==='RUN')return 'Область рішення: весь запуск і всі його товари.';
  if(target?.kind==='ROW')return 'Область рішення: цей товар і всі його поля.';
  if(target?.kind==='IDENTITY'||target?.kind==='PDF_SOURCE')return 'Область рішення: відповідність джерела точному товару. Впливає на використання доказів цього товару.';
  if(target)return 'Область рішення: '+kindLabel(target.kind)+' · '+fieldLabel(target.fieldName||target.label)+'.';
  return 'Область рішення: вибраний об’єкт перевірки.';
}
function appendDecisionAction(container: HTMLElement,control: HTMLButtonElement,action: string){
  if(!container.children.length){
    container.className+=' decision-actions';
    container.append(node('p',decisionTargetScope(),'decision-action-scope tiny muted'));
  }
  const descriptions: Record<string,string>={
    APPROVE:'Підтверджує лише вибраний об’єкт. Готовність товару й експорту перевіряється окремо.',
    REJECT:'Позначає вибрані дані як непридатні та блокує їх використання. Вибрана дія записується в історії.',
    STOP:'Блокує використання вибраного об’єкта. Наразі має такий самий вплив, як відхилення. Збір доказів не скасовується.',
    CORRECT:'Зберігає ваш варіант і вибрану дію в історії та блокує автоматичне прийняття цього поля. Оригінал зберігається. Перевірте пропозицію, окремо погодьте її та вручну оберіть у кінцевій версії.',
    FAMILY_ONLY:'Позначає застосовність лише до серії. Це не підтвердження відповідності точному товару.'
  };
  const item=node('div',undefined,'decision-action'),description=node('p',descriptions[action]||'Рішення записується для вибраного об’єкта.','tiny muted decision-action-description');
  description.id='decision-action-description-'+(++decisionActionDescriptionId);
  control.setAttribute('aria-describedby',description.id);
  control.dataset.decisionAction=action;
  item.append(control,description);container.append(item);
}

function targetActions(t: ReviewTarget){
  if(t.photoSelection?.state==='EXCLUDED')return [];
  if(t.optionalOmission)return [];
  if(['SOURCE_APPLICABILITY','SOURCE_FACT'].includes(t.kind))return [];
  const actions: Array<[string, string]>=[];
  if(t.canApprove&&!t.automaticAccepted)actions.push(['APPROVE',t.kind==='PDF_CELL'?'Зіставити й погодити':t.kind==='PDF_SOURCE'?'PDF для точного SKU':'Погодити']);
  actions.push(['REJECT','Відхилити'],['STOP','Зупинити']);
  if(t.canCorrect&&!t.correctionBlockReason&&t.kind!=='CORRECTION')actions.push(['CORRECT','Виправити']);
  if(['ASSET','PDF_CELL','PDF_SOURCE'].includes(t.kind))actions.push(['FAMILY_ONLY','Лише серія']);
  return actions;
}

let dialogContext: DialogContext | null=null;

// Generated audit metadata records the explicit local action, never a personal identity.
const localOperator='local-operator';
function operatorActionReason(action: string): string {
  const actions:Record<string,string>={APPROVE:'погодити вибрані дані',REJECT:'відхилити вибрані дані',STOP:'заборонити використання вибраних даних',CORRECT:'створити пропозицію виправлення',FAMILY_ONLY:'позначити застосовність лише до серії',DEFER:'відкласти питання',RESUME:'повернути питання до перевірки',EXCLUDE:'не включати фото у фінальну версію',RESTORE:'повернути фото до вибору',SOURCE_FACTS:'погодити лише позначені характеристики',SOURCE_APPLICABILITY:'підтвердити відповідність документа',FINAL_FIELDS:'погодити лише позначені кінцеві значення',BRAND_RULES:'застосувати підтверджений список правил бренду',EMPTY:'залишити умовне поле порожнім',MISSING_PHOTO:'позначити відсутність придатного фото'};
  return 'Запис явної дії локального оператора: '+(actions[action]||action)+'.';
}
function decisionScopeSummary(action: string,final: boolean){
  if(action==='APPROVE')return final?'Погодження лише цього кінцевого значення у поточній версії.':'Погодження лише конкретного об’єкта доказів. Кінцева версія погоджується окремо.';
  if(action==='CORRECT')return final?'Ваш варіант записується як пропозиція. Щоб змінити збережену версію, створіть нову версію через джерела та перевірте її окремо.':'Ваш варіант і вибрана дія зберігаються в історії. Вихідне поле не приймається автоматично. Пропозиція проходить окрему перевірку й погодження. Потім вручну оберіть її у кінцевій версії; кінцеве значення також потребує погодження.';
  if(action==='REJECT')return final?'Вибране кінцеве значення позначається як непридатне для використання.':'Вибрані дані позначаються як непридатні для використання.';
  if(action==='STOP')return 'Забороняється використання вибраного об’єкта перевірки. Поточний вплив на перевірки та експорт такий самий, як у відхилення. Це не команда скасування збору доказів.';
  if(action==='FAMILY_ONLY')return 'Джерело позначається як застосовне лише до серії. Це не підтверджує відповідність точному Part # / варіанту.';
  return 'Вибрана дія зберігається в історії рішень.';
}

function openDecision(key: string,action: string){
  captureDecisionDraft();
  decisionDraftDirty=false;
  if(pendingDecision){
    message('Спочатку повторіть збережене рішення з невизначеним результатом.','warn');
    return;
  }
  if(pendingFinal||pendingLaunch){
    message('Спочатку з’ясуйте результат попереднього запиту.','warn');
    return;
  }
  document.querySelectorAll('#content [data-draft-kind="decision"]').forEach(panel=>panel.remove());
  const run=state.run!,t=run.reviewTargets[key];
  dialogContext={
    runId:run.runId,
    revision:targetRevision(run,t),
    key,
    action,
    latestId:run.latestDecisionIds?.[key]??null,
    target:t
  }
  ;
  $('decision-title').textContent=t.kind==='CORRECTION'?(action==='APPROVE'?'Перевірити й погодити виправлення':action==='REJECT'?'Відхилити виправлення':actionNames[action]):actionNames[action];
  const row=run.rows.find(r=>r.rowId===t.rowId);
  $('decision-target').textContent=(row?.partNumber||t.rowId||'Весь запуск')+' · '+(['FIELD','FINAL_FIELD'].includes(t.kind)?fieldLabel(t.label||t.fieldName||''):t.label||kindLabel(t.kind));
  $('decision-summary').textContent=decisionScopeSummary(action,run.reportKind==='FINAL_REVIEW');
  $('corrected-value').value=typeof t.value==='string'?t.value:'';
  $('decision-error').textContent='';
  setupCorrectionForm(run,t,action);
  $('exact-confirm').checked=false;
  const pdf=action==='APPROVE'&&t.kind==='PDF_CELL';
  $('mapping-area').classList.toggle('hide',!pdf);
  $('correction-area').classList.toggle('hide',action!=='CORRECT');
  $('exact-area').classList.toggle('hide',!(action==='APPROVE'&&['PDF_CELL','PDF_SOURCE','CORRECTION'].includes(t.kind)));
  clear($('pdf-field'));
  for(const [i,o]of(t.mappingOptions||[]).entries()){
    const option=node('option',fieldLabel(o.fieldName)+' · колонка '+o.columnIndex);
    option.value=String(i);
    $('pdf-field').append(option);
  }
  $('pdf-unit').value='';
  $('pdf-field').onchange=updatePdfUnit;
  updatePdfUnit();
  $('submit-decision').disabled=false;
  $('submit-decision').formNoValidate=false;
  $('submit-decision').textContent='Записати рішення';
  syncDecisionPresentation();
  renderDecisionDrafts();
  $('decision-dialog').showModal();
  (action==='CORRECT'?$('corrected-value'):!$('exact-area').classList.contains('hide')?$('exact-confirm'):$('submit-decision')).focus();
}

function syncDecisionPresentation(){
  const pending=pendingDecision,locked=!!pending,awaitingDraft=!pending&&unresolvedDecisionDraft();
  for(const id of ['corrected-value'] as const)$(id).readOnly=locked||awaitingDraft;
  $('pdf-field').disabled=locked||awaitingDraft;
  $('exact-confirm').disabled=locked||awaitingDraft;
  lockCorrectionForm(locked||awaitingDraft,pending?.body);
  if(locked){
    $('pdf-unit').disabled=true;
    $('corrected-value').value=typeof pending.body.corrected_value==='string'?pending.body.corrected_value:pending.body.corrected_value?.value||'';
    $('decision-summary').textContent=(state.decisionInFlight?'Надсилаємо збережене рішення для звіту ':'Результат збереженого рішення ще не підтверджено для звіту ')+pending.runId+'. Дія та дані запиту зафіксовані. Поля заблоковані до підтвердження результату; повтор надішле той самий запит.';
  }
  else{
    if(dialogContext)$('decision-summary').textContent=decisionScopeSummary(dialogContext.action,dialogContext.target.kind==='FINAL_FIELD'||state.run?.runId===dialogContext.runId&&state.run.reportKind==='FINAL_REVIEW');
    updatePdfUnit();
    if(awaitingDraft){$('pdf-unit').disabled=true;$('submit-decision').disabled=true;}
    else if(!state.decisionInFlight)$('submit-decision').disabled=false;
  }
}

function updatePdfUnit(){
  const option=dialogContext?.target.mappingOptions?.[Number($('pdf-field').value)],units=option?.fieldName==='Weight'?['lb','kg','g']:['Length','Width','Height'].includes(option?.fieldName!)?['in','cm','mm']:[];
  $('pdf-unit').disabled=!units.length;
  for(const o of $('pdf-unit').options)o.disabled=units.length?!units.includes(o.value):o.value!=='';
  if(!$('pdf-unit').value||!units.includes($('pdf-unit').value))$('pdf-unit').value=units.length?'':'';
}

function closeDialog(){
  if(!state.decisionInFlight){captureDecisionDraft();decisionDraftDirty=false;$('decision-dialog').close();render();}
}

$('close-dialog').onclick=closeDialog;
$('cancel-dialog').onclick=closeDialog;
$('decision-dialog').addEventListener('cancel',e=>{
  if(state.decisionInFlight)e.preventDefault();
  else{captureDecisionDraft();decisionDraftDirty=false;render();}
}
);

$('decision-dialog').addEventListener('close',()=>{if($('decision-dialog').open)return;const host=document.getElementById('decision-draft');if(host)clear(host);render();});

$('decision-form').addEventListener('input',()=>{decisionDraftDirty=true;captureDecisionDraft();});
$('decision-form').addEventListener('change',event=>{if(event.target!==$('exact-confirm')){decisionDraftDirty=true;captureDecisionDraft();}});

$('decision-form').onsubmit=async event=>{
  event.preventDefault();
  if(hasMutation())return;
  if(pendingFinal||pendingLaunch){
    $('decision-error').textContent='Спочатку з’ясуйте результат попереднього збереження або запуску.';
    return;
  }
  if(pendingDecision){
    await retryDecision();
    return;
  }
  if(!dialogContext)return;
  const d=dialogContext,reason=operatorActionReason(d.action),reviewer=localOperator;
  const body: DecisionBody={
    action:d.action,
    reviewer,
    reason,
    idempotency_key:decisionId(),
    expected_revision:d.revision,
    target_key:d.key,
    expected_decision_id:d.latestId,
    corrected_value:null
  }
  ;
  if(d.action==='CORRECT'){
    const error=populateCorrectionBody(body,d.target);
    if(error){$('decision-error').textContent=error;return;}
  }
  if(d.action==='APPROVE'&&['PDF_SOURCE','PDF_CELL','CORRECTION'].includes(d.target.kind)&&!$('exact-confirm').checked){
    $('decision-error').textContent='Підтвердіть точну застосовність джерела.';
    return;
  }
  if(d.action==='APPROVE'&&d.target.kind==='PDF_CELL'){
    const option=d.target.mappingOptions?.[Number($('pdf-field').value)];
    if(!option){
      $('decision-error').textContent='Оберіть поле для зіставлення.';
      return;
    }
    const numeric=['Weight','Length','Width','Height'].includes(option.fieldName),unit=numeric?$('pdf-unit').value:'';
    if(numeric&&!unit){
      $('decision-error').textContent='Оберіть підтверджену одиницю виміру.';
      return;
    }
    body.pdf_mapping={
      fieldName:option.fieldName,
      columnIndex:option.columnIndex,
      unit,
      basis:'PRODUCT'
    }
    ;
  }
  try{
    const next={
      runId:d.runId,
      body
    }
    ;
    storePending('decision',next);
    pendingDecision=next;
  }
  catch(e){
    $('decision-error').textContent='Не вдалося зберегти ключ повтору. Рішення не надіслано.';
    return;
  }
  await retryDecision();
};

async function retryDecision(){
  if(!pendingDecision||state.decisionInFlight)return;
  state.decisionInFlight=true;
  $('submit-decision').disabled=true;
  const pending=pendingDecision;
  const originEpoch=navigationEpoch;
  syncDecisionPresentation();
  try{
    await post('/v1/operator/runs/'+encodeURIComponent(pending.runId)+'/decisions',pending.body);
    storePending('decision',null);
    pendingDecision=null;
    clearDecisionDraft(pending);
    $('decision-dialog').close();
    message('Рішення записано. Кінцева версія та експорт — окремі кроки.');
    if(state.view==='review'&&state.run?.runId===pending.runId)await refreshAfterReviewDecision(pending.runId,originEpoch);
  }
  catch(e){
    if(e instanceof ApiError&&e.status<500&&![401,403].includes(e.status)){
      storePending('decision',null);
      pendingDecision=null;
    }
    const text=(e as Error).message+(pendingDecision?' Результат невизначений. Повторіть збережений запит із тим самим ключем.':' Оновіть докази перед новим рішенням.');
    $('decision-error').textContent=text;
    message(text,'bad');
  }
  finally{
    state.decisionInFlight=false;
    $('submit-decision').disabled=false;
    $('submit-decision').formNoValidate=!!pendingDecision;
    $('submit-decision').textContent=pendingDecision?'Повторити те саме рішення':'Записати рішення';
    syncDecisionPresentation();
    if(state.view==='review'&&!$('decision-dialog').open)render();
  }
}

function agentApprovalLabel(event: {action?:string;actorKind?:string;actorId?:string;carriedFrom?:{runId:string}}|undefined){
  if(event?.carriedFrom){
    const actor=event.actorKind==='AI_AGENT'?'агентом':event.actorKind==='HUMAN'?'людиною':'';
    const verdict=event.action==='REJECT'?'Відхилено':'Схвалено';
    return (actor?verdict+' '+actor+' · перенесено з ':'Перенесено з ')+event.carriedFrom.runId+(event.actorId?' · '+event.actorId:'');
  }
  if(event?.action!=='APPROVE'||event.actorKind!=='AI_AGENT')return '';
  return 'схвалено агентом'+(typeof event.actorId==='string'&&event.actorId?' · '+event.actorId:'');
}

function renderHistory(content: HTMLElement){
  const run=state.run!;
  const card=node('section',undefined,'card');
  card.append(node('h2','Рішення та зміни'),node('p','Рішення стосуються тієї версії доказів, яку перевіряв оператор. Якщо докази змінилися, потрібна повторна перевірка.','tiny muted top-gap'));
  for(const event of run.decisions||[]){
    const h=node('div',undefined,'history-item');
    h.append(node('div',undefined,'row'));
    (h.firstChild as HTMLElement).append(badge(event.action),badge(event.state),node('span','#'+event.decisionId+' · '+(event.reviewer||'Оператор'),'tiny muted'));
    const attribution=agentApprovalLabel(event);
    if(attribution)h.append(node('p',attribution,'tiny muted'));
    h.append(node('p',event.reason||'Причина не вказана'));
    if(event.correctedValue!==undefined&&event.correctedValue!==null)h.append(node('p','Пропозиція:','tiny'),renderReviewValue(specificationRecord(event.correctedValue)?.parameter?'Specification':'',event.correctedValue));
    const target=run.reviewTargets?.[event.targetKey];
    if(target)h.append(node('p',(run.rows.find(r=>r.rowId===target.rowId)?.partNumber||target.rowId||'Весь запуск')+' · '+(['FIELD','FINAL_FIELD'].includes(target.kind)?fieldLabel(target.label):target.label||kindLabel(target.kind)),'tiny muted'));
    card.append(h);
  }
  if(!run.decisions?.length)card.append(empty('Рішень ще немає','Кожна дія буде збережена тут разом із причиною та ревізією.'));
  if(run.legacyDecisions?.length)card.append(notice('Додаткових архівних рішень: '+run.legacyDecisions.length+'. Вони не є поточними погодженнями.','warn'));
  for(const [index,version]of (run.finalVersions||[]).entries()){const b=button('Відкрити версію '+(index+1),()=>loadRun(version),'small top-gap');b.title=version;card.append(b);}
  card.append(diagnostic('Повна технічна діагностика запуску',run));
  content.append(card);
}

const exportIssueNames: Record<string,string>={
  REQUIRED_FIELD_MISSING:'Обов’язкове поле відсутнє. Оберіть підтверджене значення у кінцевій версії.',
  REQUIRED_VALUE_MISSING:'Обов’язкове значення порожнє. Перевірте джерела та вибір у кінцевій версії.',
  NO_UNIQUE_APPROVED_VALUE:'Немає одного чинного погодженого значення. Перевірте вибір та рішення для цього поля.',
  VERSIONED_TAXONOMY_MAPPING_REQUIRED:'Потрібна категорія з чинного довідника та погодження її кінцевого значення.',
  EXACT_IDENTITY_NOT_APPROVED:'Відповідність точному товару ще не погоджено. Перевірте ідентифікацію у джерелах.',
  FINAL_SOURCE_REVIEW_CHANGED:'Джерела або рішення змінилися після збереження версії. Поверніться до джерел і підготуйте нову версію.',
  OPERATOR_STOP_OR_REJECTION:'Для товару або запуску є рішення про зупинення чи відхилення. Перегляньте його причину в історії.',
  FINAL_OPERATOR_STOP_OR_REJECTION:'Для кінцевої версії є рішення про зупинення чи відхилення. Перегляньте його причину в історії.',
  UNRESOLVED_CONFLICT_OR_HOLD:'Є суперечливі докази або блокування товару. Перегляньте джерела та пояснення.',
  MULTIPLE_EXACT_SOURCE_VALUES:'Точні джерела містять різні значення. Потрібна перевірка суперечності.',
  MEDIA_NOT_UNIQUELY_APPROVED:'Для файла немає одного чинного погодження. Перевірте фото або документ у джерелах.',
  PHOTO_WORK_CHANGED_AFTER_FINAL:'На фото знайдено вади або з’явилася новіша оброблена копія. Складіть нову кінцеву версію й перевірте фото.',
  PHOTO_WITH_FLAWS_NEEDS_A_FINAL:'На фото знайдено вади. Складіть кінцеву версію й перевірте фото до й після обробки.',
  MEDIA_NOT_VALID:'Файл не пройшов перевірку. Перегляньте його стан і джерело.',
  MEDIA_FILE_MISSING:'Збережений файл недоступний. Перевірте фото або документ у джерелах.',
  FILENAME_COLLISION:'Різні файли мають однакову назву. Перевірте вибір фото та документів.',
  INVALID_FINAL_CHOICE:'Кінцевий вибір не пройшов перевірку. Перегляньте значення та підтвердні джерела.',
  FINAL_ROW_MISSING:'Товар відсутній у кінцевій версії. Перевірте склад нової версії у редакторі.',
  AUTOMATIC_PROOF_STALE_OR_REJECTED:'Підтвердження автоматичного значення застаріло або відхилене. Перегляньте джерела та чинні рішення.',
  FIELD_PROVENANCE_MISSING:'Для значення бракує підтвердження походження. Перевірте джерело.',
  PHYSICAL_SOURCE_CONFLICT:'Джерела ваги або габаритів суперечать одне одному. Перегляньте фізичні дані.',
  PHYSICAL_EVIDENCE_REQUIRES_FINAL_REVIEW:'Докази ваги або габаритів змінилися. Перевірте кінцеве значення заново.',
  SOLD_UNIT_REQUIRES_FINAL_REVIEW:'Одиниця продажу потребує повторної перевірки у кінцевій версії.',
  ACCESSORIES_UNRESOLVED_CONFLICT:'Є суперечність щодо комплектності та аксесуарів. Перегляньте відповідні джерела.',
  ACCESSORIES_PROOF_STALE_OR_REJECTED:'Підтвердження комплектності застаріло або відхилене. Перевірте джерела та кінцеву версію.',
  CURRENT_DB_REVIEW_REQUIRED:'Поточні рішення перевірки недоступні. Оновіть звіт і повторіть перевірку.',
  ADAPTER_RUN_NOT_FINISHED:'Збір доказів ще не завершено. Перевірте стан запуску в активності.',
  ROW_RUN_NOT_SUCCEEDED:'Обробку цього товару не завершено успішно. Перегляньте стан запуску в активності.',
  PROJECT_CONTEXT_CHANGED:'Правила проєкту змінилися. Перевірте контекст і можливість нового запуску.',
  INVALID_NUMERIC_FORMAT:'Числове значення має неприпустимий формат. Перевірте джерело та кінцевий вибір.',
  THREE_SORTED_PRODUCT_DIMENSIONS_REQUIRED:'Потрібні всі три габарити товару у правильному порядку. Перегляньте докази габаритів.',
  INVALID_UOM:'Одиниця продажу не відповідає допустимому формату. Перевірте кінцеве значення.'
};

function exportIssueLabel(code?: string){
  return code&&exportIssueNames[code]||'Перевірку не пройдено. Перегляньте джерела, кінцеву версію та технічні деталі цієї причини.';
}

function renderExportIssues(container: HTMLElement,run: CabinetRun,check: ExportCheck){
  for(const item of check.information||[]){
    if(item.code==='ABSENT_FROM_INPUT'&&item.severity==='INFO')container.append(notice('Колонка «'+fieldLabel(item.canonicalField)+'» відсутня у вхідній таблиці. '+item.reason+' · Рішення: '+item.decisionRef));
  }
  if(check.code)container.append(node('p',exportIssueLabel(check.code),'tiny top-gap'));
  const groups=new Map<string,NonNullable<ExportCheck['issues']>>();
  for(const issue of check.issues||[]){
    const key=JSON.stringify([issue.rowId,issue.field]);
    if(!groups.has(key))groups.set(key,[]);
    groups.get(key)!.push(issue);
  }
  for(const issues of groups.values()){
    const issue=issues[0],row=run.rows.find(r=>r.rowId===issue.rowId),group=node('section',undefined,'export-issue-group');
    const label=[row?.partNumber|| (issue.rowId?'Товар у звіті не знайдено':'Увесь звіт'),issue.field?fieldLabel(issue.field):'Загальна перевірка'].join(' · ');
    group.append(node('h3',label));
    const reasons=node('ul');
    const seen=new Set<string>();
    for(const item of issues){const identity=JSON.stringify(item);if(seen.has(identity))continue;seen.add(identity);reasons.append(node('li',exportIssueLabel(item.code)));}
    group.append(reasons);
    const target=row&&issue.field?reviewBlocks(run,row).flatMap(block=>block.entries).find(([,t])=>t.rowId===row.rowId&&targetField(t,row)===issue.field):undefined;
    if(row&&target){
      const [key,t]=target,open=button('Перевірити · '+label,()=>{
        currentRoute={...currentRoute,row:row.rowId,key};
        state.rowId=row.rowId;
        state.selectedKey=key;
        state.reviewBlockBinding=JSON.stringify([run.runId,run.reviewRevision,row.rowId]);
        state.openReviewBlocks=new Set([targetField(t,row)]);
        openReviewStage('source');
        const heading=document.getElementById('evidence-heading');
        heading?.focus({preventScroll:true});
        heading?.scrollIntoView({block:'nearest',behavior:'auto'});
      },'small');
      open.dataset.action='export-issue-target';
      open.dataset.rowId=row.rowId;
      open.dataset.key=key;
      group.append(open);
    }
    else{
      group.append(node('p','Прямий перехід до конкретного поля недоступний. Перегляньте відповідний товар і причини у звіті.','tiny muted'));
      group.append(reviewStageButton(run.reportKind==='FINAL_REVIEW'?'До збереженої версії':'До редактора кінцевих значень','final'));
    }
    if(run.reportKind==='FINAL_REVIEW'&&run.sourceBinding?.runId)group.append(button('Переглянути джерела цієї версії',()=>loadRun(run.sourceBinding!.runId),'small'));
    else if(run.reportKind!=='FINAL_REVIEW')group.append(reviewStageButton('Переглянути джерела','source'));
    container.append(group);
  }
}

function renderExport(content: HTMLElement){
  const run=state.run!,card=node('section',undefined,'card stack'),previews=node('div'),result=node('div');
  card.append(node('h2','Готовність експорту'),node('p','Перевіряються кінцеві погодження, актуальність доказів і файли. Перевірка не створює ZIP та не змінює таблицю замовника.','muted'));
  const checkReadiness=async(refresh=false)=>{
    const epoch=state.loadEpoch,check=currentExportCheck(run,refresh);
    b.disabled=true;clear(previews);
    for(const row of run.rows)renderFullProductPreview(previews,run,row,undefined,check);
    result.replaceChildren(node('p','Перевіряю погодження та файли…','tiny muted'));
    try{
      const data=await check;
      if(!card.isConnected||epoch!==state.loadEpoch||state.run!==run)return;
      clear(result).append(notice(data.status==='ELIGIBLE'?'Усі перевірки пройдено. Можна підтвердити створення ZIP.':'Експорт заблоковано. Перевірте наведені причини.',data.status==='ELIGIBLE'?'':'warn'));
      renderExportIssues(result,run,data);renderPackageCreate(result,run,data);
      result.append(diagnostic('Технічний результат перевірки',data));
    }catch(e){
      if(!card.isConnected||epoch!==state.loadEpoch||state.run!==run)return;
      result.replaceChildren(notice('Перевірка недоступна. Оновіть перевірку, щоб визначити готовність експорту.','bad'));
    }finally{if(card.isConnected)b.disabled=false;}
  };
  const b=button('Оновити перевірку',()=>checkReadiness(true),'small');
  card.append(b,result);content.append(card,previews);void checkReadiness();
}

function initialChoices(run: CabinetRun){
  const choices: FinalChoice[]=[];
  for(const [rowId,options]of Object.entries(run.finalSourceOptions||{
  }
  ))for(const [ref,f]of Object.entries(options.facts||{
  }
  ))if(!['Category','Google Product Category','Image','Images','Datasheets','Attributes','Part #','Keywords','Weight','Length','Width','Height','Accessories','Variants'].includes(f.name)&&!choices.some(c=>c.rowId===rowId&&c.field===f.name))choices.push({
    rowId,
    field:f.name,
    kind:'SOURCE',
    ref
  }
  );
  choices.push(...(run.physicalFinalChoices||[]),...(run.accessoriesFinalChoices||[]),...(run.mediaProposals?.choices||[]));
  for(const row of run.rows||[])if((row.specificationDraft?.items.length||row.automaticFields?.Specification?.status==='ACCEPTED')&&editableFields(run,row).includes('Specification')){
    const previous=choices.findIndex(c=>c.rowId===row.rowId&&c.field==='Specification');
    if(previous>=0)choices.splice(previous,1);
    choices.push(row.automaticFields?.Specification?.status==='ACCEPTED'?{rowId:row.rowId,field:'Specification',kind:'AUTOMATIC'}:{rowId:row.rowId,field:'Specification',kind:'SPECIFICATION',base_sha256:row.specificationDraft!.baseSha256,replacements:[]});
  }
  return choices.filter(c=>!run.rows.find(row=>row.rowId===c.rowId)?.optionalOmissions?.[c.field]);
}

function initEditor(run: CabinetRun,override?: FinalChoice[]){
  const binding=CabinetDrafts.canonical(run.finalSourceBinding);
  if(state.editorBinding===binding&&!override)return;
  state.editorChoices=new Map();
  state.preparedEmptyGalleries=new Map();
  for(const c of override||initialChoices(run)){
    state.editorChoices.set(c.rowId+'|'+c.field,structuredClone(c));
    if(c.kind==='MEDIA'&&c.field==='Images'&&Array.isArray(c.refs)&&c.refs.length===0&&run.automaticFieldPolicies?.Images?.requirement==='CONDITIONAL'&&Array.isArray(c.mediaPreparation?.inputRefs)&&c.mediaPreparation.inputRefs.length)state.preparedEmptyGalleries.set(c.rowId+'|'+c.field,JSON.stringify(c));
  }
  for(const row of run.rows||[]){
    const allowed=new Set(editableFields(run,row));
    for(const [key,c]of state.editorChoices)if(c.rowId===row.rowId&&!allowed.has(c.field))state.editorChoices.delete(key);
  }
  state.editorBinding=binding;
  finalDraftDirty=false;
  const working=CabinetDrafts.get('final',run.runId,finalDraftIdentity(run));
  if(!override&&working&&workingDrafts.has(CabinetDrafts.key(working)))applyFinalDraft(working,run);
}

function editableFields(run: CabinetRun,row: CabinetRow){
  const policies=run.automaticFieldPolicies||{
  },all=new Set([...Object.keys(row.optionalOmissions||{}),...Object.keys(policies),...Object.values(run.finalSourceOptions?.[row.rowId]?.facts||{
  }
  ).map(f=>f.name),...Array.from(state.editorChoices.values()).filter(c=>c.rowId===row.rowId).map(c=>c.field),...(row.fields||[]).map(f=>f.name)]);
  return [...all].filter(name=>name&&(!run.inputColumns?.length||run.inputColumns.some(c=>c.fieldName===name&&c.selection==='yes'&&c.canPropose!==false&&!['M','PRESERVE'].includes(c.automation)&&!c.immutable))&&!['Part #','Keywords','Attributes','Variants'].includes(name)&&!name.toLowerCase().startsWith('attr:')&&policies[name]?.automation!=='M'&&!policies[name]?.immutableInput&&!run.inputColumns?.some(c=>c.fieldName===name&&(c.immutable||c.selection==='service'))&&!(name==='Box Qty'&&run.boxQtyPolicy?.mode!=='FILL'));
}

function renderFinal(content: HTMLElement){
  const run=state.run!;
  if(run.reportKind==='FINAL_REVIEW'){
    const c=node('section',undefined,'card stack');
    c.append(node('h2','Збережена незмінна версія'),node('p','Значення цієї версії вже збережені. Перейдіть до кінцевих значень, щоб записати рішення для кожного потрібного поля. Для виправлень створіть нову версію через джерела.','muted'),reviewStageButton('Перевірити кінцеві значення','source'));
    if(run.sourceBinding?.runId)c.append(button('До джерел',()=>loadRun(run.sourceBinding!.runId),'small'),button('Виправити в новій версії',async()=>{
      const choices=structuredClone(run.proposal?.choices||[]),epoch=navigationEpoch+1;
      await loadRun(run.sourceBinding?.runId!);
      if(epoch===navigationEpoch&&state.view==='review'&&state.run?.runId===run.sourceBinding?.runId){
        const source=state.run;
        if(!source)return;
        const existing=source.finalSourceBinding&&CabinetDrafts.get('final',source.runId,finalDraftIdentity(source));
        if(existing){
          initEditor(source);
          await navigate({tab:'final'});
          message('У джерелі вже є локальна чернетка. Відновіть її або відкиньте, перш ніж копіювати збережену версію.','warn');
          return;
        }
        initEditor(source,choices);
        markFinalDraft();
        await navigate({tab:'final'});
      }
    },'primary'));
    c.append(diagnostic('Збережені вибори та походження',run.proposal));
    content.append(c);
    for(const row of run.rows)renderFullProductPreview(content,run,row);
    return;
  }
  if(!run.finalSourceBinding){
    content.append(empty('Редактор кінцевої версії недоступний','У цьому звіті немає потрібних даних для вибору кінцевих значень. Поверніться до джерел, перевірте їх і оновіть звіт.'),reviewStageButton('Повернутися до джерел','source'));
    return;
  }
  initEditor(run);
  const drafts=node('div');drafts.id='final-drafts';content.append(drafts);renderFinalDrafts(drafts,run);
  content.append(notice('1. Погодьте джерела. 2. Оберіть кінцеві значення. 3. Створіть і окремо погодьте нову версію. Збереження форми не надає погодження.'));
  const top=node('div',undefined,'row spread top-gap');
  const select=node('select');
  select.setAttribute('aria-label','Товар для кінцевих значень');
  for(const row of run.rows){
    const o=node('option',row.partNumber||row.rowId);
    o.value=row.rowId;
    select.append(o);
  }
  select.value=state.rowId as string;
  select.onchange=()=>{
    void navigate({row:select.value,key:null,field:null});
  }
  ;
  select.style.maxWidth='320px';
  const save=button('Створити версію для перевірки',()=>saveFinal(false),'primary');
  save.disabled=hasMutation()||!!pendingFinal||!!pendingDecision||!!pendingLaunch||unresolvedFinalDraft(run);
  top.append(select,save);
  content.append(top);
  content.append(node('p',run.rows.length===1?'У цьому звіті один товар. Кнопка створення версії зберігає його поточні вибори.':'Зараз показано один товар. Кнопка створення версії зберігає поточні вибори для всіх '+run.rows.length+' товарів цього звіту, включно з іншими товарами у списку.','tiny muted top-gap'));
  const row=run.rows.find(r=>r.rowId===state.rowId);
  if(!row)return;
  const editor=node('div',undefined,'final-editor top-gap');
  editor.append(node('p','Обов’язкові поля мають містити підтверджене значення. Відсутні вибори потрібно уточнити перед експортом.','tiny muted required-fields-explanation'));
  const fullPreview=node('div');
  const refreshPreview=()=>{clear(fullPreview);renderFullProductPreview(fullPreview,run,row,state.editorChoices);};
  editor.addEventListener('input',refreshPreview);
  editor.addEventListener('change',refreshPreview);
  editor.addEventListener('input',markFinalDraft);
  editor.addEventListener('change',markFinalDraft);
  for(const field of editableFields(run,row))renderEditorField(editor,run,row,field);
  refreshPreview();
  if(pendingFinal||state.finalInFlight||unresolvedFinalDraft(run))for(const input of editor.querySelectorAll<HTMLInputElement|HTMLSelectElement|HTMLTextAreaElement|HTMLButtonElement>('input,select,textarea,button'))input.disabled=true;
  if(!editor.childNodes.length)editor.append(empty('Немає доступних полів для вибору','Перевірте джерела цього товару та правила проєкту, потім оновіть звіт.'),reviewStageButton('Перевірити джерела','source'));
  content.append(editor,fullPreview,node('p','Ключові слова замовника і службові поля не редагуються. Вагу, габарити та комплектність обирають із перевірених доказів; довільні числа й списки для них не вводяться.','tiny muted top-gap'),diagnostic('Технічні доступні джерела',run.finalSourceOptions));
}

/** Fail closed for copied versions, restored drafts and old preparation input references. */
function photoChoiceUnavailable(run:CabinetRun,choice:FinalChoice):boolean{
  if(choice.kind!=='MEDIA'||!['Image','Images'].includes(choice.field))return false;
  const assets=run.finalSourceOptions?.[choice.rowId]?.assets||{};
  if([choice.refs,choice.mediaPreparation?.inputRefs,choice.mediaPreparation?.allSourceRefs].some(refs=>refs!==undefined&&!Array.isArray(refs)))return true;
  const refs=[...(choice.refs||[]),...(choice.mediaPreparation?.inputRefs||[]),...(choice.mediaPreparation?.allSourceRefs||[])];
  if(refs.some(ref=>typeof ref!=='string'||run.reviewTargets?.[ref]?.photoSelection?.state==='EXCLUDED'))return true;
  if(choice.mediaPreparation?.sourceBinding!==undefined&&CabinetDrafts.canonical(choice.mediaPreparation.sourceBinding)!==CabinetDrafts.canonical(run.finalSourceBinding))return true;
  // A retained preparation may refer to historical inputs removed by deduplication.
  // Only its exact trusted marker under the current editor binding permits that absence.
  if(state.editorBinding===CabinetDrafts.canonical(run.finalSourceBinding)&&isPreparedEmptyGallery(run,choice))return false;
  return refs.some(ref=>!assets[ref]);
}
function isPreparedEmptyGallery(run: CabinetRun,choice: FinalChoice){
  return choice.kind==='MEDIA'&&choice.field==='Images'&&Array.isArray(choice.refs)&&choice.refs.length===0&&run.automaticFieldPolicies?.Images?.requirement==='CONDITIONAL'&&Array.isArray(choice.mediaPreparation?.inputRefs)&&choice.mediaPreparation.inputRefs.length>0&&state.preparedEmptyGalleries.get(choice.rowId+'|'+choice.field)===JSON.stringify(choice);
}

function addOption(select: HTMLSelectElement,value: string,label: string){
  const o=node('option',label);
  o.value=value;
  select.append(o);
}

function renderSelectedSourcePreview(preview: HTMLElement,facts: Record<string,SourceFact>,ref: string){
  const fact=facts[ref];
  clear(preview);
  if(fact){const value=renderReviewValue(fact.name,fact.value);value.classList.add('selected-source-value');preview.append(node('strong','Повне обране значення','tiny muted'),value);}
  else preview.append(node('p','Оберіть факт, щоб побачити повне значення перед збереженням.','tiny muted'));
}

function renderEditorField(container: HTMLElement,run: CabinetRun,row: CabinetRow,field: string){
  const key=row.rowId+'|'+field,choice=state.editorChoices.get(key),options=run.finalSourceOptions?.[row.rowId]||{
  },facts=options.facts||{
  },assets=options.assets||{
  },policy=run.automaticFieldPolicies?.[field]||{
  }
  ;
  const card=node('div',undefined,'editor-card');
  if(row.optionalOmissions?.[field]&&!choice){
    card.append(node('h3',fieldLabel(field)),badge('OMITTED'),notice('Необов’язкове поле — даних немає, залишено порожнім.'),diagnostic('Чому поле залишено порожнім',row.optionalOmissions[field]));
    container.append(card);return;
  }
  card.append(node('div',undefined,'row spread'));
  (card.firstChild as HTMLElement).append(node('h3',fieldLabel(field)),node('span',policy.automation==='A'?'Автоматична підготовка':'Перевірка оператором','badge'));
  const mode=node('select');
  mode.setAttribute('aria-label','Спосіб заповнення '+fieldLabel(field));
  addOption(mode,'SKIP','Не додавати · потребує уточнення');
  const physical=['Weight','Length','Width','Height'].includes(field),media=['Image','Images','Datasheets'].includes(field);
  if(physical)addOption(mode,'PHYSICAL','Перевірені докази ваги або габаритів');
  else if(field==='Accessories')addOption(mode,'ACCESSORIES','Перевірений список комплектності та аксесуарів');
  else if(field==='Box Qty')addOption(mode,'AUTOMATIC','Кількість у коробці за правилами проєкту');
  else{
    if(field==='Specification'&&row.specificationDraft?.items.length)addOption(mode,'SPECIFICATION','Повна специфікація зі збереженням усіх параметрів');
    if(field!=='Specification'&&Object.values(options.corrections||{}).some(f=>f.name===field))addOption(mode,'CORRECTION','Вручну обрати погоджене виправлення');
    if(Object.values(facts).some(f=>f.name===field)&&!media&&!['Category','Google Product Category'].includes(field)&&!(field==='Specification'&&row.specificationDraft?.items.length))addOption(mode,'SOURCE','Взяти погоджений факт');
    if(['Name','Description','Specification'].includes(field)&&!(field==='Specification'&&row.specificationDraft?.items.length))addOption(mode,'TEXT','Редакційний текст із погодженими фактами');
    if(['Brand','Brand Name'].includes(field))addOption(mode,'BRAND','Зіставлення із затвердженими правилами бренду');
    if(media)addOption(mode,'MEDIA','Погоджені фото / документи');
    if(['Category','Google Product Category'].includes(field))addOption(mode,'TAXONOMY','Точний шлях у версійованому довіднику');
    if(row.automaticFields?.[field]?.status==='ACCEPTED')addOption(mode,'AUTOMATIC','Чинне автоматично прийняте значення');
  }
  if(policy.requirement==='CONDITIONAL')addOption(mode,'EMPTY','Залишити умовне поле порожнім');
  if(field==='Image')addOption(mode,'MISSING_PHOTO','Явно перевірена відсутність фото');
  if(choice?.kind&&!Array.from(mode.options).some(o=>o.value===choice.kind))addOption(mode,choice.kind,'Збережений вибір: '+choice.kind+' (перевірити)');
  mode.value=choice?.kind||'SKIP';
  const inputs=node('div',undefined,'editor-inputs');
  const draw=()=>{
    clear(inputs);
    const kind=mode.value,c=state.editorChoices.get(key);
    if(kind==='SKIP'){
      state.editorChoices.delete(key);
      inputs.append(node('p','Значення ще не обрано.','tiny muted top-gap'));
      return;
    }
    const base: FinalChoice={
      rowId:row.rowId,
      field,
      kind
    }
    ;
    const current=c?.kind===kind?c:base;
    state.editorChoices.set(key,current);
    if(kind==='SPECIFICATION')renderSpecificationEditor(inputs,run,row,current);
    else if(kind==='SOURCE'||kind==='CORRECTION'){
      const selectedFacts=kind==='CORRECTION'?options.corrections||{}:facts;
      const source=node('select');
      source.setAttribute('aria-label',(kind==='CORRECTION'?'Погоджене виправлення ':'Погоджене джерело ')+fieldLabel(field));
      addOption(source,'','Оберіть конкретний факт');
      for(const [ref,f]of Object.entries(selectedFacts))if(f.name===field)addOption(source,ref,compactReviewValue(field,f.value));
      source.value=current.ref||'';
      const preview=node('div',undefined,'selected-source-preview top-gap');
      preview.dataset.selectedSourcePreview=field;
      preview.dataset.rowId=row.rowId;
      preview.setAttribute('role','region');
      preview.setAttribute('aria-label','Повне обране значення · '+fieldLabel(field));
      renderSelectedSourcePreview(preview,selectedFacts,source.value);
      source.onchange=()=>{
        current.ref=source.value;
        renderSelectedSourcePreview(preview,selectedFacts,source.value);
      }
      ;
      inputs.append(node('label',kind==='CORRECTION'?'Погоджене виправлення · оберіть явно':'Погоджений факт'),source,preview);
      if(kind==='CORRECTION')inputs.append(notice('Після збереження версії потрібно окремо погодити її кінцеве значення.','warn'));
      if(kind==='CORRECTION'&&field==='Specification')inputs.append(notice('Кінцева специфікація міститиме лише цей параметр. Інші характеристики не включаються автоматично. Щоб зберегти кілька параметрів, сформуйте повний текст специфікації з погоджених фактів.','warn'));
      if(!Object.values(selectedFacts).some(f=>f.name===field))inputs.append(notice('Для цього поля ще немає погодженого джерела. Поверніться до джерел і запишіть потрібне рішення.','warn'),reviewStageButton('Перевірити джерела','source'));
    }
    else if(kind==='TEXT'){
      const text=node('textarea');
      text.setAttribute('aria-label','Кінцевий текст '+fieldLabel(field));
      text.value=current.value||'';
      text.oninput=()=>{
        current.value=text.value;
        delete current.draftTransformation;
      }
      ;
      if(field==='Name')text.maxLength=150;
      inputs.append(node('label',field==='Name'?'Назва · до 150 символів':'Кінцевий текст · HTML зберігається як текст'),text,node('p','Оберіть лише атомарні факти, які справді підтверджують текст.','tiny muted top-gap'));
      renderRefs(inputs,{...facts,...options.corrections},current,false);
    }
    else if(kind==='MEDIA'){
      const available=Object.fromEntries(Object.entries(assets).filter(([ref,a])=>field==='Datasheets'?a.mimeType==='application/pdf':a.mimeType?.startsWith('image/')&&run.reviewTargets[ref]?.photoSelection?.state!=='EXCLUDED'));
      if(photoChoiceUnavailable(run,current))inputs.append(notice('Попередній вибір містить фото, які зараз недоступні. Оберіть доступні фото знову; не включені фото можна повернути у джерелах.','warn'),button('Очистити попередній вибір фото',()=>{current.refs=[];delete current.mediaPreparation;delete current.draftTransformation;markFinalDraft();draw();},'small'));
      inputs.append(node('p','Оберіть погоджені файли'+(field==='Image'?' · рівно одне головне фото.':'.'),'tiny muted top-gap'));
      if(isPreparedEmptyGallery(run,current))inputs.append(notice('Підготовлена галерея порожня після усунення повторів. Збережений доказ буде переданий без змін; зміна вибору потребує нового підтвердження.'));
      renderRefs(inputs,available,current,true,field==='Datasheets');
    }
    else if(kind==='TAXONOMY'){
      for(const [prop,label]of [['catalogId','ID версійованого довідника'],['value','Точний повний англомовний шлях']]){
        const input=node('input');
        input.setAttribute('aria-label',label+' · '+fieldLabel(field));
        input.value=current[prop as 'catalogId' | 'value']||'';
        input.oninput=()=>current[prop as 'catalogId' | 'value']=input.value;
        inputs.append(node('label',label),input);
      }
      inputs.append(node('p','Система перевірить, чи є введений шлях у вказаному довіднику. Вкажіть точну категорію з нього.','tiny muted top-gap'));
    }
    else if(kind==='EMPTY'||kind==='MISSING_PHOTO'){
      if(kind==='MISSING_PHOTO'){
        const label=node('label',undefined,'checkbox-line'),check=node('input');
        check.type='checkbox';
        check.checked=current.searchComplete===true;
        check.onchange=()=>current.searchComplete=check.checked;
        label.append(check,node('span','Пошук фото завершено; придатних кандидатів немає.'));
        inputs.append(label);
      }
      if(kind==='MISSING_PHOTO')inputs.append(notice('Помилка завантаження не доводить відсутності фото. Використовується лише чинне правило заглушки.','warn'));
    }
    else if(kind==='PHYSICAL'){
      const v=row.physicalFinalPreview?.values?.[field];
      inputs.append(node('p',v?valueText(v.value):'Повних погоджених доказів ще немає.','field-value'),node('p','Система бере число з перевірених доказів і перевіряє їхню актуальність.','tiny muted'));
      if(v?.method){
        const calculated=['DERIVED_BY_RULE','ENGINEERING_ESTIMATE','DERIVED_NET'].includes(v.method);
        inputs.append(notice(calculated?'Розрахункове значення, не вимір виробника.':['OBSERVED','SOURCE_DECLARED'].includes(v.method)?'Значення наведено у джерелі.':'Перевірте спосіб отримання значення у джерелах і деталях нижче.',calculated?'warn':''),diagnostic('Спосіб отримання фізичного значення',v));
      }
    }
    else if(kind==='ACCESSORIES')inputs.append(node('p',row.accessoriesResolution?.value||'Список комплектності та аксесуарів потребує перевірки.','field-value'));
    else if(kind==='AUTOMATIC')inputs.append(node('p',valueText(row.automaticFields?.[field]?.value),'field-value'),node('p','Під час створення версії система повторно перевірить, чи значення відповідає правилам проєкту.','tiny muted'));
    else if(kind==='BRAND')inputs.append(node('p','Значення визначають затверджені правила зіставлення бренду.','tiny muted top-gap'));
    else inputs.append(node('p','Збережений спеціальний вибір залишено без змін. Для зміни використайте доступний стандартний спосіб.','tiny muted top-gap'));
  }
  ;
  mode.onchange=()=>{
    state.editorChoices.delete(key);
    draw();
  }
  ;
  card.append(node('label','Як заповнювати'),mode,inputs);
  draw();
  container.append(card);
}

function renderRefs(container: HTMLElement,options: Record<string, Evidence>,choice: FinalChoice,isMedia: boolean,withRoles=false){
  const refs=node('div',undefined,'refs'),selected=new Set(choice.refs||[]),roleByRef=new Map((choice.refs||[]).map((ref,i)=>[ref,choice.roles?.[i]||'SpecificationSheet']));
  for(const [ref,item]of Object.entries(options)){
    if(!isMedia&&['Manuf Link','Keywords','Attributes','Category','Google Product Category','Image','Images','Datasheets'].includes(item.name!))continue;
    const line=node('div');
    const label=node('label',undefined,'ref-option'),checkbox=node('input');
    checkbox.type='checkbox';
    checkbox.checked=selected.has(ref);
    checkbox.onchange=()=>{
      if(checkbox.checked)selected.add(ref);
      else selected.delete(ref);
      choice.refs=[...selected];
      if(withRoles)choice.roles=choice.refs.map(r=>roleByRef.get(r)||'SpecificationSheet');
      delete choice.draftTransformation;
      delete choice.mediaPreparation;
    }
    ;
    label.append(checkbox,node('span',isMedia?item.filename:fieldLabel(item.name||'')+' · '+compactReviewValue(item.name||'',item.value)));
    line.append(label);
    if(withRoles){
      const role=node('select');
      role.setAttribute('aria-label','Тип документа '+item.filename);
      addOption(role,'SpecificationSheet','Специфікація / datasheet');
      addOption(role,'ManualsTutorials','Інструкція / посібник');
      role.value=roleByRef.get(ref)||'SpecificationSheet';
      role.onchange=()=>{
        roleByRef.set(ref,role.value);
        choice.roles=(choice.refs||[]).map(r=>roleByRef.get(r)||'SpecificationSheet');
        delete choice.mediaPreparation;
      }
      ;
      line.append(role);
    }
    refs.append(line);
  }
  container.append(refs);
  if(!refs.childNodes.length)container.append(notice('Погоджених точних джерел для цього способу ще немає. Поверніться до джерел і перевірте потрібні факти або файли.','warn'),reviewStageButton('Перевірити джерела','source'));
}

async function saveFinal(retry: boolean){
  if(state.finalInFlight)return;
  if(pendingDecision||pendingLaunch){
    message('Спочатку з’ясуйте результат попереднього запиту.','warn');
    return;
  }
  try{
    if(!retry){
      if(pendingFinal)throw new Error('Повторіть попереднє збереження.');
      const run=state.run!,choices=Array.from(state.editorChoices.values()).map(c=>structuredClone(c));
      for(const c of choices){
        if(photoChoiceUnavailable(run,c))throw new Error(fieldLabel(c.field)+': попередній вибір містить недоступні фото. Оберіть доступні фото знову.');
        if(['SOURCE','CORRECTION'].includes(c.kind)&&!c.ref)throw new Error(c.field+': оберіть погоджений факт.');
        if(['TEXT','TAXONOMY'].includes(c.kind)&&!c.value?.trim())throw new Error(c.field+': значення порожнє.');
        if(c.kind==='TEXT'&&!c.refs?.length)throw new Error(c.field+': оберіть факти для тексту.');
        if(c.kind==='MEDIA'&&!c.refs?.length&&!isPreparedEmptyGallery(run,c))throw new Error(c.field+': оберіть погоджені файли.');
        if(c.field==='Image'&&c.kind==='MEDIA'&&c.refs!.length!==1)throw new Error('Image: оберіть рівно одне головне фото.');
        if(c.kind==='TAXONOMY'&&!c.catalogId?.trim())throw new Error(c.field+': вкажіть довідник.');
        if(c.kind==='MISSING_PHOTO'&&c.searchComplete!==true)throw new Error('Image: явно підтвердіть завершення пошуку.');
        if(['EMPTY','MISSING_PHOTO'].includes(c.kind)&&!c.reason?.trim())c.reason=operatorActionReason(c.kind);
      }
      const next={
        runId:run.runId,
        body:{
          source:run.finalSourceBinding,
          choices
        }
      }
      ;
      storePending('final',next);
      pendingFinal=next;
    }
    if(!pendingFinal)return;
    state.finalInFlight=true;
    render();
    const pending=pendingFinal,created=await post<FinalVersionResult>('/v1/operator/runs/'+encodeURIComponent(pending.runId)+'/final-values',pending.body);
    storePending('final',null);
    pendingFinal=null;
    clearFinalDraft(pending);
    message('Створено нову версію для окремого погодження. Експорт ще не дозволено.');
    if(state.view==='review'&&state.run?.runId===pending.runId)await loadRun(created.runId);
  }
  catch(e){
    if(e instanceof ApiError&&e.status<500&&![401,403].includes(e.status)){
      storePending('final',null);
      pendingFinal=null;
    }
    message('Версію не підтверджено: '+(e as Error).message+(pendingFinal?' Повторіть точний збережений запит.':''),'bad');
  }
  finally{
    state.finalInFlight=false;
    render();
  }
}

function renderSession(content: HTMLElement){

  const panel=node('section',undefined,'card stack');

  panel.append(node('h1',sessionState==='error'?'Не вдалося підключити кабінет':'Підключення кабінету'),node('p',sessionState==='error'?'Сервіс тимчасово недоступний. Збережені запити залишаються у цьому браузері. Повторіть підключення, щоб продовжити.':'Очікуємо безпечну сесію сервісу…','muted'));

  panel.setAttribute('role',sessionState==='error'?'alert':'status');

  if(sessionState==='error')panel.append(button('Повторити підключення',()=>bootstrapSession(),'primary'));

  content.append(panel);

}

async function bootstrapSession(){

  if(sessionState==='loading'||sessionState==='ready')return;

  sessionState='loading';
  csrf=null;
  message('');
  render();

  const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),10000);

  try{

    const session=await api<{ csrfToken: string }>('/v1/operator/session',{
      cache:'no-store',
      signal:controller.signal
    }
    );

    if(!session||typeof session.csrfToken!=='string'||session.csrfToken.length<1||session.csrfToken.length>512||/[\s\x00-\x1f\x7f]/.test(session.csrfToken))throw new Error('Сервіс повернув некоректну сесію.');

    csrf=session.csrfToken;
    sessionState='ready';
    await applyLocation('replace');
    await refreshOverview();

  }
  catch{
    csrf=null;
    sessionState='error';
    render();
  }
  finally{
    clearTimeout(timer);
  }

}

// Bootstrap performs reads only; saved mutation requests require an explicit operator action.
bootstrapSession();

setInterval(()=>{
  if(sessionState!=='ready'||document.hidden||hasMutation()||!['home','activity'].includes(state.view))return;
  if(state.view==='home'&&CabinetIntake.hasWork())return;
  refreshOverview().catch(()=>{
  }
  );
},15000);
