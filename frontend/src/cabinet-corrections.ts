/** Correction proposals never rewrite facts or choose final values implicitly. */
function targetRevision(run: CabinetRun,target: ReviewTarget): string {
  return target.revisionSha256??run.reviewRevision;
}

function evidencePresentation(evidence: Evidence): {status: string; explanation: string} {
  if(evidence.claimStatus!=='MISSING')return {status:evidence.claimStatus||evidence.validationStatus||'REVIEW',explanation:''};
  const material=!!((evidence.sourceUrl||evidence.url)&&(evidence.excerpt||evidence.sourceExcerpt));
  return material?{status:'REVIEW',explanation:'Матеріал джерела є. Потрібно перевірити, чи він підтверджує цей факт саме для обраного товару.'}:{status:'MISSING',explanation:'Підтверджувальних даних не знайдено.'};
}

function correctionInput(id: string): HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement {
  return document.getElementById(id) as HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement;
}

function correctionRetainedLocator(evidence?:Evidence): string {
  const retained=typeof evidence?.excerpt==='string'&&evidence.excerpt.trim().length>=8?evidence.excerpt:typeof evidence?.method==='string'?evidence.method:'';
  return retained.slice(0,2000);
}
function correctionFormDraft(): CorrectionFormDraft | null {
  if(!document.getElementById('correction-proof'))return null;
  return {parameter:correctionInput('correction-parameter').value,evidenceRef:correctionInput('correction-source').value,support:'',applicability:'',locator:correctionInput('correction-locator').value};
}
function restoreCorrectionForm(data?: CorrectionFormDraft | null): void {
  if(data)for(const [id,value]of [['parameter',data.parameter],['source',data.evidenceRef]])correctionInput('correction-'+id).value=value;
  const exact=document.getElementById('correction-exact') as HTMLInputElement|null;
  if(exact)exact.checked=false;
  correctionInput('correction-source')?.dispatchEvent(new Event('change'));
  if(data)correctionInput('correction-parameter').dispatchEvent(new Event('input'));
}

