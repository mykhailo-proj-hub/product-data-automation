"""Post-fill peer checks. Warnings never replace source weights or approve rows."""
import hashlib
import json
import re
from decimal import Decimal, InvalidOperation
from statistics import median

POLICY = {'version':'WEIGHT_QC_V1', 'ratio':'2', 'minPeers':3, 'maxDimensionRatio':'1.25'}
MARKERS = ('[Weight check]', '[/Weight check]')


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,allow_nan=False).encode()).hexdigest()


def merge_comment(existing, note, markers=MARKERS):
    existing = str(existing or '')
    start, end = markers
    if existing.count(start) != existing.count(end) or existing.count(start) > 1:
        raise ValueError('AMBIGUOUS_WEIGHT_COMMENT_MARKERS')
    if start in existing:
        a,b = existing.index(start),existing.index(end)
        if b<a: raise ValueError('AMBIGUOUS_WEIGHT_COMMENT_MARKERS')
        return existing[:a]+(start+note+end if note else '')+existing[b+len(end):]
    return existing + ('\n' if existing else '')+start+note+end if note else existing


def number(raw):
    if isinstance(raw,bool): raise ValueError('INVALID_WEIGHT')
    try: value=Decimal(str(raw))
    except (InvalidOperation,TypeError): raise ValueError('INVALID_WEIGHT') from None
    if not value.is_finite() or value<=0: raise ValueError('INVALID_WEIGHT')
    return value


def key(row):
    fields=('manufacturer','productType','material','saleUnit')
    return tuple(re.sub(r'\s+',' ',str(row.get(f) or '')).strip().casefold() for f in fields)


def dimensions(row):
    values=row.get('dimensionsIn')
    if not isinstance(values,list) or len(values)!=3: raise ValueError('DIMENSIONS_REQUIRED')
    return sorted([number(v) for v in values],reverse=True)


def trusted(row):
    return (row.get('trusted') is True and row.get('exactIdentity') is True
            and row.get('sourceStatus')=='SUPPORTED_CURRENT' and not row.get('conflict')
            and not row.get('estimated') and row.get('weightBasis') in {'PRODUCT','NET','PLAIN_PRODUCT','EXPLICIT_NET','DECLARED_UNQUALIFIED','SOLD_SET'}
            and bool(row.get('sourceFingerprint')))


def evaluate_batch(rows, config=None):
    policy=dict(POLICY,**(config or {})); ratio=number(policy['ratio']); close=number(policy['maxDimensionRatio'])
    if ratio<=1 or close<1 or type(policy['minPeers']) is not int or policy['minPeers']<3:
        raise ValueError('INVALID_WEIGHT_QC_POLICY')
    if len({r['rowId'] for r in rows})!=len(rows): raise ValueError('DUPLICATE_ROW_ID')
    records=sorted(rows,key=lambda r:str(r['rowId']))
    # Own rendered comments and previous QC must not invalidate an unchanged check.
    frozen=[{k:v for k,v in r.items() if k not in {'comment','weightQc'}} for r in records]
    fingerprint=digest({'rows':frozen,'policy':policy})
    duplicates={}
    for r in records:
        sku=(key(r)[0],str(r.get('partNumber','')).strip().casefold())
        duplicates[sku]=duplicates.get(sku,0)+1
    results=[]
    for row in records:
        result={'rowId':row['rowId'],'partNumber':row.get('partNumber'),'status':'NOT_CHECKED',
                'reason':'INSUFFICIENT_COMPARABLE_PEERS','peerCount':0,'peerPartNumbers':[],
                'weightLb':row.get('weightLb'),'fill':None,'commentAppend':'','readyForExport':False}
        peers=[]
        try:
            weight=number(row.get('weightLb')); shape=dimensions(row); identity=key(row)
            if not all(identity) or row.get('exactIdentity') is not True or row.get('conflict'):
                raise ValueError('COMPARABLE_PRODUCT_CONTEXT_REQUIRED')
            for other in records:
                sku=(key(other)[0],str(other.get('partNumber','')).strip().casefold())
                if (other['rowId']==row['rowId'] or sku[1]==str(row.get('partNumber','')).strip().casefold()
                        or not sku[1] or duplicates[sku]!=1 or key(other)!=identity or not trusted(other)):
                    continue
                try:
                    mass=number(other['weightLb']); axes=dimensions(other)
                    if all(max(a,b)/min(a,b)<=close for a,b in zip(shape,axes)):
                        peers.append((other,mass))
                except (ValueError,KeyError): continue
            result.update(peerCount=len(peers),peerPartNumbers=sorted(p['partNumber'] for p,m in peers))
            if len(peers)>=policy['minPeers']:
                typical=median(m for p,m in peers); factor=weight/typical
                result.update(status='PASS',reason=None,medianWeightLb=str(typical),ratioToMedian=str(factor))
                if factor>ratio or factor<1/ratio:
                    note=f'Підозріла вага {weight} lb: більш ніж у {ratio} рази відрізняється від медіани {typical} lb ({len(peers)} зіставних товарів). Перевірити.'
                    result.update(status='WARNING',reason='WEIGHT_PEER_OUTLIER',fill={'field':'Weight','color':'#FF0000'},commentAppend=note)
        except ValueError as exc:
            result['reason']=str(exc)
        result['qcId']=digest({'dataset':fingerprint,'rowId':row['rowId'],'result':result})
        result['comment']=merge_comment(row.get('comment',''),result['commentAppend'])
        results.append(result)
    return {'version':POLICY['version'],'policy':policy,'datasetFingerprint':fingerprint,'results':results}
