"""Load reviewed AL30 estimates from immutable local receipts, never from choice text."""

from copy import deepcopy
from hashlib import sha256
import json
import re

from product_mvp.fields.measurements.estimate_proof import validate_estimate
from product_mvp.inputs.al30_scope import PROJECT, RUN, in_al30_scope, is_729_handoff
from product_mvp.operator.source_binding import _BindingScope, binding, digest


LETTER = '20261205-132014-ec26c4'
CORRECTION_LETTER = '20261205-173949-c25139'
CORRECTION_FORMAT = 'AL30_618_ESTIMATE_DRAFT_V1'
CORRECTION_PACKET_SHA = '38ea88fffeb3b647a8564bc58870342efff949530e78ec4f841a5adc0fc84a8e'
DEF54_LETTER = '20261206-015000-feb0c6'
DEF54_ROW = 'runtime-row-50'
DEF54_PACKET_SHA = 'fc696b32c2925588c9ad285ec7942088daf5e6df8c76d6879a73d62d30f1e15e'
DEF54_CELL_SHAS = {
    'Length': 'e2e2d365b757a36fefe79f78ec7da4789d61f4ef39339da764bae6cebfa345c4',
    'Width': 'bf031898817f0e4e0b4b4d43cf375b75665f8ef179b3b993c9e1c0c939158419',
}
RECEIPT = 'LOCAL_AL30_REVIEWED_ESTIMATE_V1'
REFERENCE = re.compile(r'al30-estimate:[0-9a-f]{64}\Z')
DIMENSIONS = frozenset({'Length', 'Width', 'Height'})
CORRECTION_FIELDS = {'DEF-58': DIMENSIONS | {'Weight'}, 'DEF-1000': DIMENSIONS,
                     'DEF-54': DIMENSIONS, '2004-301': DIMENSIONS | {'Weight'}}
RECORD_KEYS = {'format', 'letter', 'projectId', 'runId', 'sourceBinding', 'rowId', 'partNumber',
               'field', 'value', 'estimate', 'packetSha256'}
DEF54_CELL_KEYS = {'rowId', 'partNumber', 'field', 'value', 'estimate', 'retainedSources', 'supersedes'}
# Approval-Letter: 20261207-214303-ddcca4; specs/013 §4.2
_HANDOFF_PACKET_SHA = 'c018d44ff518ffed38638a64224be5e3a8c9e6b1835f380dc19e3b146d265b54'
_HANDOFF_KEYS = {'predecessorReceiptId', 'predecessorReceiptSha256'}

# Approval-Letter: 20261209-232004-7bc8de; тимчасовий борг, specs/014 §4
_WEIGHT_815_LETTER = '20261209-232004-7bc8de'
_WEIGHT_815_CELL = ('runtime-row-31', '2003', 'Weight')
# Native receipt ID commits the packet SHA, both predecessor IDs and all reviewed material.
_WEIGHT_815_REFERENCE = 'al30-estimate:cbc7b80db35910e57539044151b3122ebab0c1e47f0f92903baf35ae701fcc1e'


class EstimateAuthority:
    """Worker-created authority over one source revision's reviewed measurements."""

    def __init__(self, records):
        self.records = deepcopy(tuple(records))


def estimate_reference(record):
    return 'al30-estimate:'+digest(record)


def load_estimate_authority(connection, base, choices):
    references = sorted({choice['requestId'] for choice in choices if isinstance(choice,dict)
        and choice.get('kind')=='ESTIMATE' and isinstance(choice.get('requestId'),str)
        and REFERENCE.fullmatch(choice['requestId'])})
    if not references or ((base.get('projectId'), base.get('runId')) != (PROJECT, RUN)
                          and not is_729_handoff(base)):
        return None
    weight_choices = [c for c in choices if isinstance(c, dict) and c.get('kind') == 'ESTIMATE'
                      and (c.get('rowId'), c.get('field')) == (_WEIGHT_815_CELL[0], _WEIGHT_815_CELL[2])]
    load_refs = sorted({*references, _WEIGHT_815_REFERENCE}) if weight_choices and is_729_handoff(base) else references
    records = [row for row, in connection.execute(
        """SELECT receipt->'record' FROM operator_review_groups
           WHERE run_id=%s AND request_payload->>'format'=%s
           AND receipt->>'requestId'=ANY(%s)""", (base['runId'],RECEIPT,load_refs))]
    if weight_choices and is_729_handoff(base):
        successors = [r for r in records if isinstance(r, dict) and estimate_reference(r) == _WEIGHT_815_REFERENCE
                      and r.get('sourceBinding') == binding(base)]
        if len(successors) > 1 or successors and any(c['requestId'] != _WEIGHT_815_REFERENCE for c in weight_choices):
            raise ValueError('REVIEWED_WEIGHT_815_SUCCESSOR_REQUIRED')
    def54 = [record for record in records if isinstance(record, dict) and record.get('letter') == DEF54_LETTER]
    if def54 and (len(def54) != 2 or {record.get('field') for record in def54} != DEF54_CELL_SHAS.keys()):
        raise ValueError('REVIEWED_DEF54_ESTIMATE_PAIR_REQUIRED')
    return EstimateAuthority(records)


