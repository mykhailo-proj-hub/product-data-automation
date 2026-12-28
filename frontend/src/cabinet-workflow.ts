/** Explicit operator workflow. Merely opening a panel or moving to a question never writes. */
let workflowInFlight=false;
let workflowPending: {runId:string;path:string;body:DiagnosticRecord}|null=null;
try{
  const saved=JSON.parse(sessionStorage.getItem('cabinet-workflow-pending')||'null') as {runId?:unknown;path?:unknown;body?:unknown}|null;
  if(saved&&typeof saved.runId==='string'&&typeof saved.path==='string'&&['review-groups','review-queue'].includes(saved.path)&&saved.body&&typeof saved.body==='object'&&!Array.isArray(saved.body))workflowPending={runId:saved.runId,path:saved.path,body:saved.body as DiagnosticRecord};
}catch{/* storage may be disabled */}

function workflowBusy(): boolean {return workflowInFlight||!!workflowPending;}
function workflowError(error: unknown): string {
  if(error instanceof ApiError&&error.status===409)return 'Дані змінилися. Оновіть докази, повторно звірте значення та виберіть їх знову.';
  if(error instanceof ApiError&&[400,422].includes(error.status))return 'Не вдалося зберегти рішення: перевірте позначені значення та підтвердження. Виправте дані й повторіть дію.';
  if(error instanceof ApiError&&[401,403].includes(error.status))return 'Сесію потрібно підключити знову. Після підключення повторіть дію.';
  const text=error instanceof Error?error.message:String(error);
  return /409|STALE|REVISION|CONFLICT/i.test(text)?'Дані змінилися. Оновіть докази, повторно звірте значення та виберіть їх знову.':'Не вдалося отримати підтвердження запису. Повторіть той самий запит; нові рішення поки заблоковані.';
}
async function submitWorkflow(run:CabinetRun,path:string,body:DiagnosticRecord,result:HTMLElement,control:HTMLButtonElement):Promise<void>{
  if(workflowInFlight)return;
  const pending=workflowPending||{runId:run.runId,path,body};
  if(pending.runId!==run.runId||pending.path!==path){result.replaceChildren(notice('Спершу завершіть попередній запит у його запуску.','warn'));return;}
  workflowPending=pending;workflowInFlight=true;control.disabled=true;
  const originalLabel=control.textContent,originEpoch=navigationEpoch;
  try{sessionStorage.setItem('cabinet-workflow-pending',JSON.stringify(pending));}catch{/* retry remains in memory */}
  try{
    await post('/v1/operator/runs/'+encodeURIComponent(pending.runId)+'/'+pending.path,pending.body);
    workflowPending=null;try{sessionStorage.removeItem('cabinet-workflow-pending');}catch{/* unavailable storage */}
    workflowInFlight=false;
    if(state.run?.runId===run.runId)await refreshAfterReviewDecision(run.runId,originEpoch);
    if(state.run?.runId!==run.runId||state.run.reviewRevision===run.reviewRevision)message('Рішення збережено. Перевірте наступне питання.');
  }catch(error){
    const stale=error instanceof ApiError&&error.status===409;
    const definitive=error instanceof ApiError&&error.status>=400&&error.status<500;
    if(definitive){workflowPending=null;try{sessionStorage.removeItem('cabinet-workflow-pending');}catch{/* unavailable */}}
    result.replaceChildren(notice(workflowError(error),'bad'));control.textContent=stale?'Оновити докази':definitive?originalLabel:'Повторити цей самий запит';
    if(stale)control.onclick=()=>{void loadRun(run.runId);};
    else if(definitive&&originalLabel==='Повторити незавершений запит'){
      control.textContent='Повернутися до редагування';control.onclick=()=>{render();message(workflowError(error),'warn');};
    }
  }finally{workflowInFlight=false;control.disabled=false;}
}
function workflowAudit(container:HTMLElement,needsConfirmation=true):{confirmed:HTMLInputElement;needsConfirmation:boolean}{
  const confirmed=node('input');confirmed.type='checkbox';const label=node('label',undefined,'checkbox-line');
  label.append(confirmed,node('span','Я звірив вибрані значення та підтверджую це рішення.'));
  if(needsConfirmation)container.append(label);
  return {confirmed,needsConfirmation};
}
function workflowAuditValid(a:ReturnType<typeof workflowAudit>,result:HTMLElement):boolean{
  if(a.needsConfirmation&&!a.confirmed.checked){result.replaceChildren(notice('Підтвердьте перевірку вибраних даних.','warn'));return false;}
  return true;
}
function renderWorkflowRetry(container:HTMLElement,run:CabinetRun):void{
  if(!workflowPending)return;
  const panel=node('section',undefined,'card stack top-gap'),result=node('div');
  panel.append(notice('Є запит без підтвердженої відповіді. Повтор збереже його ідентифікатор; рішення не дублюється.','warn'));
  if(workflowPending.runId===run.runId){const pending=workflowPending,b=button('Повторити незавершений запит',()=>submitWorkflow(run,pending.path,pending.body,result,b),'primary');panel.append(b,result);}
  else panel.append(button('Відкрити запуск незавершеного запиту',()=>loadRun(workflowPending!.runId),'small'));
  container.append(panel);
}
function reviewQuestionLabel(run:CabinetRun,question:ReviewQuestion):string{
  const target=run.reviewTargets[question.targetKey],value=specificationRecord(specificationDisplayValue(target?.value));
  let subject=fieldLabel(question.label);
  if((target?.fieldName||target?.label||question.label)==='Specification'&&typeof value?.parameter==='string'&&value.parameter.trim()){
    subject+=' · '+specificationParameterLabel(value.parameter);
    if(['string','number','boolean'].includes(typeof value.value)){
      const short=specificationCompactText(value.value).replace(/\s+/g,' ').trim();
      if(short&&short.length<=80)subject+=': '+short;
    }
  }
  const labels:Record<string,string>={SOURCE_APPLICABILITY:'Чи стосується офіційний документ саме цього товару?',SOURCE_FACT:'Чи підтверджено значення «'+subject+'»?',FINAL_FIELD:'Чи погоджуєте кінцеве значення «'+subject+'»?',CORRECTION:'Чи підтверджено запропоноване виправлення «'+subject+'»?',FIELD:'Перевірте значення «'+subject+'» та його джерело',PDF_CELL:'Чи правильно зіставлено значення таблиці PDF?',IDENTITY:'Чи відповідає знайдений товар точному артикулу та варіанту?'};
  return labels[question.kind]||fieldLabel(question.label);
}
function renderReviewQueue(container:HTMLElement,run:CabinetRun):void{
  const queue=run.reviewQueue;if(!queue)return;
  const panel=node('section',undefined,'review-questions card stack');panel.setAttribute('aria-label','Черга питань');
  panel.append(node('h2','Що ще потрібно перевірити'),node('p',queue.activeCount+' відкритих · '+queue.deferredCount+' відкладених','tiny muted'));
  const active=queue.questions.filter(q=>q.state==='ACTIVE'),current=active.findIndex(q=>q.targetKey===state.selectedKey),next=active[(current+1)%active.length];
  if(next)panel.append(button('Наступне питання →',()=>openWorkflowQuestion(next),'primary small'));
  if(!queue.questions.length)panel.append(node('p','Доступних питань для погодження зараз немає. Перевірте відсутні дані та причини в готовності експорту.'));
  const questions=node('details',undefined,'queue-list'),summary=node('summary','Відкриті питання ('+active.length+')');questions.open=true;questions.append(summary);
  const deferred=node('details',undefined,'queue-list queue-deferred-list');deferred.append(node('summary','Відкладені питання ('+queue.deferredCount+')'));
  for(const q of queue.questions){
    const product=run.rows.find(row=>row.rowId===q.rowId)?.partNumber;
    const item=node('section',undefined,'queue-question');
    item.append(button((product?product+' · ':'')+reviewQuestionLabel(run,q)+(q.state==='DEFERRED'?' · відкладено':''),()=>openWorkflowQuestion(q),'small queue-question-link'));
    const actionPanel=node('details',undefined,'queue-action');actionPanel.append(node('summary',q.state==='DEFERRED'?'Повернути до перевірки…':'Відкласти питання…'));item.append(actionPanel);
    if(q.reason)item.append(node('p','Причина відкладання: '+q.reason,'tiny'));
    const audit=workflowAudit(actionPanel,false),result=node('div'),action=q.state==='DEFERRED'?'RESUME':'DEFER';
    const b=button(action==='DEFER'?'Відкласти питання':'Повернути до перевірки',()=>{
      if(!workflowAuditValid(audit,result))return;
      return submitWorkflow(run,'review-queue',{expected_revision:q.expectedRevision,target_key:q.targetKey,expected_queue_event_id:q.queueEventId??null,action,reviewer:localOperator,reason:operatorActionReason(action),idempotency_key:uuid()},result,b);
    },'small');b.disabled=hasMutation();actionPanel.append(b,result);(q.state==='DEFERRED'?deferred:questions).append(item);
  }
  if(active.length)panel.append(questions);
  else if(queue.questions.length)panel.append(node('p','Відкритих питань немає. Відкладені питання можна повернути до перевірки нижче.'));
  if(queue.deferredCount)panel.append(deferred);
  const excluded=node('details',undefined,'queue-excluded-photos');excluded.append(node('summary','Не включені фото ('+(queue.excludedPhotoCount||0)+')'));
  for(const photo of queue.excludedPhotos||[]){
    const item=node('section',undefined,'queue-excluded-photo'),product=run.rows.find(row=>row.rowId===photo.rowId)?.partNumber;
    item.dataset.photoTarget=photo.targetKey;
    item.append(button((product?product+' · ':'')+photo.label,()=>openWorkflowQuestion(photo),'small'));
    const target=run.reviewTargets[photo.targetKey];if(target)renderPhotoSelectionControl(item,run,photo.targetKey,target);
    excluded.append(item);
  }
  if(queue.excludedPhotos?.length)panel.append(excluded);
  container.append(panel);
}
function photoSelectionLocked():boolean{return hasMutation()||!!pendingDecision||!!pendingFinal||!!pendingLaunch||!!pendingBrandRules;}
function renderPhotoSelectionControl(container:HTMLElement,run:CabinetRun,key:string,target:ReviewTarget):void{
  if(run.reportKind==='FINAL_REVIEW'||target.kind!=='ASSET'||target.canExcludePhoto!==true||!target.photoSelection)return;
  const selection=target.photoSelection,excluded=selection.state==='EXCLUDED';
  if(excluded)container.append(badge('EXCLUDED'));
  if(excluded&&selection.canRestore!==true){container.append(node('p','Це копія фото, яке не включено до фінальної версії. Поверніть його до вибору в розділі «Не включені фото».','tiny muted'));return;}
  const result=node('div'),action=excluded?'RESTORE':'EXCLUDE';
  const control=button(excluded?'Повернути до вибору':'Не включати у фінальну версію',()=>{
    if(photoSelectionLocked())return;
    captureDecisionDraft();
    return submitWorkflow(run,'review-queue',{expected_revision:selection.expectedRevision,target_key:key,expected_queue_event_id:selection.queueEventId??null,action,reviewer:localOperator,reason:operatorActionReason(action),idempotency_key:uuid()},result,control);
  },'small');
  control.dataset.photoAction=action;control.disabled=photoSelectionLocked();
  container.append(control,node('p',excluded?'Фото збережено. Повернення робить його доступним для вибору; кінцевий вибір потрібно зробити окремо.':'Фото збережеться у джерелах. Воно не входитиме до фінальної версії; його можна повернути до вибору.','tiny muted'),result);
}
function representedSourceField(run:CabinetRun,row:CabinetRow,target:ReviewTarget):boolean{
  return target.kind==='FIELD'&&!target.automaticAccepted&&target.rowId===row.rowId&&Object.values(run.reviewTargets).some(t=>t.kind==='SOURCE_FACT'&&t.rowId===row.rowId&&t.position===target.position);
}
async function openWorkflowQuestion(question:ReviewQuestion,mode:'push'|'replace'='push'):Promise<void>{
  await navigate({tab:'fields',row:question.rowId,key:question.targetKey,field:null},mode);
  if(state.tab==='fields'&&state.rowId===question.rowId&&state.selectedKey===question.targetKey)focusWorkflowQuestion(question.targetKey);
}
function focusWorkflowQuestion(key:string):boolean{
  if(focusSourceQuestion(key))return true;
  const card=Array.from(document.querySelectorAll<HTMLElement>('.field-card[data-key]')).find(element=>element.dataset.key===key);
  if(!card)return false;
  const collection=card.closest<HTMLDetailsElement>('.excluded-photo-cards');if(collection)collection.open=true;
  const block=card.closest<HTMLDetailsElement>('.field-block');if(block){block.open=true;state.openReviewBlocks.add(block.dataset.fieldBlock!);}
  const heading=state.selectedKey===key?document.getElementById('evidence-heading'):null;
  const area=heading||card;area.scrollIntoView({block:'center',behavior:'auto'});area.focus({preventScroll:true});return true;
}
/** Use the refreshed server queue; decisions and deferrals are never inferred here. */
async function refreshAfterReviewDecision(runId:string,originEpoch:number):Promise<void>{
  if(navigationEpoch!==originEpoch||state.view!=='review'||state.run?.runId!==runId)return;
  const route=routeFromState(),previous=state.run?.reviewQueue?.questions.filter(q=>q.state==='ACTIVE')||[],epoch=navigationEpoch,scrollY=window.scrollY,revision=state.run.reviewRevision;
  await loadRun(runId);
  if(navigationEpoch!==epoch+1||state.view!=='review'||state.run?.runId!==runId)return;
  const run=state.run,active=run.reviewQueue?.questions.filter(q=>q.state==='ACTIVE')||[];
  if(run.reviewRevision!==revision){
    // Actual evidence/context changed: keep navigate's fresh-selection/draft invalidation.
    const freshKey=state.selectedKey,restoreFresh=()=>{if(navigationEpoch===epoch+1&&state.run===run&&freshKey===state.selectedKey&&freshKey)focusWorkflowQuestion(freshKey);};
    restoreFresh();requestAnimationFrame(restoreFresh);return;
  }
  let key=route.key;
  if(route.tab==='fields'&&run.reviewQueue){
    const index=previous.findIndex(q=>q.targetKey===key),following=[...previous.slice(index+1),...previous.slice(0,index+1)];
    const next=active.find(q=>q.targetKey===key)||following.map(q=>active.find(a=>a.targetKey===q.targetKey)).find((q):q is ReviewQuestion=>!!q)||active[0];
    if(next){state.rowId=next.rowId;state.selectedKey=next.targetKey;currentRoute={...currentRoute,row:next.rowId,key:next.targetKey,field:null};key=next.targetKey;}
    else if(key&&run.reviewTargets[key]){state.rowId=route.row;state.selectedKey=key;currentRoute={...currentRoute,row:route.row,key,field:route.field};}
    validateRouteSelection();render();
  }
  const restore=()=>{
    if(navigationEpoch!==epoch+1||state.run!==run)return;
    if(route.tab==='fields'&&key&&state.selectedKey===key&&focusWorkflowQuestion(key))return;
    window.scrollTo({top:scrollY,behavior:'instant'});
  };
  restore();requestAnimationFrame(restore);
}
function focusSourceQuestion(key:string):boolean{
  const target=state.run?.reviewTargets[key];if(!target||!['SOURCE_FACT','SOURCE_APPLICABILITY'].includes(target.kind))return false;
  const fact=Array.from(document.querySelectorAll<HTMLInputElement>('[data-fact-target]')).find(input=>input.dataset.factTarget===key);
  const panel=Array.from(document.querySelectorAll<HTMLElement>('[data-source-review]')).find(element=>element.dataset.sourceReview===key);
  const area=fact?.closest<HTMLElement>('.source-fact')||panel;
  if(!area)return false;
  const control=fact&&!fact.disabled?fact:area.querySelector<HTMLElement>('button:not(:disabled),input:not(:disabled),textarea:not(:disabled)');
  if(!control)area.tabIndex=-1;
  const destination=control||area;destination.scrollIntoView({block:'center',behavior:'auto'});destination.focus({preventScroll:true});return true;
}
function renderSourceTargetDrawer(container:HTMLElement,run:CabinetRun,row:CabinetRow,key:string,target:ReviewTarget):void{
  const heading=node('h2',target.kind==='SOURCE_FACT'?fieldLabel(target.fieldName||target.label):'Офіційний документ','drawer-heading');heading.id='evidence-heading';heading.tabIndex=-1;
  const comparison=node('div',undefined,'source-comparison');comparison.append(renderReviewValue(target.fieldName||target.label,target.value));
  container.append(heading,comparison);
  const current=run.currentDecisions?.[key];if(current)container.append(badge(current.action));
  container.append(node('p','Рішення записується у блоці документа. Там позначте лише звірені характеристики та скористайтеся явною кнопкою погодження.','tiny muted'),button('До документа та перевірених характеристик',()=>focusSourceQuestion(key),'primary small'));
  const ref=evidenceRefForTarget(run,row,key);if(ref)renderRetainedEvidence(comparison,run,ref);
  container.append(diagnostic('Оригінал та історія джерела',{target,evidence:targetEvidence(target,row),current}));
}
function sourceDocumentLabel(url?:string):string{
  try{const parsed=new URL(url||'');return decodeURIComponent(parsed.pathname.split('/').filter(Boolean).pop()||parsed.hostname)+' · '+parsed.hostname;}catch{return 'Збережений документ';}
}
function appendSourceExcerpt(container:HTMLElement,excerpt:unknown):void{
  const details=node('details',undefined,'source-raw-excerpt');details.append(node('summary','Повний уривок джерела'),node('div',valueText(excerpt),'source-excerpt'));container.append(details);
}
function renderSourceWorkflow(container:HTMLElement,run:CabinetRun,row:CabinetRow):void{
  for(const source of row.sourceReview?.sources||[]){
    const panel=node('section',undefined,'source-workflow card stack top-gap');panel.dataset.sourceReview=source.targetKey;
    panel.append(node('h3','Офіційний документ · '+sourceDocumentLabel(source.sourceUrl)+' · '+(row.partNumber||row.rowId)),node('p',source.approved?'Відповідність цього документа точному товару вже підтверджено.':'Звірте артикул та варіант у документі, потім позначте перевірені характеристики.'));
    const link=sourceLink(source.sourceUrl);if(link)panel.append(link);
    if(source.evidenceRef)renderRetainedEvidence(panel,run,source.evidenceRef);
    const selected=new Set<string>(),result=node('div');
    const proof=node('div',undefined,'stack');
    const retained=run.correctionEvidenceOptions?.[row.rowId]?.find(e=>e.ref===source.evidenceRef);
    const locator=(typeof retained?.excerpt==='string'&&retained.excerpt.trim().length>=8?retained.excerpt:typeof retained?.method==='string'?retained.method:'').slice(0,2000);
    const coordinates=[retained?.page?'Сторінка '+retained.page:'',retained?.table?'таблиця '+retained.table:'',retained?.row?'рядок '+retained.row:'',retained?.column?'стовпець '+retained.column:''].filter(Boolean).join(' · ');
    proof.append(node('p','Місце в документі: '+(coordinates||'збережений уривок для цього товару'),'source-human-locator'));
    if(retained?.excerpt)appendSourceExcerpt(proof,retained.excerpt);
    proof.append(diagnostic('Технічна прив’язка документа',{locator,sourceSha256:source.sourceSha256}));
    panel.append(proof);
    panel.append(node('h4','Позначте лише характеристики, які ви звірили'));
    for(const fact of source.facts){
      const line=node('div',undefined,'source-fact'),label=node('label',undefined,'checkbox-line'),check=node('input');check.type='checkbox';check.checked=false;check.disabled=!fact.canApproveInGroup||fact.approved||hasMutation();
      check.dataset.factTarget=fact.targetKey;check.onchange=()=>{check.checked?selected.add(fact.targetKey):selected.delete(fact.targetKey);};
      label.append(check,node('span',fieldLabel(fact.name)+(fact.approved?' · уже погоджено':'')));line.append(label,renderReviewValue(fact.name,fact.value));
      if(fact.evidenceRef)renderRetainedEvidence(line,run,fact.evidenceRef);
      const target=run.reviewTargets[fact.targetKey],parent=target?.parentTargetKey||Object.entries(run.reviewTargets).find(([,t])=>t.kind==='FIELD'&&t.rowId===row.rowId&&t.position===target?.position)?.[0];
      const excluded=target?.compositionExcluded===true;
      const correctionKey=target?.canCorrect?fact.targetKey:parent,correctionTarget=correctionKey?run.reviewTargets[correctionKey]:undefined;
      if(!excluded&&correctionKey&&correctionTarget?.canCorrect&&!correctionTarget.correctionBlockReason)line.append(button('Запропонувати виправлення',()=>openDecision(correctionKey,'CORRECT'),'small'));
      if(excluded)line.append(node('p','Параметр виключено правилами проєкту; погодження для нього не потрібне.','tiny muted'));
      else if(!fact.canApproveInGroup&&!fact.approved)line.append(node('p','Потрібна окрема перевірка доказів та зіставлення.','tiny muted'));
      panel.append(line);
    }
    const eligible=source.facts.some(f=>f.canApproveInGroup&&!f.approved);
    if(!source.approved&&!source.canApprove){panel.append(notice('Погодження відповідності документа зараз недоступне. Перевірте докази та застосовність до точного товару.','warn'));container.append(panel);continue;}
    if(source.approved&&!eligible){panel.append(node('p','Документ підтверджено. Доступні характеристики вже погоджено або потребують окремої перевірки доказів. Перейдіть до наступного питання чи кінцевих значень.','tiny muted'));container.append(panel);continue;}
    const audit=workflowAudit(panel,!source.approved);
    const confirmation=audit.confirmed.nextElementSibling;
    if(confirmation)confirmation.textContent=source.approved?'Я звірив позначені характеристики для артикула '+(row.partNumber||row.rowId)+'.':'Документ стосується артикула '+(row.partNumber||row.rowId)+'; я звірив позначені характеристики.';
    const approve=(applicabilityOnly:boolean)=>{
      if(!workflowAuditValid(audit,result))return;
      if(!applicabilityOnly&&!selected.size){result.replaceChildren(notice('Спочатку позначте перевірені характеристики. Усі рядки залишаються невибраними за замовчуванням.','warn'));return;}
      if(!source.approved&&locator.trim().length<8){result.replaceChildren(notice('Немає збереженого місця в документі. Оновіть докази перед погодженням.','warn'));return;}
      const items=applicabilityOnly?[]:source.facts.filter(f=>selected.has(f.targetKey)).map(f=>({target_key:f.targetKey,expected_revision:f.expectedRevision,expected_decision_id:f.decisionId??null}));
      const body:DiagnosticRecord={mode:'SOURCE_FACTS',expected_revision:run.reviewRevision,row_id:row.rowId,source_sha256:source.sourceSha256,reviewer:localOperator,reason:operatorActionReason(applicabilityOnly?'SOURCE_APPLICABILITY':'SOURCE_FACTS'),idempotency_key:uuid(),items};
      if(!source.approved)body.applicability={target_key:source.targetKey,expected_decision_id:source.decisionId??null,exact_item_confirmed:true,locator:locator.trim(),explanation:'Оператор позначив відповідність документа точному артикулу та варіанту цього товару.'};
      return submitWorkflow(run,'review-groups',body,result,applicabilityOnly?doc:group);
    };
    const doc=button('Підтвердити лише відповідність документа',()=>approve(true),'small');doc.disabled=source.approved||!source.canApprove||hasMutation();
    const group=button(source.approved?'Погодити лише позначені характеристики':'Підтвердити документ і погодити позначені характеристики',()=>approve(false),'primary small');group.disabled=hasMutation()||!eligible;
    if(eligible)panel.append(group);
    if(!source.approved){const optional=node('details');optional.append(node('summary','Підтвердити документ без характеристик (необов’язково)'),doc);panel.append(optional);}
    panel.append(result);container.append(panel);
  }
}
const photoFlawLabels:Record<string,string>={INSCRIPTION:'напис на товарі',OUTSIDE_TEXT:'напис або емблема поза товаром',EXTRA_PART:'деталь, якої немає в комплекті',SEVERAL_PRODUCTS:'кілька різних товарів',WRONG_COLOUR:'колір не цього товару',DRAWING:'креслення без заливки',BACKGROUND:'тло не біле',OTHER:'інша вада'};
/** What was found on the photos of a final value, and each retouched copy beside its original (ADR 0071). */
function renderPhotoWork(run:CabinetRun,rowId:string,evidence:Evidence):HTMLElement|null{
  const proof=evidence.finalProof as {photoFlaws?:Record<string,PhotoFlaw[]>;photoOpenFlaws?:Record<string,PhotoFlaw[]>;photoCopies?:Record<string,{copySha256:string;note:string}>;photoOriginals?:Record<string,{note:string}>;mediaPreparation?:{outputNames?:Array<{sha256:string;basename:string}>}}|undefined;
  const flaws=proof?.photoFlaws||{},copies=proof?.photoCopies||{},originals=proof?.photoOriginals||{},photos=Array.from(new Set([...Object.keys(flaws),...Object.keys(copies),...Object.keys(originals)]));
  if(!photos.length)return null;
  const panel=node('section',undefined,'photo-work stack top-gap');panel.dataset.photoWork='true';
  for(const sha of photos){
    const told=(list:PhotoFlaw[]|undefined)=>(list||[]).map(f=>(photoFlawLabels[f.kind]||photoFlawLabels.OTHER)+(f.text?' «'+f.text+'»':'')+' ('+f.place+')').join('; ');
    const found=told(flaws[sha]),open=told(proof?.photoOpenFlaws?.[sha]),copy=copies[sha],name=proof?.mediaPreparation?.outputNames?.find(n=>n.sha256===sha)?.basename;
    if(name)panel.append(node('h4',name));
    if(found)panel.append(node('p','На фото знайдено: '+found+'.','tiny'));
    if(copy)panel.append(node('p','Що зроблено: '+copy.note,'tiny'));
    if(originals[sha])panel.append(notice('Вирішено лишити фото виробника без обробки: '+originals[sha].note));
    if(open)panel.append(notice('Ще не оброблено: '+open+'. Якщо погодити зараз, замовник отримає фото з цією вадою.','warn'));
    const pair=node('div',undefined,'photo-pair');
    for(const [side,title]of (copy?[['before','До обробки'],['after','Після обробки']]:[['before','Фото виробника']])as Array<[string,string]>){
      const figure=node('figure'),img=node('img');img.className='preview';img.alt=title;img.loading='lazy';
      img.src='/v1/operator/runs/'+encodeURIComponent(run.runId)+'/photo-copies/'+encodeURIComponent(rowId)+'/'+encodeURIComponent(sha)+'/'+side;
      img.onerror=()=>img.replaceWith(notice('Фото не відкрилося. Не погоджуйте, доки не побачите його.','warn'));
      const large=node('a');large.href=img.src;large.target='_blank';large.rel='noopener';large.title='Відкрити у повному розмірі';large.append(img);
      figure.append(large,node('figcaption',title,'tiny muted'));pair.append(figure);
    }
    panel.append(pair);if(copy)panel.append(node('p','Замовник отримає фото після обробки. Оригінал виробника збережено без змін.','tiny muted'));
  }
  return panel;
}
function renderFinalGroup(container:HTMLElement,run:CabinetRun,row:CabinetRow):void{
  const targets=Object.entries(run.reviewTargets).filter(([key,t])=>t.rowId===row.rowId&&t.kind==='FINAL_FIELD'&&!t.optionalOmission&&t.canApprove&&!t.automaticAccepted&&run.currentDecisions?.[key]?.action!=='APPROVE');
  if(!targets.length)return;
  const panel=node('section',undefined,'card stack top-gap'),selected=new Set<string>(),result=node('div');panel.append(node('h3','Погодити перевірені кінцеві значення'));
  for(const [key,t]of targets){const label=node('label',undefined,'checkbox-line'),check=node('input');check.type='checkbox';check.dataset.finalTarget=key;check.disabled=hasMutation();check.onchange=()=>{check.checked?selected.add(key):selected.delete(key);};label.append(check,node('span',fieldLabel(t.fieldName||t.label)));panel.append(label,renderReviewValue(t.fieldName||t.label,t.value));const photos=renderPhotoWork(run,row.rowId,targetEvidence(t,row));if(photos)panel.append(photos);}
  const audit=workflowAudit(panel,false),b=button('Погодити позначені кінцеві значення',()=>{
    if(!workflowAuditValid(audit,result))return;
    if(!selected.size){result.replaceChildren(notice('Позначте кінцеві значення, які ви перевірили.','warn'));return;}
    return submitWorkflow(run,'review-groups',{mode:'FINAL_FIELDS',expected_revision:run.reviewRevision,row_id:row.rowId,reviewer:localOperator,reason:operatorActionReason('FINAL_FIELDS'),idempotency_key:uuid(),items:targets.filter(([key])=>selected.has(key)).map(([key,t])=>({target_key:key,expected_revision:targetRevision(run,t),expected_decision_id:run.latestDecisionIds?.[key]??null}))},result,b);
  },'primary');b.disabled=hasMutation();panel.append(b,result);container.append(panel);
}
interface RetainedPreview {mimeType:string;excerpt?:unknown;humanLocator?:unknown;page?:number;totalPages?:number;highlightStatus?:string;previewSupported:boolean;previewUrl?:string;fileUrl?:string;}
function safeOperatorUrl(url?:string):string|null{
  if(!url)return null;try{const parsed=new URL(url,location.origin);return parsed.origin===location.origin&&parsed.pathname.startsWith('/v1/operator/')?parsed.pathname+parsed.search:null;}catch{return null;}
}
function renderRetainedEvidence(container:HTMLElement,run:CabinetRun,ref:string):void{
  const panel=node('section',undefined,'retained-evidence stack'),result=node('div');panel.append(node('h4','Збережене джерело поруч зі значенням'));
  const load=async(page?:number)=>{
    result.replaceChildren(node('p','Завантажую збережений матеріал…','tiny muted'));b.disabled=true;
    try{
      const data=await api<RetainedPreview>('/v1/operator/runs/'+encodeURIComponent(run.runId)+'/evidence/'+encodeURIComponent(ref)+'?revision='+encodeURIComponent(run.reviewRevision)+(page?'&page='+page:''));
      if(!panel.isConnected||state.run?.runId!==run.runId)return;
      clear(result);
      if(data.humanLocator)result.append(node('p',typeof data.humanLocator==='string'?data.humanLocator:valueText(data.humanLocator),'source-human-locator'));
      if(data.page)result.append(node('p','Сторінка '+data.page+(data.totalPages?' із '+data.totalPages:''),'tiny'));
      const preview=safeOperatorUrl(data.previewUrl),file=safeOperatorUrl(data.fileUrl);
      if(data.previewSupported&&preview&&data.mimeType==='application/pdf'){
        const img=node('img');img.src=preview;img.alt='Збережена сторінка джерела';img.className='retained-source-image';img.onerror=()=>img.replaceWith(notice('Сторінка недоступна. Відкрийте збережений файл.','warn'));
        const zoom=node('a','Відкрити сторінку у повному розмірі ↗');zoom.href=preview;zoom.target='_blank';zoom.rel='noopener noreferrer';result.append(img,zoom);
      }
      else if(data.previewSupported&&preview&&['text/html','text/plain'].includes(data.mimeType)){
        const response=await fetch(preview,{credentials:'same-origin'});if(!response.ok)throw new Error('PREVIEW_UNAVAILABLE');
        const text=await response.text();if(!panel.isConnected||state.run?.runId!==run.runId)return;
        result.append(node('pre',text.slice(0,200000),'source-excerpt retained-source-text'));
      }
      if(data.excerpt)appendSourceExcerpt(result,data.excerpt);
      result.append(node('p',['cell','text','VERIFIED'].includes(data.highlightStatus||'')?'Потрібний фрагмент позначено після перевірки вмісту збереженої сторінки.':'Звірте фрагмент за наведеним місцем у документі. Автоматичного виділення немає.','tiny muted'));
      if(file){const a=node('a',data.mimeType==='application/pdf'?'Завантажити збережений PDF':'Завантажити збережений матеріал');a.href=file;a.download='';result.append(a);}
      if(data.totalPages&&data.totalPages>1){const pages=node('div',undefined,'actions');if((data.page||1)>1)pages.append(button('← Попередня сторінка',()=>load((data.page||1)-1),'small'));if((data.page||1)<data.totalPages)pages.append(button('Наступна сторінка →',()=>load((data.page||1)+1),'small'));result.append(pages);}
    }catch{result.replaceChildren(notice('Збережений перегляд недоступний. Оновіть докази або відкрийте оригінал джерела.','warn'));}finally{b.disabled=false;}
  };
  const b=button('Показати збережену сторінку / уривок',()=>load(),'small');panel.append(b,result);container.append(panel);
}
function evidenceRefForTarget(run:CabinetRun,row:CabinetRow,key:string):string|undefined{
  for(const source of row.sourceReview?.sources||[]){if(source.targetKey===key)return source.evidenceRef;const fact=source.facts.find(f=>f.targetKey===key);if(fact)return fact.evidenceRef;}
  return run.correctionEvidenceOptions?.[row.rowId]?.find(e=>e.ref===key)?.ref;
}
function renderSpecificationEditor(container:HTMLElement,run:CabinetRun,row:CabinetRow,choice:FinalChoice):void{
  const draft=row.specificationDraft;if(!draft?.items.length){container.append(notice('Повний склад специфікації недоступний. Оновіть докази.','warn'));return;}
  choice.base_sha256=draft.baseSha256;choice.replacements??=[];
  container.append(node('p','Усі поточні параметри зберігаються. Лише явно вибране погоджене виправлення замінює відповідний параметр.','tiny muted'));
  const corrections=run.finalSourceOptions?.[row.rowId]?.corrections||{};
  let excludedGroup:HTMLDetailsElement|undefined;
  for(const item of draft.items){
    if(item.status==='EXCLUDED'){
      const excluded=node('section',undefined,'specification-edit-row');excluded.append(node('h4',specificationParameterLabel(item.parameter)),renderReviewValue('Specification',{parameter:item.parameter,value:item.value}),notice('Цей параметр виключено правилами проєкту. Він показаний для звірки та не входить до кінцевої специфікації.'));
      if(!excludedGroup){excludedGroup=node('details',undefined,'excluded-specification');excludedGroup.append(node('summary','Параметри, виключені правилами проєкту ('+draft.items.filter(item=>item.status==='EXCLUDED').length+')'));container.append(excludedGroup);}
      excludedGroup.append(excluded);continue;
    }
    const line=node('section',undefined,'specification-edit-row'),select=node('select');select.setAttribute('aria-label','Виправлення параметра '+item.parameter);addOption(select,'','Залишити поточне значення');
    const available=Object.entries(corrections).filter(([,fact])=>fact.name==='Specification'&&specificationEditorParameterKey(specificationRecord(fact.value)?.parameter)===item.parameterKey);
    for(const [ref,fact]of available)addOption(select,ref,compactReviewValue('Specification',fact.value));
    select.value=choice.replacements.find(r=>r.parameter_key===item.parameterKey)?.correction_ref||'';
    const after=node('div');const update=()=>{const fact=corrections[select.value],value=specificationRecord(fact?.value)?.value??item.value;after.replaceChildren(node('strong','Після'),renderReviewValue('Specification',{parameter:item.parameter,value}));};
    select.onchange=()=>{choice.replacements=choice.replacements!.filter(r=>r.parameter_key!==item.parameterKey);if(select.value)choice.replacements.push({parameter_key:item.parameterKey,correction_ref:select.value});update();markFinalDraft();};
    line.append(node('h4',specificationParameterLabel(item.parameter)),node('strong','До'),renderReviewValue('Specification',{parameter:item.parameter,value:item.value}),select,after);update();container.append(line);
  }
  if(draft.issues.length)container.append(notice('У специфікації залишилися питання. Збереження не обходить перевірку доказів і кінцеве погодження.','warn'));
  container.append(node('p','Новий варіант спочатку пропонується у джерелах, окремо погоджується та лише потім з’являється тут для явного вибору.','tiny muted'),reviewStageButton('Запропонувати / перевірити виправлення','source'));
}
function specificationEditorParameterKey(value:unknown):string{
  const normalized=String(value||'').toLocaleLowerCase().trim().replace(/\s+/g,' '),aliases:Record<string,string>={'max pressure':'maximum pressure','max temperature':'maximum temperature','riser pipe':'inner riser pipe material','stand pipe material':'stand pipe','weight (lbs)':'weight','width (manufacturer label)':'width'};
  return aliases[normalized]||normalized;
}
const completePreviewChecks=new WeakMap<CabinetRun,{revision:string;epoch:number;promise:Promise<ExportCheck>}>();
function currentExportCheck(run:CabinetRun,refresh=false):Promise<ExportCheck>{
  if(refresh)completePreviewColumns.delete(run);
  const cached=completePreviewChecks.get(run);
  if(!refresh&&cached?.revision===run.reviewRevision&&cached.epoch===state.loadEpoch)return cached.promise;
  const promise=api<ExportCheck>('/v1/exports/'+encodeURIComponent(run.runId)+'/check');
  const entry={revision:run.reviewRevision,epoch:state.loadEpoch,promise};completePreviewChecks.set(run,entry);
  void promise.catch(()=>{if(completePreviewChecks.get(run)===entry)completePreviewChecks.delete(run);});
  return promise;
}
const completePreviewColumns=new WeakMap<CabinetRun,{binding:string;epoch:number;promise:Promise<InputColumn[]>}>();
function previewInputColumns(run:CabinetRun):Promise<InputColumn[]>{
  if(run.inputColumns?.length)return Promise.resolve(run.inputColumns);
  const source=run.sourceBinding;
  if(run.reportKind!=='FINAL_REVIEW'||typeof run.projectId!=='string'||!run.projectId.trim()||!source?.runId||!source.reviewRevision||source.runId===run.runId)return Promise.resolve([]);
  const binding=JSON.stringify([run.reviewRevision,run.projectId,source.runId,source.reviewRevision]),cached=completePreviewColumns.get(run);
  if(cached?.binding===binding&&cached.epoch===state.loadEpoch)return cached.promise;
  let entry:{binding:string;epoch:number;promise:Promise<InputColumn[]>};
  const discard=()=>{if(completePreviewColumns.get(run)===entry)completePreviewColumns.delete(run);return [];};
  const promise=api<CabinetRun>('/v1/operator/runs/'+encodeURIComponent(source.runId)).then(report=>{
    if(report.runId!==source.runId||report.projectId!==run.projectId||report.reviewRevision!==source.reviewRevision||!Array.isArray(report.inputColumns))return discard();
    return report.inputColumns;
  }).catch(discard);
  entry={binding,epoch:state.loadEpoch,promise};completePreviewColumns.set(run,entry);return promise;
}
function blankPreviewValue(value:unknown):boolean{return value===null||value===undefined||typeof value==='string'&&!value.trim();}
function optionalPreviewField(run:CabinetRun,field:string,columnIndex?:number,columns:InputColumn[]=run.inputColumns||[]):boolean{
  const requirement=run.automaticFieldPolicies?.[field]?.requirement;
  return requirement!=='REQUIRED'&&(['OPTIONAL','MANUAL_OPTIONAL','CONDITIONAL'].includes(requirement||'')||columns.some(c=>c.fieldName===field&&c.selection==='service'&&(columnIndex===undefined||c.columnIndex===columnIndex)));
}
function appendPreviewColumn(container:HTMLElement,section:HTMLElement,collapse:boolean):void{
  if(!collapse){container.append(section);return;}
  let group=container.lastElementChild as HTMLDetailsElement|null;
  if(!group?.classList.contains('blank-preview-columns')){group=node('details',undefined,'blank-preview-columns');group.append(node('summary'));container.append(group);}
  group.append(section);group.firstElementChild!.textContent='Порожні необов’язкові та службові колонки ('+(group.childElementCount-1)+')';
}

