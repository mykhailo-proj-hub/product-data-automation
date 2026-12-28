export interface FinalChoice extends Record<string,unknown> {rowId:string;field:string;kind:string;}
export interface PhysicalEstimate {kind:'ESTIMATE';interval:[string,string];unit:string;basis:string;sourceVerified:false;}
export interface OwnerUnit {reason:'OWNER_DEFAULT_UOM_0512';value:'Each'|'Kit';sourceVerified:false;kitTitleSha256?:string;}
export function emptySourceReasonLabel(code:string|undefined):string {
 return ({SINGLE_DIMENSION_INSUFFICIENT:'Недостатньо габаритів виробу',
  SOLD_UNIT_SOURCE_REQUIRED:'Одиницю продажу не підтверджено',
  PHYSICAL_INPUT_OR_APPLICABILITY_REVIEW:'Недостатньо підтверджених фізичних параметрів',
  NO_RETAINED_MEDIA_BYTES:'Немає збереженого файлу для підтвердження'} as Record<string,string>)[code??'']??'Причина потребує перевірки.';
}
export function emptySourceNoticeLabel(notice:import('../review/types').EmptySourceNotice):string {
 if(!notice||typeof notice!=='object')return '';
 if(notice.noticeCode==='SINGLE_DIMENSION_RETAINED_IN_SPECIFICATION')return 'Знайдено лише один габарит виробу; він лишається у Specification.';
 if(notice.noticeCode==='REJECTED_SINGLE_PRODUCT_INFERENCE')return 'Було лише припущення про одиницю продажу; джерело її не підтвердило.';
 if(notice.noticeCode==='DOCUMENT_NOT_READ_ROW_LIMIT'){
  const n=notice.unreadDocumentCount;
  if(n===undefined)return 'Частину посилань на документи не опрацьовано через ліміт документів.';
  if(typeof n!=='number'||!Number.isSafeInteger(n)||n<1)return '';
  const word=n%10===1&&n%100!==11?'документ не прочитано':n%10>=2&&n%10<=4&&!(n%100>=12&&n%100<=14)?'документи не прочитано':'документів не прочитано';
  return `${n} ${word} через ліміт документів.`;
 }
 return '';
}
export interface FinalFact {name:string;value:unknown;}
export interface FinalAsset extends Record<string,unknown> {
 filename:string;mimeType:string;sha256:string;validationStatus:string;decisionIds?:number[];role?:string;sourceUrl?:string;
}
export interface RetainedSourceFact extends FinalFact {
 ref?:string;sourceSha256?:string;sourceUrl?:string;excerpt?:string;method?:string;
 page?:unknown;table?:unknown;row?:unknown;column?:unknown;
}
export interface SourceReviewTarget {
 kind:string;rowId?:string;label:string;value:unknown;canApprove:boolean;revisionSha256?:string;
 requiresOperatorApproval?:boolean;automaticAccepted?:boolean;optionalOmission?:boolean;compositionExcluded?:boolean;
 sourceSha256?:string;sourceTargetKey?:string;evidenceRef?:string;sourceApprovalId?:number|null;canApproveInGroup?:boolean;
 fact?:RetainedSourceFact;
 photoSelection?:{state:string;expectedRevision:string;[key:string]:unknown};
}
export interface FinalRow {
 rowId:string;partNumber?:string;m01CellScope?:unknown;rowNotFound?:{valid?:boolean};rowLeaveEmpty?:{valid?:boolean};
 identityStatus?:string;sourceSha256?:string;excludedCopy?:boolean;status?:string;fields?:RetainedSourceFact[];
 sourceReview?:{sources:{targetKey:string;facts:{targetKey:string}[]}[]};
 specificationDraft?:{items:unknown[];baseSha256:string};
 automaticFields?:Record<string,{status?:string;automation?:string;[key:string]:unknown}>;
 physicalFinalPreview?:{values?:Record<string,unknown>;[key:string]:unknown};physicalMeasurements?:Record<string,unknown>;
 physicalEstimateOptions?:Record<string,PhysicalEstimate & {value:string}>;
 ownerUnitOption?:OwnerUnit;
}
export interface FinalRun {
 emptySourceSummary?:import('../review/types').EmptySourceSummary;
 runId:string;projectId:string;reviewRevision:string;automaticContextCurrent?:boolean;finalSourceBinding?:Record<string,string>;
 rows:FinalRow[];inputColumns?:{fieldName:string;columnIndex?:number;selection:string;canPropose?:boolean;automation:string;immutable?:boolean}[];
 finalSourceOptions?:Record<string,{facts?:Record<string,FinalFact>;assets?:Record<string,FinalAsset>}>;physicalFinalChoices?:FinalChoice[];
 mediaProposals?:{choices?:FinalChoice[]};
 reviewTargets?:Record<string,SourceReviewTarget>;
 currentDecisions?:Record<string,{action:string;actorKind?:string;actorId?:string;revisionSha256?:string;decisionId?:number;runId?:string;targetKey?:string;current?:boolean;state?:string;carriedFrom?:{runId:string}}>;
 latestDecisionIds?:Record<string,number>;correctionEvidenceOptions?:Record<string,RetainedSourceFact[]>;
 photoSelection?:{version?:string;excludedTargetKeys?:string[];currentActions?:unknown[]};
}
const slice=new Set(['Manuf Link','Unit of Measure','Weight','Length','Width','Height','Image','Images','Datasheets','Specification']);
const object=(value:unknown):value is Record<string,unknown>=>typeof value==='object'&&value!==null&&!Array.isArray(value);
const nonblank=(value:unknown):value is string=>typeof value==='string'&&value.trim().length>0;
const position=(value:unknown):value is number=>typeof value==='number'&&Number.isSafeInteger(value)&&value>=0;
const hash=(value:unknown):value is string=>typeof value==='string'&&/^[0-9a-f]{64}$/.test(value);
const positiveId=(value:unknown):value is number=>typeof value==='number'&&Number.isSafeInteger(value)&&value>0;
const stable=(value:unknown)=>JSON.stringify(value,(_key,item:unknown)=>object(item)?Object.fromEntries(Object.entries(item).sort(([a],[b])=>a.localeCompare(b))):item);
const assetMetadata=(value:Record<string,unknown>)=>Object.fromEntries(Object.entries(value).filter(([key])=>key!=='decisionIds'));

