/** Read-only Specification presentation. Parsing creates display nodes, never product facts. */
function specificationRecord(value: unknown): DiagnosticRecord | null {
  return value !== null && typeof value === 'object' && !Array.isArray(value) ? value as DiagnosticRecord : null;
}

function specificationDisplayValue(value: unknown): unknown {
  if(typeof value !== 'string')return value;
  const trimmed=value.trim();
  if(/^<table[\s>]/i.test(trimmed)&&typeof DOMParser!=='undefined'){
    const parsed=new DOMParser().parseFromString(trimmed,'text/html');
    const items=Array.from(parsed.querySelectorAll('tr')).map(row=>Array.from(row.querySelectorAll('td,th')).map(cell=>cell.textContent||''));
    if(items.length&&items.every(cells=>cells.length===2))return items.map(cells=>({parameter:cells[0],value:cells[1]}));
  }
  if(!trimmed.startsWith('{')&&!trimmed.startsWith('['))return value;
  try{
    const parsed: unknown=JSON.parse(value);
    return parsed!==null&&typeof parsed==='object'?parsed:value;
  }
  catch{return value;}
}

function specificationParameterLabel(value: string): string {
  const labels: Record<string,string>={
    'max temperature':'Максимальна температура','maximum temperature':'Максимальна температура',
    'max pressure':'Максимальний тиск','maximum pressure':'Максимальний тиск',
    'outlet':'Вихід','bury depth':'Глибина закладання','overall length':'Загальна довжина',
    'width':'Ширина','weight (lbs)':'Вага (lbs)','weight':'Вага',
    'plunger assembly material':'Матеріал плунжерного вузла','heating cable':'Нагрівальний кабель',
    'heating cable material':'Матеріал нагрівального кабелю','inner riser pipe material':'Матеріал внутрішньої підйомної труби',
    'insulation material':'Матеріал ізоляції','quad ring seals material':'Матеріал ущільнень Quad Ring',
    'valve body material':'Матеріал корпусу клапана','stand pipe material':'Матеріал стояка','stand pipe':'Стояк',
    'inlet bushing material':'Матеріал вхідної втулки','cap screws material':'Матеріал гвинтів',
    'steel collar material':'Матеріал сталевого хомута','head material':'Матеріал головки',
    'riser pipe':'Підйомна труба','hydrant type':'Тип гідранта',
    'sku':'Артикул у джерелі','option1':'Варіант 1 у джерелі','option2':'Варіант 2 у джерелі','option3':'Варіант 3 у джерелі',
    'parameter':'Параметр','value':'Значення','sourceUrl':'Посилання на джерело',
    'excerpt':'Уривок джерела','sourceExcerpt':'Уривок джерела','rawValue':'Значення у джерелі',
    'source':'Джерело','evidence':'Докази','reason':'Причина','status':'Статус',
    'claimScope':'Застосовність','claimStatus':'Статус доказу','method':'Метод','reviewRequired':'Потрібна перевірка'
  };
  if(Object.prototype.hasOwnProperty.call(labels,value))return labels[value];
  const normalized=value.trim().toLowerCase();
  return Object.prototype.hasOwnProperty.call(labels,normalized)?labels[normalized]:value;
}

function specificationScalar(value: unknown): string {
  if(value===null)return 'Не зазначено';
  if(value===undefined)return 'Дані відсутні';
  if(typeof value==='boolean')return value?'Так':'Ні';
  if(value==='')return 'Порожній рядок';
  return String(value);
}

function specificationMetadataText(key: string,value: unknown): string | null {
  if(key==='claimScope'&&typeof value==='string')return scopeLabel(value);
  if((key==='claimStatus'||key==='status')&&typeof value==='string')return Object.prototype.hasOwnProperty.call(statusNames,value)?statusNames[value]:reasonLabel(value);
  if(key==='reason')return specificationReason(value);
  if(key==='reviewRequired')return specificationScalar(value);
  return null;
}

