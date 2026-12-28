"""Installation-wide exact HTTPS origin circuit.

The caller holds the installation ledger lock for check/record and commits a
record with the immutable dispatch result. HTTP never runs under this lock.
Admin authorization belongs to the installed administration entry point.
"""
from __future__ import annotations

from urllib.parse import urlsplit
from uuid import UUID

from psycopg.types.json import Jsonb

from .contracts import CollectionError, digest, fail, sha256, strict_integer
from .http_transport import TransportError, validate_url

FORMAT = 'M02_HTTP_ORIGIN_CIRCUIT_V1'
TABLE = 'm02_http_origin_circuit_events'
MINUTE = 60_000
HOUR = 60 * MINUTE
DAY = 24 * HOUR
KINDS = frozenset({'DENIAL', 'RATE_LIMIT', 'RESET_STREAK', 'ADMIN_RESUME'})
STATE_KEYS = frozenset({'strikes', 'streakStartedTick', 'last429Tick', 'blockedUntilTick', 'suspended'})
BODY_KEYS = frozenset({'format', 'origin', 'revision', 'kind', 'usageTick', 'previousSha256',
                       'state', 'provenance', 'command', 'retryAfterMilliseconds'})


class OriginCircuitBlocked(CollectionError):
    """Only an intact, currently closed origin; other failures must propagate."""


def _corrupt():
    fail('CORRUPT_ORIGIN_CIRCUIT', 'Origin circuit history requires integrity reconciliation.', 503)


def canonical_origin(url):
    checked = validate_url(url)
    return 'https://' + urlsplit(checked.exact_url).netloc


def classify(response, failure_code):
    """Only audited positive signals count; generic transport errors are neutral."""
    if failure_code == 'TLS_CERTIFICATE_VERIFICATION_FAILED':
        return 'DENIAL'
    if failure_code or not isinstance(response, dict):
        return None
    status = response.get('status')
    if type(status) is not int or not 200 <= status <= 599:
        return None
    if status == 429:
        return 'RATE_LIMIT'
    if status == 403:
        return 'DENIAL'
    if status >= 500:
        return None
    if response.get('materialStatus') == 'CHALLENGE' or response.get('challengeDetected') is True:
        return 'DENIAL'
    if 200 <= status < 400 or status in {404, 410}:
        return 'RESET_STREAK'
    return None


def empty_state():
    return {'strikes': 0, 'streakStartedTick': None, 'last429Tick': None,
            'blockedUntilTick': 0, 'suspended': False}


def _valid_state(state, tick):
    return (isinstance(state, dict) and set(state) == STATE_KEYS
        and strict_integer(state['strikes'], 0, 3)
        and type(state['suspended']) is bool
        and strict_integer(state['blockedUntilTick'])
        and (state['last429Tick'] is None or strict_integer(state['last429Tick'], 0, tick))
        and ((state['strikes'] == 0 and state['streakStartedTick'] is None)
             or (state['strikes'] > 0 and strict_integer(state['streakStartedTick'], 0, tick)))
        and (not state['suspended'] or state['strikes'] == 3)
        and (state['strikes'] != 3 or state['suspended']))


def transition(state, kind, usage_tick, retry_after_ms=0):
    if (not strict_integer(usage_tick) or not strict_integer(retry_after_ms)
            or not _valid_state(state, usage_tick)
            or (kind is not None and (not isinstance(kind, str) or kind not in KINDS))):
        _corrupt()
    after = dict(state)
    if kind is None:
        return None
    if kind == 'DENIAL':
        if state['suspended']:
            return None
        if state['strikes'] == 0 or usage_tick - state['streakStartedTick'] >= 10 * MINUTE:
            after.update(strikes=1, streakStartedTick=usage_tick)
        else:
            after['strikes'] += 1
        after['suspended'] = after['strikes'] == 3
    elif kind == 'RESET_STREAK':
        if state['suspended'] or state['strikes'] == 0:
            return None
        after.update(strikes=0, streakStartedTick=None)
    elif kind == 'RATE_LIMIT':
        repeated = state['last429Tick'] is not None and usage_tick - state['last429Tick'] < DAY
        until = usage_tick + max(DAY if repeated else HOUR, retry_after_ms)
        if not strict_integer(until):
            _corrupt()
        after.update(last429Tick=usage_tick, blockedUntilTick=max(state['blockedUntilTick'], until))
    elif kind == 'ADMIN_RESUME':
        if not state['suspended']:
            return None
        after.update(suspended=False, strikes=0, streakStartedTick=None)
    return after


def _uuid(value):
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        _corrupt()


