"""Pure attempt/hop scheduling and representation freshness decisions.

The durable coordinator validates referenced closure, current grants and ledger
allowances before calling, then atomically persists a decision before dispatch.
No helper performs transport, mints permits, verifies arbitrary caller claims,
copies a prior body, or marks a document read. Times are persisted UTC instants.
"""
from __future__ import annotations

import copy
import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

from .contracts import digest, fail, sha256, strict_integer

CONDITIONAL = frozenset(('if-match', 'if-none-match', 'if-modified-since',
                         'if-unmodified-since', 'if-range'))


def _time(value):
    try:
        result = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace('Z', '+00:00'))
        if result.tzinfo is None or result.utcoffset() is None:
            raise ValueError()
        return result.astimezone(timezone.utc)
    except (ValueError, AttributeError, TypeError):
        fail('INVALID_ACQUISITION_TIME', 'A timezone-aware persisted instant is required.')


def _iso(value):
    return value.astimezone(timezone.utc).isoformat()


def _grant_refs(refs):
    # These are references to coordinator-validated decisions, never a client
    # boolean such as "access allowed". Verifying their closure remains outside.
    if not isinstance(refs, (list, tuple)) or len(refs) > 256 or any(
            not isinstance(ref, dict) or not ref for ref in refs):
        fail('INVALID_CURRENT_GRANT_REFS', 'Supply bounded validated scoped grant references.')
    return refs


def start_attempt(acquisition_id, *, ordinal, started_at, request_deadline,
                  attempt_seconds=30):
    """Create one persisted attempt; a redirect must retain this deadline."""
    if (not isinstance(acquisition_id, str) or not acquisition_id
            or not strict_integer(ordinal, 1, 3)
            or not strict_integer(attempt_seconds, 1, 30)):
        fail('INVALID_ACQUISITION_ATTEMPT', 'Attempt must be within the three-attempt/30-second ceiling.')
    start, request_end = _time(started_at), _time(request_deadline)
    if start >= request_end:
        fail('ACQUISITION_DEADLINE', 'No request time remains for a new attempt.')
    body = {'format': 'M02_ACQUISITION_ATTEMPT_V1', 'acquisitionId': acquisition_id,
            'attemptOrdinal': ordinal, 'startedAt': _iso(start),
            'deadlineAt': _iso(min(start + timedelta(seconds=attempt_seconds), request_end)),
            'requestDeadlineAt': _iso(request_end), 'hopOrdinal': 0}
    body['attemptId'] = digest(body)
    return body


def retry_after_delay(headers, *, now):
    """Longest valid Retry-After; malformed values require reconciliation."""
    current, longest = _time(now), 0.0
    if not isinstance(headers, (list, tuple)) or len(headers) > 256:
        fail('INVALID_RESPONSE_HEADERS', 'Supply bounded retained response header pairs.')
    invalid = False
    for pair in headers:
        if not isinstance(pair, (tuple, list)) or len(pair) != 2 or any(not isinstance(x, str) for x in pair):
            fail('INVALID_RESPONSE_HEADERS', 'Expected retained response header pairs.')
        key, raw = pair
        if key.lower() != 'retry-after':
            continue
        raw = raw.strip()
        try:
            if re.fullmatch('[0-9]+', raw):
                if len(raw) > 10:
                    raise ValueError()
                seconds = int(raw)
            else:
                parsed = parsedate_to_datetime(raw)
                if parsed.tzinfo is None:
                    raise ValueError()
                seconds = max(0.0, (parsed.astimezone(timezone.utc) - current).total_seconds())
            longest = max(longest, seconds)
        except (ValueError, TypeError, OverflowError):
            invalid = True
    return {'delayMilliseconds': int(longest * 1000), 'requiresReconciliation': invalid}