function appendSpecificationValue(container: HTMLElement,input: unknown): void {
  const value=specificationDisplayValue(input);
  if(Array.isArray(value)){
    if(!value.length){container.append(node('span','Порожній список','specification-empty'));return;}
    const list=node('ul',undefined,'specification-items');
    for(const entry of value){
      const item=node('li',undefined,'specification-item');
      appendSpecificationValue(item,entry);
      list.append(item);
    }
    container.append(list);
    return;
  }
  const record=specificationRecord(value);
  if(record){
    const entries=Object.entries(record),list=node('dl',undefined,'specification-list');
    if(!entries.length){container.append(node('span','Порожній об’єкт','specification-empty'));return;}
    const pair=Object.prototype.hasOwnProperty.call(record,'parameter')&&Object.prototype.hasOwnProperty.call(record,'value');
    const appendEntry=(label: string,raw: unknown,metadataField=false)=>{
      const entry=node('div',undefined,'specification-entry'),term=node('dt',specificationParameterLabel(label));
      term.title=label;
      const definition=node('dd');
      const metadata=metadataField?specificationMetadataText(label,raw):null;
      if(metadata!==null){definition.append(node('span',metadata,'specification-scalar'));definition.title=String(raw);}
      else appendSpecificationValue(definition,raw);
      entry.append(term,definition);
      list.append(entry);
    };
    if(pair&&typeof record.parameter==='string')appendEntry(record.parameter,record.value);
    for(const [key,raw]of entries){
      if(pair&&typeof record.parameter==='string'&&(key==='parameter'||key==='value'))continue;
      appendEntry(key,raw,true);
    }
    container.append(list);
    return;
  }
  container.append(node('span',specificationScalar(value),'specification-scalar'));
}

function renderReviewValue(name: string,value: unknown): HTMLElement {
  if(name!=='Specification')return node('div',valueText(value),'field-value');
  const result=node('div',undefined,'field-value specification-value');
  appendSpecificationValue(result,value);
  return result;
}

function specificationCompactText(input: unknown): string {
  const value=specificationDisplayValue(input);
  if(Array.isArray(value))return value.length?value.map(specificationCompactText).join('; '):'Порожній список';
  const record=specificationRecord(value);
  if(record){
    if(!Object.keys(record).length)return 'Порожній об’єкт';
    if(typeof record.parameter==='string'&&Object.prototype.hasOwnProperty.call(record,'value')){
      const pair=specificationParameterLabel(record.parameter)+': '+specificationCompactText(record.value);
      const rest=Object.entries(record).filter(([key])=>key!=='parameter'&&key!=='value').map(([key,raw])=>specificationParameterLabel(key)+': '+(specificationMetadataText(key,raw)??specificationCompactText(raw)));
      return [pair,...rest].join('; ');
    }
    return Object.entries(record).map(([key,raw])=>specificationParameterLabel(key)+': '+(specificationMetadataText(key,raw)??specificationCompactText(raw))).join('; ');
  }
  return specificationScalar(value);
}

function compactReviewValue(name: string,value: unknown): string {
  if(name!=='Specification')return compactValue(value);
  // The block preview is shortened visually by CSS; source values remain intact.
  return specificationCompactText(value);
}

function specificationReason(value: unknown): string {
  const labels: Record<string,string>={
    EXACT_IDENTITY_REQUIRED:'Потрібно підтвердити точну ідентичність товару',
    UNSTRUCTURED_SPECIFICATION:'Дані потребують структурування',SOURCE_CONFLICT:'Джерела суперечать одне одному',
    PROJECT_FIELD_EXCLUDED:'Параметр виключено правилами проєкту',PARAMETER_MAPPING_REVIEW:'Потрібно перевірити зіставлення параметра',
    BRAND_FREE_MATERIAL_MAPPING_REQUIRED:'Потрібно перевірити назву матеріалу без бренду',PROVENANCE_REQUIRED:'Бракує підтвердженого походження',
    UNSUPPORTED_CLAIM_STATUS:'Статус доказу потребує перевірки',APPLICABILITY_REVIEW:'Потрібно перевірити застосовність',
    PDF_APPLICABILITY_AND_MAPPING_REVIEW:'Потрібно перевірити застосовність PDF і зіставлення параметра',
    FINAL_SPECIFICATION_APPROVAL_REQUIRED:'Потрібне окреме погодження кінцевої специфікації'
  };
  const text=specificationScalar(value);
  return Object.prototype.hasOwnProperty.call(labels,text)?labels[text]:reasonLabel(text);
}