def _result(connection, project_id, dispatch_id, expected_origin):
    row = connection.execute('''SELECT r.body,r.body_sha256,m02_http_json_sha256(r.body),
        d.body,d.body_sha256,m02_http_json_sha256(d.body)
        FROM m02_http_dispatch_results r JOIN m02_http_dispatches d
        ON d.project_id=r.project_id AND d.dispatch_id=r.dispatch_id
        WHERE r.project_id=%s AND r.dispatch_id=%s''',
        (project_id, dispatch_id)).fetchone()
    if (not row or not isinstance(row[0], dict) or digest(row[0]) != row[1]
            or row[2] != row[1] or row[0].get('dispatchId') != str(dispatch_id)
            or not isinstance(row[3], dict) or digest(row[3]) != row[4] or row[4] != row[5]
            or row[3].get('projectId') != project_id or row[3].get('dispatchId') != str(dispatch_id)
            or not isinstance(row[3].get('work'), dict)
            or not isinstance(row[3].get('acquisitionTarget', {}), dict)):
        _corrupt()
    target = {**row[3]['work'], **row[3].get('acquisitionTarget', {})}
    try:
        if canonical_origin(target.get('origin')) != expected_origin:
            _corrupt()
    except (ValueError, TypeError, TransportError):
        _corrupt()
    return row[0], row[1]


def _ordinary_kind(result):
    reasons = result.get('reasonCodes')
    if not isinstance(reasons, list) or any(not isinstance(reason, str) for reason in reasons):
        _corrupt()
    if 'TLS_CERTIFICATE_VERIFICATION_FAILED' in reasons:
        return 'DENIAL'
    retained = result.get('result')
    response = retained.get('response') if isinstance(retained, dict) else None
    return classify(response if result.get('admitted') is True and not reasons else None, None)


def _validate_observation(result, kind, retry_after_ms):
    if _ordinary_kind(result) != kind:
        _corrupt()
    if kind == 'RATE_LIMIT':
        retry = result.get('retryAfter')
        if (not isinstance(retry, dict) or retry.get('requiresReconciliation') is not False
                or not strict_integer(retry.get('delayMilliseconds'))
                or retry['delayMilliseconds'] != retry_after_ms):
            _corrupt()


def _recovery_proof(connection, project_id, dispatch_id, proof_sha256, kind):
    if not sha256(proof_sha256):
        _corrupt()
    row = connection.execute("""SELECT kind,body,body_sha256,m02_http_json_sha256(body)
        FROM m02_supervisor_receipts WHERE project_id=%s AND dispatch_id=%s
        AND body->'evidence'->>'envelopeSha256'=%s
        AND (kind='RECOVERED_SETTLEMENT' OR (kind='COMPLETION_VERIFIED' AND body->'evidence' ? 'failureCode'))
        ORDER BY receipt_id LIMIT 1""", (project_id, dispatch_id, proof_sha256)).fetchone()
    if not row:
        _corrupt()
    receipt_kind, body, body_hash, sql_hash = row
    if (not isinstance(body, dict) or digest(body) != body_hash or body_hash != sql_hash
            or body.get('format') != 'M02_SUPERVISOR_RECEIPT_V1'
            or body.get('projectId') != project_id or body.get('dispatchId') != str(dispatch_id)
            or body.get('kind') != receipt_kind or not isinstance(body.get('evidence'), dict)
            or body['evidence'].get('envelopeSha256') != proof_sha256):
        _corrupt()
    evidence = body['evidence']
    if receipt_kind == 'COMPLETION_VERIFIED':
        if (kind != 'DENIAL' or set(evidence) != {'envelopeSha256', 'failureCode'}
                or evidence['failureCode'] != 'TLS_CERTIFICATE_VERIFICATION_FAILED'):
            _corrupt()
        return
    settlement = evidence.get('settlement')
    if (not isinstance(settlement, dict) or settlement.get('outcomeKnown') is not True
            or not isinstance(settlement.get('evidenceRefs'), list)
            or 'verified-completion:' + proof_sha256 not in settlement['evidenceRefs']):
        _corrupt()

