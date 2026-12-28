/** Collection admission is a separate intent from preparing the M01 input. */
interface CollectionPreparedRef {taskId:string;taskRevision:number;manifestSha256:string;}
interface CollectionProjectView {
  projectId:string;preparedTask:CollectionPreparedRef|null;expected:Record<string,unknown>;
  activeRequest:{requestId:string;requestVersion:number;rowCount?:number;preparedTaskRef?:{taskId:string}}|null;
  currentStatus:{executionState?:string;totalRows?:number;rowCount?:number;reasonCodes?:string[]};
  currentGate:{allowed:boolean;reasonCodes:string[]};
  capabilities:{canAdmit:boolean;canExecute:boolean;reasonCodes:string[];productionExecution?:boolean;productionPublication?:boolean};
}
interface CollectionPending {commandId:string;preparedTask:CollectionPreparedRef;expected:Record<string,unknown>;}
interface CollectionAdmissionReply {replayed:boolean;receipt:{disposition:string;requestRef?:{requestId:string;requestVersion:number}};}
interface CollectionPanel {
  projectId:string;basisKey:string;host:HTMLElement|null;transport:IntakeTransport;view:CollectionProjectView|null;
  loading:boolean;busy:boolean;pending:CollectionPending|null;stale:boolean;error:string;notice:string;
}

