import type { FinalRow,FinalRun,RetainedSourceFact,SourceReviewTarget } from './finalPreparationLogic';

export interface SourceProof {exact_item_confirmed:boolean;locator:string;explanation:string;}
export interface SourceDecision extends Record<string,unknown> {
 action:'APPROVE';target_key:string;expected_revision:string;expected_decision_id:number|null;
 idempotency_key:string;reviewer:'LOCAL_OPERATOR';reason:string;source_applicability?:SourceProof;
}
export interface PrerequisiteTarget {targetKey:string;target:SourceReviewTarget;approved:boolean;evidence:RetainedSourceFact[];}
export interface PrerequisiteSource extends PrerequisiteTarget {facts:PrerequisiteTarget[];}
export interface PrerequisiteRow {row:FinalRow;identity:PrerequisiteTarget|null;sources:PrerequisiteSource[];}
const hash=(value:unknown):value is string=>typeof value==='string'&&/^[0-9a-f]{64}$/.test(value);
const positiveId=(value:unknown):value is number=>typeof value==='number'&&Number.isSafeInteger(value)&&value>0;
const object=(value:unknown):value is Record<string,unknown>=>typeof value==='object'&&value!==null&&!Array.isArray(value);
const eligible=(target:SourceReviewTarget)=>target.canApprove===true&&target.requiresOperatorApproval===true
 &&target.automaticAccepted!==true&&target.optionalOmission!==true&&target.compositionExcluded!==true;