def check_def54_final_selection(connection, base, choices):
    if (not isinstance(choices, list) or ((base.get('projectId'), base.get('runId')) != (PROJECT, RUN)
                                          and not is_729_handoff(base))):
        return
    relevant = [choice for choice in choices if isinstance(choice, dict)
                and choice.get('rowId') == DEF54_ROW and choice.get('field') in ('Length', 'Width')
                and choice.get('kind') == 'ESTIMATE']
    if relevant:
        load_estimate_authority(connection, base, relevant)


def check_weight815_final_selection(connection, base, choices):
    if is_729_handoff(base) and isinstance(choices, list):
        relevant = [c for c in choices if isinstance(c, dict) and c.get('kind') == 'ESTIMATE'
                    and (c.get('rowId'), c.get('field')) == (_WEIGHT_815_CELL[0], _WEIGHT_815_CELL[2])]
        if relevant:
            load_estimate_authority(connection, base, relevant)

def estimate_options(connection, base, allowed_fields):
    handoff = is_729_handoff(base)
    if not allowed_fields or ((base.get('projectId'), base.get('runId')) != (PROJECT, RUN) and not handoff):
        return []
    records = [record for record, in connection.execute(
        """SELECT receipt->'record' FROM operator_review_groups
           WHERE run_id=%s AND request_payload->>'format'=%s""", (base['runId'], RECEIPT))]
    rows = {row['rowId']: row for row in base['rows']}
    options = {}
    binding_scope = _BindingScope(base)

    def option_binding(report):
        return binding_scope.get(report, binding)

    for record in records:
        if not isinstance(record, dict):
            continue
        row = rows.get(record.get('rowId'))
        field = record.get('field')
        if row is None or field not in allowed_fields:
            continue
        preview = row['physicalFinalPreview']
        if preview['values'].get(field) is not None or preview['status'] == 'HOLD':
            continue
        choice = {'rowId': row['rowId'], 'field': field, 'kind': 'ESTIMATE', 'requestId': estimate_reference(record)}
        try:
            amount, proof = _reviewed_estimate(
                base, row, choice, EstimateAuthority([record]), option_binding,
            )
        except ValueError:
            continue
        options.setdefault((row['rowId'], field), []).append((choice, amount, proof['estimate'], record.get('supersedes')))
    def54 = {}
    for cell, matches in options.items():
        if cell[0] != DEF54_ROW or cell[1] not in DEF54_CELL_SHAS or len(matches) != 3:
            continue
        originals = [match for match in matches if match[3] is None]
        if len({match[0]['requestId'] for match in matches}) != 3 or len(originals) != 1:
            continue
        first = [match for match in matches if match[3] == originals[0][0]['requestId']]
        if len(first) == 1:
            tip = [match for match in matches if match[3] == first[0][0]['requestId']]
            if len(tip) == 1:
                def54[cell[1]] = tip[0]
    choices = []
    for cell, matches in options.items():
        if len(matches) == 1 and (matches[0][3] is None or handoff):
            choice, amount, proof, _ = matches[0]
        elif len(matches) == 2:
            original, corrected = sorted(matches, key=lambda match: match[3] is not None)
            if original[3] is not None or corrected[3] != original[0]['requestId']:
                continue
            choice, amount, proof, _ = corrected
        elif cell[0] == DEF54_ROW and cell[1] in def54 and def54.keys() == DEF54_CELL_SHAS.keys():
            choice, amount, proof, _ = def54[cell[1]]
        else:
            continue
        rows[choice['rowId']].setdefault('physicalEstimateOptions', {})[choice['requestId']] = {
            'value': amount, **proof,
        }
        choices.append(choice)
    return sorted(choices, key=lambda choice: (choice['rowId'], choice['field']))