function approvedImage(run:FinalRun,rowId:string,ref:string){
 const row=run.rows.find(row=>row.rowId===rowId);const binding=run.finalSourceBinding;
 if(!row||row.excludedCopy||row.status==='EXCLUDED_COPY'||!canPrepareFinalField(run,rowId,'Image')||!nonblank(run.projectId)||!nonblank(run.runId)
  ||run.automaticContextCurrent!==true||!hash(run.reviewRevision)||binding?.runId!==run.runId||binding.reviewRevision!==run.reviewRevision||!hash(binding.decisionDigest))return null;
 const asset=run.finalSourceOptions?.[rowId]?.assets?.[ref];const target=run.reviewTargets?.[ref];const event=run.currentDecisions?.[ref];
 if(!asset||!target||target.kind!=='ASSET'||target.rowId!==rowId||target.canApprove!==true||target.optionalOmission===true||target.compositionExcluded===true
  ||!object(target.value)||!nonblank(asset.filename)||asset.validationStatus!=='VALID'||!hash(asset.sha256)
  ||!nonblank(asset.mimeType)||!asset.mimeType.startsWith('image/')||asset.byteSize!==undefined&&!positiveId(asset.byteSize)
  ||stable(assetMetadata(asset))!==stable(assetMetadata(target.value)))return null;
 const revision=target.revisionSha256??run.reviewRevision;
 if(!hash(revision)||!event||event.action!=='APPROVE'||event.revisionSha256!==revision||!positiveId(event.decisionId)
  ||event.runId!==run.runId||event.targetKey!==ref||event.current===false||event.state!==undefined&&event.state!=='CURRENT'
  ||!Array.isArray(asset.decisionIds)||asset.decisionIds.length!==1||asset.decisionIds[0]!==event.decisionId
  ||run.latestDecisionIds?.[ref]!==undefined&&run.latestDecisionIds[ref]!==event.decisionId)return null;
 const photo=target.photoSelection;const availability=run.photoSelection;
 if(availability?.version!=='PHOTO_SELECTION_V1'||!Array.isArray(availability.excludedTargetKeys)||!availability.excludedTargetKeys.every(nonblank)
  ||availability.excludedTargetKeys.includes(ref)||photo?.state!=='INCLUDED'||photo.expectedRevision!==revision
  ||photo.explicitlyExcluded===true||photo.action==='EXCLUDE'||!Array.isArray(photo.excludedByTargetKeys)||photo.excludedByTargetKeys.length!==0)return null;
 return {asset,target,event,revision,photo};
}
function imageRef(choice:FinalChoice):string|null {
 return choice.field==='Image'&&choice.kind==='MEDIA'&&Array.isArray(choice.refs)&&choice.refs.length===1&&nonblank(choice.refs[0])?choice.refs[0]:null;
}
export function imageChoiceLabel(run:FinalRun,choice:FinalChoice):string {
 const ref=imageRef(choice);const image=ref?approvedImage(run,choice.rowId,ref):null;
 if(!image)return 'Погоджене фото недоступне';
 const role=image.asset.role==='PRIMARY_IMAGE'?'Основне фото':image.asset.role==='GALLERY_IMAGE'?'Фото галереї':'Погоджене фото';
 return `${image.asset.filename} · ${role}`;
}