export const targetRevision=(run:FinalRun,target:SourceReviewTarget)=>target.revisionSha256??run.reviewRevision;
export function canApprovePrerequisite(run:FinalRun,item:PrerequisiteTarget):boolean {
 const previous=run.latestDecisionIds?.[item.targetKey];
 if(!eligible(item.target)||item.approved||!hash(targetRevision(run,item.target))
  ||previous!==undefined&&!positiveId(previous))return false;
 if(item.target.kind==='SOURCE_FACT'){
  const sourceKey=item.target.sourceTargetKey;
  const source=sourceKey?run.reviewTargets?.[sourceKey]:undefined;
  const event=sourceKey?run.currentDecisions?.[sourceKey]:undefined;
  return Boolean(source&&eligible(source)&&event?.action==='APPROVE'&&event.revisionSha256===targetRevision(run,source)
   &&positiveId(item.target.sourceApprovalId)&&event.decisionId===item.target.sourceApprovalId);
 }
 return true;
}
function joined(run:FinalRun,targetKey:string,target:SourceReviewTarget,evidence:RetainedSourceFact[]):PrerequisiteTarget {
 const decision=run.currentDecisions?.[targetKey];
 return {targetKey,target,evidence,approved:eligible(target)&&hash(targetRevision(run,target))
  &&decision?.action==='APPROVE'&&decision.revisionSha256===targetRevision(run,target)};
}
function evidenceFor(run:FinalRun,rowId:string,target:SourceReviewTarget):RetainedSourceFact[] {
 if(!hash(target.sourceSha256)||typeof target.evidenceRef!=='string')return [];
 const options=run.correctionEvidenceOptions?.[rowId]??[];
 const exact=options.filter(option=>option.ref===target.evidenceRef&&option.sourceSha256===target.sourceSha256);
 return exact.length===1?exact:[];
}
// Server keys are opaque. Every action has to survive these exact row/source/evidence joins.
export function prerequisiteRows(run:FinalRun|null,projectId:string,runId:string):PrerequisiteRow[] {
 if(!run||run.projectId!==projectId||run.runId!==runId)return [];
 const targets=Object.entries(run.reviewTargets??{});
 return run.rows.filter(row=>run.rows.filter(other=>other.rowId===row.rowId).length===1
  &&row.rowNotFound?.valid!==true&&row.rowLeaveEmpty?.valid!==true&&!row.excludedCopy&&row.status!=='EXCLUDED_COPY').map(row=>{
  const identities=targets.filter(([,target])=>target.kind==='IDENTITY'&&target.rowId===row.rowId);
  const identityEvidence=(row.fields??[]).filter(fact=>fact.name==='Manuf Link'&&fact.sourceSha256===row.sourceSha256);
  const identity=identities.length===1&&row.identityStatus==='EXACT'&&hash(row.sourceSha256)
   ?joined(run,identities[0]![0],identities[0]![1],identityEvidence):null;
  const groups=row.sourceReview?.sources??[];
  const sources:PrerequisiteSource[]=[];
  for(const group of groups){
   if(groups.filter(other=>other.targetKey===group.targetKey).length!==1)continue;
   const target=run.reviewTargets?.[group.targetKey];
   if(!target||target.kind!=='SOURCE_APPLICABILITY'||target.rowId!==row.rowId||!hash(target.revisionSha256))continue;
   const evidence=evidenceFor(run,row.rowId,target);if(!evidence.length)continue;
   const facts:PrerequisiteTarget[]=[];
   for(const item of group.facts){
    if(group.facts.filter(other=>other.targetKey===item.targetKey).length!==1)continue;
    const fact=run.reviewTargets?.[item.targetKey];
    if(!fact||fact.kind!=='SOURCE_FACT'||fact.rowId!==row.rowId||fact.sourceTargetKey!==group.targetKey
     ||fact.sourceSha256!==target.sourceSha256||!hash(fact.revisionSha256)||fact.automaticAccepted===true
     ||fact.optionalOmission===true||fact.compositionExcluded===true)continue;
    const retained=evidenceFor(run,row.rowId,fact);
    if(!retained.length||!fact.fact||fact.fact.ref!==fact.evidenceRef||fact.fact.sourceSha256!==fact.sourceSha256)continue;
    facts.push(joined(run,item.targetKey,fact,[fact.fact]));
   }
   sources.push({...joined(run,group.targetKey,target,evidence),facts});
  }
  return {row,identity,sources};
 });
}
export function validSourceProof(proof:SourceProof):boolean {
 return proof.exact_item_confirmed===true&&[proof.locator,proof.explanation].every(value=>typeof value==='string'&&value.trim().length>=8&&value.trim().length<=2000);
}
export function sourceDecision(run:FinalRun,projectId:string,runId:string,targetKey:string,idempotencyKey:string,proof?:SourceProof):SourceDecision|null {
 const rows=prerequisiteRows(run,projectId,runId);
 const item=rows.flatMap(row=>[...(row.identity?[row.identity]:[]),...row.sources.flatMap(source=>[source,...source.facts])]).find(item=>item.targetKey===targetKey);
 if(!item||!canApprovePrerequisite(run,item)||!idempotencyKey.trim())return null;
 const previous=run.latestDecisionIds?.[targetKey];
 const body:SourceDecision={action:'APPROVE',target_key:targetKey,expected_revision:targetRevision(run,item.target),
  expected_decision_id:previous??null,idempotency_key:idempotencyKey,reviewer:'LOCAL_OPERATOR',
  reason:item.target.kind==='IDENTITY'?'Оператор звірив точний артикул і варіант товару.':item.target.kind==='SOURCE_APPLICABILITY'
   ?'Оператор перевірив відповідність збереженого джерела точному товару.':'Оператор переглянув і окремо погодив цей факт із джерела.'};
 if(item.target.kind==='SOURCE_APPLICABILITY'){
  if(!proof||!validSourceProof(proof))return null;
  body.source_applicability={exact_item_confirmed:proof.exact_item_confirmed,locator:proof.locator.trim(),explanation:proof.explanation.trim()};
 }
 return body;
}
// Bind to the stored request, not a refreshed target: an uncertain replay may now be stale.
export function validateSourceDecisionResponse(result:unknown,command:{url:string;body:Record<string,unknown>},runId:string):boolean {
 return command.url===`/v1/operator/runs/${encodeURIComponent(runId)}/decisions`&&object(result)
  &&typeof command.body.target_key==='string'&&command.body.target_key.trim().length>0
  &&hash(command.body.expected_revision)&&typeof command.body.idempotency_key==='string'&&command.body.idempotency_key.trim().length>0
  &&(!Object.hasOwn(result,'runId')||result.runId===runId)&&positiveId(result.decisionId)
  &&result.targetKey===command.body.target_key&&result.action==='APPROVE'&&command.body.action==='APPROVE'
  &&result.revisionSha256===command.body.expected_revision&&result.idempotencyKey===command.body.idempotency_key;
}
