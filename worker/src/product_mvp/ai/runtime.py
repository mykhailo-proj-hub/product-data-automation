"""CLI runtime bridge: current DB approvals -> atomic facts -> review-only draft."""
import argparse
import json
import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from pydantic import BaseModel, ConfigDict, Field, model_validator

from product_mvp.ai.draft import AiDraftError, EvidenceItem, ModelPrice, OpenAIDraftGenerator, freeze_evidence_bundle
from product_mvp.ai.ledger import PostgresAiLedger
from product_mvp.operator.postgres import PostgresOperatorStore
from product_mvp.operator.review import digest
from product_mvp.fields.text.policy import VERSION as TEXT_POLICY_VERSION
from product_mvp.fields.text.preparation import (TEXT_FIELDS, VERSION as PREPARATION_VERSION,
    policy_sha256, prepare_text, row_identifiers)
from product_mvp.operator.text_brand_rules import policy_binding


class RateCard(BaseModel):
    model_config = ConfigDict(extra='forbid',frozen=True)
    model: str = Field(min_length=1,max_length=150)
    input_per_million: Decimal = Field(gt=0,allow_inf_nan=False)
    cached_input_per_million: Decimal = Field(gt=0,allow_inf_nan=False)
    output_per_million: Decimal = Field(gt=0,allow_inf_nan=False)
    verified_at: date
    source_url: str = 'https://developers.openai.com/api/docs/pricing'
    service_tier: str = 'default'
    @model_validator(mode='after')
    def validate_current(self):
        if not 0 <= (date.today()-self.verified_at).days <= 7 or self.service_tier!='default':
            raise ValueError('Pricing requires verification within 7 days, default tier only')
        if self.source_url != 'https://developers.openai.com/api/docs/pricing':
            raise ValueError('Record the official pricing source')
        return self


def approved_bundle(report, row_id, product_row_id):
    profile = report.get('textBrandRules')
    if profile and (profile.get('provenance') == 'UNCONFIGURED' or profile.get('contextCurrent') is not True):
        raise AiDraftError('Current operator-confirmed project branding policy is required')
    rows=[r for r in report['rows'] if r['rowId']==row_id]
    if len(rows)!=1: raise AiDraftError('Row is absent from runtime run')
    row=rows[0]; targets=report.get('reviewTargets',{}); current=report.get('currentDecisions',{})
    if report.get('decisionBackend')!='POSTGRESQL' or not report.get('reviewRevision'):
        raise AiDraftError('DB-backed current approval is required')
    if row.get('status')=='HOLD' or any(f.get('claimStatus')=='CONFLICT' for f in row.get('fields',[])):
        raise AiDraftError('Unresolved row conflict blocks AI')
    for k,e in current.items():
        t=targets.get(k,{})
        if t.get('rowId') in (None,row_id) and t.get('kind') in {'RUN','ROW'} and e.get('action') in {'STOP','REJECT'}:
            raise AiDraftError('Operator stopped this run or row')
    approved={k:e for k,e in current.items() if e.get('action')=='APPROVE' and targets.get(k,{}).get('rowId')==row_id
              and targets[k].get('canApprove') and e.get('revisionSha256')==report['reviewRevision']}
    identity=any(targets[k]['kind']=='IDENTITY' for k in approved)
    pdf_identity=any(targets[k]['kind']=='PDF_SOURCE' for k in approved)
    if not ((row.get('identityStatus')=='EXACT' and identity) or (pdf_identity and row.get('fallbackGate',{}).get('eligible'))):
        raise AiDraftError('Human exact-identity/PDF applicability approval is required')
    evidence=[]
    preparation_bindings=[]
    identifiers=row_identifiers(row)
    def prepared_atomic(name, value, source_binding):
        if name not in TEXT_FIELDS:
            return value
        prepared=prepare_text(name,value,project_id=report['projectId'],identifiers=identifiers,
                              brand_rules=report.get('textBrandRules'))
        if prepared['preparationStatus']=='BLOCKED' or prepared['issues']:
            raise AiDraftError('Approved text requires safe deterministic preparation before AI')
        preparation_bindings.append({'field':name,'sha256':prepared['sha256'],
                                     'sourceBindingSha256':digest(source_binding)})
        return prepared['value']
    for key,event in approved.items():
        target=targets[key]
        if target['kind']!='FIELD': continue
        field=row['fields'][target['position']]
        if field.get('claimStatus')!='SUPPORTED_CURRENT' or field.get('claimScope')!='EXACT_VARIANT' or field.get('reviewRequired',True): continue
        if field['name'] in {'Manuf Link','Image','Images','Datasheets','Category','Google Product Category','Attributes','Keywords'}: continue
        # Send only the approved atomic value, NOT its surrounding raw page excerpt.
        value=prepared_atomic(field['name'],field['value'],field)
        raw=json.dumps({'field':field['name'],'value':value},ensure_ascii=False)
        evidence.append(EvidenceItem(evidence_id='decision-'+str(event['decisionId']),source_url=field['sourceUrl'],
            excerpt=raw,extraction_method='DB_APPROVED_ATOMIC_FIELD',source_tier='OFFICIAL',content_sha256=field.get('sourceSha256') or '',
            claim_status='SUPPORTED_CURRENT',field_scope=('Name','Description','Specification')))
    for index,claim in enumerate(row.get('fallbackResolution',{}).get('approvedClaims',[])):
        if claim.get('name') in {'Manuf Link','Image','Images','Datasheets','Category','Google Product Category','Keywords','Attributes'}: continue
        p=claim['provenance']
        if p['sourceDecisionId'] not in {e['decisionId'] for e in approved.values()} or p['cellDecisionId'] not in {e['decisionId'] for e in approved.values()}: continue
        value=prepared_atomic(claim['name'], {'parameter':claim.get('parameter'),'value':claim['value']}
                              if claim['name']=='Specification' else claim['value'],claim)
        parameter=value.get('parameter') if claim['name']=='Specification' else claim.get('parameter')
        value=value.get('value') if claim['name']=='Specification' else value
        evidence.append(EvidenceItem(evidence_id='pdf-'+str(p['cellDecisionId'])+'-'+str(index),source_url=p['sourceUrl'],
            excerpt=json.dumps({'field':claim['name'],'parameter':parameter,'value':value},ensure_ascii=False),
            extraction_method='DB_APPROVED_PDF_CELL',source_tier='VERIFIED_FALLBACK',content_sha256=p['sourceSha256'],
            claim_status='SUPPORTED_CURRENT',field_scope=('Name','Description','Specification')))
    if not evidence: raise AiDraftError('No approved atomic facts; AI request not sent')
    authorization={'runId':report['runId'],'rowId':row_id,'reviewRevision':report['reviewRevision'],
                   'decisionIds':sorted(e['decisionId'] for e in approved.values()),
                   'textPreparation':{'version':PREPARATION_VERSION,
                       **policy_binding(report),
                       'inputsSha256':digest(preparation_bindings)}}
    authorization['sha256']=digest(authorization)
    bundle=freeze_evidence_bundle(project_id=report['projectId'],product_row_id=product_row_id,row_id=row_id,part_number=row['partNumber'],
        project_context=TEXT_POLICY_VERSION + ': Review-only US English. No categories without approved mapping. Never use missing technical facts. '
            + 'Deterministic text preparation: ' + json.dumps(authorization['textPreparation'],sort_keys=True),evidence=evidence)
    return bundle,authorization