export function canPrepareFinalField(run:FinalRun,rowId:string,field:string):boolean {
 const rows=run.rows.filter(row=>row.rowId===rowId);
 const columns=run.inputColumns?.filter(column=>column.fieldName===field&&column.selection==='yes'&&column.canPropose===true
  &&!column.immutable&&!['M','PRESERVE'].includes(column.automation))??[];
 if(rows.length!==1||!columns.length)return false;
 const row=rows[0]!;
 if(row.rowNotFound?.valid===true||row.rowLeaveEmpty?.valid===true)return false;
 // Historical reports have no frozen row marker. A present marker must supply
 // explicit writable field+physical-column goals; runtime and M01 IDs differ.
 if(!Object.hasOwn(row,'m01CellScope'))return true;
 const scope=row.m01CellScope;
 if(!object(scope)||scope.format!=='M01_CELL_SCOPE_V1'||!nonblank(scope.rowId)||!Array.isArray(scope.goals)
  ||columns.length!==1||!position(columns[0]!.columnIndex))return false;
 const seen=new Set<string>();
 for(const goal of scope.goals){
  if(!object(goal)||!nonblank(goal.field)||!position(goal.columnIndex)||!nonblank(goal.operation))return false;
  const key=JSON.stringify([goal.field,goal.columnIndex]);if(seen.has(key))return false;seen.add(key);
 }
 return scope.goals.some(goal=>goal.field===field&&goal.columnIndex===columns[0]!.columnIndex
  &&['FILL_EMPTY','UPDATE_OWN_UNCHANGED'].includes(goal.operation));
}
function supportedSpecification(row:FinalRow):boolean {
 const draft=row.specificationDraft;
 if(!draft||!/^[0-9a-f]{64}$/.test(draft.baseSha256)||!Array.isArray(draft.items)||!draft.items.length)return false;
 return draft.items.some(item=>object(item)&&item.status==='READY')&&draft.items.every(item=>object(item)
  &&(item.status==='EXCLUDED'||item.status==='READY'&&Array.isArray(item.issues)&&item.issues.length===0
   &&Array.isArray(item.refs)&&item.refs.length>0&&item.refs.every(nonblank)));
}
export function availableFinalChoices(run:FinalRun):FinalChoice[] {
 const choices:FinalChoice[]=[];
 for(const [rowId,options]of Object.entries(run.finalSourceOptions??{}))for(const [ref,fact]of Object.entries(options.facts??{})){
  if(slice.has(fact.name)&&!['Weight','Length','Width','Height','Image','Images','Datasheets','Specification'].includes(fact.name))choices.push({rowId,field:fact.name,kind:'SOURCE',ref});
 }
 choices.push(...(run.physicalFinalChoices??[]),...(run.mediaProposals?.choices??[]));
 for(const [rowId,options]of Object.entries(run.finalSourceOptions??{}))for(const ref of Object.keys(options.assets??{})){
  if(approvedImage(run,rowId,ref)&&!choices.some(choice=>choice.rowId===rowId&&imageRef(choice)===ref))choices.push({rowId,field:'Image',kind:'MEDIA',refs:[ref]});
 }
 for(const row of run.rows)if(canPrepareFinalField(run,row.rowId,'Specification')){
  const automatic=row.automaticFields?.Specification;
  if(run.automaticContextCurrent===true&&automatic?.status==='ACCEPTED'&&automatic.automation==='A'
   &&run.inputColumns?.some(column=>column.fieldName==='Specification'&&column.automation==='A')){
   choices.push({rowId:row.rowId,field:'Specification',kind:'AUTOMATIC'});
  }else if(supportedSpecification(row)){
   choices.push({rowId:row.rowId,field:'Specification',kind:'SPECIFICATION',base_sha256:row.specificationDraft!.baseSha256,replacements:[]});
  }
 }
 return choices.filter(choice=>slice.has(choice.field)&&canPrepareFinalField(run,choice.rowId,choice.field)
  &&(choice.field!=='Image'||Boolean(imageRef(choice)&&approvedImage(run,choice.rowId,imageRef(choice)!))));
}
export function manualTextChoice(run:FinalRun,rowId:string,field:'Name'|'Description',value:string,refs:string[]):FinalChoice|null {
 const facts=run.finalSourceOptions?.[rowId]?.facts??{};
 if(!canPrepareFinalField(run,rowId,field)||!value.trim()||!refs.length||new Set(refs).size!==refs.length||refs.some(ref=>!Object.hasOwn(facts,ref)))return null;
 return {rowId,field,kind:'TEXT',value:value.trim(),refs:[...refs]};
}

