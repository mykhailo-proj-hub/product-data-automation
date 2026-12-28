/** M01 source acquisition keeps pending request identity separate from drafts. */
interface IntakeIssue { code: string; message?: string; coordinate?: string; rowNumber?: number; severity?: string; symbol?: string|null; position?: number|null; }
interface IntakeCell { columnIndex: number; coordinate: string; cell: {formattedValue?: string; userEnteredValue?: {stringValue?: string; numberValue?: number; boolValue?: boolean; formulaValue?: string}}; }
interface IntakeRowPreview { rowId: string; sourceRow: number; cells: IntakeCell[]; part: {value: unknown; issues: IntakeIssue[]; warnings: IntakeIssue[]}|null; }
interface IntakeDuplicate { kind: string; rows: Array<{sourceId: string; rowNumber: number; partText: string; comparisonReasons: string[]}>; exactSubgroups: Array<{partText: string; rowIds: string[]}>; differences: Array<{columnIndex: number;values:Array<{sourceId:string;cell:IntakeCell|null}>}>; }
interface IntakePreview { snapshotId: string; source: {spreadsheetId: string; sheetId: number; title: string; spreadsheetTitle?: string; headerRow: number}; counts: {productRows: number; physicalColumns: number}; columns: Array<{columnIndex: number; rawHeader: string}>; rows: IntakeRowPreview[]; issues: IntakeIssue[]; issueCount: number; duplicates: IntakeDuplicate[]; duplicateCount: number; structuralReady: boolean; coherence: {verified: boolean}; pagination: {offset: number; totalRows: number; hasMore: boolean}; }
interface IntakeEnvelope { projectId: string; replayed?: boolean; snapshot: IntakePreview; }
interface IntakeReadBody { reference: string; headerRow: number; requestId: string; projectId?:string; }
interface IntakeTransport { post<T>(url: string, body: unknown): Promise<T>; get<T>(url: string): Promise<T>; }