def _validate(connection, row):
    # origin/revision/kind/tick/project/dispatch/command/body/hash/sql-hash
    origin, revision, kind, tick, project_id, dispatch_id, command_id, body, body_hash, sql_hash = row
    if (not isinstance(body, dict) or set(body) != BODY_KEYS or body.get('format') != FORMAT
            or not strict_integer(revision, 1) or kind not in KINDS or not strict_integer(tick)
            or body.get('origin') != origin or canonical_origin(origin) != origin
            or body.get('revision') != revision or type(body['revision']) is not int
            or body.get('kind') != kind or body.get('usageTick') != tick
            or type(body['usageTick']) is not int or not _valid_state(body.get('state'), tick)
            or not strict_integer(body.get('retryAfterMilliseconds'))
            or not sha256(body_hash) or digest(body) != body_hash or sql_hash != body_hash
            or (revision == 1 and body.get('previousSha256') is not None)
            or (revision > 1 and not sha256(body.get('previousSha256')))):
        _corrupt()
    if revision > 1:
        previous = connection.execute('SELECT body_sha256 FROM ' + TABLE + ' WHERE origin=%s AND revision=%s',
                                      (origin, revision - 1)).fetchone()
        if not previous or previous[0] != body['previousSha256']:
            _corrupt()
    if kind == 'ADMIN_RESUME':
        command = body['command']
        if (project_id is not None or dispatch_id is not None or command_id is None
                or body['provenance'] is not None or not isinstance(command, dict)
                or set(command) != {'commandId', 'expectedRevision', 'evidenceRef'}
                or command['commandId'] != str(command_id)
                or not strict_integer(command['expectedRevision'])
                or command['expectedRevision'] != revision - 1
                or not isinstance(command['evidenceRef'], str) or not command['evidenceRef'].strip()
                or len(command['evidenceRef']) > 2048 or body['state']['suspended']):
            _corrupt()
    else:
        proof = body['provenance']
        if (project_id is None or dispatch_id is None or command_id is not None or body['command'] is not None
                or not isinstance(proof, dict)
                or set(proof) != {'projectId', 'dispatchId', 'resultSha256', 'recoveryEnvelopeSha256'}
                or proof['projectId'] != project_id or proof['dispatchId'] != str(dispatch_id)
                or not sha256(proof['resultSha256'])):
            _corrupt()
        result, result_hash = _result(connection, project_id, dispatch_id, origin)
        if result_hash != proof['resultSha256']:
            _corrupt()
        if proof['recoveryEnvelopeSha256'] is not None:
            _recovery_proof(connection, project_id, dispatch_id, proof['recoveryEnvelopeSha256'], kind)
        else:
            _validate_observation(result, kind, body['retryAfterMilliseconds'])
    return body


def _select(connection, where, params, *, latest=False):
    row = connection.execute('''SELECT origin,revision,kind,usage_tick_ms,project_id,dispatch_id,
        command_id,body,body_sha256,m02_http_json_sha256(body) FROM ''' + TABLE +
        ' WHERE ' + where + (' ORDER BY revision DESC LIMIT 1' if latest else ''), params).fetchone()
    if row:
        try:
            return _validate(connection, row)
        except (ValueError, TypeError, KeyError, OverflowError, TransportError) as error:
            if getattr(error, 'code', None) == 'CORRUPT_ORIGIN_CIRCUIT':
                raise
            _corrupt()
    return None


def _head(connection, origin):
    return _select(connection, 'origin=%s', (origin,), latest=True)


def needs_reset(connection, origin):
    head = _head(connection, canonical_origin(origin))
    return bool(head and head['state']['strikes'] > 0 and not head['state']['suspended'])


def _check_head(head, usage_tick):
    if not head:
        return None
    if usage_tick < head['usageTick']:
        _corrupt()
    state = head['state']
    if state['suspended']:
        raise OriginCircuitBlocked('ORIGIN_SUSPENDED', 'Origin is suspended pending administrator review.', 409,
             origin=head['origin'], revision=head['revision'], blockedUntilTick=state['blockedUntilTick'],
             retryAfterMilliseconds=max(0, state['blockedUntilTick'] - usage_tick))
    if usage_tick < state['blockedUntilTick']:
        raise OriginCircuitBlocked('RATE_LIMITED', 'Origin cooldown remains active.', 409,
             origin=head['origin'], revision=head['revision'], blockedUntilTick=state['blockedUntilTick'],
             retryAfterMilliseconds=state['blockedUntilTick'] - usage_tick)
    return None


def check(connection, origin, usage_tick):
    if not strict_integer(usage_tick):
        _corrupt()
    return _check_head(_head(connection, canonical_origin(origin)), usage_tick)


def read_check(connection, origin, usage_tick):
    """Evaluate a verified head for display, including a concurrently committed newer tick."""
    if not strict_integer(usage_tick):
        _corrupt()
    head = _head(connection, canonical_origin(origin))
    return _check_head(head, max(usage_tick, head['usageTick']) if head else usage_tick)