// User drafts persist across authority reloads; no server capability or source binding is restored.
export interface FinalDraft {
 projectId:string;runId:string;selected:Record<string,FinalChoice>;text:Record<string,string>;refs:Record<string,string[]>;
 factBindings:Record<string,Record<string,string>>;choiceBindings:Record<string,string>;
}
export function restoreFinalDraft(value:unknown,projectId:string,runId:string):FinalDraft {
 const empty:FinalDraft={projectId,runId,selected:{},text:{},refs:{},factBindings:{},choiceBindings:{}};
 const strings=(item:unknown)=>object(item)&&Object.values(item).every(value=>typeof value==='string');
 if(!object(value)||value.projectId!==projectId||value.runId!==runId||!object(value.selected)
  ||!Object.values(value.selected).every(choice=>object(choice)&&nonblank(choice.rowId)&&nonblank(choice.field)&&nonblank(choice.kind))
  ||!strings(value.text)||!object(value.refs)||!Object.values(value.refs).every(refs=>Array.isArray(refs)&&refs.every(nonblank)&&new Set(refs).size===refs.length)
  ||!object(value.factBindings)||!Object.values(value.factBindings).every(strings)||!strings(value.choiceBindings))return empty;
 return value as unknown as FinalDraft;
}
export function estimateOption(row:FinalRow|undefined,choice:FinalChoice){
 return typeof choice.requestId==='string'?row?.physicalEstimateOptions?.[choice.requestId]:undefined;
}