const CabinetIntake = (()=>{
  const key='operator-intake-v1';
  let draft={reference:'',headerRow:1},pending: IntakeReadBody|null=null,last: {projectId:string;snapshotId:string}|null=null;
  let envelope: IntakeEnvelope|null=null,busy=false,error='',storageError=false;
  let host: HTMLElement|null=null,transport: IntakeTransport|null=null;
  try{
    const saved=JSON.parse(sessionStorage.getItem(key)||'null');
    if(saved&&typeof saved.draft?.reference==='string'&&Number.isInteger(saved.draft.headerRow))draft=saved.draft;
    if(saved?.pending&&typeof saved.pending.reference==='string'&&typeof saved.pending.requestId==='string'&&Number.isInteger(saved.pending.headerRow))pending=saved.pending;
    if(typeof saved?.last?.projectId==='string'&&/^[0-9a-f]{64}$/.test(saved.last.snapshotId))last=saved.last;
  }catch{storageError=true;}
  function persist(){try{sessionStorage.setItem(key,JSON.stringify({draft,pending,last}));}catch{storageError=true;}}
  function el<K extends keyof HTMLElementTagNameMap>(tag: K,text?: string,cls?: string): HTMLElementTagNameMap[K]{
    const element=document.createElement(tag);if(text!==undefined)element.textContent=text;if(cls)element.className=cls;return element;
  }
  const reasons: Record<string,string>={
    GOOGLE_DISABLED:'Підключення Google ще не ввімкнене.',
    GOOGLE_ACCESS_REQUIRED:'Немає підтвердженого доступу до таблиці. Перевірте підключення Google.',
    REVISION_METADATA_ACCESS_REQUIRED:'Для перевірки незмінності таблиці потрібен доступ до метаданих файлу Google Drive. Адміністратор має підключити цей доступ.',
    REVISION_METADATA_UNAVAILABLE:'Google не надав версію файлу. Узгоджений знімок ще не отримано.',
    SOURCE_CHANGED:'Таблицю змінювали під час читання. Завершіть редагування й повторіть читання.',
    SOURCE_TRASHED:'Таблиця перебуває в кошику Google Drive.',
    INVALID_REFERENCE:'Вставте посилання на Google-таблицю.',
    GOOGLE_READ_FAILED:'Google не завершив читання. Спробуйте ще раз.',
    CAPTURE_TIMEOUT:'Читання зайняло надто багато часу. Знімок не передано далі; повторіть читання.',
    CAPTURE_BUSY:'Інше читання ще завершується. Зачекайте та повторіть той самий запит.',
    UNBOUNDED_TRANSPORT:'Підключення не підтримує безпечне обмеження часу читання. Потрібна перевірка налаштувань сервера.',
    INVALID_GRID_RESPONSE:'Google не повернув повний узгоджений стан таблиці. Повторіть читання.',
    SHEET_NOT_FOUND:'Обраний аркуш недоступний. Перевірте посилання й доступ.',
    UNSUPPORTED_SHEET:'Потрібен звичайний товарний аркуш Google Sheets.',
    RESPONSE_TOO_LARGE:'Таблиця перевищує доступний обсяг читання. Знімок не обрізано й не передано далі.',
    SHEET_SELECTION_REQUIRED:'Відкрийте потрібний аркуш у Google й скопіюйте його посилання з адресного рядка.',
    TOO_MANY_ROWS:'Понад 2 000 товарних рядків. Потрібно зменшити область вхідної таблиці.',
    TOO_MANY_COLUMNS:'Понад 100 колонок. Потрібно зменшити область вхідної таблиці.',
    HIDDEN_ROW:'Є прихований рядок. Зробіть його видимим у Google-таблиці.',
    HIDDEN_COLUMN:'Є прихована колонка. Її значення прочитано повністю, підготовку вона не блокує.',
    HIDDEN_PRODUCT_SHEET:'Обраний аркуш прихований.',
    MERGED_TABLE_CELLS:'Є об’єднані клітинки. Скасуйте об’єднання в Google-таблиці.',
    PART_COLUMN_MAPPING_REQUIRED:'Потрібно однозначно визначити колонку артикула «Part #».',
    MISSING_HEADER:'Не знайдено заголовків колонок.',BLANK_HEADER:'Є колонка без заголовка. Її збережено без змін як службову; за потреби визначте її призначення в налаштуваннях.',
    HEADER_REQUIRES_MAPPING:'Потрібно визначити назву та призначення колонки.',FORMULA_HEADER:'Заголовок містить формулу. Потрібна перевірка структури.',
    NO_PRODUCT_ROWS:'У вибраній області немає товарних рядків.',
    unreadable_character:'Артикул містить невидимий або керувальний символ. Перевірте клітинку у джерелі.',
    unknown_type:'Не вдалося визначити тип значення клітинки.',cell_error:'Google повідомляє про помилку клітинки. Перевірте її у джерелі.',
    inconsistent_value:'Вхідне значення та результат читання відрізняються. Потрібно перечитати таблицю.',
    unavailable_result:'Результат клітинки недоступний. Перевірте її у Google й перечитайте таблицю.',
    missing_value:'Не вистачає потрібного вхідного значення.',missing_part:'Не вдалося прочитати артикул: клітинка порожня.',
    invalid_part_type:'Артикул має неоднозначний тип значення. Укажіть точний артикул у Google-таблиці.',
    empty_result:'Формула повертає порожнє значення. Оригінальну формулу збережено.',
    date_part:'Артикул перетворено на дату. Виправте його у джерелі або виключіть рядок.',
    scientific_part:'Артикул показаний як скорочене число. Потрібен точний текст у джерелі.',
    precision_risk:'Довгий числовий артикул міг втратити точність. Перевірте його у джерелі.',
    missing_formatted_part:'Не вдалося зберегти видимий артикул із початковими нулями. Повторіть читання.',
    numeric_display_ambiguous:'Числове представлення артикула неоднозначне. Перевірте точний текст у джерелі.',
    rounded_part:'Числовий артикул показаний з округленням. Перевірте точний текст у джерелі.',
    unproven_leading_zeros:'Початкові нулі не підтверджені збереженим форматом. Перевірте артикул у джерелі.',
  };
  function issueText(issue: IntakeIssue): string {
    const at=issue.coordinate?issue.coordinate+': ':issue.rowNumber?'Рядок '+issue.rowNumber+': ':'';
    const detail=issue.code==='unreadable_character'&&issue.symbol?' Символ '+issue.symbol+(issue.position?' на позиції '+issue.position:'')+'.':'';
    return at+(reasons[issue.code]||issue.message||'Потрібно перевірити читання цієї клітинки.')+detail;
  }
  const comparisonReasons: Record<string,string>={unicode_nfc:'еквівалентний запис Unicode',edge_spaces:'пробіли на краях',space_kind_or_count:'вид або кількість пробілів',ascii_case:'регістр латинських літер',hyphen_kind:'вид дефіса'};
  function capturedText(cell: IntakeCell|null): string {
    if(!cell)return 'Представлення відсутнє';
    const raw=cell.cell,entered=raw.userEnteredValue;
    if(raw.formattedValue!==undefined)return raw.formattedValue===''?'Порожній видимий текст':raw.formattedValue;
    if(entered?.stringValue!==undefined)return entered.stringValue===''?'Порожній текст':entered.stringValue;
    if(entered?.numberValue!==undefined)return String(entered.numberValue);
    if(entered?.boolValue!==undefined)return entered.boolValue?'Так':'Ні';
    if(entered?.formulaValue!==undefined)return 'Формула: '+entered.formulaValue+' · результат недоступний';
    return 'Порожня клітинка';
  }
  function errorText(value: unknown): string {
    const raw=value instanceof Error?value.message:String(value);
    try{const detail=JSON.parse(raw) as IntakeIssue;return issueText(detail);}catch{return raw;}
  }
  function action(text: string,run:()=>void,cls='small'): HTMLButtonElement {
    const b=el('button',text,cls);b.type='button';b.disabled=busy;b.addEventListener('click',run);return b;
  }
  function draw(){
    if(!host?.isConnected)return;
    host.replaceChildren();
    const section=el('details',undefined,'card stack intake-panel');section.open=!!draft.reference||!!envelope||!!pending||!!last;
    section.append(el('summary','Додати таблицю товарів'));
    section.append(el('p','Прочитаємо таблицю та покажемо проблеми входу. Товарні дані в Google залишаться збереженими.','muted'));
    if(storageError)section.append(el('p','Браузер не зміг зберегти місце роботи. Не закривайте вкладку до завершення читання.','notice'));
    const form=el('form');form.className='stack';
    const label=el('label','Посилання на Google-таблицю');label.htmlFor='intake-reference';
    const input=el('input');input.id='intake-reference';input.type='url';input.required=true;input.placeholder='https://docs.google.com/spreadsheets/d/…';input.value=draft.reference;input.disabled=busy||!!pending;
    input.addEventListener('input',()=>{draft.reference=input.value;persist();});
    const advanced=el('details');advanced.append(el('summary','Розташування заголовків'));
    const headerLabel=el('label','Номер рядка з назвами колонок');headerLabel.htmlFor='intake-header';
    const header=el('input');header.id='intake-header';header.type='number';header.min='1';header.max='100';header.value=String(draft.headerRow);header.disabled=busy||!!pending;
    header.addEventListener('input',()=>{draft.headerRow=Number(header.value);persist();});advanced.append(headerLabel,header);
    const submit=el('button',busy?'Читаємо й зберігаємо…':pending?'Повторити той самий запит':'Прочитати таблицю','primary');submit.type='submit';submit.disabled=busy;
    form.append(label,input,advanced,submit);
    form.addEventListener('submit',event=>{event.preventDefault();void acquire();});section.append(form);
    if(pending&&!busy)section.append(action('Змінити посилання',()=>{pending=null;error='';persist();draw();}));
    if(error){const alert=el('p',error,'notice bad');alert.setAttribute('role','alert');section.append(alert);}
    if(last&&!envelope)section.append(action('Відкрити збережений знімок',()=>{void load(0);}));
    if(envelope)renderSnapshot(section,envelope.snapshot);
    host.append(section);
  }
  function renderSnapshot(section: HTMLElement,s: IntakePreview){
    section.append(el('h3',s.source.spreadsheetTitle||'Таблиця товарів'),el('p','Аркуш «'+s.source.title+'» · '+s.counts.productRows+' товарів · '+s.counts.physicalColumns+' колонок'));
    const reread=action('Перечитати цю таблицю',()=>{void recapture();});reread.disabled=busy||!!pending||CabinetIntakeWorkflow.hasWork();section.append(reread);
    section.append(el('p','Знімок збережено. Перевірте контекст і розв’яжіть питання щодо рядків перед передачею до збору.','notice'));
    if(envelope&&transport)CabinetIntakeWorkflow.mount(section,{projectId:envelope.projectId,snapshotId:s.snapshotId,rows:s.rows},transport);
    if(!s.coherence.verified)section.append(el('p','Узгодженість джерела не підтверджена. Цей знімок не можна передати до обробки.','notice bad'));
    if(s.issueCount){
      section.append(el('h4','Що потрібно перевірити · '+s.issueCount));const list=el('ul');
      for(const issue of s.issues)list.append(el('li',issueText(issue)));
      section.append(list);if(s.issueCount>s.issues.length)section.append(el('p','Показано перші '+s.issues.length+' повідомлень із '+s.issueCount+'. Повний стан збережено.','tiny muted'));
    }
    if(s.duplicateCount){
      section.append(el('h4','Повтори й можливі збіги · '+s.duplicateCount));
      for(const group of s.duplicates){
        const detail=el('details');detail.append(el('summary',group.kind==='exact'?'Точний повтор артикула':'Можливий збіг через оформлення'));
        const list=el('ul');for(const row of group.rows)list.append(el('li','Рядок '+row.rowNumber+' · '+row.partText+(row.comparisonReasons.length?' · '+row.comparisonReasons.map(reason=>comparisonReasons[reason]||reason).join(', '):'')));detail.append(list);
        if(group.exactSubgroups.length)detail.append(el('p','Точні підгрупи: '+group.exactSubgroups.map(g=>g.partText+' ('+g.rowIds.length+')').join(', ')));
        if(group.differences.length){
          const different=el('details');different.append(el('summary','Відмінності інших значень · '+group.differences.length));
          // Build the potentially large comparison only when the operator opens
          // it. Read-only source values never become a merge or selection.
          different.addEventListener('toggle',()=>{
            if(!different.open||different.dataset.loaded)return;different.dataset.loaded='1';
            for(const difference of group.differences){
              const label=s.columns.find(c=>c.columnIndex===difference.columnIndex)?.rawHeader||'Колонка '+difference.columnIndex;
              const column=el('details');column.append(el('summary',label+' · колонка '+difference.columnIndex));
              column.addEventListener('toggle',()=>{
                if(!column.open||column.dataset.loaded)return;column.dataset.loaded='1';
                const values=el('ul');for(const value of difference.values){
                  const row=group.rows.find(item=>item.sourceId===value.sourceId);
                  values.append(el('li','Рядок '+(row?.rowNumber||'?')+' · '+capturedText(value.cell)));
                }column.append(values);
              });different.append(column);
            }
          });detail.append(different);
        }
        detail.append(el('p','Рядки збережені окремо. Виберіть потрібні у блоці «Налаштування цього проєкту».','tiny muted'));section.append(detail);
      }
      if(s.duplicateCount>s.duplicates.length)section.append(el('p','Показано перші '+s.duplicates.length+' груп із '+s.duplicateCount+'.','tiny muted'));
    }
    const table=el('table'),thead=el('thead'),head=el('tr');
    for(const title of ['Рядок','Артикул','Стан читання'])head.append(el('th',title));thead.append(head);table.append(thead);
    const body=el('tbody');for(const row of s.rows){const tr=el('tr');tr.append(el('td',String(row.sourceRow)),el('td',row.part?.value===null||row.part?.value===undefined?'Не прочитано':String(row.part.value)),el('td',row.part?.issues.length?'Потрібна перевірка':'Прочитано'));body.append(tr);}table.append(body);section.append(table);
    const pager=el('div',undefined,'row');
    if(s.pagination.offset>0)pager.append(action('Попередні рядки',()=>{void load(Math.max(0,s.pagination.offset-50));}));
    if(s.pagination.hasMore)pager.append(action('Наступні рядки',()=>{void load(s.pagination.offset+50);}));section.append(pager);
  }
  async function acquire(){
    if(busy||!transport)return;
    if(!pending){
      if(typeof crypto.randomUUID!=='function'){error='Відкрийте кабінет через localhost або захищене HTTPS-посилання, щоб почати читання.';draw();return;}
      pending={...draft,requestId:crypto.randomUUID()};persist();
    }
    busy=true;error='';draw();
    try{const wasRecheck=!!pending.projectId;const result=await transport.post<IntakeEnvelope>('/v1/operator/intake',pending);envelope=result;last={projectId:result.projectId,snapshotId:result.snapshot.snapshotId};pending=null;draft={reference:'',headerRow:1};persist();
      if(wasRecheck)await CabinetIntakeWorkflow.stageSnapshot(result.projectId,result.snapshot.snapshotId);
    }
    catch(e){error=errorText(e);}finally{busy=false;draw();}
  }
  async function load(offset: number){
    if(busy||!last||!transport)return;busy=true;error='';draw();
    try{envelope=await transport.get<IntakeEnvelope>('/v1/operator/intake/'+encodeURIComponent(last.projectId)+'/'+last.snapshotId+'?offset='+offset+'&limit=50');}
    catch(e){error=errorText(e);}finally{busy=false;draw();}
  }
  async function recapture(){
    if(busy||pending||!envelope||CabinetIntakeWorkflow.hasWork())return;
    const source=envelope.snapshot.source;
    pending={projectId:envelope.projectId,reference:'https://docs.google.com/spreadsheets/d/'+encodeURIComponent(source.spreadsheetId)+'/edit#gid='+source.sheetId,headerRow:source.headerRow,requestId:crypto.randomUUID()};persist();await acquire();
  }
  window.addEventListener('beforeunload',event=>{if(busy||pending||draft.reference){event.preventDefault();event.returnValue='';}});
  return {hasWork:()=>busy||!!pending||!!draft.reference||CabinetIntakeWorkflow.hasWork(),
    mount(container: HTMLElement,api: IntakeTransport){host=el('div');container.append(host);transport=api;draw();}};
})();