def response_decision(attempt, *, now, status=None, error=None,
                      redirect_ref=None, headers=(), origin_due_at=None,
                      retry_safe=True, resources_available=True,
                      current_grant_refs=(), outcome_verified=True,
                      work_stage=None, material_class=None, response_complete=False, retry_wall=None):
    """Classify retained response separately from logical work outcome.

    Returned scheduling decisions are proposals requiring fresh access/robots/
    DNS/throttle checks. Each hop gets its own reservation/dispatch ID. A retry
    starts a new bounded attempt only at its persisted due time; redirects never
    reset attempt time or increment attempt ordinal.
    """
    current, deadline = _time(now), _time(attempt['deadlineAt'])
    _grant_refs(current_grant_refs)
    request_end = _time(attempt['requestDeadlineAt'])
    started = _time(attempt['startedAt'])
    ordinal, hop = attempt['attemptOrdinal'], attempt['hopOrdinal']
    if (not strict_integer(ordinal, 1, 3) or not strict_integer(hop, 0, 5)
            or deadline > min(started + timedelta(seconds=30), request_end)
            or deadline <= started or current < started):
        fail('INVALID_ACQUISITION_ATTEMPT', 'Persisted attempt boundaries are invalid.')
    base = {'format': 'M02_ACQUISITION_DECISION_V1', 'attemptId': attempt['attemptId'],
            'attemptOrdinal': ordinal, 'hopOrdinal': hop, 'responseRetained': bool(outcome_verified),
            'disposition': 'GAP', 'code': None}
    if not outcome_verified or error in ('UNKNOWN_DISPATCH', 'UNKNOWN_TRAFFIC', 'PROCESS_OUTCOME_UNKNOWN'):
        return base | {'disposition': 'RECONCILIATION_REQUIRED', 'code': 'ACQUISITION_OUTCOME_UNKNOWN'}
    if not current_grant_refs:
        return base | {'code': 'CURRENT_ACCESS_REQUIRED'}
    if not resources_available:
        return base | {'code': 'ACQUISITION_RESOURCE_LIMIT'}
    if status is not None and not strict_integer(status, 100, 599):
        fail('INVALID_HTTP_STATUS', 'Expected a retained HTTP status.')
    if error in ('SIZE_LIMIT', 'MEMORY_LIMIT', 'RESOURCE_TIME_LIMIT', 'DETERMINISTIC_PARSE_FAILURE',
                 'UNSUPPORTED_TYPE', 'TYPE_MISMATCH', 'CORRUPT_BODY', 'ROBOTS_DENIED',
                 'POLICY_DENIED', 'CHALLENGE', 'LOGIN_REQUIRED'):
        return base | {'code': error}
    if status in (401, 403):
        return base | {'code': 'ACCESS_DENIED'}
    if status in (404, 410):
        if ((work_stage, material_class) == ('ROBOTS', 'ROBOTS')
                and error is None and response_complete is True):
            from .robots import robots_response
            policy = robots_response(status, b'', '', complete=response_complete)
            if policy.state == 'NO_RULES':
                if current > deadline:
                    return base | {'code': 'HTTP_CHAIN_DEADLINE'}
                return base | {'disposition': 'VERIFY_NEW_CAPTURE', 'code': policy.reason}
        return base | {'code': 'ADDRESS_NOT_FOUND', 'nextProposal': 'CURRENT_CATALOG_SEARCH'}
    if status == 304:
        if current > deadline:
            return base | {'code': 'HTTP_CHAIN_DEADLINE'}
        return base | {'disposition': 'VALIDATE_PRIOR_REPRESENTATION', 'code': 'BODY_NOT_RETURNED'}
    if status in (301, 302, 303, 307, 308):
        if not redirect_ref:
            return base | {'code': 'REDIRECT_ADDRESS_REQUIRED'}
        if hop >= 5:
            return base | {'code': 'REDIRECT_LIMIT'}
        if current >= deadline:
            return base | {'code': 'HTTP_CHAIN_DEADLINE'}
        next_attempt = copy.deepcopy(attempt) | {'hopOrdinal': hop + 1}
        return base | {'disposition': 'PROPOSE_HOP', 'code': 'REDIRECT_ACCESS_CHECK_REQUIRED',
                       'redirectRef': copy.deepcopy(redirect_ref), 'attempt': next_attempt,
                       'dispatchKey': digest({'attemptId': attempt['attemptId'], 'hopOrdinal': hop + 1}),
                       'headerPolicy': 'REBUILD_FOR_EXACT_TARGET_NO_CREDENTIAL_CARRYOVER',
                       'requiredChecks': ['CURRENT_ACCESS', 'ROBOTS', 'DNS_PINNING', 'ORIGIN_DELAY', 'RESOURCES']}
    transient = error in ('TEMPORARY_DNS', 'CONNECTION', 'TIMEOUT') or status in (408, 429) or (
        status is not None and 500 <= status <= 599)
    if transient:
        # Retry-After HTTP dates and the queue not-before value use real wall time.
        # Charge the same wait against the reconciled request deadline.
        retry_base = _time(retry_wall) if retry_wall is not None else current
        policy = retry_after_delay(headers, now=retry_base)
        if policy['requiresReconciliation']:
            return base | {'disposition': 'RECONCILIATION_REQUIRED', 'code': 'RETRY_AFTER_INVALID'}
        pause = (5, 20)[min(ordinal - 1, 1)]
        delay = max(pause * 1000, policy['delayMilliseconds'])
        try:
            due = retry_base + timedelta(milliseconds=delay)
            if origin_due_at is not None:
                due = max(due, _time(origin_due_at))
            effective_due = current + (due - retry_base)
        except OverflowError:
            return base | {'code': 'REQUEST_DEADLINE'}
        extra = {'sharedOriginDueAt': _iso(due)} if status == 429 else {}
        if not retry_safe:
            return base | extra | {'code': 'METHOD_NOT_RETRY_SAFE'}
        if ordinal >= 3:
            return base | extra | {'code': 'LOGICAL_ATTEMPT_LIMIT'}
        if effective_due >= request_end:
            return base | extra | {'code': 'REQUEST_DEADLINE'}
        return base | extra | {'disposition': 'WAITING_RETRY', 'code': 'TRANSIENT_ACQUISITION_FAILURE',
                              'nextAttemptOrdinal': ordinal + 1, 'dueAt': _iso(due),
                              'requestDeadlineAt': _iso(request_end)}
    if error:
        return base | {'code': 'NON_RETRYABLE_FAILURE'}
    if status is not None and 200 <= status <= 299:
        if current > deadline:
            return base | {'code': 'HTTP_CHAIN_DEADLINE'}
        return base | {'disposition': 'VERIFY_NEW_CAPTURE', 'code': 'RESPONSE_TYPE_AND_BYTES_REQUIRED'}
    return base | {'code': 'UNSUPPORTED_HTTP_RESPONSE'}


