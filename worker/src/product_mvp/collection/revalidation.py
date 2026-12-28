"""Bounded conditional request plans shared by dispatch and package readers."""
import re
from email.utils import parsedate_to_datetime
from uuid import uuid5, NAMESPACE_URL

from . import contracts as c
from .acquisition import _cache_headers, representation_key, cache_reuse_eligible as eligible


def effective_headers(user_agent, language=None):
    headers={'user-agent':user_agent,'accept-encoding':'identity','connection':'close'}
    if language is not None:headers['accept-language']=language
    return checked_headers(headers)


def checked_headers(headers):
    allowed={'user-agent','accept-encoding','connection','accept-language','if-none-match','if-modified-since'}
    if (not isinstance(headers,dict) or len(headers)>6 or set(headers)-allowed
            or any(not isinstance(v,str) or not v or len(v)>2048 or any(ord(x)<32 or ord(x)>126 for x in v)
                   for v in headers.values()) or sum(len(k)+len(v) for k,v in headers.items())>8192):
        c.fail('INVALID_CONDITIONAL_HEADERS','Bounded installed request headers required.',409)
    if headers.get('accept-encoding')!='identity' or headers.get('connection')!='close':
        c.fail('INVALID_CONDITIONAL_HEADERS','Installed transport headers required.',409)
    if 'if-none-match' in headers and 'if-modified-since' in headers:
        c.fail('INVALID_CONDITIONAL_HEADERS','Exactly one validator is supported.',409)
    return dict(headers)


def validator(headers):
    """Duplicate or malformed ETag never silently falls back to another header."""
    for source,target in (('etag','if-none-match'),('last-modified','if-modified-since')):
        values=[v for k,v in headers if k.lower()==source]
        if not values:continue
        if len(values)!=1:return None
        value=values[0]
        if not isinstance(value,str) or len(value)>2048 or any(ord(x)<32 or ord(x)>126 for x in value):return None
        if source=='etag':
            if not re.fullmatch(r'(?:W/)?"[\x21\x23-\x7e]*"',value):return None
        else:
            try:
                parsed=parsedate_to_datetime(value)
                if parsed.tzinfo is None:return None
            except (ValueError,TypeError,OverflowError):return None
        return {'responseHeader':source,'requestHeader':target,'value':value}
    return None


def prior_material_plan(prior, verified, headers, request, *, private_cache_reuse=False):
    """An eligible dated prior for failed full GETs; no validator assertion."""
    body=prior['body'];response_headers=verified['responseHeaders'];old=verified['requestHeaders']
    if (body.get('status')!=200 or body.get('bodyComplete') is not True or body.get('method')!='GET'
            or body['acquisitionIdentity'].get('body')!={'kind':'NONE'}
            or body['acquisitionIdentity'].get('region')!=request.get('region')
            or body['acquisitionIdentity'].get('language')!=request.get('language')
            or not eligible(response_headers,private_cache_reuse=private_cache_reuse)):return None
    _,vary=_cache_headers(response_headers)
    if any(name not in old or name not in headers or old[name]!=headers[name] for name in vary):return None
    key=representation_key(project_id=body['projectId'],access_scope_ref=body['grantRef'],
        exact_address_sha256=body['requestedAddress']['exactSha256'],method='GET',
        language=request.get('language'),region=request.get('region'),vary_request_values={k:old[k] for k in vary})
    effective=checked_headers(headers)
    return {'format':'M02_STALE_PRIOR_INTENT_V1','priorCaptureRef':{'captureId':prior['captureId'],'sha256':prior['sha256']},
        'priorResponseRef':prior['responseRef'],'verifiedBytesRef':body.get('decodedBlob') or body['rawBlob'],
        'priorHeadersRef':body['responseHeadersRef'],'priorRequestHeadersRef':body['acquisitionIdentity']['representationHeadersRef'],
        'representationKey':key,'effectiveRequestHeaders':effective,'effectiveRequestHeadersSha256':c.digest(effective)}


def plan(prior, verified, headers, request, *, private_cache_reuse=False):
    prior_plan=prior_material_plan(prior,verified,headers,request,private_cache_reuse=private_cache_reuse)
    selected=validator(verified['responseHeaders'])
    if prior_plan is None or selected is None:return None
    effective=checked_headers(headers | {selected['requestHeader']:selected['value']})
    return prior_plan | {'format':'M02_CONDITIONAL_REVALIDATION_V1','validator':selected,
        'effectiveRequestHeaders':effective,'effectiveRequestHeadersSha256':c.digest(effective)}


