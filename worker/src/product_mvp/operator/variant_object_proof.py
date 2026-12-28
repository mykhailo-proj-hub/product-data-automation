"""Immutable-snapshot reconstruction for new tagged variant object proposals.

Method tags select this verifier; client hashes and tags never grant authority.
Legacy HTML proof functions and legacy proposal readers are deliberately separate.
"""
import hashlib
import json
import re

from product_mvp.operator.source_binding import digest
from product_mvp.operator.store import OperatorStoreError
from product_mvp.collection.variant_object import VERSION as DERIVATION, tagged, known

VERSION = 'EXACT_VARIANT_OBJECT_REVIEW_V1'
REASON = 'EXACT_VARIANT_OBJECT_PROOF_REQUIRED'
INVALID = 'EXACT_VARIANT_OBJECT_PROOF_INVALID'


def identity_fact(row):
    discovery=row.get('officialDiscovery',{})
    has_marker='identityDerivationVersion' in discovery
    marker=discovery.get('identityDerivationVersion')
    fields = [f for f in row.get('fields',()) if tagged(f.get('method')) or tagged(f.get('sourceMethod'))]
    if not has_marker and not fields: return None
    from product_mvp.collection.variant_object import METHOD
    known_marker = (marker == DERIVATION if has_marker else all(known(f.get('method')) for f in fields))
    return {'name':'Part #','value':row.get('partNumber'),'sourceSha256':row.get('sourceSha256'),
        'sourceUrl':next((f.get('sourceUrl') for f in fields if f.get('sourceSha256') == row.get('sourceSha256')),None),
        'excerpt':None,'method':METHOD if known_marker else 'EXACT_VARIANT_OBJECT_UNKNOWN'}


def required(report):
    for row in report.get('rows', ()):
        identity = identity_fact(row)
        if identity is not None: yield row,-1,identity
        for position, fact in enumerate(row.get('fields', ())):
            if tagged(fact.get('method')) or tagged(fact.get('sourceMethod')):
                yield row, position, fact


def source_binding(report):
    return digest([report.get('projectId'), report.get('runId'),
        [[row.get('rowId'), row.get('partNumber'), row.get('bridge'), row.get('sourceSha256'), row.get('fields'), row.get('officialDiscovery',{}).get('identityDerivationVersion')]
         for row in report.get('rows', ())]])


def checked_proof(report, resolve=None):
    entries = []
    for row, position, fact in required(report):
        proof = None
        if known(fact.get('method')) and resolve is not None:
            try:
                proof = resolve(row, fact)
            except (ValueError, KeyError, TypeError, OSError):
                pass
        entries.append({'rowId':row['rowId'], 'position':position, 'factSha256':digest(fact),
            'state':'SAFE' if proof is not None else 'UNKNOWN', 'proof':proof})
    result = {'version':VERSION, 'sourceBinding':source_binding(report), 'checked':entries}
    result['sha256'] = digest(result)
    return result


def property_valid(row, fact, body):
    from product_mvp.adapter_contract import part_numbers_match
    if not isinstance(body, dict): return False
    required_keys = {'packageRef','packageRowId','captureId','responseRef','extractionRef','rawBlob','inputBlob',
        'version','partNumber','sourceUrl','sourceSha256','bodySha256','captureOriginalSha256','encoding',
        'domVersion','nodeLocator','ownerObjectId','ownerPointer','identityPointer','identityQuote',
        'propertyPointer','propertyOwnerObjectId','value','quote','quoteSha256','offsetUnit','start','end','offerEdge'}
    if set(body) != required_keys: return False
    owner, pointer, loc = body.get('ownerPointer'), body.get('propertyPointer'), body.get('nodeLocator')
    if (not isinstance(owner,str) or not isinstance(pointer,str) or not isinstance(loc,dict)
            or body.get('domVersion') != 'STDLIB_HTMLPARSER_LEXICAL_V2'
            or body.get('offsetUnit') != 'DECODED_UNICODE_CHARACTER'
            or body.get('packageRef') != row.get('bridge',{}).get('packageRef')
            or body.get('packageRowId') != row.get('bridge',{}).get('rowId')
            or body.get('identityPointer') not in {owner+'/sku',owner+'/mpn'}
            or type(body.get('start')) is not int or type(body.get('end')) is not int
            or not isinstance(body.get('quote'),str) or body['end']-body['start'] != len(body['quote'])
            or loc.get('domVersion') != body['domVersion']
            or loc.get('inputSha256') != body.get('bodySha256')
            or loc.get('captureSha256') != body.get('captureOriginalSha256')
            or loc.get('endStatus') != 'EXPLICIT_END_TAG'
            or type(loc.get('startTagEnd')) is not int or type(loc.get('end')) is not int
            or not loc['startTagEnd'] <= body['start'] < body['end'] <= loc['end']):
        return False
    for key, expected in [('rawBlob',body['captureOriginalSha256']),('inputBlob',body['bodySha256'])]:
        ref = body.get(key)
        if not isinstance(ref,dict) or ref.get('sha256') != expected: return False
    if any(not re.fullmatch('[0-9a-f]{64}',str(body.get(k,'')))
            for k in ('sourceSha256','bodySha256','captureOriginalSha256','quoteSha256')):
        return False
    try:
        identity, value = json.loads(body['identityQuote']), json.loads(body['quote'])
    except (ValueError,TypeError): return False
    if not isinstance(identity,str) or not part_numbers_match(identity,row['partNumber']) or (not part_numbers_match(value,fact.get('value','')) if fact.get('name')=='Part #' and isinstance(value,str) else value != fact.get('value')):
        return False
    name = {'Name':'name','Description':'description','Manuf Link':'offers/url','Part #':body['identityPointer'][len(owner)+1:]}.get(fact.get('name'))
    if name is None or pointer != owner+'/'+name: return False
    edge = body.get('offerEdge')
    if fact['name'] == 'Manuf Link':
        if edge != {'ownerPointer':owner,'offerPointer':owner+'/offers',
                'ownerObjectId':body['ownerObjectId'],'offerObjectId':body['propertyOwnerObjectId'],'relation':'offers'}:
            return False
    elif edge is not None or body['propertyOwnerObjectId'] != body['ownerObjectId']:
        return False
    return True


