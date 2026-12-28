"""Document accounting reconstruction and queries shared by both ledgers.

No execution/HTTP ledger import: this module cannot dispatch or release work.
"""
from .contracts import digest, fail, sha256, strict_integer
from .sources import text
from .document_plan import ROUTE_COSTS

RESOURCE_LOCK = 245020021
COUNTERS = ('digitalPageAttempts', 'heavyPageAttempts', 'ocrPageAttempts',
            'activeMilliseconds', 'peakMemoryBytes', 'temporaryBytes')
PAGE_LIMITS = ('rowDigitalPages', 'rowHeavyPages', 'rowOcrPages')
RESERVATION = 'M02_DOCUMENT_RESOURCE_RESERVATION_V1'
EVENT = 'M02_DOCUMENT_RESOURCE_EVENT_V1'


def corrupt():
    fail('CORRUPT_DOCUMENT_RESOURCE_LEDGER', 'Document resource history, bindings or projection failed reconstruction.', 503)


def counters(value):
    if not isinstance(value, dict) or set(value) != set(COUNTERS) or any(
            not strict_integer(value[k], 0, 2**63-1) for k in COUNTERS):
        fail('INVALID_DOCUMENT_RESOURCE_COUNTERS', 'Exact finite nonnegative measured counters are required.')
    return dict(value)


def route_allowance(operation, physical_pages, route):
    if operation == 'DOCUMENT_INVENTORY':
        if physical_pages != [] or route is not None:
            fail('INVALID_DOCUMENT_RESOURCE_ROUTE', 'Structural inventory has no page or route charge.')
        return (0, 0, 0)
    if (operation != 'DOCUMENT_PAGE' or not isinstance(physical_pages, list)
            or len(physical_pages) != 1 or not strict_integer(physical_pages[0], 1, 1_000_000)
            or not isinstance(route, str) or route not in ROUTE_COSTS):
        fail('INVALID_DOCUMENT_RESOURCE_ROUTE', 'A PAGE job reserves one physical page and an accepted route.')
    return ROUTE_COSTS[route]


def validate_measured_settlement(reservation, actual):
    """Pure exact-cost/overrun validation; never proves termination or writes SQL.

    The future settlement owner must verify parent-observed termination of the
    exact retained dispatch/run before using exact costs or releasing occupancy.
    Illegal counts remain in actual; conservative charges never clamp evidence.
    """
    actual = counters(actual)
    allowance = counters(reservation['allowance'])
    charges = {k: max(allowance[k], actual[k]) for k in COUNTERS}
    return {'actual': actual, 'charges': charges,
            'limitExceeded': any(actual[k] > allowance[k] for k in COUNTERS),
            'occupied': True, 'outcomeKnown': False}