export function finalChoiceBinding(run:FinalRun,choice:FinalChoice):string {
 const rows=run.rows.filter(row=>row.rowId===choice.rowId);const row=rows.length===1?rows[0]:undefined;
 if(choice.field==='Image'){
  const ref=imageRef(choice);const image=ref?approvedImage(run,choice.rowId,ref):null;if(!image)return '';
  return stable({choice,asset:image.asset,target:{rowId:image.target.rowId,value:image.target.value,revision:image.revision},
   approval:{decisionId:image.event.decisionId,action:image.event.action,runId:image.event.runId,targetKey:image.event.targetKey},photo:image.photo});
 }
 if(choice.kind==='PHYSICAL'){
  const preview=row?.physicalFinalPreview;
  if(!object(preview)||!object(preview.values)||!Object.hasOwn(preview.values,choice.field)||preview.values[choice.field]===null||preview.values[choice.field]===undefined
   ||!object(row?.physicalMeasurements))return '';
  // These are the existing full-report projections of the approved preview and retained measurement proof.
  return JSON.stringify({choice,physicalFinalPreview:preview,physicalMeasurements:row.physicalMeasurements});
 }
 if(choice.kind==='ESTIMATE'){
  const estimate=estimateOption(row,choice);
  return estimate?.kind==='ESTIMATE'&&estimate.sourceVerified===false?stable({choice,estimate}):'';
 }
 if(choice.kind==='OWNER_DEFAULT_UOM'){
  const unit=row?.ownerUnitOption;
  return unit?.reason==='OWNER_DEFAULT_UOM_0512'&&unit.sourceVerified===false?stable({choice,unit}):'';
 }
 return JSON.stringify({choice,...(choice.kind==='SOURCE'?{fact:run.finalSourceOptions?.[choice.rowId]?.facts?.[String(choice.ref)]}
  :choice.kind==='AUTOMATIC'?{automatic:row?.automaticFields?.[choice.field]}:{})});
}
export function currentFinalDraft(run:FinalRun,draft:FinalDraft):FinalDraft {
 const available=availableFinalChoices(run);
 const selected=Object.fromEntries(Object.entries(draft.selected).filter(([id,choice])=>id===`${choice.rowId}:${choice.field}`
  &&available.some(option=>JSON.stringify(option)===JSON.stringify(choice))&&nonblank(finalChoiceBinding(run,choice))&&draft.choiceBindings[id]===finalChoiceBinding(run,choice)));
 const refs=Object.fromEntries(Object.entries(draft.refs).map(([id,refs])=>{
  const row=run.rows.find(row=>(['Name','Description'] as const).some(field=>id===`${row.rowId}:${field}`));
  return [id,refs.filter(ref=>row&&Object.hasOwn(run.finalSourceOptions?.[row.rowId]?.facts??{},ref)
   &&draft.factBindings[id]?.[ref]===JSON.stringify(run.finalSourceOptions?.[row.rowId]?.facts?.[ref]))];
 }));
 return {...draft,selected,refs};
}
export function finalDraftChoices(run:FinalRun,draft:FinalDraft):FinalChoice[]|null {
 if(run.projectId!==draft.projectId||run.runId!==draft.runId)return null;
 const available=availableFinalChoices(run);const choices:FinalChoice[]=[];
 for(const [id,choice]of Object.entries(draft.selected)){
  if(id!==`${choice.rowId}:${choice.field}`||!available.some(option=>JSON.stringify(option)===JSON.stringify(choice))
   ||!nonblank(finalChoiceBinding(run,choice))||draft.choiceBindings[id]!==finalChoiceBinding(run,choice))return null;
  choices.push(choice);
 }
 for(const [id,text]of Object.entries(draft.text)){
  if(!text.trim())continue;
  const match=run.rows.flatMap(row=>(['Name','Description'] as const).filter(field=>id===`${row.rowId}:${field}`).map(field=>({rowId:row.rowId,field})));
  if(match.length!==1)return null;
  const {rowId,field}=match[0]!;const refs=draft.refs[id]??[];
  if(refs.some(ref=>!Object.hasOwn(run.finalSourceOptions?.[rowId]?.facts??{},ref)
   ||draft.factBindings[id]?.[ref]!==JSON.stringify(run.finalSourceOptions?.[rowId]?.facts?.[ref])))return null;
  const choice=manualTextChoice(run,rowId,field,text,refs);if(!choice)return null;
  choices.push(choice);
 }
 return choices;
}
