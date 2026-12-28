"""Current H3 waiting diagnostics, outside immutable row evidence and hashes."""
from product_mvp.collection import origin_circuit
from product_mvp.collection.contracts import digest, fail, strict_integer
from product_mvp.collection.http_transport import TransportError
from product_mvp.collection.search.examination import public_display

CODES = frozenset({'ORIGIN_SUSPENDED', 'RATE_LIMITED'})
MAX_PUBLIC_MILLISECONDS = 2**53 - 1


def _corrupt():
    fail('CORRUPT_ORIGIN_CIRCUIT', 'Current origin waiting diagnostics failed integrity.', 503)


def _target_origin(connection, authority, work):
    request = authority['request']
    params = (authority['projectId'], request['requestId'], request['requestVersion'], work['workId'])
    row = connection.execute('''SELECT h.body,h.body_sha256,m02_http_json_sha256(h.body),
        e.body,e.body_sha256,m02_http_json_sha256(e.body)
        FROM m02_acquisition_heads h LEFT JOIN m02_acquisition_events e
        ON e.project_id=h.project_id AND e.request_id=h.request_id AND e.request_version=h.request_version
        AND e.work_id=h.work_id AND e.sequence=h.sequence
        WHERE h.project_id=%s AND h.request_id=%s AND h.request_version=%s AND h.work_id=%s''', params).fetchone()
    definition = work['body']
    target = {}
    if row:
        if (not isinstance(row[0], dict) or digest(row[0]) != row[1] or row[1] != row[2]
                or row[0] != row[3] or row[1] != row[4] or row[4] != row[5]
                or not isinstance(row[0].get('target', {}), dict)):
            _corrupt()
        # A scheduled retry returns to its original definition, as in dispatch_target.
        if row[0].get('state') != 'WAITING_RETRY':
            target = row[0].get('target', {})
    try:
        return origin_circuit.canonical_origin({**definition, **target}['origin'])
    except (KeyError, TypeError, ValueError, TransportError):
        _corrupt()


def _waiting(connection, authority, tick):
    related = {binding['workId'] for binding in authority.get('bindings', [])
               if binding.get('rowId') == authority.get('m01RowId')}
    for work in authority.get('work', []):
        if (work.get('workId') not in related or work.get('state') != 'WAITING_DEPENDENCY'
                or work.get('reason') not in CODES):
            continue
        event = next((event for event in reversed(authority.get('events', []))
                      if event.get('workId') == work['workId'] and event.get('kind') == 'HTTP_WAITING'), None)
        if event is None:
            continue  # Older non-H3 waiting records have no current H3 diagnostic.
        body = event.get('body', {})
        ref = body.get('originCircuit')
        if ref is None:
            continue
        if (body.get('code') != work['reason'] or not isinstance(ref, dict)
                or set(ref) != {'origin', 'revision', 'blockedUntilTick'}
                or not strict_integer(ref.get('revision'), 1)
                or not strict_integer(ref.get('blockedUntilTick'))):
            _corrupt()
        origin = _target_origin(connection, authority, work)
        if ref.get('origin') != origin:
            _corrupt()
        recorded = origin_circuit._select(connection, 'origin=%s AND revision=%s', (origin, ref['revision']))
        if (recorded is None or recorded['state']['blockedUntilTick'] != ref['blockedUntilTick']
                or (body['code'] == 'ORIGIN_SUSPENDED' and not recorded['state']['suspended'])
                or (body['code'] == 'RATE_LIMITED' and recorded['state']['suspended'])):
            _corrupt()
        try:
            origin_circuit.read_check(connection, origin, tick)
        except origin_circuit.OriginCircuitBlocked as blocked:
            remaining = blocked.details.get('retryAfterMilliseconds')
            result = {'code': blocked.code, 'status': 'BLOCKED', 'absencePower': 'NONE'}
            if strict_integer(remaining):
                result['retryAfterMilliseconds'] = min(remaining, MAX_PUBLIC_MILLISECONDS)
            yield public_display(result)


def project(connection, report, authorities):
    """Use the caller's guarded read snapshot; never sample a new clock or write."""
    if report.get('currentAuthority') is not True or not isinstance(authorities, dict):
        return
    tick = None
    for row in report.get('rows', []):
        authority = authorities.get(row['rowId'])
        if (not isinstance(authority, dict)
                or any(authority.get(key) is not True for key in ('current', 'scopeVerified', 'authorityCurrent'))
                or authority.get('integrityReason')
                or report.get('adapterRunId') != authority.get('runtimeRunId')
                or row['rowId'] != authority.get('runtimeRowId')
                or row.get('bridge') != authority.get('bridge')):
            continue
        related = {binding['workId'] for binding in authority.get('bindings', [])
                   if binding.get('rowId') == authority.get('m01RowId')}
        if not any(work.get('workId') in related and work.get('state') == 'WAITING_DEPENDENCY'
                   and work.get('reason') in CODES for work in authority.get('work', [])):
            continue
        if tick is None:
            clock = connection.execute('SELECT usage_tick_ms,policy_version FROM m02_http_clock_head WHERE singleton').fetchone()
            if not clock or not strict_integer(clock[0]) or clock[1] != 'M02_DURABLE_CLOCK_V1':
                _corrupt()
            tick = clock[0]
        values = list(_waiting(connection, authority, tick))
        if values:
            # A permanent hold is the stronger current operating constraint.
            row['examination'] = next((value for value in values if value['code'] == 'ORIGIN_SUSPENDED'), values[0])
