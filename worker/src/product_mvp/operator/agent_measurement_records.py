"""Local-only worker intake for two-pass measurement reviews, with byte replay."""
from .agent_measurements import CHOICE, PREFIX, SHA, require
from .agent_measurement_review import choices_for, verify_retained
from .source_binding import digest

RECEIPT = 'LOCAL_AGENT_MEASUREMENT_V1'


def _identity(record):
    return {'format': RECEIPT, 'actorKind': 'AI_AGENT', 'recordSha256': digest(record),
            'projectId': record['payload']['projectId']}


def stage(store, record, *, authorized_project, approved_order_sha256=None, apply=False):
    """The local order digest is independent of any FINAL submission or vote."""
    from psycopg.types.json import Jsonb
    from .review import decorate
    from .store import _review_run_id
    from .workflow import lock

    run = record['payload']['runId']
    _review_run_id(run, 'run_id')
    order = record['order']
    require(approved_order_sha256 == (digest(order) if order is not None else None),
            'MEASUREMENT_ORDER_NOT_AUTHORIZED')
    with store.connect() as connection:
        repeatable = lock(connection, run)
        guard = store._final_base_guard(connection, run) if repeatable else None
        envelope = store._envelope(connection, run, **({'_base_guard': guard} if guard is not None else {}))
        store._require_current_member(connection, run, envelope, head=True, _base_guard=guard)
        base = decorate(envelope, store._events(connection, run))
        require(authorized_project and base['projectId'] == authorized_project
                and base.get('reportKind') != 'FINAL_REVIEW', 'MEASUREMENT_PROJECT_NOT_AUTHORIZED')
        result = verify_retained(base, record, store.reports.root.parent)
        identity, key = _identity(record), digest(record)
        receipt = {'record': record, 'requestId': result['requestId']}
        prior = connection.execute(
            'SELECT request_payload,receipt FROM operator_review_groups WHERE run_id=%s AND idempotency_key=%s',
            (run, key)).fetchone()
        if prior:
            require(prior[0] == identity and prior[1] == receipt, 'MEASUREMENT_RECEIPT_CHANGED')
        elif apply:
            connection.execute(
                'INSERT INTO operator_review_groups(run_id,idempotency_key,request_payload,receipt) VALUES (%s,%s,%s,%s)',
                (run, key, Jsonb(identity), Jsonb(receipt)))
        return {'requestId': result['requestId'], 'choices': choices_for(result),
                'idempotentReplay': bool(prior), 'recorded': bool(apply or prior)}


def load(connection, base, storage_root, choices):
    """A client may only point at an existing immutable receipt, never provide the data."""
    selected = [c for c in choices if c.get('kind') == CHOICE]
    if not selected:
        return {}
    refs = {c['requestId'] for c in selected}
    require(all(isinstance(k, str) and k.startswith(PREFIX) and SHA.fullmatch(k[len(PREFIX):])
                for k in refs))
    matches = connection.execute(
        """SELECT idempotency_key, request_payload, receipt FROM operator_review_groups
           WHERE run_id=%s AND request_payload->>'format'=%s AND receipt->>'requestId'=ANY(%s)""",
        (base['runId'], RECEIPT, sorted(refs)))
    verified = {}
    for key, identity, receipt in matches:
        record = receipt['record']
        require(_identity(record) == identity and identity['recordSha256'] == key
                and receipt['requestId'] == PREFIX + key and receipt['requestId'] in refs)
        result = verify_retained(base, record, storage_root)
        rid = record['payload']['rowId']
        expected = choices_for(result)
        supplied = sorted((c for c in selected if c['rowId'] == rid), key=lambda c: c['field'])
        require(rid not in verified and supplied == expected, 'MEASUREMENT_SELECTION_CHANGED')
        require(not result['omission'] or not any(c['rowId'] == rid and c['field'] == 'Specification'
                                                   for c in choices), 'SPECIFICATION_DISPOSITION_CHANGED')
        verified[rid] = result
    require({v['requestId'] for v in verified.values()} == refs, 'MEASUREMENT_RECEIPT_MISSING')
    return verified