function setupCorrectionForm(run: CabinetRun,target: ReviewTarget,action: string): void {
  document.getElementById('correction-proof')?.remove();
  document.getElementById('correction-proof-fields')?.remove();
  const value=$('corrected-value');value.classList.remove('hide');
  if(action!=='CORRECT')return;
  const field=target.fieldName||target.label,spec=field==='Specification',record=specificationRecord(specificationDisplayValue(target.value));
  const host=node('section',undefined,'correction-proof');host.id='correction-proof';
  const parameter=node('input');parameter.id='correction-parameter';parameter.value=spec&&typeof record?.parameter==='string'?record.parameter:'';
  parameter.maxLength=200;
  value.maxLength=spec?4000:100000;
  const parameterLabel=node('label','Параметр характеристики');parameterLabel.htmlFor=parameter.id;
  parameter.classList.toggle('hide',!spec);parameterLabel.classList.toggle('hide',!spec);
  if(spec)value.value=typeof record?.value==='string'?record.value:'';
  host.append(parameterLabel,parameter);
  if(spec){
    const row=run.rows.find(r=>r.rowId===target.rowId),draft=row?.specificationDraft;
    if(draft){
      const full=node('section',undefined,'specification-correction-context'),comparison=node('details',undefined,'specification-full-comparison');
      const changed=node('div',undefined,'specification-changed-parameter');
      comparison.append(node('summary','Повна поточна специфікація ('+draft.items.length+' параметрів)'),node('h3','Повна поточна специфікація'),node('p','Пропозиція змінює один параметр. Інші параметри зберігаються у повній специфікації.','tiny muted'));
      const preview=node('div');
      const update=()=>{clear(preview);clear(changed);for(const item of draft.items){
        const current=renderReviewValue('Specification',{parameter:item.parameter,value:item.value});
        if(item.status==='EXCLUDED')current.append(node('p','Виключено правилами проєкту · не входить до кінцевої специфікації.','tiny muted'));
        preview.append(current);
        if(item.parameter===parameter.value){changed.append(renderReviewValue('Specification',{parameter:item.parameter,value:item.value}),node('p','Після: '+specificationCompactText(value.value),'tiny'));}
      }};
      parameter.addEventListener('input',update);value.addEventListener('input',update);update();comparison.append(preview);full.append(changed,comparison);host.append(full);
    }
  }
  $('correction-area').insertBefore(host,value.previousElementSibling);
  const valueLabel=value.previousElementSibling as HTMLLabelElement;
  valueLabel.textContent=spec?'Нове значення характеристики':'Нове значення · пропозиція';
  const proof=node('div',undefined,'correction-proof-fields');proof.id='correction-proof-fields';
  const source=node('select');source.id='correction-source';
  const sources=run.correctionEvidenceOptions?.[target.rowId||'']||[];
  addOption(source,'','Оберіть збережене джерело');
  for(const item of sources)addOption(source,item.ref,(item.name?fieldLabel(item.name)+' · ':'')+compactReviewValue(item.name||'',item.value??item.excerpt??item.method));
  // A single already attached source is the only safe default. Confirmation stays manual.
  const targetKey=Object.entries(run.reviewTargets).find(([,item])=>item===target)?.[0];
  const attached=sources.find(item=>item.ref===targetKey)||sources.find(item=>item.name===field&&CabinetDrafts.canonical(item.value)===CabinetDrafts.canonical(target.value));
  if(attached)source.value=attached.ref;
  else if(sources.length===1)source.value=sources[0].ref;
  const sourceLabel=node('label','Джерело, яке підтверджує виправлення');sourceLabel.htmlFor=source.id;
  const preview=node('div',undefined,'correction-source-preview source-excerpt');
  source.onchange=()=>{
    clear(preview);const selected=sources.find(item=>item.ref===source.value);
    const exact=document.getElementById('correction-exact') as HTMLInputElement|null;if(exact)exact.checked=false;
    correctionInput('correction-locator').value=correctionRetainedLocator(selected);
    if(selected){
      const link=sourceLink(selected.sourceUrl||selected.url||'');if(link)preview.append(link);
      if(selected.excerpt||selected.sourceExcerpt)preview.append(renderEvidenceExcerpt(target,selected));
      if(selected.claimScope)preview.append(node('p','Застосовність джерела: '+scopeLabel(selected.claimScope),'tiny muted'));
      if(selected.claimStatus)preview.append(badge(evidencePresentation(selected).status));
      if(evidencePresentation(selected).explanation)preview.append(node('p',evidencePresentation(selected).explanation,'tiny muted'));
      if(typeof selected.method==='string')preview.append(diagnostic('Технічний метод джерела',{method:selected.method}));
    }
  };
  proof.append(sourceLabel,source,preview);
  const locator=node('textarea');locator.id='correction-locator';locator.maxLength=2000;locator.readOnly=true;
  const locatorLabel=node('label','Місце у збереженому джерелі');locatorLabel.htmlFor=locator.id;proof.append(locatorLabel,locator);
  const exactLabel=node('label',undefined,'checkbox-line'),exact=node('input');exact.type='checkbox';exact.id='correction-exact';
  exactLabel.append(exact,node('span','Я звірив обране джерело: воно підтверджує нове значення саме для точного артикула та варіанта цього товару.'));
  for(const input of [value,parameter])input.addEventListener('input',()=>exact.checked=false);
  proof.append(exactLabel,node('p','Збереження створить пропозицію. Далі перевірте її, окремо погодьте та вручну оберіть для кінцевої версії.','tiny muted top-gap'));
  if(!sources.length)proof.append(notice('Немає збереженого підтверджувального джерела. Щоб подати виправлення на погодження, спершу потрібні перевірені матеріали цього товару.','warn'));
  $('correction-area').append(proof);source.onchange(new Event('change'));
}