def reviewed_estimate(base, row, choice, authority):
    return _reviewed_estimate(base, row, choice, authority, binding)


def _reviewed_estimate(base, row, choice, authority, source_binding):
    reference = choice.get('requestId')
    field = choice.get('field')
    if (not isinstance(authority,EstimateAuthority) or set(choice)!={'kind','rowId','field','requestId'}
            or choice.get('kind')!='ESTIMATE' or choice.get('rowId')!=row.get('rowId')
            or not in_al30_scope(base, row)
            or row.get('identityStatus')!='EXACT' or row.get('status') in {'HOLD','REJECTED','STOPPED'}
            or not isinstance(reference,str) or not REFERENCE.fullmatch(reference)):
        raise ValueError('REVIEWED_AL30_ESTIMATE_REQUIRED')
    matches = [record for record in authority.records if isinstance(record,dict) and estimate_reference(record)==reference]
    if len(matches)!=1:
        raise ValueError('REVIEWED_AL30_ESTIMATE_UNAVAILABLE')
    record, = matches
    handoff = is_729_handoff(base)
    keys = RECORD_KEYS | _HANDOFF_KEYS if handoff else RECORD_KEYS
    if handoff and (not REFERENCE.fullmatch(str(record.get('predecessorReceiptId', '')))
                    or not re.fullmatch('[0-9a-f]{64}', str(record.get('predecessorReceiptSha256', '')))):
        raise ValueError('REVIEWED_AL30_ESTIMATE_PREDECESSOR_REQUIRED')
    original = set(record) == keys and record['letter'] == LETTER
    supersedes = record.get('supersedes')
    correction_scope = (record.get('letter') == CORRECTION_LETTER
                        and field in CORRECTION_FIELDS.get(row['partNumber'], ())
                        and record.get('packetSha256') == CORRECTION_PACKET_SHA)
    def54_scope = (record.get('letter') == DEF54_LETTER and record.get('packetSha256') == DEF54_PACKET_SHA
                   and field in DEF54_CELL_SHAS and DEF54_CELL_KEYS <= record.keys()
                   and digest({key: record[key] for key in DEF54_CELL_KEYS}) == DEF54_CELL_SHAS[field])
    corrected = (set(record) == keys | {'supersedes', 'retainedSources'} and (correction_scope or def54_scope)
                 and isinstance(supersedes, str) and REFERENCE.fullmatch(supersedes)
                 and isinstance(record['retainedSources'], list) and record['retainedSources'])
    weight_successor = (
        handoff and reference == _WEIGHT_815_REFERENCE and record['letter'] == _WEIGHT_815_LETTER
        and (row['rowId'], row['partNumber'], field) == _WEIGHT_815_CELL
        and set(record) == keys | {'supersedes', 'retainedSources', 'historicalReceiptId', 'reviewEvidence'}
    )
    if (not (original or corrected or weight_successor)
            or record['format']!=RECEIPT or record['projectId']!=base['projectId']
            or record['runId']!=base['runId'] or record['sourceBinding']!=source_binding(base) or record['rowId']!=row['rowId']
            or record['partNumber']!=row['partNumber'] or record['field']!=field
            or not isinstance(record['packetSha256'],str) or not re.fullmatch('[0-9a-f]{64}',record['packetSha256'])):
        raise ValueError('REVIEWED_AL30_ESTIMATE_STALE_OR_OUTSIDE_SCOPE')
    value = record['value']
    proof = validate_estimate(field,value,record['estimate'])
    final_proof = {'estimate':proof,'estimateReceiptId':reference,'estimateAuthorization':record['letter'],
                   'estimatePacketSha256':record['packetSha256'],'semanticReviewRequired':True}
    if corrected or weight_successor:
        final_proof.update(estimateSupersedes=supersedes, estimateRetainedSources=deepcopy(record['retainedSources']))
    if weight_successor:
        final_proof['weightCorrectionEvidence'] = deepcopy(record['reviewEvidence'])
    if handoff:
        final_proof.update({key: record[key] for key in sorted(_HANDOFF_KEYS)})
    return value, final_proof