const CabinetCollection=(()=>{
  const panels=new Map<string,CollectionPanel>(),storageKey='operator-collection-v1:';
  const messages:Record<string,string>={
    EXECUTOR_DISABLED:'Виконавця збору ще не підключено. Збережене завдання чекатиме його підключення.',
    EXECUTOR_UNAVAILABLE:'Виконавець збору зараз недоступний.',
    RESTORE_NOT_READY:'Після відновлення системи потрібно перевірити актуальність завдання.',
    RESTORE_BLOCKED:'Збір призупинено до перевірки після відновлення системи.',
    RESTORE_GENERATION_CHANGED:'Завдання створено до відновлення системи. Потрібна нова перевірка входу.',
    PREPARED_TASK_REQUIRED:'Спочатку підготуйте вхідні дані у блоці вище.',
    NO_ACTIVE_TASK:'Спочатку підготуйте вхідні дані у блоці вище.',
    PREPARED_TASK_STALE:'Підготовлені дані змінилися. Перевірте їх і підготуйте нову версію.',
    PRODUCER_STALE:'Вхідні дані змінилися. Перевірте підготовку перед новим збором.',
    MARKS_REQUIRED:'Спочатку мають бути підтверджені позначки повторів у Comment.',
    MARKS_NOT_VERIFIED:'Позначки повторів ще не підтверджено.',
    GRANT_REQUIRED:'Для цього збору ще не налаштовано дозволений доступ до джерел.',
    GRANT_MISSING:'Для цього збору ще не налаштовано дозволений доступ до джерел.',
    SOURCE_GRANT_UNAVAILABLE:'Доступ до дозволених джерел ще не підключено.',
    M01_BINDING_CHANGED:'Підготовлені дані змінилися. Перевірте вхід і заплануйте збір для нової версії.',
    GRANT_CHANGED:'Умови доступу змінилися. Потрібна перевірка налаштувань збору.',
    CONFIGURATION_CHANGED:'Налаштування збору змінилися. Оновіть стан перед новою дією.',
    CONFIGURATION_UNAVAILABLE:'Налаштування збору тимчасово недоступні.',
    ALREADY_ADMITTED:'Завдання для цих даних уже збережено. Оновіть стан, щоб переглянути його.',
    STALE_BASIS:'Дані змінилися. Оновіть стан і перегляньте нову основу.',
    COMMAND_KEY_CONFLICT:'Цей запит уже належить іншій дії. Оновіть стан перед продовженням.',
    INVALID_PREPARED_TASK:'Не вдалося звірити підготовлені дані. Потрібна перевірка входу.',
    INPUT_REJECTED:'Підготовлені дані потребують виправлення перед збором.',
  };
  function element<K extends keyof HTMLElementTagNameMap>(tag:K,label?:string,cls?:string):HTMLElementTagNameMap[K]{
    const result=document.createElement(tag);if(label!==undefined)result.textContent=label;if(cls)result.className=cls;return result;
  }
  function status(error:unknown){return error&&typeof error==='object'&&'status' in error?Number(error.status):0;}
  function errorCode(error:unknown){try{return (JSON.parse(error instanceof Error?error.message:String(error)) as {code?:string}).code||'';}catch{return '';}}
  function errorMessage(error:unknown){
    return messages[errorCode(error)]||(status(error)===409?messages.STALE_BASIS:status(error)===422?messages.INPUT_REJECTED:
      status(error)===401||status(error)===403?'Потрібно відновити доступ до кабінету. Запит збережено у цій вкладці.':
      'Не вдалося отримати підтвердження від сервера. Запит збережено; спершу перевірте його результат.');
  }
  function persist(panel:CollectionPanel){
    try{sessionStorage.setItem(storageKey+panel.projectId,JSON.stringify({pending:panel.pending,stale:panel.stale,error:panel.error,notice:panel.notice}));}
    catch{panel.notice='Не вдалося зберегти запит у браузері. Не закривайте вкладку до отримання результату.';}
  }
  function saved(projectId:string){
    try{const value=JSON.parse(sessionStorage.getItem(storageKey+projectId)||'null');return value&&typeof value==='object'?value:null;}
    catch{return null;}
  }
  function isPending(value:unknown):value is CollectionPending{
    if(!value||typeof value!=='object')return false;const command=value as Partial<CollectionPending>;
    return typeof command.commandId==='string'&&!!command.preparedTask&&typeof command.preparedTask.taskId==='string'&&!!command.expected;
  }
  function parseView(value:unknown):CollectionProjectView{
    const view=value as Partial<CollectionProjectView>;
    if(!view||typeof view.projectId!=='string'||!view.expected||!view.currentStatus||!view.currentGate||
      !view.capabilities||typeof view.capabilities.canAdmit!=='boolean'||!Array.isArray(view.currentGate.reasonCodes))throw new Error('Invalid collection status');
    return view as CollectionProjectView;
  }
  function button(panel:CollectionPanel,label:string,run:()=>void,cls='small',disabled=false){
    const result=element('button',label,cls);result.type='button';result.disabled=panel.busy||panel.loading||disabled;result.addEventListener('click',run);return result;
  }
  function path(panel:CollectionPanel){return '/v1/operator/projects/'+encodeURIComponent(panel.projectId)+'/collection';}
  async function refresh(panel:CollectionPanel,explicit=false){
    if(panel.loading||panel.busy)return;panel.loading=true;draw(panel);
    try{panel.view=parseView(await panel.transport.get<unknown>(path(panel)));if(explicit&&!panel.pending){panel.stale=false;panel.error='';}persist(panel);}
    catch(error){panel.view=null;panel.error=status(error)===404?'Підключення парсера ще недоступне для цього проєкту.':
      'Не вдалося прочитати стан збору. Оновіть його пізніше; збережений запит не втрачено.';}
    finally{panel.loading=false;persist(panel);draw(panel);}
  }
  async function admit(panel:CollectionPanel,retry=false){
    if(panel.busy||panel.loading||!retry&&(panel.pending||panel.stale||!panel.view?.capabilities.canAdmit||!panel.view.preparedTask))return;
    if(!retry){panel.pending={commandId:crypto.randomUUID(),preparedTask:structuredClone(panel.view!.preparedTask!),expected:structuredClone(panel.view!.expected)};persist(panel);}
    if(!panel.pending)return;panel.busy=true;panel.error='';draw(panel);
    try{
      const reply=await panel.transport.post<CollectionAdmissionReply>(path(panel)+'/admissions',panel.pending);
      panel.pending=null;panel.stale=false;panel.view=null;
      panel.notice=reply.receipt.disposition==='NO_ROWS'?'У відборі немає рядків для збору.':reply.receipt.disposition==='REJECTED'?messages.INPUT_REJECTED:
        reply.replayed?'Знайдено збережений результат цього запиту.':'Завдання збору збережено. Його поточний стан наведено нижче.';
      persist(panel);
      try{panel.view=parseView(await panel.transport.get<unknown>(path(panel)));}catch{panel.error='Завдання збережено, але стан ще не вдалося прочитати. Оновіть стан збору.';}
    }catch(error){
      panel.error=errorMessage(error);
      // Definitive rejection permits a fresh intent after an explicit state read.
      // Unknown transport/server outcomes keep the original command unchanged.
      if(status(error)>=400&&status(error)<500&&status(error)!==408){panel.pending=null;panel.stale=true;}
    }finally{panel.busy=false;persist(panel);draw(panel);}
  }
  function draw(panel:CollectionPanel){
    if(!panel.host?.isConnected)return;panel.host.replaceChildren();
    const card=element('section',undefined,'card stack collection-panel');card.append(element('h3','Збір джерел'));
    if(panel.loading)card.append(element('p','Перевіряємо стан збору…','muted'));
    if(panel.error){const error=element('p',panel.error,'notice bad');error.setAttribute('role','alert');card.append(error);}
    if(panel.notice){const notice=element('p',panel.notice,'notice');notice.setAttribute('role','status');card.append(notice);}
    if(panel.pending){
      card.append(element('p','Результат попереднього запиту ще не підтверджено. Повтор використовує той самий запит і не створює новий збір.','notice'));
      card.append(button(panel,'Перевірити попередній запит збору',()=>{void admit(panel,true);}));
    }
    const view=panel.view;
    if(view){
      if(view.activeRequest){
        const count=view.activeRequest.rowCount??view.currentStatus.totalRows??view.currentStatus.rowCount;
        card.append(element('p','Версія завдання '+view.activeRequest.requestVersion+(typeof count==='number'?' · товарних рядків: '+count:''),'muted'));
        const states:Record<string,string>={WAITING_DEPENDENCY:'Збір очікує виконання потрібних умов.',QUEUED:'Збір заплановано.',RUNNING:'Збір виконується.',
          RECONCILIATION_REQUIRED:'Потрібно перевірити результат попередньої спроби.',STOPPED_OPERATOR:'Збір зупинено оператором.',STOPPED_LIMIT:'Збір зупинено через досягнутий ліміт.',
          FAILED:'Збір завершився з проблемою.',PARTIAL_TERMINAL:'Збір завершено частково.',
          FIXTURE_COMPLETED:'Перевірний сценарій виконано. Матеріали із сайтів ще не збиралися.',PLAN_COMPLETED:'Заплановані операції збору завершено.'};
        card.append(element('p',states[view.currentStatus.executionState||'']||'Завдання збережено. Поточний стан перевіряється.'));
      }else card.append(element('p',view.preparedTask?'Вхідні дані підготовлено. Можна створити завдання збору.':'Спершу підготуйте вхідні дані у блоці вище.','muted'));
      const codes=[...new Set([...(view.currentGate.reasonCodes||[]),...(view.capabilities.reasonCodes||[]),...(view.currentStatus.reasonCodes||[])])];
      const translated=[...new Set(codes.map(code=>messages[code]).filter(Boolean))];
      for(const label of translated)card.append(element('p',label,'notice'));
      if(view.activeRequest&&view.capabilities.productionPublication===false)card.append(element('p','Результат для перевірки товарів ще не сформовано.','tiny muted'));
      if(view.capabilities.canAdmit)card.append(button(panel,'Запланувати збір',()=>{void admit(panel);},'primary',!!panel.pending||panel.stale||!view.preparedTask));
    }
    card.append(button(panel,'Оновити стан збору',()=>{void refresh(panel,true);}));panel.host.append(card);
  }
  window.addEventListener('beforeunload',event=>{if([...panels.values()].some(panel=>panel.busy||!!panel.pending)){event.preventDefault();event.returnValue='';}});
  return {hasWork:()=>[...panels.values()].some(panel=>panel.busy||!!panel.pending),
    mount(container:HTMLElement,binding:{projectId:string;basisKey:string},transport:IntakeTransport){
      let panel=panels.get(binding.projectId),changed=false;
      if(!panel){const stored=saved(binding.projectId);panel={projectId:binding.projectId,basisKey:binding.basisKey,host:null,transport,view:null,loading:false,busy:false,
        pending:isPending(stored?.pending)?stored.pending:null,stale:stored?.stale===true,error:typeof stored?.error==='string'?stored.error:'',notice:typeof stored?.notice==='string'?stored.notice:''};panels.set(binding.projectId,panel);}
      else{changed=panel.basisKey!==binding.basisKey;panel.basisKey=binding.basisKey;panel.transport=transport;}
      panel.host=element('div');container.append(panel.host);draw(panel);if((changed||!panel.view)&&!panel.loading&&!panel.busy)void refresh(panel);
    }};
})();
