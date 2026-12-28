"""Typed HTML-link admission before quotas; no acquisition or role promotion.

Only the installed writer supplies current authority records. Literal source
inputs, URL/resource identities and already-admitted work remain unchanged.
"""
from __future__ import annotations
from collections import Counter
import re
from urllib.parse import urlsplit
from .contracts import CollectionError, digest, fail
from . import discovery_input as inputs
from .discovery import official_candidate, split_address
from .media_alias import comparison_path
from .sources import exact_origin

VERSION = 'HTML_PLAN_ADMISSION_V1'
CODES = frozenset(('NON_DOCUMENT_LINK_REL','NON_HTML_TARGET_EXTENSION','COMMERCE_OR_SYSTEM_PATH','UNOFFICIAL_HTML_ORIGIN'))
DOCUMENT_RELS = frozenset(('canonical','next','prev'))
NON_HTML_EXTENSIONS = frozenset(('.exe','.msi','.mib','.zip','.tar','.gz','.tgz','.bz2','.xz','.7z','.rar',
    '.bin','.fw','.firmware','.hex','.dmg','.pkg','.iso','.css','.js','.mjs','.woff','.woff2','.ttf','.otf','.eot','.oembed'))
_TAG = re.compile(r'/([a-zA-Z][a-zA-Z0-9:_-]*)\[[0-9]+\]$')


def material_kind(edge):
    return edge.get('materialClass') or {'document_links':'PDF','media_links':'IMAGE'}.get(edge.get('kind'),'HTML')


def lexical_tag(edge):
    # Source locators are retained/validated by the existing extraction boundary.
    # No coordinator-supplied tag/classification flag is interpreted here.
    path=edge.get('locator',{}).get('path')
    found=_TAG.search(path) if isinstance(path,str) else None
    return found[1].lower() if found else None


def classify(edge, *, external_allowed):
    """Only HTML-routed links participate; PDF/images preserve exact routing."""
    if material_kind(edge)!='HTML': return None
    try: exact,_=split_address(edge.get('resolvedUrl'))
    except (TypeError,ValueError,RuntimeError): return None  # Existing unsupported-URL guard owns this case.
    if lexical_tag(edge)=='link':
        attrs=edge.get('rawAttributes') or {}
        if not isinstance(attrs,dict): fail('INVALID_LINK_ADMISSION','Retained link attributes must be an object.')
        rel=attrs.get('rel')
        tokens=set(rel.lower().split()) if isinstance(rel,str) else set()
        if not tokens or not tokens<=DOCUMENT_RELS: return 'NON_DOCUMENT_LINK_REL'
    path=comparison_path(urlsplit(exact).path or '/')
    if path.lower().endswith(tuple(NON_HTML_EXTENSIONS)): return 'NON_HTML_TARGET_EXTENSION'
    if path=='/cart' or path.startswith(('/cart/','/checkout','/account','/.well-known/')):
        return 'COMMERCE_OR_SYSTEM_PATH'
    if not external_allowed: return 'UNOFFICIAL_HTML_ORIGIN'
    return None


def filter_projection(compact, *, request, official_domains, authority, now, input_digest):
    """Filter an already guarded compact projection, preserving raw source input.

    Evaluate each unique external HTML destination once against the writer's
    current snapshot before interpreting rel/path reasons. An invalid retained
    origin is ineligible. Errors from the current authority still propagate.
    """
    inputs.validate_input(compact)
    destinations={}
    links=inputs.LinkViews(compact)
    for edge in links:
        if material_kind(edge)!='HTML': continue
        try: url,_=split_address(edge.get('resolvedUrl'))
        except (TypeError,ValueError,RuntimeError): continue
        if url in destinations: continue
        external=not official_candidate(url,official_domains)
        decision=None
        if external:
            parts=urlsplit(url)
            origin='https://'+parts.netloc
            # Guard marker: task 1059, reject an ineligible retained address per edge.
            try:
                exact_origin(origin)
            except CollectionError as error:
                if error.code!='INVALID_ORIGIN': raise
                decision={'access':None}
            else:
                decision=authority.evaluate(manufacturer=request['manufacturer'],origin=origin,
                    path=parts.path or '/',resource_id=digest({'url':url}),purpose='CANDIDATE_RESEARCH',
                    material_type='HTML',method='GET',now=now)
        destinations[url]=(external,decision)
    retained, rejected, observed, kept = [], {}, set(), set()
    for (source,overlay_id),edge in zip(compact['views'],links,strict=True):
        if material_kind(edge)!='HTML':
            retained.append(edge); continue
        observed.add(source)
        try: url,_=split_address(edge.get('resolvedUrl'))
        except (TypeError,ValueError,RuntimeError):
            kept.add(source); retained.append(edge); continue
        external,decision=destinations[url]
        code=classify(edge,external_allowed=not external or decision['access'] is not None)
        if code:
            entry=rejected.setdefault(source,{'policyVersion':VERSION,'code':code,'sourceOrdinal':source,
                'sourceRef':compact['sources'][source]['ref'],'locatorSha256':digest(edge['locator']),
                'materialClass':'HTML','route':'HTML_PLAN_ADMISSION','rowIds':[]})
            if entry['code']!=code: fail('INVALID_LINK_ADMISSION','Source occurrence has conflicting dispositions.')
            entry['rowIds']=sorted(set(entry['rowIds'])|set(edge.get('rowIds',compact['metadata']['rowIds'])))
        else:
            kept.add(source)
            if external:
                edge=inputs.overlay_link(edge,{'genericAcquisition':True,'productCandidate':False,
                    'productSourceStatus':'UNOFFICIAL_SOURCE'},('productDiscoveryStage',))
            retained.append(edge)
    if kept & set(rejected): fail('INVALID_LINK_ADMISSION','One HTML source occurrence cannot be kept and rejected.')
    rejections=[rejected[n] for n in sorted(rejected)]
    page=Counter(e['code'] for e in rejections)
    by_row={}
    for entry in rejections:
        for rid in entry['rowIds']: by_row.setdefault(rid,Counter())[entry['code']]+=1
    summary={'version':VERSION,'inputDigest':input_digest,'observedHtmlSources':sorted(observed),
        'retainedHtmlSources':sorted(kept),'rejectedCounts':dict(sorted(page.items())),
        'rejectedByRow':{rid:dict(sorted(counts.items())) for rid,counts in sorted(by_row.items())}}
    projected=inputs.compact_projection(compact,{**compact['metadata'],'linkProposals':retained})
    return projected,rejections,summary


