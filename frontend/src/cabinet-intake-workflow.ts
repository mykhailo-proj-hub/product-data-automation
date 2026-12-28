/** M01 context/selection commands echo server-owned bindings and durable receipts. */
interface IntakeWorkflowExpected {
  workflowRevision:number;snapshotId:string;snapshotDigest:string;draftVersion:string;
  appliedContextVersion:string|null;selectionVersion:number;selectionDigest:string;
  rulesHash:string;policyHash:string;activeTaskId:string|null;producerGeneration:number;restoreGeneration:string;markRevision:number;
}
interface IntakeContextField {value:unknown;kind?:string;provenance?:Array<{source:string;reference:string}>;}
interface IntakeContextDraft {draftVersion:string;questions:string[];fields:Record<string,IntakeContextField>;
  inputSummary:{manufacturers?:Record<string,string[]>;brands?:Record<string,string[]>};
  columns:Array<{columnIndex:number;rawHeader:string;canonicalField:string|null;baseRole:string;effectiveRole:string}>;}
interface IntakeWorkflowRow {rowId:string;sourceRow:number;partText:string|null;issues:IntakeIssue[];}
interface IntakeWorkflowGroup {fingerprint:string;kind:string;rowIds:string[];
  rows:Array<{sourceId:string;rowNumber:number;partText:string;comparisonReasons:string[]}>;
  exactSubgroups:Array<{partText:string;rowIds:string[]}>;differingColumns:Array<{columnIndex:number;rawHeader:string}>;}
interface IntakeWorkflowView {
  projectId:string;workflowRevision:number;expected:IntakeWorkflowExpected;contextDraft:IntakeContextDraft;
  appliedContext:{appliedVersion:string;manufacturer:string|null}|null;
  selection:{selectionVersion:number;selectionDigest:string;keptRowIds:string[];excludedRowIds:string[];
    unresolvedGroups:Array<{groupFingerprint:string;rowIds:string[]}>;rowBlockers:IntakeIssue[];inputSelectionReady:boolean};
  marks:CabinetMarkSummary;
  handoff:{state:string;selectedCount:number;blockers:Array<{code:string;message:string;rowIds?:string[]}>};
  activation?:{canPrepare:boolean;blockers:Array<{code:string;message:string;rowIds?:string[]}>;willReuseContext:boolean};
  rows:IntakeWorkflowRow[];groups:IntakeWorkflowGroup[];activeTask:Record<string,unknown>|null;
}
interface IntakeWorkflowReply {replayed:boolean;receipt:unknown;workflow:IntakeWorkflowView;}
interface IntakeWorkflowCommand {action:'KEEP_SELECTED'|'KEEP_ALL_VARIANTS'|'KEEP_ORIGINALS'|'INPUT_EXCLUDE';scopeRowIds:string[];keepRowIds?:string[];groupFingerprint?:string;}
interface IntakeSelectionPreview {previewDigest:string;preview:{keptRowIds:string[];excludedRowIds:string[]};expected:IntakeWorkflowExpected;}
interface IntakeWorkflowPending {suffix:string;body:Record<string,unknown>;}
interface IntakeWorkflowDraft {basis:IntakeWorkflowExpected;values:Record<string,unknown>|null;choices?:Record<string,string[]>;editedFields?:string[];}
interface IntakeWorkflowPanel {
  projectId:string;snapshotId:string;host:HTMLElement|null;transport:IntakeTransport|null;
  view:IntakeWorkflowView|null;loading:boolean;busy:boolean;notFound:boolean;error:string;notice:string;
  pending:IntakeWorkflowPending|null;knownStale:boolean;dirty:boolean;values:Record<string,unknown>|null;
  savedDraft:IntakeWorkflowDraft|null;preview:IntakeSelectionPreview|null;previewBody:Record<string,unknown>|null;
  draftBasis:IntakeWorkflowExpected|null;choices:Record<string,string[]>;reviewRequired:boolean;editedFields:string[];
  snapshotRows:Map<string,number>;
}

