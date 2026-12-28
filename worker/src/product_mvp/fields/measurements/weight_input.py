"""Evidence descriptions and approved input preparation for weight estimation."""
import re

from product_mvp.ai.weight import build_weight_input
from product_mvp.fields.measurements.physical import build_measurement_preview
from product_mvp.fields.measurements.labels import normalize_label
from product_mvp.operator.final_values import source_options


def facts(row):
    result={}
    for f in row.get('fields',[]):
        if f.get('claimScope')!='EXACT_VARIANT' or f.get('claimStatus')!='SUPPORTED_CURRENT': continue
        v=f.get('value'); k=f.get('name')
        if k=='Specification' and isinstance(v,dict): k,v=v.get('parameter',''),v.get('value')
        if isinstance(v,(str,int,float)):
            result.setdefault(normalize_label(k),set()).add(str(v))
    return {k:next(iter(v)) for k,v in result.items() if len(v)==1}


def describe(row,physical):
    f=facts(row); name=f.get('name','')
    types=[x for x in ('hydrant','valve','washer','pipe','pump','rod','flange') if re.search(r'\b'+x+r's?\b',name,re.I)]
    material='; '.join(k+': '+v for k,v in sorted(f.items()) if 'material' in k)
    dims=physical.get('values',{})
    axes=[dims.get(k) or physical.get('autoDimensionDecision',{}).get('proposedDimensions',{}).get(k) for k in ('Length','Width','Height')]
    return {'manufacturer':f.get('brand name'),'productType':f.get('product type') or (types[0] if len(types)==1 else None),
            'material':material or None,'saleUnit':physical.get('unitOfMeasure',{}).get('value'),
            'dimensionsIn':[a['value'] for a in axes] if all(axes) else None}


def approved_ai_input(report,row_id):
    # Reuse exact identity/stop/current DB decision guards. Product row is supplied by runtime execute.
    row=next(r for r in report['rows'] if r['rowId']==row_id)
    p=build_measurement_preview(row)
    if p['status']=='HOLD' or not p['weightDecision'].get('aiEligible') or p['weightDecision'].get('value'):
        raise ValueError('WEIGHT_AI_NOT_ELIGIBLE')
    approved,_,_,eligible=source_options(report,row)
    if not eligible: raise ValueError('WEIGHT_AI_SOURCE_APPROVAL_REQUIRED')
    subset=dict(row,fields=list(approved.values())); f=facts(subset)
    d=describe(subset,build_measurement_preview(subset))
    description=re.sub('<[^>]+>',' ',f.get('description',''))
    # A complete leading sentence budget, not full pages or PDF excerpts.
    description=' '.join(description.split())
    if len(description)>800:
        description=description[:800].rsplit(' ',1)[0]
    materials=[k+': '+v for k,v in sorted(f.items()) if 'material' in k]
    if not f.get('name') or not (materials or d['dimensionsIn'] or description):
        raise ValueError('INSUFFICIENT_WEIGHT_MODEL_INPUTS')
    return build_weight_input(sku=row['partNumber'],name=f.get('name')[:180],product_type=d['productType'],
        materials=materials[:12],description=description,
        dimensions={'values':d['dimensionsIn'],'unit':'in','derived':bool(p.get('derivation'))} if d['dimensionsIn'] else None,
        sold_unit=d['saleUnit'],source_context_sha256=p['bundleSha256'])
