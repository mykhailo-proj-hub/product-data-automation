"""Weight-only working draft, separate from the approved customer release."""
import argparse
import json
from pathlib import Path
from product_mvp.fields.measurements.physical import build_measurement_preview
from product_mvp.fields.measurements.qc import evaluate_batch,merge_comment,digest
from product_mvp.fields.measurements.weight_input import facts, describe, approved_ai_input


def build_draft(report,ai_results=None,config=None):
    rows=[]; qc_rows=[]
    for row in report['rows']:
        physical=build_measurement_preview(row); decision=physical['weightDecision']; value=None
        note='';origin=None;reason=decision.get('reason'); estimate=False
        if physical['status']!='HOLD' and decision.get('status')=='AUTO_PROPOSED':
            value=decision['value'];note=decision.get('comment','');origin=decision['method']
            estimate=origin=='ENGINEERING_ESTIMATE'
        ai=(ai_results or {}).get(row['rowId'])
        if value is None and decision.get('aiEligible') and physical['status']!='HOLD' and ai:
            if ai.get('sourceContextSha256')==physical['bundleSha256'] and ai.get('classification')=='AI_ESTIMATE':
                value=ai.get('value');note=ai.get('comment','');origin='AI_ESTIMATE';estimate=True
        current=row.get('comment')
        if current is None:
            cs=[f.get('value') for f in row.get('fields',[]) if f.get('name')=='Comment']
            if len(cs)>1: raise ValueError('AMBIGUOUS_COMMENT_COLUMN')
            current=cs[0] if cs else ''
        comment=merge_comment(current,note,('[Weight estimate]','[/Weight estimate]'))
        item={'rowId':row['rowId'],'partNumber':row['partNumber'],'Weight':value['value'] if value else None,
              'Unit of Measure':physical['unitOfMeasure']['value'],'unitOfMeasure':physical['unitOfMeasure'],
              'Comment':comment,'method':origin,'estimated':estimate,'reason':reason,
              'sourceContextSha256':physical['bundleSha256'],'decision':decision,
              'aiEligible':decision.get('aiEligible',False) and physical['status']!='HOLD','readyForExport':False}
        rows.append(item)
        qc_rows.append(dict(describe(row,physical),rowId=row['rowId'],partNumber=row['partNumber'],
            weightLb=item['Weight'],weightBasis=(value or {}).get('basis','ESTIMATE' if estimate else 'PLAIN_PRODUCT'),
            trusted=not estimate and origin=='SOURCE_DECLARED',exactIdentity=row.get('identityStatus')=='EXACT',
            sourceStatus='SUPPORTED_CURRENT' if origin=='SOURCE_DECLARED' else 'ESTIMATED',
            sourceFingerprint=physical['bundleSha256'],estimated=estimate,conflict=physical['status']=='HOLD',comment=comment))
    qc=evaluate_batch(qc_rows,config)
    results={r['rowId']:r for r in qc['results']}
    for row in rows:
        row['weightQc']=results[row['rowId']];row['Comment']=row['weightQc']['comment']
    return {'version':'WEIGHT_WORKFLOW_V1','runId':report['runId'],'sourceFingerprint':digest(report),
            'rows':rows,'qcPolicy':qc['policy'],'qcFingerprint':qc['datasetFingerprint'],'readyForExport':False}


def main():
    parser=argparse.ArgumentParser(description='Weight working draft; no customer writeback or automatic approval')
    source=parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--runtime-report',type=Path);source.add_argument('--run-id')
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--with-ai',action='store_true');parser.add_argument('--rate-card',type=Path)
    args=parser.parse_args()
    if args.with_ai and (not args.run_id or not args.rate_card): parser.error('AI needs --run-id and --rate-card')
    if args.output.exists(): parser.error('Output already exists; choose a new version')
    store=None
    if args.run_id:
        from product_mvp.config import get_settings
        from product_mvp.operator.postgres import PostgresOperatorStore
        settings=get_settings();store=PostgresOperatorStore(settings.storage_root,settings.database_url.get_secret_value(),settings=settings)
        report=store.read_run(args.run_id)
    else: report=json.loads(args.runtime_report.read_text(encoding='utf-8-sig'))
    draft=build_draft(report);results={}
    if args.with_ai:
        from product_mvp.ai.runtime import execute,RateCard
        card=RateCard.model_validate_json(args.rate_card.read_text(encoding='utf-8'))
        for row in draft['rows']:
            if row['Weight'] is None and row['aiEligible']:
                results[row['rowId']]=execute(settings,run_id=args.run_id,row_id=row['rowId'],
                    request_key='weight-'+digest({'run':args.run_id,'row':row['rowId'],'source':row['sourceContextSha256']}),
                    rate_card=card,weight=True)
        report=store.read_run(args.run_id);draft=build_draft(report,results)
    with args.output.open('x',encoding='utf-8') as f: json.dump(draft,f,ensure_ascii=False,indent=2)
    print(json.dumps({'rows':len(draft['rows']),'filled':sum(r['Weight'] is not None for r in draft['rows']),
                      'aiEnabled':args.with_ai,'readyForExport':False}))


if __name__=='__main__':main()
