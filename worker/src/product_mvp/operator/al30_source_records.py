"""Locally stage the 19 reviewed AL30 measurements backed by retained bytes."""

from hashlib import sha256
import json
import re

from product_mvp.evidence.archive import ArchiveIntegrityError, SourceArchive
from product_mvp.evidence.retained import MAX_RETAINED_BYTES
from product_mvp.fields.measurements.policy import FIELDS, parse_quantity, rounded
from product_mvp.inputs.al30_scope import PROJECT, RUN, in_al30_scope, is_729_handoff
from product_mvp.operator.source_binding import binding, digest


RECEIPT = 'LOCAL_AL30_RETAINED_SOURCE_V1'
PROOF_SHA = 'ee0e9efc0be4de914d8521656190e7cf0fde99cb568d3303e10563626604e9cd'
LETTER = '20261205-135444-c7b4b5'
# Approval-Letter: 20261207-214303-ddcca4; specs/013 §4.2
_HANDOFF_SHA = 'a0adffbdefc6261e33e470c92eaeee84d5b9867b3efbb4862efd0bf51528fad2'
_HANDOFF_LETTER = '20261207-214303-ddcca4'
REFERENCE = re.compile(r'al30-source:[0-9a-f]{64}\Z')


def _validated_source(root, row, cell):
    field = cell['field']
    if (field not in FIELDS or row.get('identityStatus') != 'EXACT' or row.get('status') in {'HOLD','STOPPED','REJECTED'}
            or (cell['rowId'],cell['partNumber']) != (row['rowId'],row['partNumber'])):
        raise ValueError('AL30_MEASUREMENT_SCOPE_MISMATCH')
    original = cell['sourceQuantity']
    normalized = parse_quantity('',re.sub(r'^(\d+)-(\d+/\d+)( in)$',r'\1 \2\3',original))
    if (not normalized or normalized['unit'] != cell['unit']
            or rounded(field, normalized['value']) != rounded(field, cell['value'])):
        raise ValueError('AL30_MEASUREMENT_CONVERSION_MISMATCH')
    url, source_sha, capture = cell['sourceUrl'], cell['sourceSha256'], cell['captureRef']
    pdf = cell['captureMediaType'] == 'application/pdf'
    if pdf:
        linked = any(asset.get('sourceUrl') == url and asset.get('sha256') == source_sha
                     and asset.get('mimeType') == 'application/pdf' and asset.get('validationStatus') == 'VALID'
                     for asset in row.get('assets',()))
    else:
        linked = row.get('sourceSha256') == source_sha and any(
            fact.get('name') == 'Name' and fact.get('sourceUrl') == url and fact.get('sourceSha256') == source_sha
            and (fact.get('sourceCapture') or {}).get('archiveManifest') == capture for fact in row.get('fields',()))
    if not linked:
        raise ValueError('AL30_MEASUREMENT_CAPTURE_NOT_CURRENT')
    try:
        archive = SourceArchive(root/('media/merrill-runtime' if pdf else 'raw/merrill-runtime'))
        document = archive.read(capture, max_bytes=MAX_RETAINED_BYTES)
    except (ArchiveIntegrityError, OSError) as error:
        raise ValueError('AL30_MEASUREMENT_BYTES_UNAVAILABLE') from error
    if (document.status_code != 200 or document.sha256 != source_sha or document.final_url != url
            or document.content_type != cell['captureMediaType']):
        raise ValueError('AL30_MEASUREMENT_CAPTURE_MISMATCH')
    return cell['value']