def reconstruct(reservation, reservation_hash, index, events, bindings, head):
    """Rebuild one complete identity, chain, attribution and conservative head."""
    if (digest(reservation) != reservation_hash or reservation.get('format') != RESERVATION
            or any(reservation.get(k) != v or type(reservation.get(k)) is not type(v) for k, v in index.items())):
        corrupt()
    try:
        allowance = counters(reservation['allowance'])
        if (set(reservation) != {'format','projectId','reservationId','requestId','requestVersion',
                'attemptId','jobSha256','rowIds','operation','physicalPages','route','allowance',
                'usageTick','elapsedTick','clockPolicyVersion'}
                or not sha256(reservation['jobSha256'])
                or not strict_integer(reservation['requestVersion'],1)
                or not strict_integer(reservation['usageTick']) or not strict_integer(reservation['elapsedTick'])
                or reservation['clockPolicyVersion'] != 'M02_DURABLE_CLOCK_V1'
                or any(allowance[k] <= 0 for k in COUNTERS[3:])):
            corrupt()
        pages = route_allowance(reservation['operation'], reservation['physicalPages'], reservation['route'])
        if tuple(allowance[k] for k in COUNTERS[:3]) != pages:
            corrupt()
        expected_rows = {r: 1 for r in reservation['rowIds']}
        if (not expected_rows or sorted(expected_rows) != reservation['rowIds']
                or any(not text(r) for r in expected_rows)):
            corrupt()
        charges, state, previous, observation = allowance, 'RESERVED', None, None
        occupied, stop_ref, settlement = True, None, None
        for number, (sequence, body, body_hash) in enumerate(events, 1):
            if (sequence != number or digest(body) != body_hash or set(body) != {
                    'format','projectId','reservationId','sequence','previousSha256','kind','data'}
                    or body['format'] != EVENT or body['projectId'] != index['projectId']
                    or body['reservationId'] != index['reservationId']
                    or type(body['sequence']) is not int or body['sequence'] != sequence
                    or body['previousSha256'] != previous):
                corrupt()
            data = body['data']
            if number == 1:
                if body['kind'] != 'RESERVATION' or digest(data) != reservation_hash:
                    corrupt()
            elif body['kind'] == 'OBSERVATION':
                if (set(data) != {'actual','evidenceRefs'} or not isinstance(data['evidenceRefs'], list)
                        or not data['evidenceRefs'] or any(not text(r, 512) for r in data['evidenceRefs'])):
                    corrupt()
                actual = counters(data['actual'])
                if settlement is not None:
                    corrupt()
                if observation and any(actual[k] < observation[k] for k in COUNTERS):
                    corrupt()
                observation = actual
                charges = validate_measured_settlement(reservation, actual)['charges']
                state = 'UNKNOWN'
            elif body['kind'] == 'PHYSICAL_STOP':
                if (set(data) != {'stopRef'} or not occupied or not isinstance(data['stopRef'],dict)
                        or set(data['stopRef']) != {'id','sha256'}
                        or not text(data['stopRef']['id']) or not sha256(data['stopRef']['sha256'])):
                    corrupt()
                occupied, stop_ref = False, data['stopRef']
            elif body['kind'] == 'SETTLEMENT':
                if (set(data) != {'actual','evidenceRefs','stopRef','completionRef','accountingRef'}
                        or occupied or settlement is not None or data['stopRef'] != stop_ref
                        or not isinstance(data['evidenceRefs'],list) or not data['evidenceRefs']
                        or any(not text(r,512) for r in data['evidenceRefs'])):
                    corrupt()
                for key in ('completionRef','accountingRef'):
                    ref=data[key]
                    if not isinstance(ref,dict) or set(ref)!={'id','sha256'} or not text(ref['id']) or not sha256(ref['sha256']):
                        corrupt()
                actual=counters(data['actual'])
                if observation and any(actual[k]<observation[k] for k in COUNTERS):
                    corrupt()
                observation,charges,state,settlement=actual,actual,'SETTLED',data
            elif body['kind'] == 'ATTACHMENT':
                if (set(data) != {'rowId','attributedCharges','elapsedTick'} or not text(data['rowId'])
                        or data['rowId'] in expected_rows or digest(data['attributedCharges']) != digest(charges)
                        or not strict_integer(data['elapsedTick'])):
                    corrupt()
                expected_rows[data['rowId']] = sequence
            else:
                corrupt()
            previous = body_hash
        # JSON identity distinguishes true / 1 / 1.0; Python equality does not.
        if (not events or bindings != expected_rows or digest(head) != digest({
                'sequence':len(events),'eventSha256':previous,'state':state,'charges':charges,'occupied':occupied})):
            corrupt()
        physical={k:(max(allowance[k],observation[k] if observation else 0) if occupied else 0)
                  for k in ('peakMemoryBytes','temporaryBytes')}
        physical['heavyJobs']=int(occupied and bool(allowance['heavyPageAttempts']))
        return {'reservation':reservation,'charges':charges,'occupied':occupied,'rows':expected_rows,
                'physicalHolds':physical,'stopRef':stop_ref,'settlement':settlement,
                'head':head,'actual':observation,'overrun':any(charges[k]>allowance[k] for k in COUNTERS)}
    except (KeyError, TypeError, ValueError):
        corrupt()


def verified_records(connection):
    """All retained document occupancy participates, across projects/restarts.

    The global advisory lock serializes reconstruction and admission. No
    rolling expiry applies to these still unresolved document reservations.
    """
    connection.execute('SELECT pg_advisory_xact_lock(%s)', (RESOURCE_LOCK,))
    records = []
    for project, rid, request, version, attempt, job, body, body_hash in connection.execute('''
        SELECT project_id,reservation_id,request_id,request_version,attempt_id,job_sha256,body,body_sha256
        FROM m02_document_resource_reservations ORDER BY project_id,reservation_id''').fetchall():
        events = connection.execute('''SELECT sequence,body,body_sha256 FROM m02_document_resource_events
            WHERE project_id=%s AND reservation_id=%s ORDER BY sequence''',(project,rid)).fetchall()
        rows = connection.execute('''SELECT row_id,event_sequence FROM m02_document_resource_rows
            WHERE project_id=%s AND reservation_id=%s''',(project,rid)).fetchall()
        head = connection.execute('''SELECT sequence,event_sha256,state,charges,occupied
            FROM m02_document_resource_heads WHERE project_id=%s AND reservation_id=%s FOR UPDATE''',(project,rid)).fetchone()
        if not head:
            corrupt()
        index = {'projectId':project,'reservationId':str(rid),'requestId':str(request),
                 'requestVersion':version,'attemptId':str(attempt),'jobSha256':job}
        records.append(reconstruct(body,body_hash,index,events,dict(rows),dict(zip(
            ('sequence','eventSha256','state','charges','occupied'),head))))
    return records

def row_usage(connection, params, row_id):
    records = verified_records(connection)
    selected = [r for r in records if belongs(r, params) and row_id in r['rows']]
    return {k:sum(r['charges'][k] for r in selected) for k in COUNTERS} | {
        'occupied':sum(r['occupied'] for r in selected)}

def belongs(record, params):
    r = record['reservation']
    return (r['projectId'],r['requestId'],r['requestVersion']) == (params[0],str(params[1]),params[2])

def assert_no_overrun(connection, params):
    if any(r['overrun'] for r in verified_records(connection) if belongs(r,params)):
        fail('RESOURCE_OVERRUN_RECONCILIATION_REQUIRED', 'Document overrun must be reconciled before dependent work.',409)