function renderSpecificationSource(container: HTMLElement,input: unknown): void {
  const sources=Array.isArray(input)?input:[input];
  for(const source of sources){
    const record=specificationRecord(source),section=node('div',undefined,'specification-source tiny top-gap');
    if(!record){appendSpecificationValue(section,source);container.append(section);continue;}
    for(const [key,value]of Object.entries(record)){
      if(key==='sourceUrl'||key==='url'){
        const line=node('p','Джерело: '),link=typeof value==='string'?sourceLink(value):null;
        if(link)line.append(link);else appendSpecificationValue(line,value);
        section.append(line);
      }
      else if(key==='claimScope'&&typeof value==='string')section.append(node('p','Застосовність: '+scopeLabel(value)));
      else if(key==='claimStatus'&&typeof value==='string')section.append(badge(evidencePresentation(record as Evidence).status));
      else if(key==='excerpt'||key==='sourceExcerpt'){
        const excerpt=node('div',undefined,'specification-source-excerpt');
        appendSpecificationValue(excerpt,value);section.append(excerpt);
      }
      else if(['name','parameter','value'].includes(key)){
        const line=node('div',undefined,'specification-source-detail');
        line.append(node('span',specificationParameterLabel(key)+': '));appendSpecificationValue(line,value);section.append(line);
      }
    }
    container.append(section);
  }
}

function renderSpecificationSummary(container: HTMLElement,data: SpecialistEvidence): void {
  container.append(node('h3','Специфікація · редакційний перегляд'),badge(data.status));
  const items=Array.isArray(data.items)?data.items:[];
  if(items.length){
    const list=node('ul',undefined,'specification-items specification-summary-items');
    for(const raw of items){
      const item=node('li',undefined,'specification-item'),record=specificationRecord(raw);
      if(record){
        if(Object.prototype.hasOwnProperty.call(record,'parameter')&&Object.prototype.hasOwnProperty.call(record,'value'))item.append(renderReviewValue('Specification',{parameter:record.parameter,value:record.value}));
        else item.append(renderReviewValue('Specification',raw));
        const status=typeof record.status==='string'?record.status:'REVIEW',evidence=Array.isArray(record.evidence)?record.evidence[0]:record.evidence;
        const context=specificationRecord(evidence);
        item.append(badge(status==='MISSING'?evidencePresentation({...context,claimStatus:status} as Evidence).status:status));
        if(status==='MISSING')item.append(node('p',evidencePresentation({...context,claimStatus:status} as Evidence).explanation,'tiny muted'));
        if(record.reviewRequired!==undefined)item.append(node('p','Потрібна перевірка: '+specificationScalar(record.reviewRequired),'tiny'));
        if(record.reason!==undefined)item.append(node('p',specificationReason(record.reason),'tiny muted'));
        if(record.evidence!==undefined)renderSpecificationSource(item,record.evidence);
        for(const [key,value]of Object.entries(record))if(!['parameter','value','status','reviewRequired','reason','evidence','method','sourceSha256','rawValue','sha256','version'].includes(key)){
          if(['sourceUrl','url','claimScope','claimStatus','excerpt','sourceExcerpt'].includes(key))renderSpecificationSource(item,{[key]:value});
          else item.append(renderReviewValue('Specification',{[key]:value}));
        }
      }
      else item.append(renderReviewValue('Specification',raw));
      list.append(item);
    }
    container.append(list);
  }
  else container.append(renderReviewValue('Specification',data.text||'Безпечних кандидатів немає.'));
  if(Array.isArray(data.issues)&&data.issues.length){
    container.append(node('h4','Пропущені факти та невирішені питання','top-gap'));
    const issues=node('ul',undefined,'specification-items specification-issues');
    for(const raw of data.issues){
      const issue=node('li',undefined,'specification-item'),record=specificationRecord(raw);
      if(record)for(const [key,value]of Object.entries(record)){
        if(key==='reason')issue.append(node('p',specificationReason(value)));
        else if(key==='parameter'&&typeof value==='string'){const label=node('p',specificationParameterLabel(value));label.title=value;issue.append(label);}
        else if(key==='evidence'||key==='source')renderSpecificationSource(issue,value);
        else issue.append(renderReviewValue('Specification',{[key]:value}));
      }
      else appendSpecificationValue(issue,raw);
      issues.append(issue);
    }
    container.append(issues);
  }
  container.append(node('p','Перегляд не є погодженим експортом.','tiny muted'),diagnostic('Походження та пропущені факти',{items:data.items,issues:data.issues}));
}

function renderEvidenceExcerpt(target: ReviewTarget,evidence: Evidence): HTMLElement {
  const value=evidence.excerpt||evidence.sourceExcerpt;
  if((target.label||target.fieldName)!=='Specification')return node('div',value,'source-excerpt');
  const excerpt=node('div',undefined,'source-excerpt specification-value');
  appendSpecificationValue(excerpt,value);
  return excerpt;
}
