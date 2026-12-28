import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe,expect,it } from 'vitest';
import { SourcePrerequisites } from './SourcePrerequisites';
import { prerequisiteRows,sourceDecision,validSourceProof,validateSourceDecisionResponse } from './sourcePrerequisitesLogic';
import type { FinalRun } from './finalPreparationLogic';

const sha='a'.repeat(64),revision='b'.repeat(64),factRevision='c'.repeat(64);
export function sourceRun():FinalRun {
 const evidence={ref:'e-name',name:'Name',value:'Synthetic valve',sourceSha256:sha,sourceUrl:'https://synthetic.example.test/item',excerpt:'Exact item SKU-A, retained valve text <script>unsafe</script>',method:'RETAINED_HTML'};
 return {runId:'P-runtime',projectId:'P',reviewRevision:revision,rows:[{rowId:'runtime-row',partNumber:'SKU-A',identityStatus:'EXACT',sourceSha256:sha,
  fields:[{...evidence,name:'Manuf Link'}],sourceReview:{sources:[{targetKey:'source',facts:[{targetKey:'fact'}]}]}}],
  correctionEvidenceOptions:{'runtime-row':[evidence]},reviewTargets:{
   identity:{kind:'IDENTITY',rowId:'runtime-row',label:'Exact Part # / variant',value:'SKU-A',canApprove:true,requiresOperatorApproval:true},
   source:{kind:'SOURCE_APPLICABILITY',rowId:'runtime-row',label:'Source',value:evidence.sourceUrl,sourceSha256:sha,evidenceRef:evidence.ref,revisionSha256:revision,canApprove:true,requiresOperatorApproval:true},
   fact:{kind:'SOURCE_FACT',rowId:'runtime-row',label:'Name',value:evidence.value,sourceTargetKey:'source',sourceSha256:sha,evidenceRef:evidence.ref,revisionSha256:factRevision,canApprove:false,canApproveInGroup:true,requiresOperatorApproval:true,fact:evidence}},currentDecisions:{},latestDecisionIds:{source:7}};
}

it('shows agent attribution for approved identity, source and fact using actor kind',()=>{
 const current=sourceRun();
 current.reviewTargets!.fact!.canApprove=true;
 for(const [targetKey,revisionSha256] of [['identity',revision],['source',revision],['fact',factRevision]])
  current.currentDecisions![targetKey!]=Object.assign({action:'APPROVE',revisionSha256}, {actorKind:'AI_AGENT',actorId:'fixture-worker'});
 const html=renderToStaticMarkup(createElement(SourcePrerequisites,{projectId:'P',runId:'P-runtime',run:current,onChange:()=>{}}));
 expect(html.match(/схвалено агентом/g)).toHaveLength(3);
 expect(html).toContain('fixture-worker');
});

it.each([['HUMAN','Схвалено людиною'],['AI_AGENT','Схвалено агентом']])('shows a carried %s decision with its predecessor and original actor', (actorKind,label)=>{
 const current=sourceRun();
 current.currentDecisions!.identity={action:'APPROVE',revisionSha256:revision,actorKind,
  actorId:'original-reviewer',carriedFrom:{runId:'P-runtime-1'}};
 const html=renderToStaticMarkup(createElement(SourcePrerequisites,{projectId:'P',runId:'P-runtime',run:current,onChange:()=>{}}));
 expect(html).toContain(label+' · перенесено з P-runtime-1 · original-reviewer');
});