def stage_sources(store, raw, expected_revision):
    from psycopg.types.json import Jsonb
    from product_mvp.inputs.cell_scope import allows, row_scope
    from product_mvp.operator.review import decorate
    from product_mvp.operator.workflow import lock
    proof_sha = sha256(raw).hexdigest()
    if proof_sha not in (PROOF_SHA, _HANDOFF_SHA):
        raise ValueError('AL30_SOURCE_PROOF_SHA_MISMATCH')
    packet = json.loads(raw)
    handoff = proof_sha == _HANDOFF_SHA
    if handoff:
        destination = packet['destination']
        project, run, revision = destination['projectId'], destination['runId'], destination['baseRevision']
    else:
        project, run, revision = packet['projectId'], packet['runId'], packet['reviewRevision']
        if (project, run) != (PROJECT, RUN):
            raise ValueError('AL30_SOURCE_PROOF_REVISION_MISMATCH')
    if expected_revision != revision:
        raise ValueError('AL30_SOURCE_PROOF_REVISION_MISMATCH')
    with store.connect() as connection:
        lock(connection, run)
        envelope = store._envelope(connection, run)
        store._require_current_member(connection, run, envelope, head=True)
        base = decorate(envelope, store._events(connection, run))
        if ((base['projectId'], base['runId'], base['reviewRevision']) != (project, run, revision)
                or (handoff and not is_729_handoff(base))):
            raise ValueError('AL30_BASE_REVISION_CHANGED')
        rows = {row['rowId']: row for row in base['rows']}
        source_binding = binding(base)
        records = []
        for entry in packet['cells']:
            cell = entry['cell'] if handoff else entry
            row = rows[cell['rowId']]
            if (not in_al30_scope(base, row) or not allows(row_scope(row), cell['field'])
                    or (handoff and row['sourceRow'] != entry['sourceRow'])):
                raise ValueError('AL30_MEASUREMENT_CELL_OUTSIDE_SCOPE')
            _validated_source(store.reports.root.parent, row, cell)
            record = {'sourceBinding': source_binding, 'letter': _HANDOFF_LETTER if handoff else LETTER,
                      'projectId': project, 'cell': cell}
            if handoff:
                record['predecessorReceiptId'] = entry['previousReceiptId']
                record['predecessorReceiptSha256'] = entry['previousReceiptSha256']
            records.append(record)
        if len(records) != 19 or len({(r['cell']['rowId'],r['cell']['field']) for r in records}) != 19:
            raise ValueError('EXACT_19_MEASUREMENTS_REQUIRED')
        written, choices = 0, []
        for record in records:
            key = digest(record)
            reference = 'al30-source:'+key
            request = {'format':RECEIPT,'proofSha256':proof_sha,'recordSha256':key}
            receipt = {'requestId':reference,'record':record}
            existing = connection.execute('SELECT request_payload,receipt FROM operator_review_groups WHERE run_id=%s AND idempotency_key=%s',(run,key)).fetchone()
            if existing is None:
                connection.execute('INSERT INTO operator_review_groups(run_id,idempotency_key,request_payload,receipt) VALUES (%s,%s,%s,%s)',
                                   (run,key,Jsonb(request),Jsonb(receipt)))
                written += 1
            elif existing != (request,receipt):
                raise ValueError('AL30_MEASUREMENT_RECEIPT_CHANGED')
            cell = record['cell']
            choices.append({'rowId':cell['rowId'],'field':cell['field'],'kind':'SOURCE_AL','requestId':reference})
    return {'staged':written,'choices':choices}


def load_source_authority(connection, base, choices):
    if is_729_handoff(base):
        run, proof_sha = base['runId'], _HANDOFF_SHA
    elif (base.get('projectId'), base.get('runId')) == (PROJECT, RUN):
        run, proof_sha = RUN, PROOF_SHA
    else:
        return None
    refs = sorted({c['requestId'] for c in choices if c.get('kind') == 'SOURCE_AL'
                   and isinstance(c.get('requestId'),str) and REFERENCE.fullmatch(c['requestId'])})
    if not refs:
        return None
    return dict(connection.execute("""SELECT receipt->>'requestId',receipt->'record' FROM operator_review_groups
        WHERE run_id=%s AND request_payload->>'format'=%s AND request_payload->>'proofSha256'=%s
        AND receipt->>'requestId'=ANY(%s)""",(run,RECEIPT,proof_sha,refs)).fetchall())


def reviewed_source(base, row, choice, records, root):
    reference = choice.get('requestId')
    record = (records or {}).get(reference)
    handoff = is_729_handoff(base)
    if (not record or set(choice) != {'rowId','field','kind','requestId'} or not in_al30_scope(base, row)
            or record.get('projectId') != base['projectId']
            or record.get('letter') != (_HANDOFF_LETTER if handoff else LETTER)
            or reference != 'al30-source:'+digest(record) or record.get('sourceBinding') != binding(base)):
        raise ValueError('AL30_MEASUREMENT_RECEIPT_REQUIRED')
    cell = record['cell']
    if choice['rowId'] != row['rowId'] or choice['field'] != cell['field']:
        raise ValueError('AL30_MEASUREMENT_WRONG_TARGET')
    value = _validated_source(root,row,cell)
    proof = {**cell,'kind':'SOURCE_AL','measurementSourceVerified':True}
    if handoff:
        proof['predecessorReceiptId'] = record['predecessorReceiptId']
        proof['predecessorReceiptSha256'] = record['predecessorReceiptSha256']
    return value, {'sourceAL':proof,'sources':[proof],'sourceALReceiptId':reference,'semanticReviewRequired':True}