def validate(report, proof):
    if (not isinstance(proof, dict) or set(proof) != {'version','sourceBinding','checked','sha256'}
            or proof.get('version') != VERSION or proof.get('sourceBinding') != source_binding(report)
            or proof.get('sha256') != digest({k:v for k,v in proof.items() if k != 'sha256'})
            or not isinstance(proof.get('checked'), list)):
        raise OperatorStoreError(INVALID)
    expected = list(required(report))
    if len(expected) != len(proof['checked']): raise OperatorStoreError(INVALID)
    for (row, position, fact), entry in zip(expected, proof['checked'], strict=True):
        if (not isinstance(entry, dict) or set(entry) != {'rowId','position','factSha256','state','proof'}
                or entry['rowId'] != row['rowId'] or type(entry['position']) is not int or entry['position'] != position
                or entry['factSha256'] != digest(fact) or entry['state'] not in {'SAFE','UNKNOWN'}):
            raise OperatorStoreError(INVALID)
        body = entry['proof']
        if entry['state'] == 'UNKNOWN':
            if body is not None: raise OperatorStoreError(INVALID)
        elif (not known(fact.get('method')) or not property_valid(row,fact,body) or body.get('version') != DERIVATION
                or body.get('partNumber') != row['partNumber']
                or fact.get('name') != 'Part #' and (body.get('value') != fact.get('value') or body.get('quote') != fact.get('excerpt'))
                or fact.get('sourceUrl') is not None and body.get('sourceUrl') != fact.get('sourceUrl')
                or body.get('sourceSha256') != fact.get('sourceSha256')
                or body.get('quoteSha256') != hashlib.sha256(body.get('quote','').encode()).hexdigest()):
            raise OperatorStoreError(INVALID)
    return proof


_ISSUER = object()


class _ResolvedProof(dict):
    def __init__(self, value, issuer=None):
        if issuer is not _ISSUER: raise OperatorStoreError(INVALID)
        super().__init__(value)
        self._resolved_sha = digest(value)

    def trusted(self):
        return self._resolved_sha == digest(dict(self))


class _VerifiedContext:
    def __init__(self, report, proof, issuer=None, expected=None):
        if issuer is not _ISSUER: raise OperatorStoreError(INVALID)
        self._report,self._source = report,source_binding(report)
        self._rows={id(row):row['rowId'] for row in report.get('rows',())}
        self._safe,self._identity = {},set()
        self.sha256 = proof['sha256']
        wanted = {(e['rowId'],e['position']):e for e in expected['checked']} if expected else None
        for (row,position,fact),entry in zip(required(report),proof['checked'],strict=True):
            if entry['state'] != 'SAFE' or wanted is not None and wanted.get((row['rowId'],position)) != entry: continue
            if position == -1:self._identity.add(row['rowId'])
            if row['rowId'] in self._identity:self._safe[(row['rowId'],semantic_key(fact))]=entry['proof']

    def assert_row(self,report,row):
        if self._report is not report or self._rows.get(id(row)) != row.get('rowId'):
            raise OperatorStoreError(INVALID)

    def permits(self,report,row,fact):
        self.assert_row(report,row)
        return (row['rowId'] in self._identity and known(fact.get('sourceMethod') or fact.get('method'))
            and (row['rowId'],semantic_key(fact)) in self._safe)

    def identity(self,report,row):
        self.assert_row(report,row)
        return row['rowId'] in self._identity

    def close(self):
        try:
            if self._report is not None and source_binding(self._report) != self._source:
                raise OperatorStoreError(INVALID)
        finally:
            self._report=None;self._rows.clear();self._safe.clear();self._identity.clear()