def stage_reviewed_estimates(store, packet, *, packet_sha256, expected_revision):
    """Stage already reviewed estimates locally in one transaction; do not approve FINAL."""
    from psycopg.types.json import Jsonb

    from product_mvp.inputs.cell_scope import allows, row_scope
    from product_mvp.operator.review import decorate
    from product_mvp.operator.store import OperatorConflictError
    from product_mvp.operator.workflow import lock

    if (not re.fullmatch('[0-9a-f]{64}',packet_sha256) or not re.fullmatch('[0-9a-f]{64}',expected_revision)
            or not isinstance(packet,dict)):
        raise ValueError('REVIEWED_AL30_PACKET_REQUIRED')
    def54 = packet.get('authorizationLetter') == DEF54_LETTER
    correction = packet.get('authorizationLetter') == CORRECTION_LETTER
    if def54:
        if (packet_sha256 != DEF54_PACKET_SHA or digest(packet) != DEF54_PACKET_SHA
                or packet.get('reviewRevision') != expected_revision):
            raise ValueError('REVIEWED_DEF54_ESTIMATE_PAIR_REQUIRED')
    elif correction:
        if (packet_sha256 != CORRECTION_PACKET_SHA or packet.get('format') != CORRECTION_FORMAT
                or packet.get('projectId') != PROJECT or packet.get('runId') != RUN
                or packet.get('reviewRevision') != expected_revision):
            raise ValueError('REVIEWED_AL30_CORRECTION_PACKET_REQUIRED')
    elif (packet.get('authorizationLetter') != LETTER
          or packet.get('coveredPhysFieldCounts') != {'SOURCE_AL':19,'ESTIMATE':101}):
        raise ValueError('REVIEWED_AL30_PACKET_REQUIRED')
    with store.connect() as connection:
        repeatable = lock(connection,RUN)
        guard = store._final_base_guard(connection,RUN) if repeatable else None
        kwargs = {'_base_guard':guard} if guard is not None else {}
        envelope = store._envelope(connection,RUN,**kwargs)
        store._require_current_member(connection,RUN,envelope,head=True,_base_guard=guard)
        base = decorate(envelope,store._events(connection,RUN))
        if base['projectId']!=PROJECT or base['reviewRevision']!=expected_revision:
            raise OperatorConflictError('AL30 base review revision changed')
        rows = {row['rowId']:row for row in base['rows']}
        parts = {row['partNumber'] for row in rows.values()}
        submitted = packet['rows']
        source_binding = binding(base)
        if def54 and digest(source_binding) != packet['sourceBindingSha256']:
            raise OperatorConflictError('AL30 DEF-54 source binding changed')
        if correction or def54:
            records = _correction_records(connection, base, rows, submitted, packet_sha256, def54=def54)
            submitted = []
        else:
            if len(submitted)!=30 or {row['rowId'] for row in submitted}!=set(rows):
                raise ValueError('EXACT_AL30_ROW_SCOPE_REQUIRED')
            records = []
        seen = set()
        for item in submitted:
            row = rows[item['rowId']]
            if item['partNumber']!=row['partNumber']:
                raise ValueError('AL30_ROW_PART_CHANGED')
            evidence = {(asset.get('sourceUrl'),asset.get('sha256')) for asset in row.get('assets',())}
            for value in item['physical']:
                if value['kind']!='ESTIMATE':
                    if value['kind']!='SOURCE_AL':
                        raise ValueError('UNKNOWN_AL30_MEASUREMENT_KIND')
                    continue
                field, amount = value['field'], value['value']
                key = (row['rowId'],field)
                if key in seen or not allows(row_scope(row), field):
                    raise ValueError('ESTIMATE_OUTSIDE_CELL_SCOPE')
                seen.add(key)
                proof = validate_estimate(field,amount,value['estimate'])
                if row['partNumber'] not in proof['evidencePartNumbers'] or not set(proof['evidencePartNumbers'])<=parts:
                    raise ValueError('ESTIMATE_EVIDENCE_PART_OUTSIDE_SCOPE')
                for reading in proof.get('conflictingReadings',()):
                    if (reading['sourceUrl'],reading['sourceSha256']) not in evidence:
                        raise ValueError('ESTIMATE_CONFLICT_SOURCE_NOT_RETAINED')
                record = {'format':RECEIPT,'letter':LETTER,'projectId':PROJECT,'runId':RUN,'sourceBinding':source_binding,
                          'rowId':row['rowId'],'partNumber':row['partNumber'],'field':field,'value':amount,'estimate':proof,
                          'packetSha256':packet_sha256}
                reference = estimate_reference(record)
                choice = {'kind':'ESTIMATE','rowId':row['rowId'],'field':field,'requestId':reference}
                reviewed_estimate(base,row,choice,EstimateAuthority([record]))
                records.append((choice,record))
        if not (correction or def54) and len(records)!=101:
            raise ValueError('EXACT_611_ESTIMATE_COUNT_REQUIRED')

        written = 0
        for choice,record in records:
            reference = choice['requestId']
            key = reference.split(':',1)[1]
            identity = {'format':RECEIPT,'recordSha256':key,'packetSha256':packet_sha256}
            receipt = {'record':record,'requestId':reference}
            existing = connection.execute(
                'SELECT request_payload,receipt FROM operator_review_groups WHERE run_id=%s AND idempotency_key=%s',
                (RUN,key)).fetchone()
            if existing is not None:
                if existing != (identity,receipt):
                    raise OperatorConflictError('Existing estimate receipt has different content')
                continue
            connection.execute('''INSERT INTO operator_review_groups(run_id,idempotency_key,request_payload,receipt)
                                  VALUES (%s,%s,%s,%s)''',(RUN,key,Jsonb(identity),Jsonb(receipt)))
            written += 1
        return {'runId':RUN,'reviewRevision':expected_revision,'estimatesStaged':written,
                'choices':[choice for choice,_ in records]}


