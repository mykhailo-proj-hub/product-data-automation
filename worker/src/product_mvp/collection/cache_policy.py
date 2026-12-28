"""Source-bound cache restrictions; immutable archive reads are separate."""
from . import contracts as c
from .acquisition import _cache_headers, representation_key


def restriction_codes(headers, *, private_cache_reuse):
    if type(private_cache_reuse) is not bool:c.fail('INVALID_FRESHNESS_POLICY','Strict installed private policy required.')
    controls,_=_cache_headers(headers)
    return [code for name,code in (('no-store','NO_STORE'),('private','PRIVATE_CACHE_DISABLED'))
            if name in controls and (name!='private' or not private_cache_reuse)]


def restriction_body(intent, response, response_ref, headers, sequence, *, private_cache_reuse):
    kind='conditionalRevalidation' if intent.get('conditionalRevalidation') else 'stalePriorIntent'
    binding=intent.get(kind)
    codes=restriction_codes(headers,private_cache_reuse=private_cache_reuse)
    if response.get('status')!=304 or not binding or not codes:return None
    return {'format':'M02_CACHE_REUSE_RESTRICTION_V1','projectId':intent['projectId'],
        'representationKey':binding['representationKey'],'priorCaptureRef':binding['priorCaptureRef'],
        'dispatchRef':{'dispatchId':intent['dispatchId'],'sha256':c.digest(intent)},
        'bindingKind':kind,'bindingSha256':c.digest(binding),
        'captureRef':{'captureId':response['responseId'],'sha256':c.digest(response)},
        'responseRef':response_ref,'responseHeadersRef':response['responseHeadersRef'],
        'observationSequence':sequence,'privateCacheReuse':private_cache_reuse,'restrictionCodes':codes}


def verify_restriction(record, verified):
    body=record['body'];capture=record['capture'];response=capture['body'];key=body.get('representationKey') or {}
    headers=verified['requestHeaders']
    try:
        expected=representation_key(project_id=response['projectId'],access_scope_ref=response['grantRef'],
            exact_address_sha256=response['requestedAddress']['exactSha256'],method=response['method'],
            language=response['acquisitionIdentity']['language'],region=response['acquisitionIdentity']['region'],
            vary_request_values={name:headers[name] for name in key['varyRequestValues']})
    except (KeyError,TypeError):c.fail('CACHE_RESTRICTION_INVALID','Restriction lacks exact verified representation.',503)
    if (body.get('format')!='M02_CACHE_REUSE_RESTRICTION_V1' or body.get('projectId')!=response['projectId']
            or record.get('restrictionId')!=c.digest(body) or record.get('sha256')!=c.digest(body)
            or response.get('status')!=304 or body.get('captureRef')!={'captureId':capture['captureId'],'sha256':c.digest(response)}
            or body.get('responseRef')!=capture['responseRef'] or body.get('responseHeadersRef')!=response['responseHeadersRef']
            or type(body.get('observationSequence')) is not int or body['observationSequence']<=0
            or capture.get('cacheObservationSequence')!=body['observationSequence']
            or expected!=key or response['acquisitionIdentity']['body']!={'kind':'NONE'}
            or c.digest(verified['responseHeaders'])!=body['responseHeadersRef']['sha256']
            or not body.get('restrictionCodes') or body['restrictionCodes']!=restriction_codes(
                verified['responseHeaders'],private_cache_reuse=body.get('privateCacheReuse'))):
        c.fail('CACHE_RESTRICTION_INVALID','Cache restriction differs from retained source evidence.',503)
    return body


def require_reuse_policy(proof, prior_ref, representation, *, accepted_sequence=None, restriction=None):
    if (not isinstance(proof,dict) or proof.get('format')!='M02_CACHE_REUSE_POLICY_CHECK_V1'
            or proof.get('projectId')!=representation['projectId'] or proof.get('priorCaptureRef')!=prior_ref
            or proof.get('representationKeySha256')!=representation['keySha256']
            or (accepted_sequence is None and proof.get('asOfObservationSequence') is not None)
            or type(proof.get('priorObservationSequence')) is not int or proof['priorObservationSequence']<=0
            or type(proof.get('legacyCaptureCutoff')) is not int or proof['legacyCaptureCutoff']<0
            or (accepted_sequence is not None and (type(accepted_sequence) is not int
                or accepted_sequence<=proof['priorObservationSequence'] or proof.get('asOfObservationSequence')!=accepted_sequence))):
        c.fail('CACHE_REUSE_POLICY_UNVERIFIED','A source-bound ordered cache policy check is required.',409)
    if proof['priorObservationSequence']<=proof['legacyCaptureCutoff']:
        c.fail('CACHE_REUSE_LEGACY_REFRESH_REQUIRED','Pre-cutover archive requires a fresh acquisition before new HTTP-cache use.',409)
    ref={'restrictionId':restriction['restrictionId'],'sha256':restriction['sha256']} if restriction else None
    if proof.get('restrictionRef')!=ref:c.fail('CACHE_REUSE_POLICY_UNVERIFIED','Restriction evidence is missing or substituted.',409)
    if restriction:
        body=restriction['body'];order=body['observationSequence']
        if (body['representationKey']!=representation or body['projectId']!=proof['projectId']
                or (accepted_sequence is not None and order>accepted_sequence)):
            c.fail('CACHE_REUSE_POLICY_UNVERIFIED','Restriction is outside the exact representation/observation scope.',409)
        if order>proof['priorObservationSequence']:
            c.fail('CACHE_REUSE_RESTRICTED','A later retained source response excludes this archived capture from new cache reuse.',409,
                   restrictionRef=ref)
    return proof