function lockCorrectionForm(locked: boolean,pending?: DecisionBody): void {
  const area=$('correction-area');
  if(pending?.correction_proof&&document.getElementById('correction-proof')){
    const proof=pending.correction_proof,corrected=specificationRecord(pending.corrected_value);
    restoreCorrectionForm({parameter:typeof corrected?.parameter==='string'?corrected.parameter:'',evidenceRef:proof.evidence_refs[0]||'',support:proof.support_explanation,applicability:proof.applicability_explanation,locator:proof.applicability_locator});
    (document.getElementById('correction-exact') as HTMLInputElement).checked=proof.exact_item_confirmed;
  }
  area.querySelectorAll<HTMLInputElement|HTMLTextAreaElement|HTMLSelectElement>('input,textarea,select').forEach(input=>input.disabled=locked);
}

function populateCorrectionBody(body: DecisionBody,target: ReviewTarget): string | null {
  const data=correctionFormDraft(),exact=document.getElementById('correction-exact') as HTMLInputElement|null;
  const selected=state.run?.correctionEvidenceOptions?.[target.rowId||'']?.find(item=>item.ref===data?.evidenceRef),locator=correctionRetainedLocator(selected).trim();
  if(!data||!selected||locator.length<8||data.locator.trim()!==locator||!exact?.checked)return 'Оберіть збережене джерело з придатним уривком або місцем у джерелі та поставте позначку перевірки нового значення і точного товару.';
  const value=$('corrected-value').value.trim();
  if(!value||(target.fieldName||target.label)==='Specification'&&!data.parameter.trim())return 'Заповніть параметр і нове значення характеристики.';
  body.corrected_value=(target.fieldName||target.label)==='Specification'?{parameter:data.parameter.trim(),value}:value;
  body.correction_proof={version:'OPERATOR_CORRECTION_V1',evidence_refs:[data.evidenceRef],support_explanation:('Обраний збережений уривок / метод джерела: '+locator).slice(0,2000),applicability_explanation:'Оператор позначив: обране джерело підтверджує нове значення для точного артикула та варіанта цього товару.',applicability_locator:locator,exact_item_confirmed:true};
  return null;
}

function correctionBlockText(reason?: string|null): string {
  const labels: Record<string,string>={
    CORRECTION_PARENT_STALE_OR_SUPERSEDED:'Джерело або попередня пропозиція змінилися. Це виправлення застаріло; створіть інше на поточних доказах.',
    CORRECTION_EVIDENCE_PROOF_INVALID:'Підтвердження виправлення більше не відповідає збереженим доказам або правилам. Створіть інше виправлення на поточних матеріалах.',
    CORRECTION_EVIDENCE_PROOF_REQUIRED:'Ця давня пропозиція не містить повного підтвердження. Створіть інше виправлення зі збереженим джерелом і підтвердженням відповідності товару.',
    CORRECTION_CANONICAL_PROOF_REQUIRED:'Це поле має спеціальні правила доказів. Виправлення тексту не замінює перевірку ваги, розмірів, комплектності, медіа або інших спеціальних даних.',
    CORRECTION_PROOF_REQUIRED:'Ця давня пропозиція не містить повного підтвердження. Створіть інше виправлення зі збереженим джерелом і підтвердженням відповідності товару.',
    LEGACY_CORRECTION_PROOF_REQUIRED:'Ця давня пропозиція не містить повного підтвердження. Створіть інше виправлення зі збереженим джерелом і підтвердженням відповідності товару.'
  };
  return reason&&labels[reason]||'Погодження виправлення недоступне. '+reasonLabel(reason)+' Перевірте докази або створіть інше виправлення.';
}