def context_for(report, proof=None, *, expected=None):
    if not any(required(report)):return None
    trusted=isinstance(proof,_ResolvedProof) and proof.trusted()
    value=validate(report,proof) if trusted else checked_proof(report)
    return _VerifiedContext(report,value,_ISSUER,expected=expected)


def fact_key(row_id, fact):
    return row_id, digest({k:v for k,v in fact.items() if k != 'ref'})


def safe_facts(proof):
    # Call once at the server projection/build boundary, then O(1) per fact.
    if not isinstance(proof,_ResolvedProof) or not proof.trusted():return {}
    identity={e['rowId'] for e in proof['checked'] if e['position']==-1 and e['state']=='SAFE'}
    return {(e['rowId'],e['factSha256']):e['proof'] for e in proof['checked']
        if e['state']=='SAFE' and e['rowId'] in identity}




def final_context(report, proposal, fresh=None):
    """New proposals require fresh reconstruction; old untagged replay is inert."""
    if 'variantObjectPolicyVersion' not in proposal and not any(required(report)):return None
    stored=proposal.get('variantObjectProof')
    reason=REASON
    expected=None
    if (proposal.get('variantObjectPolicyVersion') == VERSION and isinstance(stored,dict)
            and proposal.get('variantObjectProofSha256') == stored.get('sha256')):
        if stored.get('version') != VERSION:raise OperatorStoreError(INVALID)
        if stored.get('sourceBinding') == source_binding(report):
            expected=validate(report,stored)
        else:reason='STALE_EXACT_VARIANT_OBJECT_SNAPSHOT'
    # Missing/stale stored proof cannot acquire later fresh positive authority.
    verified=context_for(report,fresh if expected is not None else None,expected=expected)
    return {'sha256':verified.sha256 if verified else None,'safe':verified._safe if verified else {},
        'reason':reason,'verified':verified}


def semantic_key(fact):
    method = fact.get('sourceMethod') if tagged(fact.get('sourceMethod')) else fact.get('method')
    return digest([fact.get(k) for k in ('name','value','sourceUrl','sourceSha256','excerpt')] + [method])


def tagged_dependencies(sources):
    """Visit known correction wrappers once; use their existing 20-ref bound.

    The sealed input's finite size bounds total work. Active IDs reject cycles;
    shared DAG nodes are visited once. Unknown correction formats fail closed.
    """
    if not isinstance(sources,(list,tuple)):raise ValueError(INVALID)
    stack=[(source,False) for source in reversed(sources)]
    active,seen,result=set(),set(),[]
    while stack:
        source,exit_node=stack.pop()
        if not isinstance(source,dict):raise ValueError(INVALID)
        identity=id(source)
        if exit_node:
            active.remove(identity)
            continue
        if identity in active:raise ValueError(INVALID)
        if identity in seen:continue
        seen.add(identity)
        if tagged(source.get('method')) or tagged(source.get('sourceMethod')):
            result.append(source)
        method=str(source.get('method') or '')
        if method=='OPERATOR_CORRECTION_V1':
            children=source.get('sources')
            if not isinstance(children,list) or not 1<=len(children)<=20:raise ValueError(INVALID)
            active.add(identity);stack.append((source,True))
            stack.extend((child,False) for child in reversed(children))
        elif method.startswith('OPERATOR_CORRECTION_'):
            raise ValueError(INVALID)
    return result


def has_dependencies(sources):
    try:return bool(tagged_dependencies(sources))
    except ValueError:return True


def dependencies_permitted(context,report,row,sources):
    try:leaves=tagged_dependencies(sources)
    except ValueError:return False
    return not leaves or isinstance(context,_VerifiedContext) and all(context.permits(report,row,leaf) for leaf in leaves)


def sources_affected(context, row_id, sources):
    if context is None:return False
    try:leaves=tagged_dependencies(sources)
    except ValueError:return True
    return any((row_id,semantic_key(leaf)) not in context['safe'] for leaf in leaves)