function renderCompleteOutput(container:HTMLElement,rowId:string,preview:ExportPreview,status:string,run:CabinetRun,issues:ExportCheck['issues']=[],columns:InputColumn[]=run.inputColumns||[]):boolean{
  const row=preview.rows.find(r=>r.rowId===rowId);if(!row)return false;
  const unresolved=new Set((issues||[]).filter(issue=>!issue.rowId||issue.rowId===rowId).map(issue=>issue.field));
  for(const cell of row.cells){
    const section=node('section',undefined,'product-preview-field');section.dataset.outputColumn=String(cell.columnIndex);
    let value=cell.value;const omitted=cell.method==='OPTIONAL_NO_DATA'&&!unresolved.has(cell.field)&&run.automaticFieldPolicies?.[cell.field]?.requirement!=='REQUIRED',optional=(omitted||optionalPreviewField(run,cell.field,cell.columnIndex,columns))&&!unresolved.has(cell.field);
    if(blankPreviewValue(value))value=omitted?'Необов’язкове поле — даних немає, залишено порожнім.':cell.method==='PRESERVE_INPUT'&&!unresolved.has(cell.field)&&run.automaticFieldPolicies?.[cell.field]?.requirement!=='REQUIRED'?'Порожнє у вхідній таблиці':optional?'Не заповнено':status==='ELIGIBLE'?'Порожнє значення':'Значення ще не підготовлено · перевірте причини блокування';
    if(cell.field==='Description'&&typeof value==='string'&&/<[a-z][\s\S]*>/i.test(value))value=new DOMParser().parseFromString(value,'text/html').body.textContent||'';
    section.append(node('h4',cell.header||fieldLabel(cell.field)),renderReviewValue(cell.field,value));
    if(cell.method==='PRESERVE_INPUT')section.append(node('p','Збережено з вхідної таблиці','tiny muted'));
    appendPreviewColumn(container,section,blankPreviewValue(cell.value)&&optional);
  }
  const rowFiles=preview.files?.filter(file=>file.rowIds?.length?file.rowIds.includes(rowId):preview.rows[0]?.rowId===rowId)||[];
  if(rowFiles.length){
    const files=node('section',undefined,'package-preview-files stack');files.append(node('h4','Фото та документи товару'));
    for(const file of rowFiles){
      files.append(node('p',file.filename));const url=safeOperatorUrl(file.previewUrl);if(!url)continue;
      if(['image/png','image/jpeg','image/gif','image/webp'].includes(file.mimeType||'')){const img=node('img');img.src=url;img.alt=file.filename;img.className='preview';img.loading='lazy';files.append(img);}
      else{const link=node('a','Завантажити · '+file.filename);link.href=url;link.download=file.filename;files.append(link);}
    }
    container.append(files);
  }
  return true;
}
function renderFullProductPreview(container:HTMLElement,run:CabinetRun,row:CabinetRow,choices?:Map<string,FinalChoice>,sharedCheck?:Promise<ExportCheck>):void{
  const details=node('details',undefined,'full-product-preview card stack top-gap');details.open=true;details.append(node('summary','Повна кінцева картка · '+(row.partNumber||row.rowId)));
  const values=node('div');details.append(values);
  const opts=run.finalSourceOptions?.[row.rowId]||{},fields=new Set([...Object.keys(row.optionalOmissions||{}),...(row.fields||[]).map(f=>f.name),...Object.keys(run.automaticFieldPolicies||{}),...(run.inputColumns||[]).map(c=>c.fieldName),...Array.from(choices?.values()||[]).filter(c=>c.rowId===row.rowId).map(c=>c.field)]);
  for(const field of fields){
    const section=node('section',undefined,'product-preview-field'),choice=choices?.get(row.rowId+'|'+field),original=(row.fields||[]).find(f=>f.name===field);let value:unknown=original?.value;
    const invalidFinal=!choice&&original?.finalEligible===false,omitted=!choice&&Boolean(row.optionalOmissions?.[field]||original?.optionalOmission&&original.finalEligible!==false);
    section.append(node('h4',fieldLabel(field)));
    if(omitted){section.append(notice('Необов’язкове поле — даних немає, залишено порожнім.'));appendPreviewColumn(values,section,true);continue;}
    if(field==='Specification'&&row.specificationDraft&&(!choice||choice.kind==='SPECIFICATION')){value=row.specificationDraft.items.filter(item=>item.status!=='EXCLUDED').map(item=>{const ref=choice?.replacements?.find(r=>r.parameter_key===item.parameterKey)?.correction_ref;return {parameter:item.parameter,value:specificationRecord(ref?opts.corrections?.[ref]?.value:undefined)?.value??item.value};});}
    else if(choice?.kind==='SOURCE')value=opts.facts?.[choice.ref||'']?.value;
    else if(choice?.kind==='CORRECTION')value=opts.corrections?.[choice.ref||'']?.value;
    else if(choice?.kind==='TEXT'||choice?.kind==='TAXONOMY')value=choice.value;
    else if(choice?.kind==='AUTOMATIC')value=row.automaticFields?.[field]?.value;
    else if(choice?.kind==='PHYSICAL')value=row.physicalFinalPreview?.values?.[field]?.value;
    else if(choice?.kind==='ACCESSORIES')value=row.accessoriesResolution?.value;
    else if(choice?.kind==='EMPTY'||choice?.kind==='MISSING_PHOTO')value=choice.reason;
    if(choice?.kind==='MEDIA'){
      for(const ref of choice.refs||[]){const asset=opts.assets?.[ref];if(!asset)continue;section.append(node('p',asset.filename));const safe=localAssetUrl(run,ref);if(asset.mimeType?.startsWith('image/')){const img=node('img');img.src=safe;img.alt=asset.filename;img.className='preview';img.loading='lazy';section.append(img);}else{const link=node('a','Завантажити документ');link.href=safe;link.target='_blank';link.rel='noopener noreferrer';section.append(link);}}
    }else{
      if(field==='Description'&&typeof value==='string'&&/<[a-z][\s\S]*>/i.test(value))value=new DOMParser().parseFromString(value,'text/html').body.textContent||'';
      section.append(renderReviewValue(field,invalidFinal?'Значення потребує повторної перевірки.':value??'Значення ще не обрано'));
    }
    if(!choice&&choices)section.append(node('p','Поле ще не включено до пропозиції.','tiny muted'));
    appendPreviewColumn(values,section,!invalidFinal&&blankPreviewValue(value)&&optionalPreviewField(run,field)&&!(choice?.kind==='MEDIA'&&choice.refs?.length));
  }
  if(!choices)for(const [index,asset]of (row.assets||[]).entries()){
    const key=Object.entries(run.reviewTargets).find(([,target])=>target.kind==='ASSET'&&target.rowId===row.rowId&&target.position===index)?.[0];
    details.append(node('p',asset.filename));
    if(key&&asset.mimeType?.startsWith('image/')){const img=node('img');img.src=localAssetUrl(run,key);img.alt=asset.filename;img.className='preview';img.loading='lazy';details.append(img);}
    else if(key){const link=node('a','Завантажити збережений документ');link.href=localAssetUrl(run,key);link.download=asset.filename;details.append(link);}
  }
  details.append(node('p','Готовність визначається перевірками доказів, кінцевих погоджень та файлів.','tiny muted'),badge(row.status));container.append(details);
  if(!choices&&run.reportKind==='FINAL_REVIEW'){
    const pending=node('p','Завантажую всі колонки кінцевої таблиці, включно зі збереженим входом…','tiny muted');values.prepend(pending);
    const epoch=state.loadEpoch,check=sharedCheck||currentExportCheck(run),columns=previewInputColumns(run);
    const current=()=>details.isConnected&&state.run===run&&state.loadEpoch===epoch;
    void check.then(data=>{
      const show=(metadata:InputColumn[])=>{
        if(!current())return;
        const complete=node('div');if(data.preview&&renderCompleteOutput(complete,row.rowId,data.preview,data.status,run,data.issues,metadata))values.replaceChildren(...complete.childNodes);
        else pending.textContent='Повна вихідна таблиця ще недоступна. Нижче показано підготовлені поля; перевірте блокування експорту.';
      };
      show(run.inputColumns||[]);
      void columns.then(metadata=>{if(metadata.length)show(metadata);});
    }).catch(()=>{if(!current())return;pending.textContent='Не вдалося отримати всі вихідні колонки. Повторіть перевірку готовності експорту.';});
  }
}
function renderPackageCreate(container:HTMLElement,run:CabinetRun,check:ExportCheck):void{
  if(check.status!=='ELIGIBLE'||!check.planToken)return;
  const confirmation=node('label',undefined,'checkbox-line'),confirmed=node('input');confirmed.type='checkbox';confirmation.append(confirmed,node('span','Я переглянув повну кінцеву картку та підтверджую створення ZIP.'));
  const result=node('div'),b=button('Створити ZIP для завантаження',async()=>{
    if(!container.isConnected||state.run!==run)return;
    if(!confirmed.checked){result.replaceChildren(notice('Підтвердьте створення пакета після перегляду картки.','warn'));return;}
    b.disabled=true;try{
      const data=await post<{filename:string;downloadUrl:string;photosUrl?:string;status:string}>('/v1/operator/runs/'+encodeURIComponent(run.runId)+'/export-packages',{expected_plan_token:check.planToken,confirmed:true});
      if(state.run?.runId!==run.runId)return;const url=safeOperatorUrl(data.downloadUrl);if(!url)throw new Error('INVALID_DOWNLOAD');
      const a=node('a','Завантажити ZIP · '+data.filename);a.href=url;a.download=data.filename;a.className='button primary';result.replaceChildren(notice('Пакет створено після повторної перевірки актуальності.'),a);
      const photos=safeOperatorUrl(data.photosUrl);if(photos){const link=node('a','Завантажити архів фото для замовника');link.href=photos;link.download='';link.className='button';result.append(link);}
    }catch(error){result.replaceChildren(notice(/409|STALE|REVISION|CONFLICT/i.test(error instanceof Error?error.message:String(error))?'Дані змінилися. Знову перевірте готовність і створіть актуальний пакет.':'Не вдалося створити пакет. Повторіть перевірку готовності.','bad'));}finally{b.disabled=false;}
  },'primary');container.append(confirmation,b,result);
}