def representation_key(*, project_id, access_scope_ref, exact_address_sha256,
                       method='GET', body_sha256=None, language=None, region=None,
                       vary_request_values=None):
    """Cache lookup identity, distinct from a full acquisition audit identity."""
    if (not isinstance(project_id, str) or not project_id or not access_scope_ref
            or not sha256(exact_address_sha256) or method not in ('GET', 'HEAD')
            or (body_sha256 is not None and not sha256(body_sha256))):
        fail('INVALID_REPRESENTATION_KEY', 'Representation requires exact address, method and access scope.')
    if any(value is not None and (not isinstance(value, str) or len(value) > 2048)
           for value in (language, region)):
        fail('INVALID_REPRESENTATION_KEY', 'Language/region must be bounded explicit context or unknown.')
    values = vary_request_values or {}
    if not isinstance(values, dict) or len(values) > 64:
        fail('INVALID_REPRESENTATION_KEY', 'Vary request values require a bounded mapping.')
    normalized = {}
    for key, value in values.items():
        if (not isinstance(key, str) or not re.fullmatch(r'[!#$%&\'*+.^_`|~0-9A-Za-z-]+', key)
                or not isinstance(value, str) or len(value) > 16384):
            fail('INVALID_REPRESENTATION_KEY', 'Vary names and exact values must be bounded headers.')
        name = key.lower()
        if name in CONDITIONAL:
            continue
        if name in normalized:
            fail('INVALID_REPRESENTATION_KEY', 'Duplicate case-insensitive Vary name.')
        normalized[name] = value
    body = {'format': 'M02_REPRESENTATION_KEY_V1', 'projectId': project_id,
            'accessScopeRef': copy.deepcopy(access_scope_ref), 'exactAddressSha256': exact_address_sha256,
            'method': method, 'bodySha256': body_sha256, 'language': language,
            'region': region, 'varyRequestValues': dict(sorted(normalized.items()))}
    return body | {'keySha256': digest(body)}