def validate_receipt(receipt, *, row_ids=None):
    """Missing is immutable legacy; explicit unknown policy never falls back."""
    if 'htmlPlanAdmissionPolicyVersion' not in receipt:
        if 'htmlPlanAdmission' in receipt: fail('INVALID_LINK_ADMISSION','Admission proof requires explicit policy.')
        return None
    if receipt['htmlPlanAdmissionPolicyVersion']!=VERSION:
        fail('UNKNOWN_HTML_PLAN_ADMISSION_POLICY','Unsupported HTML admission policy.')
    proof=receipt.get('htmlPlanAdmission')
    if not isinstance(proof,dict) or set(proof)!={'version','inputDigest','observedHtmlSources','retainedHtmlSources','rejectedCounts','rejectedByRow'}:
        fail('INVALID_LINK_ADMISSION','Complete versioned admission summary required.')
    if proof['version']!=VERSION or proof['inputDigest']!=receipt.get('inputDigest'):
        fail('INVALID_LINK_ADMISSION','Admission summary must bind the original input.')
    def ordinals(value):
        return isinstance(value,list) and all(type(n)is int and n>=0 for n in value) and value==sorted(set(value))
    if not ordinals(proof['observedHtmlSources']) or not ordinals(proof['retainedHtmlSources']):
        fail('INVALID_LINK_ADMISSION','Distinct ordered source ordinals required.')
    entries=[e for e in receipt.get('rejectedEdges',[]) if e.get('route')=='HTML_PLAN_ADMISSION']
    page,by_row,seen=Counter(),{},set()
    for entry in entries:
        ordinal=entry.get('sourceOrdinal'); ref=entry.get('sourceRef')
        rows=entry.get('rowIds')
        if (entry.get('policyVersion')!=VERSION or entry.get('code') not in CODES or type(ordinal)is not int or ordinal<0
                or ordinal in seen or entry.get('materialClass')!='HTML' or not isinstance(ref,dict)
                or ref.get('ordinal')!=ordinal or ref.get('parentRef')!=receipt.get('parentRef')
                or ref.get('extractionRef')!=receipt.get('extractionRef')
                or not re.fullmatch('[0-9a-f]{64}',str(ref.get('sha256','')))
                or not re.fullmatch('[0-9a-f]{64}',str(entry.get('locatorSha256','')))
                or not isinstance(rows,list) or not rows or any(not isinstance(rid,str) for rid in rows)
                or rows!=sorted(set(rows)) or any(row_ids is not None and rid not in row_ids for rid in rows)):
            fail('INVALID_LINK_ADMISSION','Typed rejection lacks source/locator/row closure.')
        seen.add(ordinal);page[entry['code']]+=1
        for rid in rows: by_row.setdefault(rid,Counter())[entry['code']]+=1
    for counts in [proof['rejectedCounts'],*(proof['rejectedByRow'].values() if isinstance(proof['rejectedByRow'],dict) else [None])]:
        if not isinstance(counts,dict) or any(k not in CODES or type(v)is not int or v<1 for k,v in counts.items()):
            fail('INVALID_LINK_ADMISSION','Rejection counts require exact nonnegative integers.')
    kept=set(proof['retainedHtmlSources'])
    if (kept & seen or kept|seen != set(proof['observedHtmlSources'])
            or proof['rejectedCounts']!=dict(sorted(page.items()))
            or proof['rejectedByRow']!={rid:dict(sorted(counts.items())) for rid,counts in sorted(by_row.items())}):
        fail('INVALID_LINK_ADMISSION','HTML occurrence and row rejection counts do not conserve.')
    return proof