def _correction_records(connection, base, rows, submitted, packet_sha256, *, def54=False):
    from product_mvp.fields.measurements.physical import build_reviewed_measurements
    from product_mvp.inputs.cell_scope import allows, row_scope
    from product_mvp.operator.source_review import source_options

    target_fields = {'DEF-54': DEF54_CELL_SHAS.keys()} if def54 else CORRECTION_FIELDS
    scope = {(part, field) for part, fields in target_fields.items() for field in fields}
    if len(submitted) != len(scope) or {(item['partNumber'], item['field']) for item in submitted} != scope:
        raise ValueError('EXACT_618_ESTIMATE_SCOPE_REQUIRED')
    parts = {row['partNumber']: row for row in rows.values()}
    for part, fields in target_fields.items():
        row = parts[part]
        facts, _, _, identity_approved = source_options(base, row)
        measured = build_reviewed_measurements(row, facts.values(), identity_approved=identity_approved)
        if measured['status'] == 'HOLD' or any(measured['values'].get(field) is not None
                                               for field in (DIMENSIONS if def54 else fields)):
            raise ValueError('MEASURED_PHYSICAL_VALUE_TAKES_PRECEDENCE')

    current = binding(base)
    parent_letter = CORRECTION_LETTER if def54 else LETTER
    prior = {}
    for record, in connection.execute(
        """SELECT receipt->'record' FROM operator_review_groups
           WHERE run_id=%s AND request_payload->>'format'=%s""", (RUN, RECEIPT),
    ):
        if isinstance(record, dict) and record.get('letter') == parent_letter and record.get('sourceBinding') == current:
            key = (record.get('partNumber'), record.get('field'))
            if key in scope:
                prior.setdefault(key, []).append(record)
    records = []
    for item in submitted:
        part, field = item['partNumber'], item['field']
        row = parts[part]
        if item['rowId'] != row['rowId'] or not allows(row_scope(row), field):
            raise ValueError('ESTIMATE_OUTSIDE_CELL_SCOPE')
        parent = prior.get((part, field), ())
        if (len(parent) != 1 or (estimate_reference(parent[0]) != item['supersedes'] if def54
                                 else parent[0].get('value') != item['priorCandidate'])):
            raise ValueError('ESTIMATE_PREDECESSOR_NOT_CURRENT')
        old_reference = estimate_reference(parent[0])
        choice = {'kind': 'ESTIMATE', 'rowId': row['rowId'], 'field': field, 'requestId': old_reference}
        reviewed_estimate(base, row, choice, EstimateAuthority(parent))

        assets = {(asset.get('sourceUrl'), asset.get('sha256')) for asset in row.get('assets', ())}
        retained = assets | {
            (capture.get('sourceUrl'), fact['sourceSha256']) for fact in row.get('fields', ())
            if fact.get('sourceSha256') == row.get('sourceSha256') and isinstance(capture := fact.get('sourceCapture'), dict)
        }
        if not item['retainedSources'] or any(
            (source['url'], source['sha256']) not in retained for source in item['retainedSources']
        ):
            raise ValueError('ESTIMATE_SOURCE_NOT_RETAINED')
        proof = validate_estimate(field, item['value'], item['estimate'])
        if proof['evidencePartNumbers'] != [part] or any(
            (reading['sourceUrl'], reading['sourceSha256']) not in assets
            for reading in proof.get('conflictingReadings', ())
        ):
            raise ValueError('ESTIMATE_CONFLICT_SOURCE_NOT_RETAINED')
        record = {**parent[0], 'letter': DEF54_LETTER if def54 else CORRECTION_LETTER, 'packetSha256': packet_sha256,
                  'value': item['value'], 'estimate': proof, 'supersedes': old_reference,
                  'retainedSources': item['retainedSources']}
        choice['requestId'] = estimate_reference(record)
        reviewed_estimate(base, row, choice, EstimateAuthority([record]))
        records.append((choice, record))
    return records