const CabinetIntakeWorkflow=(()=>{
  const panels=new Map<string,IntakeWorkflowPanel>(),namespace='operator-intake-workflow-v1';
  const labels:Record<string,string>={MANUFACTURER_REQUIRED:'Укажіть виробника.',MANUFACTURER_CONFLICT:'У таблиці зазначено різних виробників. Уточніть, якому виробнику належить цей проєкт.',
    MANUFACTURER_RESOLUTION_STALE:'Попереднє уточнення виробника застаріло. Перевірте нові дані.',PART_COLUMN_MAPPING_REQUIRED:'Визначте одну колонку артикула «Part #».',
    MANUFACTURER_REQUIRES_EXPLICIT_SOURCE:'Виробника потрібно підтвердити наданими даними.',REQUIREMENTS_CONFLICT:'Є суперечності у вимогах проєкту.',
    RESTORE_REQUIRED:'Систему відновлено з копії. Потрібна перевірка актуальності перед новими діями.',RESTORE_QUARANTINE:'Триває звірка після відновлення резервної копії.',
    STALE_BASIS:'Дані змінилися. Оновіть основу й перегляньте свою дію.',REQUEST_KEY_CONFLICT:'Цей запит уже пов’язаний з іншою дією. Перевірте стан.',
    PREVIEW_CHANGED:'Попередній перегляд застарів. Сформуйте новий відбір.',COMMENT_REQUIRED:'Потрібні позначки повторів у колонці Comment.',
    COMMENT_PENDING:'Позначки повторів ще не підтверджені в Google-таблиці.',COMMENT_COLUMN_MISSING:'У таблиці немає визначеної колонки Comment для позначок повторів.',
    COMMENT_FORMULA:'У клітинці Comment є формула. Автоматичний запис у неї заборонений.',CONTEXT_REQUIRED:'Застосуйте перевірений контекст.',
    SELECTION_UNRESOLVED:'Розв’яжіть питання щодо рядків і повторів.',NO_ROWS:'Не залишилося рядків для обробки.',
    RESTORE_NOT_READY:'Триває перевірка після відновлення. Нові рішення тимчасово недоступні.',
    HANDOFF_BLOCKED:'Спочатку усуньте перелічені перешкоди для підготовки завдання.',
    INVALID_CONTEXT:'Перевірте введені налаштування контексту та призначення колонок.',
    INVALID_SELECTION:'Перевірте вибрані рядки цієї групи.',CONTEXT_NOT_APPLIED:'Застосуйте контекст для поточного читання таблиці.',
    CONTEXT_STALE:'Контекст потребує повторної перевірки для поточного читання.',
    MARKS_PENDING:'Потрібні позначки повторів ще не підтверджені.',
    REQUEST_INVALID:'Перевірте введені налаштування та повторіть дію.',
    COMMENT_COLUMN_REQUIRED:'У таблиці потрібна колонка Comment для позначок повторів.',
    COMMENT_FORMULA_PROTECTED:'У Comment є формула. Потрібно зберегти її та узгодити інше місце для позначки.',
    COMMENT_WRITER_UNAVAILABLE:'Безпечний запис позначок Comment ще не налаштовано. Підготовку буде доступно після підключення та перевірки запису.',
    APPLIED_CONTEXT_REQUIRED:'Застосуйте перевірений контекст проєкту.',
    APPLIED_BASIS_REQUIRED:'Застосуйте контекст і відбір для поточного читання таблиці.',
    DUPLICATE_DECISION_REQUIRED:'Виберіть рішення для кожної групи повторів.',
    COHERENT_CAPTURE_REQUIRED:'Потрібно повторно прочитати узгоджену таблицю.',
    WORKFLOW_UNAVAILABLE:'Підготовка проєкту тимчасово недоступна. Спробуйте оновити стан пізніше.',
    RESTORE_AUTHORITY_UNAVAILABLE:'Перевірка стану після відновлення тимчасово недоступна. Нові дії призупинено.',
    CAPABILITY_UNAVAILABLE:'Безпечний запис позначок у Comment ще недоступний.',
    MARK_RESULT_UNKNOWN:'Результат запису позначок невідомий. Спочатку потрібно перевірити попередню спробу.',
    MARK_STALE:'Вхідні дані або позначки змінилися. Перечитайте таблицю перед продовженням.'};
  function element<K extends keyof HTMLElementTagNameMap>(tag:K,text?:string,cls?:string):HTMLElementTagNameMap[K]{
    const result=document.createElement(tag);if(text!==undefined)result.textContent=text;if(cls)result.className=cls;return result;
  }
  const text=(value:unknown)=>typeof value==='string'?value:'';
  function object(value:unknown):Record<string,unknown>{return value&&typeof value==='object'&&!Array.isArray(value)?value as Record<string,unknown>:{};}
  function values(view:IntakeWorkflowView):Record<string,unknown>{return Object.fromEntries(Object.entries(view.contextDraft.fields).map(([key,field])=>[key,structuredClone(field.value)]));}
  function path(panel:IntakeWorkflowPanel){return '/v1/operator/intake/'+encodeURIComponent(panel.projectId)+'/workflow';}
  function status(error:unknown){return typeof error==='object'&&error!==null&&'status' in error?Number(error.status):0;}
  function errorCode(error:unknown):string{try{return text(JSON.parse(error instanceof Error?error.message:String(error)).code);}catch{return '';}}
  function staleError(error:unknown){return status(error)===409&&!['APPLIED_CONTEXT_REQUIRED','CONTEXT_NOT_APPLIED'].includes(errorCode(error));}
  function message(error:unknown):string{
    const raw=error instanceof Error?error.message:String(error);
    try{const data=JSON.parse(raw) as {code?:string;message?:string;blockers?:Array<{code:string}>};
      const detail=(data.blockers||[]).map(item=>labels[item.code]).filter(Boolean).join(' ');
      return (labels[data.code||'']||(data.message&&/[а-яіїєґ]/i.test(data.message)?data.message:'')||errorFallback(error))+(detail?' '+detail:'');
    }catch{return /[а-яіїєґ]/i.test(raw)?raw:errorFallback(error);}
  }
  function errorFallback(error:unknown){return status(error)===422?'Дію не збережено. Перевірте введені дані та виправте налаштування.':status(error)===409?labels.STALE_BASIS:status(error)===401||status(error)===403?'Потрібно відновити доступ до кабінету. Ваші зміни збережено в цій вкладці.':'Не вдалося отримати підтвердження від сервера. Ваші зміни збережено в цій вкладці.';}
  function loadSaved(projectId:string):{pending:IntakeWorkflowPending|null;draft:IntakeWorkflowDraft|null;error:string;notice:string;knownStale:boolean}{
    try{
      const saved=JSON.parse(sessionStorage.getItem(namespace+':'+projectId)||'null');
      const pending=saved?.pending;
      return {pending:pending&&typeof pending.suffix==='string'&&pending.body&&typeof pending.body.requestId==='string'?pending:null,
        draft:saved?.draft&&saved.draft.basis&&(saved.draft.values||saved.draft.choices)?saved.draft:null,
        error:text(saved?.error),notice:text(saved?.notice),knownStale:saved?.knownStale===true};
    }catch{return {pending:null,draft:null,error:'',notice:'',knownStale:false};}
  }
  function localWork(panel:IntakeWorkflowPanel){return panel.dirty||Object.keys(panel.choices).length>0;}
  function hasWork(panel:IntakeWorkflowPanel){return panel.busy||!!panel.pending||localWork(panel)||!!panel.savedDraft||!!panel.preview;}
  function touch(panel:IntakeWorkflowPanel){
    if(!panel.draftBasis&&panel.view)panel.draftBasis=structuredClone(panel.view.expected);panel.preview=null;panel.previewBody=null;
    panel.host?.querySelector('[data-workflow-preview]')?.remove();
  }
  function edit(panel:IntakeWorkflowPanel,field:string,value:unknown){
    if(!panel.values)panel.values=values(panel.view!);touch(panel);panel.values[field]=value;
    if(!panel.editedFields.includes(field))panel.editedFields.push(field);panel.dirty=true;persist(panel);
    const activate=panel.host?.querySelector<HTMLButtonElement>('[data-workflow-activate]');if(activate)activate.disabled=true;
    const discard=panel.host?.querySelector<HTMLButtonElement>('[data-workflow-discard]');if(discard)discard.hidden=false;
  }
  function persist(panel:IntakeWorkflowPanel){
    try{sessionStorage.setItem(namespace+':'+panel.projectId,JSON.stringify({pending:panel.pending,
      draft:localWork(panel)&&panel.view?{basis:panel.draftBasis||panel.view.expected,values:panel.dirty?panel.values:null,choices:panel.choices,editedFields:panel.editedFields}:panel.savedDraft,
      error:panel.error,notice:panel.notice,knownStale:panel.knownStale}));}
    catch{panel.notice='Браузер не зміг зберегти чернетку. Не закривайте вкладку, доки не завершите дію.';}
  }
  function button(panel:IntakeWorkflowPanel,label:string,action:()=>void,cls='small',disabled=false){
    const result=element('button',label,cls);result.type='button';result.disabled=panel.busy||panel.loading||disabled;result.addEventListener('click',action);return result;
  }
  function input(panel:IntakeWorkflowPanel,parent:HTMLElement,label:string,field:string,type='text',help?:string){
    const id='intake-context-'+field+'-'+panel.projectId;
    const caption=element('label',label);caption.htmlFor=id;
    const control=element(type==='textarea'?'textarea':'input');control.id=id;
    if(control instanceof HTMLInputElement)control.type=type;
    const current=(panel.values||values(panel.view!))[field];
    control.value=Array.isArray(current)?current.map(String).join('\n'):text(current);
    control.disabled=panel.busy||!!panel.pending||!!panel.savedDraft;
    control.addEventListener('input',()=>{
      edit(panel,field,['sourceUrls','brands','searchHints'].includes(field)?control.value.split('\n').map(line=>line.trim()).filter(Boolean):control.value.trim()||null);
    });
    parent.append(caption,control);if(help)parent.append(element('p',help,'tiny muted'));return control;
  }
  async function refresh(panel:IntakeWorkflowPanel,explicit=false){
    if(panel.loading||panel.busy||!panel.transport)return;panel.loading=true;draw(panel);
    try{
      panel.view=await panel.transport.get<IntakeWorkflowView>(path(panel));panel.notFound=false;panel.preview=null;panel.previewBody=null;
      if(panel.values){const current=values(panel.view);for(const key of panel.editedFields)current[key]=panel.values[key];panel.values=current;}
      panel.reviewRequired=panel.dirty&&!!panel.draftBasis&&JSON.stringify(panel.draftBasis)!==JSON.stringify(panel.view.expected);
      if(explicit)panel.knownStale=false;persist(panel);
    }catch(error){if(status(error)===404){panel.notFound=true;panel.view=null;}else panel.error=message(error);}
    finally{panel.loading=false;persist(panel);draw(panel);}
  }
  async function mutate(panel:IntakeWorkflowPanel,suffix:string,body:Record<string,unknown>,retry=false):Promise<boolean>{
    if(panel.busy||panel.loading||!panel.transport)return false;
    if(!retry&&(panel.knownStale||panel.reviewRequired||panel.savedDraft)){panel.error='Перевірте збережені зміни та актуальну основу перед новою дією.';draw(panel);return false;}
    if(panel.pending&&!retry){panel.error='Спочатку з’ясуйте результат попереднього запиту.';draw(panel);return false;}
    panel.pending=retry?panel.pending:{suffix,body:structuredClone(body)};if(!panel.pending)return false;
    persist(panel);panel.busy=true;panel.error='';draw(panel);
    try{
      const sent=panel.pending;
      const reply=await panel.transport.post<IntakeWorkflowReply>(path(panel)+sent.suffix,sent.body);
      panel.view=reply.workflow;panel.pending=null;panel.notFound=false;panel.knownStale=false;panel.preview=null;panel.previewBody=null;
      if(sent.suffix==='/context/draft'){
        panel.dirty=false;panel.values=null;panel.editedFields=[];panel.reviewRequired=false;
        if(panel.savedDraft){panel.savedDraft.values=null;if(!Object.keys(panel.savedDraft.choices||{}).length)panel.savedDraft=null;}
      }
      if(sent.suffix==='/selection/apply'){
        const command=object(sent.body.command),fingerprint=text(command.groupFingerprint);
        if(fingerprint){delete panel.choices[fingerprint];if(panel.savedDraft?.choices)delete panel.savedDraft.choices[fingerprint];}
        if(panel.savedDraft&&!panel.savedDraft.values&&!Object.keys(panel.savedDraft.choices||{}).length)panel.savedDraft=null;
      }
      if(!localWork(panel))panel.draftBasis=null;
      panel.reviewRequired=panel.dirty&&!!panel.draftBasis&&JSON.stringify(panel.draftBasis)!==JSON.stringify(panel.view.expected);
      panel.notice=reply.replayed?'Знайдено збережений результат цього запиту.':'Рішення збережено.';
      persist(panel);return true;
    }catch(error){
      panel.error=message(error);panel.knownStale=staleError(error);
      // A rejected command cannot have committed. Unknown transport/server outcomes
      // keep the exact request until an explicit idempotent retry confirms it.
      if(status(error)>=400&&status(error)<500&&status(error)!==408)panel.pending=null;
      panel.preview=null;panel.previewBody=null;return false;
    }
    finally{panel.busy=false;persist(panel);draw(panel);}
  }
  function expectedBody(panel:IntakeWorkflowPanel):Record<string,unknown>{return {requestId:crypto.randomUUID(),expected:structuredClone(panel.view!.expected)};}
  async function saveAndApply(panel:IntakeWorkflowPanel){
    if(!panel.view||panel.pending||panel.busy||panel.knownStale||panel.reviewRequired||panel.savedDraft)return;
    if(panel.dirty&&panel.values){
      const changes:Record<string,unknown>={};
      for(const key of panel.editedFields){const value=panel.values[key];if(JSON.stringify(value)!==JSON.stringify(panel.view.contextDraft.fields[key]?.value))changes[key]=value;}
      if(Object.keys(changes).length&&!(await mutate(panel,'/context/draft',{...expectedBody(panel),changes})))return;
      panel.dirty=false;panel.values=null;panel.editedFields=[];panel.savedDraft=null;if(!localWork(panel))panel.draftBasis=null;persist(panel);
    }
    if(await mutate(panel,'/context/apply',expectedBody(panel))){panel.notice='Контекст застосовано. Старі залежні результати перевірятимуться за новою основою.';persist(panel);}
    draw(panel);
  }
  async function preview(panel:IntakeWorkflowPanel,command:IntakeWorkflowCommand){
    if(!panel.view||panel.busy||panel.pending||panel.knownStale||panel.reviewRequired||panel.savedDraft||!panel.transport)return;
    const body={...expectedBody(panel),command};panel.preview=null;panel.previewBody=null;panel.busy=true;panel.error='';draw(panel);
    try{panel.preview=await panel.transport.post<IntakeSelectionPreview>(path(panel)+'/selection/preview',body);panel.previewBody=body;}
    catch(error){panel.error=message(error);panel.knownStale=staleError(error);}
    finally{panel.busy=false;persist(panel);draw(panel);}
  }
  function rowNumbers(panel:IntakeWorkflowPanel,ids:string[]){
    const numbers=new Map(panel.view!.rows.map(row=>[row.rowId,row.sourceRow]));return ids.map(id=>String(numbers.get(id)||panel.snapshotRows.get(id)||'?')).join(', ')||'немає';
  }
  function nestedInput(panel:IntakeWorkflowPanel,parent:HTMLElement,label:string,field:string,key:string,list=false){
    const current=object((panel.values||values(panel.view!))[field])[key];
    const supported=current==null||typeof current==='string'||list&&Array.isArray(current)&&current.every(item=>typeof item==='string');
    const id='intake-context-'+field+'-'+key+'-'+panel.projectId,caption=element('label',label);caption.htmlFor=id;
    const control=element(list||key==='textRequirements'?'textarea':'input');control.id=id;
    control.value=Array.isArray(current)?current.join('\n'):text(current);control.disabled=panel.busy||!!panel.pending||!!panel.savedDraft||!supported;
    control.addEventListener('input',()=>{
      const updated={...object((panel.values||values(panel.view!))[field])};
      if(control.value.trim())updated[key]=list&&typeof current!=='string'?control.value.split('\n').map(line=>line.trim()).filter(Boolean):control.value.trim();else delete updated[key];
      edit(panel,field,updated);
    });parent.append(caption,control);
    if(!supported)parent.append(element('p','Збережено складні вимоги. Ця форма їх зберігає; для зміни потрібне окреме уточнення вимог.','tiny muted'));
  }
  function drawAdvanced(panel:IntakeWorkflowPanel,form:HTMLElement){
    const detail=element('details');detail.append(element('summary','Додаткові вимоги проєкту'));
    input(panel,detail,'Бренди','brands','textarea','Один бренд у рядку. Бренд не замінює виробника.');
    input(panel,detail,'Підказки для пошуку','searchHints','textarea','Одна підказка в рядку. Вони не підтверджують характеристики товарів.');
    for(const [field,title] of [['sourceUnits','Одиниці у вхідних даних'],['targetUnits','Одиниці для результату']]){
      const group=element('fieldset',undefined,'stack');group.append(element('legend',title),element('p','Укажіть лише відомі одиниці, наприклад mm, in, kg або lb. Порожнє поле означає, що одиниці не задано.','tiny muted'));
      for(const [key,label] of [['dimensions','Габарити загалом'],['length','Довжина'],['width','Ширина'],['height','Висота'],['weight','Вага']])nestedInput(panel,group,label,field,key);
      detail.append(group);
    }
    const requirements=element('fieldset',undefined,'stack');requirements.append(element('legend','Вимоги замовника'));
    nestedInput(panel,requirements,'Мова результату','requirements','outputLanguage');
    nestedInput(panel,requirements,'Формати результату, один у рядку','requirements','outputFormats',true);
    nestedInput(panel,requirements,'Вимоги до тексту','requirements','textRequirements',true);
    const conflicts=object((panel.values||values(panel.view!)).requirements).conflicts;
    if(conflicts){
      requirements.append(element('p','У вимогах збережено суперечності: '+(Array.isArray(conflicts)?conflicts.filter(item=>typeof item==='string').join('; '):'потрібне уточнення замовника'),'notice'));
      const label=element('label',undefined,'row'),confirm=element('input');confirm.type='checkbox';confirm.disabled=panel.busy||!!panel.pending||!!panel.savedDraft;
      confirm.addEventListener('change',()=>{if(confirm.checked){const updated={...object((panel.values||values(panel.view!)).requirements)};delete updated.conflicts;edit(panel,'requirements',updated);}});
      label.append(confirm,element('span','Суперечності уточнено із замовником; наведені вище вимоги узгоджено'));requirements.append(label);
    }
    detail.append(requirements,element('p','Інші збережені вимоги залишаються у контексті. Застосування цих налаштувань не запускає збір і не погоджує товари.','tiny muted'));form.append(detail);
  }
  function drawContext(panel:IntakeWorkflowPanel,parent:HTMLElement,view:IntakeWorkflowView){
    const card=element('section',undefined,'card stack intake-context');card.append(element('h3','Контекст проєкту'));
    card.append(element('p',view.appliedContext?'Застосований виробник: '+(view.appliedContext.manufacturer||'не визначено'):'Перевірте виробника та потрібні налаштування. Застосування контексту не погоджує характеристики товарів.','muted'));
    for(const question of view.contextDraft.questions)card.append(element('p',labels[question]||'Потрібно уточнити налаштування проєкту.','notice'));
    const form=element('form',undefined,'stack');form.addEventListener('submit',event=>{event.preventDefault();void saveAndApply(panel);});
    input(panel,form,'Виробник','manufacturer','text');
    const manufacturers=Object.keys(view.contextDraft.inputSummary.manufacturers||{});
    if(manufacturers.length>1||view.contextDraft.questions.includes('MANUFACTURER_RESOLUTION_STALE')){
      form.append(element('p','У вхідних даних зазначено: '+manufacturers.join(', '),'tiny muted'));
      const label=element('label',undefined,'row'),confirm=element('input');confirm.type='checkbox';confirm.disabled=panel.busy||!!panel.pending||!!panel.savedDraft;
      confirm.checked=!!(panel.values||values(view)).manufacturerResolution;
      confirm.addEventListener('change',()=>{
        const manufacturer=text((panel.values||values(view)).manufacturer);const observed=[...new Set([...manufacturers,manufacturer].filter(Boolean))].sort();
        edit(panel,'manufacturerResolution',confirm.checked?{manufacturer,observedManufacturers:observed}:null);
      });label.append(confirm,element('span','Уточнений виробник стосується всіх рядків цього проєкту'));form.append(label);
    }
    input(panel,form,'Ринок збуту, якщо відомий','targetMarket','text','Наприклад, US або EU. Порожнє значення не означає автоматичний вибір Америки.');
    input(panel,form,'Початкові посилання для пошуку','sourceUrls','textarea','Одне посилання в рядку. Офіційність джерела парсер перевіряє окремо.');
    const searchLabel=element('label',undefined,'row'),search=element('input');search.type='checkbox';search.disabled=panel.busy||!!panel.pending||!!panel.savedDraft;search.checked=(panel.values||values(view)).sourceSearchAllowed===true;
    search.addEventListener('change',()=>{edit(panel,'sourceSearchAllowed',search.checked);});
    searchLabel.append(search,element('span','Дозволити пошук офіційних джерел без готового посилання'));form.append(searchLabel);
    drawAdvanced(panel,form);
    const columnDetails=element('details');columnDetails.append(element('summary','Колонки та правила заповнення'));
    const table=element('table'),body=element('tbody');
    const choices=['','Part #','Manufacturer','Name','Description','Google Product Category','Manuf Link','Unit of Measure','Image','Length','Width','Height','Weight','Brand','Brand Name','Model #','Specification','Images','Datasheets','Box Qty','Accessories','Attributes','Variants'];
    const protectedNames=['Part #','Category','Keywords','Product Code','First Model # (Different)','Comment','Price','Cost','MSRP','Stock','Inventory','Email','Phone','Contact'];
    const protectedColumn=(value:string)=>protectedNames.some(name=>name.toLocaleLowerCase()===value.trim().replace(/\s+/g,' ').toLocaleLowerCase());
    for(const column of view.contextDraft.columns){
      const row=element('tr');row.append(element('td',column.rawHeader||'Без заголовка'),element('td',column.effectiveRole==='REQUIRED'?'Обов’язково':column.effectiveRole==='OPTIONAL'?'За наявності':'Зберігати без обробки'));
      const cell=element('td'),select=element('select');select.setAttribute('aria-label','Призначення колонки '+column.columnIndex);
      const mappings=object((panel.values||values(view)).columnMappings),index=String(column.columnIndex);
      const selected=index in mappings?text(mappings[index]):column.canonicalField||'';
      for(const value of [...new Set([...choices,selected])]){const option=element('option',value||'Не обробляти');option.value=value;option.selected=value===selected;select.append(option);}
      const protectedIdentity=protectedColumn(column.canonicalField||'')||protectedColumn(column.rawHeader);
      select.disabled=panel.busy||!!panel.pending||!!panel.savedDraft||protectedIdentity;
      select.addEventListener('change',()=>{
        const changes={...object((panel.values||values(view)).columnMappings)};changes[index]=select.value||null;edit(panel,'columnMappings',changes);draw(panel);
      });cell.append(select);row.append(cell);
      const roleCell=element('td'),roles=element('select');roles.setAttribute('aria-label','Правило заповнення колонки '+column.columnIndex);
      const overrides=object((panel.values||values(view)).roleOverrides),selectedRole=text(overrides[index]);
      for(const [value,label] of [['','За правилами проєкту'],['REQUIRED','Обов’язково'],['OPTIONAL','За наявності'],['PRESERVE_ONLY','Зберігати без обробки']]){
        const option=element('option',label);option.value=value;option.selected=value===selectedRole;roles.append(option);
      }
      roles.disabled=panel.busy||!!panel.pending||!!panel.savedDraft||protectedIdentity||!selected||selected==='Manufacturer'||protectedColumn(selected);
      roles.addEventListener('change',()=>{
        const updated={...object((panel.values||values(view)).roleOverrides)};if(roles.value)updated[index]=roles.value;else delete updated[index];edit(panel,'roleOverrides',updated);
      });roleCell.append(roles);row.append(roleCell);body.append(row);
    }table.append(body);columnDetails.append(table);form.append(columnDetails);
    const submit=element('button',panel.busy?'Зберігаємо…':'Застосувати контекст','primary');submit.type='submit';submit.disabled=panel.busy||panel.loading||!!panel.pending||!!panel.savedDraft||panel.knownStale||panel.reviewRequired;form.append(submit);card.append(form);parent.append(card);
  }
  function drawSelection(panel:IntakeWorkflowPanel,parent:HTMLElement,view:IntakeWorkflowView){
    const card=element('section',undefined,'card stack');card.append(element('h3','Які рядки обробляти'),element('p','Залишено: '+view.selection.keptRowIds.length+' · виключено з обробки: '+view.selection.excludedRowIds.length+'. Рішення щодо повторів зберігаються в кабінеті; Google-таблиця не змінюється.','muted'));
    const unresolved=new Map(view.selection.unresolvedGroups.map(group=>[group.groupFingerprint,group]));
    for(const group of view.groups){
      if(!unresolved.has(group.fingerprint))continue;
      const remaining=new Set(unresolved.get(group.fingerprint)!.rowIds);
      const scope=group.rowIds.filter(id=>view.selection.keptRowIds.includes(id)&&remaining.has(id)),selectable=new Set(scope);
      const detail=element('details');detail.open=group.fingerprint in panel.choices;detail.append(element('summary',(group.kind==='exact'?'Повтор артикула':'Можливий збіг')+' · рядки '+group.rows.map(row=>row.rowNumber).join(', ')));
      detail.append(element('p','Для прибирання копій позначте рядки, які потрібно залишити. Дія стосується лише цієї групи.','tiny muted'));
      const chooseHint=element('p','Позначте хоча б один рядок, який потрібно залишити.','notice');chooseHint.hidden=true;chooseHint.setAttribute('role','alert');
      for(const row of group.rows){const label=element('label',undefined,'row'),check=element('input'),available=selectable.has(row.sourceId);check.type='checkbox';check.disabled=panel.busy||!!panel.pending||!!panel.savedDraft||!available;check.checked=available&&(panel.choices[group.fingerprint]||[]).includes(row.sourceId);
        check.addEventListener('change',()=>{
          if(!available)return;chooseHint.hidden=true;
          touch(panel);const selected=new Set(panel.choices[group.fingerprint]||[]);if(check.checked)selected.add(row.sourceId);else selected.delete(row.sourceId);
          panel.choices[group.fingerprint]=[...selected];persist(panel);
          const activate=panel.host?.querySelector<HTMLButtonElement>('[data-workflow-activate]');if(activate)activate.disabled=true;
          const discard=panel.host?.querySelector<HTMLButtonElement>('[data-workflow-discard]');if(discard)discard.hidden=false;
        });label.append(check,element('span',available?'Залишити рядок '+row.rowNumber+' · '+row.partText:'Рядок '+row.rowNumber+' · '+row.partText+' · '+(view.selection.excludedRowIds.includes(row.sourceId)?'Вже виключено з обробки':'Рішення вже збережено')));detail.append(label);
      }
      detail.append(chooseHint);
      const locked=!!panel.pending||!!panel.savedDraft||panel.knownStale||panel.reviewRequired||!scope.length;
      detail.append(button(panel,'Прибрати непозначені копії',()=>{
        const keep=(panel.choices[group.fingerprint]||[]).filter(id=>selectable.has(id));
        if(!keep.length){chooseHint.hidden=false;return;}
        void preview(panel,{action:'KEEP_SELECTED',scopeRowIds:scope,keepRowIds:keep,groupFingerprint:group.fingerprint});
      },'small',locked));
      detail.append(button(panel,'Залишити всі рядки',()=>{void preview(panel,{action:'KEEP_ALL_VARIANTS',scopeRowIds:scope,groupFingerprint:group.fingerprint});},'small',locked));
      if(group.kind!=='exact')detail.append(button(panel,'Залишити різні написання',()=>{void preview(panel,{action:'KEEP_ORIGINALS',scopeRowIds:scope,groupFingerprint:group.fingerprint});},'small',locked));
      card.append(detail);
    }
    const blocked=new Set(view.selection.rowBlockers.map(issue=>(issue as IntakeIssue&{rowId?:string}).rowId).filter(Boolean));
    for(const row of view.rows){if(!blocked.has(row.rowId)||!view.selection.keptRowIds.includes(row.rowId))continue;
      const item=element('div',undefined,'notice');item.append(element('p','Рядок '+row.sourceRow+': не вдалося підготувати вхідні дані. Виправте джерело й перечитайте його або виключіть рядок.'));
      item.append(button(panel,'Не обробляти рядок '+row.sourceRow,()=>{void preview(panel,{action:'INPUT_EXCLUDE',scopeRowIds:[row.rowId]});},'small',!!panel.pending||!!panel.savedDraft||panel.knownStale||panel.reviewRequired));card.append(item);
    }
    if(!unresolved.size&&!blocked.size)card.append(element('p','Невирішених питань щодо відбору немає.','notice'));
    if(panel.preview&&panel.previewBody){
      const previewBox=element('section',undefined,'notice');previewBox.dataset.workflowPreview='true';previewBox.append(element('h4','Перевірте відбір перед застосуванням'),element('p','Продовжать обробку: '+rowNumbers(panel,panel.preview.preview.keptRowIds)),element('p','Не оброблятимуться: '+rowNumbers(panel,panel.preview.preview.excludedRowIds)));
      previewBox.append(button(panel,'Застосувати цей відбір',()=>{void mutate(panel,'/selection/apply',{...panel.previewBody!,previewDigest:panel.preview!.previewDigest});},'primary',!!panel.pending),button(panel,'Повернутися до вибору',()=>{panel.preview=null;panel.previewBody=null;draw(panel);}));card.append(previewBox);
    }parent.append(card);
  }
  function draw(panel:IntakeWorkflowPanel){
    if(!panel.host?.isConnected)return;panel.host.replaceChildren();
    const container=element('div',undefined,'intake-workflow stack');container.append(element('h3','Налаштування цього проєкту'));
    if(panel.loading)container.append(element('p','Читаємо збережений стан…','muted'));
    if(panel.error){const error=element('p',panel.error,'notice bad');error.setAttribute('role','alert');container.append(error);}
    if(panel.notice){const notice=element('p',panel.notice,'notice');notice.setAttribute('role','status');container.append(notice);}
    if(panel.pending){container.append(element('p','Результат попереднього запиту ще потрібно з’ясувати. Повтор використовує ту саму дію та той самий ідентифікатор.','notice'));
      container.append(button(panel,'Повторити попередній запит',()=>{void mutate(panel,panel.pending!.suffix,panel.pending!.body,true);},'small',panel.knownStale));}
    if(panel.error||panel.knownStale)container.append(button(panel,'Оновити основу',()=>{void refresh(panel,true);}));
    if(panel.notFound&&!panel.loading)container.append(button(panel,'Налаштувати проєкт',()=>{void mutate(panel,'/initialize',{requestId:crypto.randomUUID(),snapshotId:panel.snapshotId});},'primary',!!panel.pending));
    if(panel.view){
      if(panel.savedDraft&&!localWork(panel)){
        const same=JSON.stringify(panel.savedDraft.basis)===JSON.stringify(panel.view.expected);
        container.append(element('p',same?'Є незбережена чернетка з попереднього відкриття.':'Основа збереженої чернетки змінилася. Відновіть її, порівняйте налаштування та сформуйте новий перегляд відбору.','notice'));
        container.append(button(panel,'Відновити чернетку',()=>{
          const saved=panel.savedDraft!;panel.values=saved.values?structuredClone(saved.values):null;panel.dirty=!!saved.values;
          panel.editedFields=saved.editedFields||Object.keys(saved.values||{});
          if(panel.values){const current=values(panel.view!);for(const key of panel.editedFields)current[key]=panel.values[key];panel.values=current;}
          panel.choices=structuredClone(saved.choices||{});panel.draftBasis=structuredClone(saved.basis);panel.savedDraft=null;
          panel.reviewRequired=panel.dirty&&!same;panel.preview=null;panel.previewBody=null;persist(panel);draw(panel);
        },'small',!!panel.pending));
        container.append(button(panel,'Відкинути чернетку',()=>{panel.savedDraft=null;persist(panel);draw(panel);},'small',!!panel.pending));
      }
      if(panel.reviewRequired){
        container.append(element('p','Чернетка збережена, але її основа змінилася. Перевірте введені значення та колонки перед застосуванням. Для відбору потрібен новий попередній перегляд.','notice'));
        container.append(button(panel,'Переглянуто: використовувати нову основу',()=>{
          panel.draftBasis=structuredClone(panel.view!.expected);panel.reviewRequired=false;panel.preview=null;panel.previewBody=null;persist(panel);draw(panel);
        },'small',!!panel.pending||panel.knownStale));
      }
      if(!panel.savedDraft){const discard=button(panel,'Відкинути локальні зміни',()=>{
        panel.values=null;panel.dirty=false;panel.editedFields=[];panel.choices={};panel.draftBasis=null;panel.savedDraft=null;panel.reviewRequired=false;panel.preview=null;panel.previewBody=null;persist(panel);draw(panel);
      },'small',!!panel.pending);discard.dataset.workflowDiscard='true';discard.hidden=!localWork(panel);container.append(discard);}
      if(panel.view.expected.snapshotId!==panel.snapshotId){
        container.append(element('p','Отримано нове читання таблиці. Потрібно оновити підготовку й перевірити, які рішення можна зберегти.','notice'));
        container.append(button(panel,'Оновити підготовку з нового читання',()=>{void mutate(panel,'/recheck',{...expectedBody(panel),snapshotId:panel.snapshotId});},'primary',!!panel.pending||!!panel.savedDraft||panel.knownStale||panel.reviewRequired));
        panel.host.append(container);return;
      }
      drawContext(panel,container,panel.view);drawSelection(panel,container,panel.view);
      CabinetIntakeMarks.render(container,panel.view.marks,{disabled:!!panel.pending||panel.busy||panel.loading||localWork(panel)||!!panel.savedDraft||panel.knownStale||panel.reviewRequired,
        reconcile:operationIds=>{void mutate(panel,'/marks/reconcile',{...expectedBody(panel),operationIds});}});
      const summary=element('section',undefined,'card stack');summary.append(element('h3','Передача до збору'));
      const handoffLabels:Record<string,string>={NO_ROWS:'У відборі немає рядків для обробки.',BLOCKED:'Потрібно усунути перешкоди нижче.',PREPARED:'Вхідні дані підготовлено. Можна зберегти завдання для наступного етапу.',ACTIVE:'Збережено версію завдання для наступного етапу.'};
      const activation=panel.view.activation,canPrepare=activation?activation.canPrepare:panel.view.handoff.blockers.length===0&&panel.view.handoff.state!=='NO_ROWS';
      summary.append(element('p',activation?.canPrepare&&panel.view.handoff.state==='BLOCKED'?'Нове читання перевірено. Можна зберегти завдання для наступного етапу.':handoffLabels[panel.view.handoff.state]||'Стан підготовки потребує перевірки.','muted'));
      if(activation?.willReuseContext)summary.append(element('p','Попередній контекст підходить. Підготовка застосує його до нового читання.','notice'));
      const blockerRows=new Map<string,Set<string>>();
      for(const blocker of activation?.blockers||panel.view.handoff.blockers){const rows=blockerRows.get(blocker.code)||new Set<string>();for(const rowId of blocker.rowIds||[])rows.add(rowId);blockerRows.set(blocker.code,rows);}
      for(const [code,rows] of blockerRows)summary.append(element('p',(labels[code]||'Є невирішене питання підготовки. Перевірте контекст і відбір або зверніться до адміністратора.')+(rows.size?' Рядків: '+rows.size+'.':''),'notice'));
      if(panel.view.marks.state!=='NOT_REQUIRED'&&panel.view.marks.state!=='VERIFIED')summary.append(element('p','Позначки повторів у Comment ще не підтверджені. Без них сценарій не завершено; формули та текст замовника зберігаються.','notice'));
      const activate=button(panel,'Підготувати до збору',()=>{if(!localWork(panel))void mutate(panel,'/activate',expectedBody(panel));},'primary',!!panel.pending||localWork(panel)||!!panel.savedDraft||panel.knownStale||panel.reviewRequired||!canPrepare);activate.dataset.workflowActivate='true';summary.append(activate);
      if(panel.view.activeTask){
        const task=panel.view.activeTask,current=task.admissible===true&&task.restoreState==='READY'&&panel.view.handoff.state==='ACTIVE';
        summary.append(element('p',current?'Збережена версія завдання відповідає поточній основі. Збір ще не запущено; погодження товарів відбувається на наступних етапах.':task.restoreState!=='READY'?'Історичне завдання збережено. Його використання призупинено до перевірки після відновлення.':'Історичне завдання збережено, але воно не відповідає поточній основі. Після усунення перешкод підготуйте нову версію.','notice'));
      }
      container.append(summary);
      if(panel.view.activeTask&&panel.transport)CabinetCollection.mount(container,{projectId:panel.projectId,
        basisKey:JSON.stringify([panel.view.expected.activeTaskId,panel.view.expected.producerGeneration,panel.view.expected.markRevision])},panel.transport);
    }panel.host.append(container);
  }
  window.addEventListener('beforeunload',event=>{if([...panels.values()].some(hasWork)){event.preventDefault();event.returnValue='';}});
  return {hasWork:()=>[...panels.values()].some(hasWork)||CabinetCollection.hasWork(),
    async stageSnapshot(projectId:string,snapshotId:string){const panel=panels.get(projectId);if(panel){panel.snapshotId=snapshotId;panel.preview=null;panel.previewBody=null;draw(panel);}},
    mount(container:HTMLElement,binding:{projectId:string;snapshotId:string;rows:IntakeRowPreview[]},api:IntakeTransport){
      let panel=panels.get(binding.projectId);
      if(!panel){const saved=loadSaved(binding.projectId);panel={projectId:binding.projectId,snapshotId:binding.snapshotId,host:null,transport:api,view:null,loading:false,busy:false,notFound:false,error:saved.error,notice:saved.notice,pending:saved.pending,knownStale:saved.knownStale,dirty:false,values:null,savedDraft:saved.draft,preview:null,previewBody:null,draftBasis:null,choices:{},reviewRequired:false,editedFields:[],snapshotRows:new Map()};panels.set(binding.projectId,panel);}
      panel.host=element('div');container.append(panel.host);panel.transport=api;panel.snapshotId=binding.snapshotId;panel.snapshotRows=new Map(binding.rows.map(row=>[row.rowId,row.sourceRow]));draw(panel);
      if(!panel.view&&!panel.loading&&!panel.notFound)void refresh(panel);
    }};
})();