def scan_hint(connection, origin):
    """Deny-only scheduling hint. An uncertain expiry always goes to dispatch."""
    from .ledger import CLOCK_TOLERANCE_MS

    head = _head(connection, canonical_origin(origin))
    if not head:
        return None
    tick = head['usageTick']
    state = head['state']
    if not state['suspended']:
        if tick >= state['blockedUntilTick']:
            return None
        clock = connection.execute("""SELECT usage_tick_ms,
            floor(EXTRACT(EPOCH FROM clock_timestamp()-last_wall_sample)*1000)::bigint
            FROM m02_http_clock_head WHERE singleton AND policy_version='M02_DURABLE_CLOCK_V1'""").fetchone()
        if not clock or not strict_integer(clock[0], tick) or not strict_integer(clock[1]):
            return None
        # A valid next sample cannot advance faster than wall time plus the
        # ledger tolerance. Near the boundary, use the authoritative gate.
        tick = clock[0] + clock[1] + CLOCK_TOLERANCE_MS
    try:
        return _check_head(head, tick)
    except OriginCircuitBlocked as blocked:
        return blocked


def _append(connection, origin, head, kind, tick, state, *, provenance=None, command=None, retry_after_ms=0):
    body = {'format': FORMAT, 'origin': origin, 'revision': head['revision'] + 1 if head else 1,
            'kind': kind, 'usageTick': tick, 'previousSha256': digest(head) if head else None,
            'state': state, 'provenance': provenance, 'command': command,
            'retryAfterMilliseconds': retry_after_ms}
    connection.execute('''INSERT INTO m02_http_origin_circuit_events
        (origin,revision,kind,usage_tick_ms,project_id,dispatch_id,command_id,body,body_sha256)
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
        (origin, body['revision'], kind, tick, provenance['projectId'] if provenance else None,
         provenance['dispatchId'] if provenance else None, command['commandId'] if command else None,
         Jsonb(body), digest(body)))
    return body


def record(connection, origin, usage_tick, project_id, dispatch_id, kind, retry_after_ms=0, proof_sha256=None):
    """Append at most once per immutable physical result under caller's lock."""
    origin = canonical_origin(origin)
    dispatch_id = _uuid(dispatch_id)
    if (not strict_integer(usage_tick) or not strict_integer(retry_after_ms)
            or kind == 'ADMIN_RESUME'
            or (kind is not None and (not isinstance(kind, str) or kind not in KINDS))):
        _corrupt()
    result, result_hash = _result(connection, project_id, dispatch_id, origin)
    if proof_sha256 is not None:
        _recovery_proof(connection, project_id, dispatch_id, proof_sha256, kind)
    else:
        _validate_observation(result, kind, retry_after_ms)
    prior = _select(connection, 'project_id=%s AND dispatch_id=%s', (project_id, dispatch_id))
    if prior:
        if (prior['origin'] != origin or prior['kind'] != kind
                or prior['retryAfterMilliseconds'] != retry_after_ms
                or prior['provenance']['recoveryEnvelopeSha256'] != proof_sha256):
            _corrupt()
        return prior
    head = _head(connection, origin)
    if head and usage_tick < head['usageTick']:
        _corrupt()
    state = head['state'] if head else empty_state()
    after = transition(state, kind, usage_tick, retry_after_ms)
    if after is None:
        return None
    return _append(connection, origin, head, kind, usage_tick, after,
        provenance={'projectId': project_id, 'dispatchId': dispatch_id, 'resultSha256': result_hash,
                    'recoveryEnvelopeSha256': proof_sha256},
        retry_after_ms=retry_after_ms)


def resume(connection, origin, expected_revision, command_id, evidence_ref, *, clock):
    """Installed admin only; lock, historical replay, verified clock, append."""
    from .admin import require_administrator
    from .ledger import ResourceLedger
    require_administrator(connection)
    origin = canonical_origin(origin)
    command_id = _uuid(command_id)
    if (not strict_integer(expected_revision) or not isinstance(evidence_ref, str)
            or not evidence_ref.strip() or len(evidence_ref) > 2048):
        fail('INVALID_ORIGIN_CIRCUIT_COMMAND', 'Revision and review evidence are required.')
    ledger = ResourceLedger()
    ledger._lock(connection)
    command = {'commandId': command_id, 'expectedRevision': expected_revision, 'evidenceRef': evidence_ref}
    prior = _select(connection, 'command_id=%s', (command_id,))
    if prior:
        if prior['origin'] != origin or prior['command'] != command:
            fail('ORIGIN_CIRCUIT_COMMAND_CONFLICT', 'Command identity has a different payload.', 409)
        return prior
    head = _head(connection, origin)
    if (head['revision'] if head else 0) != expected_revision:
        fail('ORIGIN_CIRCUIT_REVISION_MISMATCH', 'Origin circuit revision changed.', 409)
    if not head or not head['state']['suspended']:
        fail('ORIGIN_NOT_SUSPENDED', 'Only a permanent origin suspension can be resumed.', 409)
    tick = ledger.sample_clock(connection, clock)['usageTick']
    if tick < head['usageTick']:
        _corrupt()
    after = transition(head['state'], 'ADMIN_RESUME', tick)
    return _append(connection, origin, head, 'ADMIN_RESUME', tick, after, command=command)