def stage_729_estimates(store, raw, expected_revision):
    from psycopg.types.json import Jsonb
    from product_mvp.fields.measurements.physical import build_reviewed_measurements
    from product_mvp.inputs.cell_scope import allows, row_scope
    from product_mvp.operator.review import decorate
    from product_mvp.operator.source_review import source_options
    from product_mvp.operator.workflow import lock

    if sha256(raw).hexdigest() != _HANDOFF_PACKET_SHA:
        raise ValueError('REVIEWED_AL30_729_PACKET_REQUIRED')
    packet = json.loads(raw)
    destination = packet['destination']
    run = destination['runId']
    if destination['baseRevision'] != expected_revision:
        raise ValueError('REVIEWED_AL30_729_REVISION_CHANGED')
    with store.connect() as connection:
        lock(connection, run)
        envelope = store._envelope(connection, run)
        store._require_current_member(connection, run, envelope, head=True)
        base = decorate(envelope, store._events(connection, run))
        if not is_729_handoff(base):
            raise ValueError('REVIEWED_AL30_729_REVISION_CHANGED')
        current_binding = binding(base)
        rows = {row['rowId']: row for row in base['rows']}
        parts = {row['partNumber'] for row in rows.values()}
        by_row = {}
        records = []
        for entry in packet['cells']:
            previous = entry['record']
            row = rows[previous['rowId']]
            field = previous['field']
            if (entry['sourceRow'] != row['sourceRow'] or previous['partNumber'] != row['partNumber']
                    or not in_al30_scope(base, row) or not allows(row_scope(row), field)):
                raise ValueError('ESTIMATE_OUTSIDE_CELL_SCOPE')
            if row['rowId'] not in by_row:
                facts, _, _, approved = source_options(base, row)
                by_row[row['rowId']] = build_reviewed_measurements(row, facts.values(), identity_approved=approved)
            measured = by_row[row['rowId']]
            if measured['status'] == 'HOLD' or measured['values'].get(field) is not None:
                raise ValueError('MEASURED_PHYSICAL_VALUE_TAKES_PRECEDENCE')
            proof = validate_estimate(field, previous['value'], previous['estimate'])
            if row['partNumber'] not in proof['evidencePartNumbers'] or not set(proof['evidencePartNumbers']) <= parts:
                raise ValueError('ESTIMATE_EVIDENCE_PART_OUTSIDE_SCOPE')
            predecessor = {'requestId': entry['previousReceiptId'], 'record': previous}
            if (estimate_reference(previous) != entry['previousReceiptId']
                    or digest(predecessor) != entry['previousReceiptSha256']):
                raise ValueError('REVIEWED_AL30_ESTIMATE_PREDECESSOR_REQUIRED')
            _validate_729_estimate_sources(store.reports.root.parent, row, previous, proof)
            record = {**previous, 'projectId': base['projectId'], 'runId': run, 'sourceBinding': current_binding,
                      'predecessorReceiptId': entry['previousReceiptId'],
                      'predecessorReceiptSha256': entry['previousReceiptSha256']}
            reference = estimate_reference(record)
            choice = {'kind': 'ESTIMATE', 'rowId': row['rowId'], 'field': field, 'requestId': reference}
            reviewed_estimate(base, row, choice, EstimateAuthority([record]))
            records.append((choice, record))
        if len(records) != 101 or len({(c['rowId'], c['field']) for c, _ in records}) != 101:
            raise ValueError('EXACT_729_ESTIMATE_COUNT_REQUIRED')
        written = 0
        for choice, record in records:
            reference = choice['requestId']
            key = reference.split(':', 1)[1]
            identity = {'format': RECEIPT, 'recordSha256': key, 'packetSha256': _HANDOFF_PACKET_SHA}
            receipt = {'record': record, 'requestId': reference}
            existing = connection.execute(
                'SELECT request_payload,receipt FROM operator_review_groups WHERE run_id=%s AND idempotency_key=%s',
                (run, key),
            ).fetchone()
            if existing is None:
                connection.execute('''INSERT INTO operator_review_groups(run_id,idempotency_key,request_payload,receipt)
                                      VALUES (%s,%s,%s,%s)''', (run, key, Jsonb(identity), Jsonb(receipt)))
                written += 1
            elif existing != (identity, receipt):
                raise ValueError('REVIEWED_AL30_729_ESTIMATE_RECEIPT_CHANGED')
        return {'runId': run, 'reviewRevision': expected_revision, 'estimatesStaged': written,
                'choices': [choice for choice, _ in records]}