function renderCorrectionDrawer(drawer: HTMLElement,key: string,target: ReviewTarget,row: CabinetRow): void {
  const run=state.run!,current=run.currentDecisions?.[key],name=target.fieldName||target.label;
  const heading=node('h2','Виправлення · '+fieldLabel(name),'drawer-heading');heading.id='evidence-heading';heading.tabIndex=-1;
  drawer.setAttribute('role','region');drawer.setAttribute('aria-labelledby',heading.id);
  drawer.append(node('div','ПЕРЕВІРКА ВИПРАВЛЕННЯ','eyebrow'),heading,node('p',(row.partNumber||row.rowId)+' · пропозиція #'+target.parentDecisionId,'tiny muted'));
  const comparison=node('div',undefined,'source-comparison has-prepared');
  for(const [label,value]of [['Було',target.oldValue],['Запропоновано',target.value]] as const){
    const pane=node('section',undefined,'source-pane');pane.append(node('h3',label),renderReviewValue(name,value));comparison.append(pane);
  }
  drawer.append(comparison,node('p','Запропонував: '+(target.reviewer||'Не зазначено'),'tiny top-gap'),node('p','Причина: '+(target.reason||'Не зазначено'),'tiny top-gap'));
  drawer.append(node('h3','Джерело й відповідність товару','top-gap'));
  for(const source of target.sources||[]){
    const link=sourceLink(source.sourceUrl||source.url||'');if(link)drawer.append(link);
    if(source.excerpt||source.sourceExcerpt)drawer.append(renderEvidenceExcerpt(target,source));
    if(source.claimScope)drawer.append(node('p','Застосовність джерела: '+scopeLabel(source.claimScope),'tiny muted'));
    if(source.claimStatus)drawer.append(badge(evidencePresentation(source).status));
    if(evidencePresentation(source).explanation)drawer.append(node('p',evidencePresentation(source).explanation,'tiny muted'));
  }
  if(target.proof){
    drawer.append(node('p','Підтвердження значення: '+target.proof.support_explanation,'tiny top-gap'),node('p','Місце в джерелі: '+target.proof.applicability_locator,'tiny top-gap'),node('p','Чому саме цей товар: '+target.proof.applicability_explanation,'tiny top-gap'));
  }
  else drawer.append(notice('Для цієї пропозиції немає повного підтвердження. Потрібне інше виправлення зі збереженим джерелом.','warn'));
  drawer.append(node('h3','Стан виправлення','top-gap'),badge(current?.action||(typeof target.state==='string'?target.state:'REVIEW')));
  if(current)drawer.append(node('p',current.reason,'tiny'));
  if(current?.action==='APPROVE')drawer.append(reviewStageButton('Обрати виправлення в кінцевій версії','final'));
  if(!target.canApprove)drawer.append(notice(correctionBlockText(target.approvalBlockReason),'warn'));
  const actions=node('div',undefined,'actions');
  for(const [action,label]of targetActions(target)){
    if(action==='STOP'||action==='CORRECT')continue;
    const control=button(action==='APPROVE'?'Перевірити й погодити виправлення':action==='REJECT'?'Відхилити виправлення':label,()=>openDecision(key,action),action==='APPROVE'?'primary small':'small');
    control.disabled=hasMutation();appendDecisionAction(actions,control,action);
  }
  const parent=target.parentTargetKey?run.reviewTargets[target.parentTargetKey]:undefined;
  if(parent?.canCorrect&&!parent.correctionBlockReason){
    const replacement=button('Створити інше виправлення',()=>openDecision(target.parentTargetKey!,'CORRECT'),'small');replacement.disabled=hasMutation();actions.append(replacement);
  }
  drawer.append(actions,node('p','Погодження виправлення дозволяє обрати його в редакторі кінцевої версії. Оберіть його вручну, збережіть версію та окремо погодьте кінцеве значення.','tiny muted top-gap'),diagnostic('Технічні докази виправлення',{target,current}));
}

function renderCorrectionNextStep(drawer: HTMLElement,key: string,current?: ReviewDecision): void {
  if(current?.action!=='CORRECT')return;
  const candidate=Object.entries(state.run!.reviewTargets).find(([,target])=>target.kind==='CORRECTION'&&target.parentTargetKey===key&&target.parentDecisionId===current.decisionId);
  if(candidate)drawer.append(button('Перевірити запропоноване виправлення',()=>{void navigate({tab:'fields',row:candidate[1].rowId,key:candidate[0],field:null});},'primary small top-gap'));
}