def require_stale_intent(intent, prior_ref, representation, request_headers):
    """Bind failed refresh to an actual attempt, independently of validators."""
    prior=intent.get('stalePriorIntent')
    if prior is None:
        # Existing immutable conditional dispatches remain valid stale inputs.
        prior=require_intent(intent,prior_ref,representation,request_headers,())
        return prior
    expected=checked_headers(prior['effectiveRequestHeaders'])
    actual=checked_headers(request_headers)
    base={k:v for k,v in actual.items() if k not in ('if-none-match','if-modified-since')}
    if (prior.get('format')!='M02_STALE_PRIOR_INTENT_V1' or prior.get('priorCaptureRef')!=prior_ref
            or prior.get('representationKey')!=representation or expected!=base
            or c.digest(expected)!=prior.get('effectiveRequestHeadersSha256')
            or intent.get('effectiveRequestHeaders')!=actual
            or c.digest(actual)!=intent.get('effectiveRequestHeadersSha256')):
        c.fail('STALE_PRIOR_INTENT_REQUIRED','Failed refresh requires its immutable permitted prior binding.',409)
    return prior


def require_unknown_fence(proof, intent):
    """Authenticate a stale-only supervisor fence; never admits HTTP output."""
    reasons={'HTTP_OUTCOME_UNKNOWN','HTTP_COMPLETION_UNVERIFIED','ISOLATION_UNPROVEN',
             'SUPERVISOR_SHUTDOWN','ATTEMPT_DEADLINE_EXCEEDED','HEARTBEAT_FENCED'}
    if not isinstance(proof,dict):c.fail('UNKNOWN_ASSIGNMENT_FENCE_REQUIRED','Exact supervisor fence required.',409)
    receipt=proof.get('body') or {};assignment=proof.get('fencedAssignment') or {}
    expected={'state':'RECONCILIATION_REQUIRED','assignmentGeneration':intent['assignmentGeneration']+1,
        'attemptId':intent['attemptId'],'workerIdentity':intent['workerIdentity'],'reason':assignment.get('reason')}
    if (proof.get('format')!='M02_UNKNOWN_ASSIGNMENT_FENCE_V1' or assignment!=expected
            or assignment.get('reason') not in reasons or proof.get('sha256')!=c.digest(receipt)
            or proof.get('receiptId')!=str(uuid5(NAMESPACE_URL,'M02_SUPERVISOR:'+c.digest(receipt)))
            or receipt.get('format')!='M02_SUPERVISOR_RECEIPT_V1'
            or receipt.get('kind')!='FENCED' or receipt.get('projectId')!=intent['projectId']
            or receipt.get('dispatchId')!=intent['dispatchId'] or receipt.get('attemptId')!=intent['attemptId']
            or receipt.get('assignmentGeneration')!=intent['assignmentGeneration']
            or (receipt.get('evidence') or {}).get('reasonCode')!=assignment['reason']):
        c.fail('UNKNOWN_ASSIGNMENT_FENCE_REQUIRED','Supervisor fence cannot authorize this stale assignment.',409)
    return proof


def require_intent(intent, prior_ref, representation, request_headers, response_headers):
    conditional=intent.get('conditionalRevalidation')
    if (not conditional or conditional['priorCaptureRef']!=prior_ref or conditional['representationKey']!=representation
            or checked_headers(conditional['effectiveRequestHeaders'])!=request_headers
            or c.digest(request_headers)!=conditional['effectiveRequestHeadersSha256']
            or intent.get('effectiveRequestHeaders')!=request_headers):
        c.fail('CONDITIONAL_INTENT_REQUIRED','304 requires its exact immutable dispatched validator intent.',409)
    selected=conditional['validator']
    if request_headers.get(selected['requestHeader'])!=selected['value']:
        c.fail('CONDITIONAL_INTENT_REQUIRED','Dispatched validator differs from selected prior.',409)
    values=[v for k,v in response_headers if k.lower()==selected['responseHeader']]
    if values and values!=[selected['value']]:
        c.fail('CONDITIONAL_VALIDATOR_MISMATCH','304 validator contradicts dispatched prior.',409)
    return conditional