def execute(settings, *, run_id, row_id, request_key, rate_card, client=None, weight=False):
    if not settings.ai_enabled: raise AiDraftError('AI is disabled; no request sent')
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,96}',request_key): raise AiDraftError('Invalid request key')
    store=PostgresOperatorStore(settings.storage_root,settings.database_url.get_secret_value(),settings=settings)
    ledger=PostgresAiLedger(settings.database_url.get_secret_value())
    import psycopg
    with psycopg.connect(settings.database_url.get_secret_value()) as c:
        r=c.execute("SELECT rr.product_row_id,ar.project_id || '-runtime-' || ar.id::text FROM adapter_row_runs rr JOIN adapter_runs ar ON ar.id=rr.adapter_run_id WHERE 'runtime-row-' || rr.id::text=%s",(row_id,)).fetchone()
    if not r or r[1]!=run_id: raise AiDraftError('Run/row mismatch')
    bundle,auth=approved_bundle(store.read_run(run_id),row_id,r[0])
    if weight:
        from product_mvp.fields.measurements.weight_input import approved_ai_input
        from product_mvp.ai.weight import OpenAIWeightEstimator
        payload=approved_ai_input(store.read_run(run_id),row_id)
        def eligible():
            current=store.read_run(run_id)
            _,current_auth=approved_bundle(current,row_id,r[0])
            return current_auth==auth and approved_ai_input(current,row_id)==payload
        estimator=OpenAIWeightEstimator(api_key=settings.openai_api_key_value().get_secret_value(),ledger=ledger,
            model=rate_card.model,price=ModelPrice(rate_card.input_per_million,rate_card.cached_input_per_million,rate_card.output_per_million),
            hard_stop_usd=settings.openai_budget_hard_stop_usd,client=client)
        result=estimator.generate(payload,project_id=store.read_run(run_id)['projectId'],product_row_id=r[0],row_id=row_id,
            request_key=request_key,eligibility_check=eligible,metadata=auth)
        return dict(result,sourceContextSha256=payload['sourceContextSha256'])
    def fresh():
        try:
            b,a=approved_bundle(store.read_run(run_id),row_id,r[0])
            return a==auth and b.bundle_sha256==bundle.bundle_sha256
        except Exception: return False
    generator=OpenAIDraftGenerator(api_key=settings.openai_api_key_value().get_secret_value(),ledger=ledger,model=rate_card.model,
        price=ModelPrice(rate_card.input_per_million,rate_card.cached_input_per_million,rate_card.output_per_million),
        hard_stop_usd=Decimal(str(settings.openai_budget_hard_stop_usd)),max_output_tokens=settings.openai_max_output_tokens,client=client)
    return generator.generate(bundle,request_key=request_key,approval_check=fresh,metadata=auth)


def main():
    p=argparse.ArgumentParser(description='Explicit, single-row AI draft; never export or approve')
    p.add_argument('--run-id',required=True); p.add_argument('--row-id',required=True)
    p.add_argument('--request-key',required=True); p.add_argument('--rate-card',type=Path,required=True)
    args=p.parse_args()
    from product_mvp.config import get_settings
    try:
        card=RateCard.model_validate_json(args.rate_card.read_text(encoding='utf-8'))
        result=execute(get_settings(),run_id=args.run_id,row_id=args.row_id,request_key=args.request_key,rate_card=card)
        print(json.dumps({'status':result.status,'costUsd':str(result.usage.cost_usd),'readyForExport':False}))
    except Exception as exc:
        # No provider error/body/request, DSN, key, or raw product text in logs.
        print(json.dumps({'status':'BLOCKED','errorType':type(exc).__name__,'readyForExport':False}))
        raise SystemExit(1)

if __name__=='__main__': main()