it.each(['HUMAN',undefined])('keeps %s prerequisite attribution unchanged even when reviewer says AI_AGENT',actorKind=>{
 const current=sourceRun();
 current.reviewTargets!.fact!.canApprove=true;
 for(const [targetKey,revisionSha256] of [['identity',revision],['source',revision],['fact',factRevision]])
  current.currentDecisions![targetKey!]=Object.assign({action:'APPROVE',revisionSha256},{actorKind,reviewer:'AI_AGENT'});
 const html=renderToStaticMarkup(createElement(SourcePrerequisites,{projectId:'P',runId:'P-runtime',run:current,onChange:()=>{}}));
 expect(html).not.toContain('схвалено агентом');
 expect(html).toContain('Точний товар підтверджено.');
 expect(html).toContain('Відповідність джерела погоджено.');
 expect(html).toContain('Факт погоджено.');
});
describe('authoritative source prerequisite joins',()=>{
 it('renders actual unapproved identity and source proof, with no prefilled proof or automatic fact action',()=>{
  const html=renderToStaticMarkup(createElement(SourcePrerequisites,{projectId:'P',runId:'P-runtime',run:sourceRun(),onChange:()=>{}}));
  expect(html).toContain('Перевірка товару та джерел');expect(html).toContain('Підтвердити точний товар');
  expect(html).toContain('Місце в збереженому джерелі');expect(html).toContain('Пояснення відповідності');
  expect(html).not.toContain('checked=""');expect(html).not.toContain('<script>unsafe</script>');
  expect(html).not.toContain('>Погодити факт</button>');expect(html).not.toContain('<a ');
 });
 it('requires exact project/run/unique runtime row and excludes terminal rows and copies',()=>{
  const current=sourceRun();expect(prerequisiteRows(current,'P','P-runtime')).toHaveLength(1);
  expect(prerequisiteRows(current,'foreign','P-runtime')).toEqual([]);expect(prerequisiteRows(current,'P','foreign')).toEqual([]);
  current.rows.push({...current.rows[0]!});expect(prerequisiteRows(current,'P','P-runtime')).toEqual([]);
  for(const change of [{rowNotFound:{valid:true}},{rowLeaveEmpty:{valid:true}},{excludedCopy:true},{status:'EXCLUDED_COPY'}]){
   const excluded=sourceRun();Object.assign(excluded.rows[0]!,change);expect(prerequisiteRows(excluded,'P','P-runtime')).toEqual([]);
  }
  const stale=sourceRun();stale.rows[0]!.rowLeaveEmpty={valid:false};expect(prerequisiteRows(stale,'P','P-runtime')).toHaveLength(1);
 });
 it.each(['foreignRow','foreignSource','foreignEvidence','wrongKind'] as const)('rejects %s source/fact joins',change=>{
  const current=sourceRun();const target=current.reviewTargets!.fact!;
  if(change==='foreignRow')target.rowId='other';if(change==='foreignSource')target.sourceTargetKey='other';
  if(change==='foreignEvidence')target.evidenceRef='other';if(change==='wrongKind')target.kind='FIELD';
  expect(prerequisiteRows(current,'P','P-runtime')[0]!.sources[0]!.facts).toEqual([]);
 });
 it('never substitutes unrelated or duplicate retained evidence',()=>{
  const current=sourceRun();current.correctionEvidenceOptions!['runtime-row']![0]!.sourceSha256='f'.repeat(64);
  expect(prerequisiteRows(current,'P','P-runtime')[0]!.sources).toEqual([]);
  const duplicate=sourceRun();duplicate.correctionEvidenceOptions!['runtime-row']!.push({...duplicate.correctionEvidenceOptions!['runtime-row']![0]!});
  expect(prerequisiteRows(duplicate,'P','P-runtime')[0]!.sources).toEqual([]);
  const foreign=sourceRun();foreign.reviewTargets!.source!.rowId='other';
  expect(prerequisiteRows(foreign,'P','P-runtime')[0]!.sources).toEqual([]);
 });
 it('offers only an existing exact identity target and retains its own Manuf Link provenance',()=>{
  const current=sourceRun();current.rows[0]!.identityStatus='REVIEW';
  expect(prerequisiteRows(current,'P','P-runtime')[0]!.identity).toBeNull();
  expect(sourceDecision(current,'P','P-runtime','identity','key')).toBeNull();
  const exact=sourceRun();exact.rows[0]!.fields!.push({name:'Weight',value:'99',sourceSha256:'foreign',excerpt:'unrelated'});
  expect(prerequisiteRows(exact,'P','P-runtime')[0]!.identity!.evidence).toHaveLength(1);
  delete exact.reviewTargets!.identity;expect(prerequisiteRows(exact,'P','P-runtime')[0]!.identity).toBeNull();
 });
 it('approves only strict current individual targets and derives status only from matching current events',()=>{
  const current=sourceRun();expect(sourceDecision(current,'P','P-runtime','fact','key')).toBeNull();
  current.reviewTargets!.fact!.canApprove=true;current.reviewTargets!.fact!.sourceApprovalId=8;
  expect(sourceDecision(current,'P','P-runtime','fact','key')).toBeNull();
  current.currentDecisions!.source={action:'APPROVE',revisionSha256:revision,decisionId:8};
  expect(sourceDecision(current,'P','P-runtime','fact','key')?.expected_revision).toBe(factRevision);
  current.currentDecisions!.fact={action:'APPROVE',revisionSha256:'stale'};
  expect(prerequisiteRows(current,'P','P-runtime')[0]!.sources[0]!.facts[0]!.approved).toBe(false);
  current.currentDecisions!.fact={action:'APPROVE',revisionSha256:factRevision};
  expect(prerequisiteRows(current,'P','P-runtime')[0]!.sources[0]!.facts[0]!.approved).toBe(true);
  current.reviewTargets!.fact!.automaticAccepted=true;expect(sourceDecision(current,'P','P-runtime','fact','key')).toBeNull();
 });
 it('uses the refreshed fact revision and precise source approval dependency, never grouped capability',()=>{
  const current=sourceRun();const sourceBefore=sourceDecision(current,'P','P-runtime','source','key',{exact_item_confirmed:true,locator:'retained valve',explanation:'Exact SKU-A variant'});
  expect(sourceBefore?.target_key).toBe('source');expect(sourceBefore).not.toHaveProperty('sourceApprovalId');
  expect(sourceDecision(current,'P','P-runtime','fact','fact-key')).toBeNull();
  current.reviewTargets!.fact!.canApprove=true;current.reviewTargets!.fact!.sourceApprovalId=81;
  current.reviewTargets!.fact!.revisionSha256='d'.repeat(64);
  current.currentDecisions!.source={action:'APPROVE',revisionSha256:revision,decisionId:80};
  expect(sourceDecision(current,'P','P-runtime','fact','fact-key')).toBeNull();
  current.currentDecisions!.source.decisionId=81;
  expect(sourceDecision(current,'P','P-runtime','fact','fact-key')?.expected_revision).toBe('d'.repeat(64));
 });
});
describe('explicit source proof and decision identity',()=>{
 it('has no default proof, enforces both trimmed 8..2000 fields, and sends only actual user proof',()=>{
  expect(validSourceProof({exact_item_confirmed:false,locator:'retained valve',explanation:'Exact SKU-A'})).toBe(false);
  for(const text of ['', '1234567','x'.repeat(2001)])expect(validSourceProof({exact_item_confirmed:true,locator:text,explanation:'Exact SKU-A'})).toBe(false);
  const proof={exact_item_confirmed:true,locator:'  retained valve  ',explanation:'  Exact SKU-A variant  '};
  expect(sourceDecision(sourceRun(),'P','P-runtime','source','key')).toBeNull();
  expect(sourceDecision(sourceRun(),'P','P-runtime','source','key',proof)).toEqual({action:'APPROVE',target_key:'source',expected_revision:revision,expected_decision_id:7,idempotency_key:'key',reviewer:'LOCAL_OPERATOR',reason:expect.any(String),source_applicability:{exact_item_confirmed:true,locator:'retained valve',explanation:'Exact SKU-A variant'}});
  expect(sourceDecision(sourceRun(),'P','P-runtime','identity','key')).not.toHaveProperty('source_applicability');
 });
 it('validates the actual numeric PG event before pending is cleared, independent of disappearing targets',()=>{
  const body=sourceDecision(sourceRun(),'P','P-runtime','identity','key')!;
  const command={url:'/v1/operator/runs/P-runtime/decisions',body};
  const event={runId:'P-runtime',targetKey:'identity',action:'APPROVE',revisionSha256:revision,idempotencyKey:'key',decisionId:9};
  expect(validateSourceDecisionResponse(event,command,'P-runtime')).toBe(true);
  for(const change of [{runId:'foreign'},{targetKey:'foreign'},{action:'CORRECT'},{revisionSha256:'old'},{idempotencyKey:'new'},{decisionId:0},{decisionId:'9'}])expect(validateSourceDecisionResponse({...event,...change},command,'P-runtime')).toBe(false);
 });
});