def _cache_headers(headers):
    controls, vary = set(), set()
    if not isinstance(headers, (list, tuple)) or len(headers) > 256:
        fail('INVALID_RESPONSE_HEADERS', 'Supply bounded retained response header pairs.')
    for pair in headers:
        if (not isinstance(pair, (tuple, list)) or len(pair) != 2
                or any(not isinstance(x, str) or len(x) > 16384 for x in pair)):
            fail('INVALID_RESPONSE_HEADERS', 'Expected bounded retained response header pairs.')
        key, value = pair
        if key.lower() == 'cache-control':
            controls.update(v.strip().split('=', 1)[0].strip().lower() for v in value.split(','))
        if key.lower() == 'vary':
            vary.update(v.strip().lower() for v in value.split(',') if v.strip())
    return controls, vary


def cache_reuse_eligible(headers, *, private_cache_reuse=False):
    controls,vary=_cache_headers(headers)
    # Invalid Vary names and conditional dimensions are unsupported metadata.
    return (not ({'no-store'} & controls) and (private_cache_reuse or 'private' not in controls)
            and '*' not in vary and len(vary)<=64
            and all(re.fullmatch(r'[!#$%&\'*+.^_`|~0-9a-z-]+',name) for name in vary)
            and not vary.intersection({'if-none-match','if-modified-since','if-match','if-range','if-unmodified-since'}))


