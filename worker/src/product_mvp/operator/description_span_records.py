"""Append-only local records for independently reviewed Description spans."""
from product_mvp.operator.description_spans import FORMAT, PREFIX, checked_record
from product_mvp.operator.source_binding import digest


def stage_span_set(store, payload, *, actor, authorized_project, pass_bytes, pass_sha256):
    """Append an exact two-pass set through a trusted local runner only."""
    from psycopg.types.json import Jsonb
    from product_mvp.operator.review import decorate
    from product_mvp.operator.workflow import lock

    run = payload['runId']
    with store.connect() as connection:
        lock(connection, run)
        envelope = store._envelope(connection, run)
        store._require_current_member(connection, run, envelope, head=True)
        base = decorate(envelope, store._events(connection, run))
        record = checked_record(base, payload, store.reports.root.parent, actor=actor,
            authorized_project=authorized_project, pass_bytes=pass_bytes, pass_sha256=pass_sha256)
        key = digest(record)
        reference = PREFIX + key
        identity = {'format': FORMAT, 'recordSha256': key}
        receipt = {'record': record, 'requestId': reference}
        prior = connection.execute(
            'SELECT request_payload,receipt FROM operator_review_groups WHERE run_id=%s AND idempotency_key=%s',
            (run, key)).fetchone()
        if prior is None:
            connection.execute(
                'INSERT INTO operator_review_groups(run_id,idempotency_key,request_payload,receipt) VALUES (%s,%s,%s,%s)',
                (run, key, Jsonb(identity), Jsonb(receipt)))
        elif prior != (identity, receipt):
            raise ValueError('SPAN_REVIEW_RECORD_CHANGED')
        return reference


def load_records(connection, run):
    rows = connection.execute(
        "SELECT request_payload,receipt FROM operator_review_groups WHERE run_id=%s AND request_payload->>'format'=%s ORDER BY id",
        (run, FORMAT)).fetchall()
    records = []
    for request, receipt in rows:
        record = receipt.get('record') or {}
        if (request != {'format': FORMAT, 'recordSha256': digest(record)}
                or receipt != {'record': record, 'requestId': PREFIX + digest(record)}):
            raise ValueError('SPAN_REVIEW_RECORD_CHANGED')
        records.append(record)
    return records
