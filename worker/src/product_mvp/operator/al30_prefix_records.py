"""One verified retained Description receipt for the existing AL30 runtime."""
from hashlib import sha256

from product_mvp.collection.reviewed_description import replay_reviewed_description
from product_mvp.evidence.archive import ArchiveIntegrityError
from product_mvp.evidence.retained import resolve_retained_document
from product_mvp.inputs.al30_scope import PROJECT, RUN, prefix_scope
from product_mvp.operator.source_binding import digest


FORMAT = 'AL30_2003_DESCRIPTION_PREFIX_V1'
ROW = 'runtime-row-31'
CAPTURE = 'dc9953fdee004ceab5dcb776ac99496e85ab53977281836af123d28602cc880a'
URL = 'https://www.americanlube.com/item/2003/'
TEXT = '533725f5220915b532298ffae506627d4c28cdaff6e6049bd4e6e8deea00b191'
LOCATOR = 'm02_html_extract_v2; review=RAW_TEXT_REQUIRES_EDITORIAL_REVIEW'
HOLD = 'm02_html_extract_v2; review=HOLD:CAUSAL_LOCAL_REPAIR'
KEY = digest([FORMAT, PROJECT, RUN, ROW])


# Approval-Letter: 20261207-214303-ddcca4; specs/013 §4.2
_PREDECESSOR_RECEIPT = 'al30-prefix:fa5c147de1a097fbe4660c18b31ef35dc75658629489b39547cee83ea8624cb0'
_PREDECESSOR_RECEIPT_SHA = '81bcc42a9a01be06cfc80a6c617ed4c169644e3a5ccef1fd5c4511069f732d15'


def _materialize(envelope, root):
    report = envelope['report']
    scope = prefix_scope(envelope)
    if scope is None:
        return None
    project, run = scope
    rows = [r for r in report['rows'] if r['rowId'] == ROW]
    if len(rows) != 1 or envelope.get('_rowNotFoundAuthority', {}).get(ROW, {}).get('authorityCurrent') is not True:
        return None
    row = rows[0]
    if ((row.get('partNumber'), row.get('identityStatus'), row.get('rowRunStatus'), row.get('sourceSha256'))
            != ('2003', 'EXACT', 'SUCCEEDED', CAPTURE) or row.get('status') == 'HOLD'
            or envelope.get('currentContextSha256') != report.get('context', {}).get('sha256')):
        return None
    held = [f for f in row['fields'] if (f.get('name'), f.get('method'), f.get('sourceSha256'), f.get('sourceUrl'))
            == ('Description', HOLD, CAPTURE, URL)]
    if len(held) != 1:
        return None
    anchor = held[0]
    if digest(anchor) not in envelope.get('correctionVerifiedEvidence', {}).get(ROW, ()):
        return None
    try:
        prefix = replay_reviewed_description(resolve_retained_document(root, anchor))
    except (ArchiveIntegrityError, OSError, KeyError, TypeError, ValueError):
        return None
    if not prefix:
        return None
    text = prefix['rawText']
    locator = {key: prefix[key] for key in ('start', 'end', 'cutoff', 'nodeId')}
    if ((locator['start'], locator['end'], locator['cutoff']) != (32132, 32966, 33021)
            or (run != RUN and locator['nodeId'] != 406)
            or sha256(text.encode()).hexdigest() != TEXT):
        return None
    # Bind immutable source authority, not the mutable review-decision digest.
    # Approving this fact updates FINAL binding without invalidating its own receipt.
    record = {'projectId': project, 'runId': run, 'reviewRevision': envelope['revisionSha256'],
              'rowId': ROW, 'partNumber': '2003', 'sourceSha256': CAPTURE, 'sourceUrl': URL,
              'sourceAnchorSha256': digest(anchor), 'locator': locator, 'text': text, 'textSha256': TEXT}
    if run != RUN:
        record.update(predecessorReceiptId=_PREDECESSOR_RECEIPT, predecessorReceiptSha256=_PREDECESSOR_RECEIPT_SHA,
                      ownerAuthorization='20261207-214303-ddcca4')
    fact = {**anchor, 'value': text, 'excerpt': text, 'method': LOCATOR, 'reviewedPrefix': locator,
            'claimStatus': 'MISSING', 'claimScope': 'EXACT_VARIANT', 'reviewRequired': True}
    return record, fact


def _request_receipt(record):
    checksum = digest(record)
    return ({'format': FORMAT, 'recordSha256': checksum},
            {'requestId': 'al30-prefix:' + checksum, 'record': record})


def load_prefix(connection, envelope, root):
    scope = prefix_scope(envelope)
    if scope is None:
        return None
    project, run = scope
    key = KEY if run == RUN else digest([FORMAT, project, run, ROW])
    saved = connection.execute('SELECT request_payload,receipt FROM operator_review_groups WHERE run_id=%s AND idempotency_key=%s',
                               (run, key)).fetchone()
    if saved is None:
        return None
    derived = _materialize(envelope, root)
    if not derived or saved != _request_receipt(derived[0]):
        return None
    return derived[1]


def stage_prefix(store, expected_revision, *, run_id=RUN):
    """Stage only the checked prefix; ordinary review still decides applicability."""
    from psycopg.types.json import Jsonb
    from product_mvp.operator.workflow import lock

    with store.connect() as connection:
        lock(connection, run_id)
        envelope = store._envelope(connection, run_id)
        store._require_current_member(connection, run_id, envelope, head=True)
        if envelope['revisionSha256'] != expected_revision:
            raise ValueError('AL30_PREFIX_REVISION_CHANGED')
        derived = _materialize(envelope, store.reports.root.parent)
        if derived is None:
            raise ValueError('AL30_PREFIX_RETAINED_EVIDENCE_UNAVAILABLE')
        record, _ = derived
        request, receipt = _request_receipt(record)
        key = KEY if run_id == RUN else digest([FORMAT, record['projectId'], run_id, ROW])
        saved = connection.execute('SELECT request_payload,receipt FROM operator_review_groups WHERE run_id=%s AND idempotency_key=%s',
                                   (run_id, key)).fetchone()
        if saved is None:
            connection.execute('INSERT INTO operator_review_groups(run_id,idempotency_key,request_payload,receipt) VALUES (%s,%s,%s,%s)',
                               (run_id, key, Jsonb(request), Jsonb(receipt)))
        elif saved != (request, receipt):
            raise ValueError('AL30_PREFIX_RECEIPT_CHANGED')
        return {'state': 'STAGED', 'requestId': receipt['requestId'], 'idempotentReplay': saved is not None}