def freshness_decision(key, prior, *, request_id, current_grant_refs,
                       status=None, response_headers=(), validation_ref=None,
                        remaining_attempts=0, allow_stale=False, private_cache_reuse=False, validation_failed=False):
    """Bind a 304 validation to existing verified bytes; never clone a capture.

    ``prior`` references must already have been closure/byte-hash verified by the
    caller under current access. This function validates identity and decides
    use only; a truthy arbitrary ref is never a substitute for that verification.
    Current grant refs are validated scoped READ/REUSE decisions, not booleans.
    Private cache reuse additionally requires explicit installed policy; even
    when enabled it remains bound to this exact project/access representation.
    """
    if type(private_cache_reuse) is not bool:
        fail('INVALID_FRESHNESS_POLICY', 'Private cache reuse policy must be an explicit boolean.')
    if not strict_integer(remaining_attempts, 0, 3):
        fail('INVALID_ACQUISITION_ATTEMPT', 'Remaining attempts must fit the logical ceiling.')
    required = {'format', 'keySha256', 'projectId', 'accessScopeRef', 'exactAddressSha256',
                'method', 'bodySha256', 'language', 'region', 'varyRequestValues'}
    if not isinstance(key, dict) or set(key) != required:
        fail('INVALID_REPRESENTATION_KEY', 'Supply the complete versioned representation identity.')
    expected_key = representation_key(project_id=key['projectId'], access_scope_ref=key['accessScopeRef'],
        exact_address_sha256=key['exactAddressSha256'], method=key['method'], body_sha256=key['bodySha256'],
        language=key['language'], region=key['region'], vary_request_values=key['varyRequestValues'])
    if key != expected_key:
        fail('INVALID_REPRESENTATION_KEY', 'Representation key digest must match its full identity.')
    _grant_refs(current_grant_refs)
    base = {'format': 'M02_FRESHNESS_DECISION_V1', 'representationKeySha256': key['keySha256'],
            'disposition': 'GAP', 'code': None}
    if not current_grant_refs:
        return base | {'code': 'CURRENT_REUSE_ACCESS_REQUIRED'}
    if status == 200:
        return base | {'disposition': 'NEW_CAPTURE_REQUIRED', 'code': 'HTTP_200_ALWAYS_NEW_CAPTURE'}
    valid = bool(isinstance(prior, dict) and prior.get('representationKey') == key
                 and prior.get('captureRef') and prior.get('verifiedBytesRef')
                 and prior.get('acquiredAt') and prior.get('requestId'))
    controls, vary = _cache_headers(prior.get('responseHeaders', ())) if valid else (set(), set())
    new_controls, new_vary = _cache_headers(response_headers)
    blocked = not (cache_reuse_eligible(prior.get('responseHeaders',()),private_cache_reuse=private_cache_reuse)
                   and cache_reuse_eligible(response_headers,private_cache_reuse=private_cache_reuse)) or bool('no-store' in controls or '*' in vary or 'no-store' in new_controls or '*' in new_vary
                   or (not private_cache_reuse and 'private' in controls | new_controls))
    # A newly declared Vary dimension cannot be reconstructed from a key that
    # never recorded its original request value. Force a fresh body instead.
    vary_mismatch = bool((vary | new_vary) - set(key['varyRequestValues']))
    if status == 304:
        if not valid or blocked or vary_mismatch or (new_vary and new_vary != vary):
            code = 'PRIOR_REPRESENTATION_UNUSABLE' if not valid else 'CACHE_POLICY_OR_VARY_MISMATCH'
            return base | {'disposition': 'FULL_GET_REQUIRED' if remaining_attempts else 'GAP',
                           'code': code, 'consumeRemainingAttempt': bool(remaining_attempts)}
        if not validation_ref:
            return base | {'code': 'RETAINED_VALIDATION_EVENT_REQUIRED'}
        return base | {'disposition': 'USE_VALIDATED_PRIOR', 'code': 'HTTP_304_VALIDATION',
                       'priorCaptureRef': copy.deepcopy(prior['captureRef']),
                       'verifiedBytesRef': copy.deepcopy(prior['verifiedBytesRef']),
                       'validationRef': copy.deepcopy(validation_ref), 'acquiredAt': prior['acquiredAt'],
                       'currentGrantRefs': copy.deepcopy(list(current_grant_refs)),
                       'newBody': False, 'freshness': 'NETWORK_VALIDATED'}
    if status is None and not validation_failed:
        if valid and not blocked and not vary_mismatch and 'no-cache' not in controls and prior['requestId'] == request_id:
            return base | {'disposition': 'USE_VERIFIED_ORIGINAL', 'code': 'SAME_REQUEST_VERIFIED_CAPTURE',
                           'priorCaptureRef': copy.deepcopy(prior['captureRef']),
                           'verifiedBytesRef': copy.deepcopy(prior['verifiedBytesRef']),
                           'acquiredAt': prior['acquiredAt'], 'newBody': False}
        return base | {'disposition': 'NETWORK_VALIDATION_REQUIRED' if valid and not blocked and not vary_mismatch
                       else 'FULL_GET_REQUIRED', 'code': 'NEW_REQUEST_REQUIRES_NETWORK' if valid else 'NO_VERIFIED_PRIOR'}
    if valid and not blocked and not vary_mismatch and allow_stale:
        return base | {'disposition': 'STALE_PRIOR_ONLY', 'code': 'VALIDATION_FAILED',
                       'priorCaptureRef': copy.deepcopy(prior['captureRef']),
                       'verifiedBytesRef': copy.deepcopy(prior['verifiedBytesRef']),
                       'acquiredAt': prior['acquiredAt'], 'freshness': 'STALE_UNCERTAIN', 'newBody': False}
    return base | {'code': 'VALIDATION_FAILED'}


def acquisition_byte_cap(intended_material, limits, *, actual_material=None):
    """Streaming/expanded cap; an unexpected type cannot widen its allowance."""
    kinds = {'CATALOG_JSON': ('htmlBytes', 10 * 1024 ** 2), 'ITEM_JSON': ('htmlBytes', 10 * 1024 ** 2), 'HTML': ('htmlBytes', 10 * 1024 ** 2), 'SITEMAP': ('htmlBytes', 10 * 1024 ** 2),
             'ROBOTS': ('htmlBytes', 10 * 1024 ** 2), 'PDF': ('pdfBytes', 50 * 1024 ** 2),
             'IMAGE': ('imageBytes', 20 * 1024 ** 2)}
    def cap(kind):
        if kind not in kinds:
            fail('UNSUPPORTED_MATERIAL_CLASS', 'No streaming cap exists for this admitted type.')
        name, ceiling = kinds[kind]
        value = limits.get(name, ceiling)
        if not strict_integer(value, 1, ceiling):
            fail('INVALID_ACQUISITION_LIMIT', 'Streaming cap exceeds the agreed ceiling.')
        return value
    maximum = cap(intended_material)
    return min(maximum, cap(actual_material)) if actual_material else maximum