def stage_815_weight(store, raw, blind_raw, expected_revision):
    """Append the one reviewed G2 successor on the exact retained handoff."""
    from psycopg.types.json import Jsonb
    from product_mvp.fields.measurements.physical import build_reviewed_measurements
    from product_mvp.inputs.cell_scope import allows, row_scope
    from product_mvp.operator.review import decorate
    from product_mvp.operator.source_review import source_options
    from product_mvp.operator.store import OperatorConflictError
    from product_mvp.operator.workflow import lock

    packet, blind = json.loads(raw), json.loads(blind_raw)
    evidence = packet['blindResults']
    if (sha256(blind_raw).hexdigest() != evidence['fileSha256']
            or any(evidence[role] != blind[role] for role in ('passA', 'passB'))):
        raise ValueError('REVIEWED_WEIGHT_815_PASSES_CHANGED')
    submitted_binding = packet['sourceBinding']
    run = submitted_binding['runId']
    with store.connect() as connection:
        repeatable = lock(connection, run)
        guard = store._final_base_guard(connection, run) if repeatable else None
        envelope = store._envelope(connection, run, **({'_base_guard': guard} if guard is not None else {}))
        store._require_current_member(connection, run, envelope, head=True, _base_guard=guard)
        base = decorate(envelope, store._events(connection, run))
        if (not is_729_handoff(base) or base['reviewRevision'] != expected_revision
                or binding(base) != submitted_binding):
            raise ValueError('REVIEWED_WEIGHT_815_SCOPE_CHANGED')
        row, = (item for item in base['rows'] if item['rowId'] == packet['rowId'])
        if ((row['rowId'], row['partNumber'], packet['field']) != _WEIGHT_815_CELL
                or row['sourceRow'] != packet['sourceRow'] or not allows(row_scope(row), 'Weight')):
            raise ValueError('ESTIMATE_OUTSIDE_CELL_SCOPE')
        facts, _, _, approved = source_options(base, row)
        measured = build_reviewed_measurements(row, facts.values(), identity_approved=approved)
        if measured['status'] == 'HOLD' or measured['values'].get('Weight') is not None:
            raise ValueError('MEASURED_PHYSICAL_VALUE_TAKES_PRECEDENCE')

        def persisted(reference):
            matches = connection.execute(
                """SELECT receipt->'record' FROM operator_review_groups
                   WHERE run_id=%s AND request_payload->>'format'=%s AND receipt->>'requestId'=%s""",
                (run, RECEIPT, reference)).fetchall()
            if len(matches) != 1 or estimate_reference(matches[0][0]) != reference:
                raise ValueError('REVIEWED_AL30_ESTIMATE_PREDECESSOR_REQUIRED')
            return matches[0][0]

        historical_ref = packet['supersedes']
        historical = persisted(historical_ref)
        rebound = {**historical, 'sourceBinding': submitted_binding}
        previous_ref = estimate_reference(rebound)
        if persisted(previous_ref) != rebound:
            raise ValueError('REVIEWED_AL30_ESTIMATE_PREDECESSOR_REQUIRED')
        choice = {'kind': 'ESTIMATE', 'rowId': row['rowId'], 'field': 'Weight', 'requestId': previous_ref}
        reviewed_estimate(base, row, choice, EstimateAuthority([rebound]))
        sources = packet['sources']
        page, document = sources
        asset, = (item for item in row['assets'] if item.get('sha256') == document['sha256'])
        retained = [
            {'kind': 'RETAINED_ITEM_PAGE', 'url': page['url'], 'sha256': page['sha256']},
            {'kind': 'RETAINED_PDF', 'url': asset['sourceUrl'], 'sha256': document['sha256']},
        ]
        proof = validate_estimate('Weight', packet['value'], packet['nativeEstimateProofShape'])
        record = {**rebound, 'letter': _WEIGHT_815_LETTER, 'packetSha256': sha256(raw).hexdigest(),
                  'value': packet['value'], 'estimate': proof, 'supersedes': previous_ref,
                  'retainedSources': retained, 'historicalReceiptId': historical_ref,
                  'reviewEvidence': {'reviewedPayloadSha256': digest(packet),
                                     'blindResultsSha256': sha256(blind_raw).hexdigest(),
                                     'assumedInputs': [{k: item[k] for k in ('item','kind','lowLb','centralLb','highLb')}
                                                       for item in packet['assumptions']]}}
        choice['requestId'] = estimate_reference(record)
        reviewed_estimate(base, row, choice, EstimateAuthority([record]))
        _validate_729_estimate_sources(store.reports.root.parent, row, record, proof)
        key = choice['requestId'].split(':', 1)[1]
        request = {'format': RECEIPT, 'recordSha256': key, 'packetSha256': record['packetSha256']}
        receipt = {'record': record, 'requestId': choice['requestId']}
        previous = connection.execute(
            'SELECT request_payload,receipt FROM operator_review_groups WHERE run_id=%s AND idempotency_key=%s',
            (run, key)).fetchone()
        if previous is None:
            connection.execute(
                """INSERT INTO operator_review_groups(run_id,idempotency_key,request_payload,receipt)
                   VALUES (%s,%s,%s,%s)""", (run, key, Jsonb(request), Jsonb(receipt)))
        elif previous != (request, receipt):
            raise OperatorConflictError('REVIEWED_AL30_729_ESTIMATE_RECEIPT_CHANGED')
        return {'runId': run, 'reviewRevision': expected_revision, 'estimatesStaged': int(previous is None),
                'choices': [choice]}


def _validate_729_estimate_sources(root, row, previous, proof):
    from product_mvp.evidence.media import asset_body
    from product_mvp.evidence.retained import resolve_retained_document

    assets = {(asset.get('sourceUrl'), asset.get('sha256')): asset for asset in row.get('assets', ())
              if asset.get('mimeType') == 'application/pdf' and asset.get('validationStatus') == 'VALID'}
    required_pdfs = {(reading['sourceUrl'], reading['sourceSha256']) for reading in proof.get('conflictingReadings', ())}
    for source in previous.get('retainedSources', ()):
        pin = source['url'], source['sha256']
        if source['kind'] == 'RETAINED_PDF':
            required_pdfs.add(pin)
        elif source['kind'] == 'RETAINED_ITEM_PAGE':
            facts = [fact for fact in row.get('fields', ()) if fact.get('name') == 'Name'
                     and pin == (fact.get('sourceUrl'), fact.get('sourceSha256'))]
            if len(facts) != 1 or row.get('sourceSha256') != pin[1]:
                raise ValueError('ESTIMATE_SOURCE_NOT_RETAINED')
            resolve_retained_document(root, facts[0])
        elif source['kind'] == 'RETAINED_PRIMARY_IMAGE':
            images = [asset for asset in row.get('assets', ()) if asset.get('role') == 'PRIMARY_IMAGE'
                      and asset.get('validationStatus') == 'VALID'
                      and pin == (asset.get('sourceUrl'), asset.get('sha256'))]
            if len(images) != 1:
                raise ValueError('ESTIMATE_SOURCE_NOT_RETAINED')
            asset_body(root, {**images[0], 'kind': 'image'})
        else:
            raise ValueError('ESTIMATE_SOURCE_NOT_RETAINED')
    for pin in sorted(required_pdfs):
        if pin not in assets:
            raise ValueError('ESTIMATE_CONFLICT_SOURCE_NOT_RETAINED')
        asset_body(root, {**assets[pin], 'kind': 'pdf'})
