"""Retain independently checked AL30 specification pairs for a current source revision."""
import re
from dataclasses import dataclass
from pathlib import Path

from product_mvp.inputs.al30_scope import PROJECT, RUN, in_al30_scope, is_729_handoff
from product_mvp.operator.agent_text import SHA
from product_mvp.operator.source_binding import binding, digest


FORMAT = 'AL30_AI_SPEC_PAIRS_V1'
# Approval-Letter: 20261207-214303-ddcca4 and 20261207-234609-2c7b2d; specs/013 §4.2
_HANDOFF_PACKET_SHA = '7245454db25fcc0ab6b5b642fe804e09ef58d8003437e3e7ee7e555fe64e7dbf'
PREFIX = 'al30-spec:'
PAIR_KEYS = {'label', 'value', 'quote', 'factId', 'sourceSha256', 'locator', 'sourceUrl'}
ROW_KEYS = {'format', 'projectId', 'runId', 'rowId', 'partNumber', 'reviewRevision', 'pairs'}
MEASUREMENT_UNITS = {'lb': 'lb', 'lbs': 'lb', 'pound': 'lb', 'pounds': 'lb',
                     'kg': 'kg', 'oz': 'oz', 'in': 'in', 'inch': 'in', 'inches': 'in',
                     '"': 'in', '”': 'in', '″': 'in'}
MEASUREMENT_SPELLING = re.compile(
    r'([0-9]+(?:[.,][0-9]+|[- ][0-9]+/[0-9]+)?)\s*([A-Za-z]+|["”″])\.?\Z')
# Properties with unresolved disagreements in the reviewed 618 evidence log.
DISPUTED = {
    '2003': r'pressure relief|thermal relief|\bpr-750\b',
    '2003-BOX': r'\bfuse\b|\b(?:width|length)\b',
    '2003-CON': r'\bfuse\b',
    'DEF-1000': r'flow rate|pumping capacity|gal(?:lons)?\s*(?:/|per)\s*min',
    'DEF-52H33S': r'working pressure|swivel inlet|supply side|delivery (?:end|hose thread)|\bbspt\b',
    'PR-750': r'hose material|rubber|polymers?|compatib|pump ratios?|\b[3519]:1\b',
    'PR-100': r'hose thread|\b(?:1/4|3/8)\s*["”]?\s*npt\b',
    'DEF-58': r'\bweight\b|\b(?:0[,.]8|1[,.]0)\s*kg\b',
}


@dataclass(frozen=True)
class PairAuthority:
    records: dict
    measurements: dict
    root: Path

    def reviewed_pairs(self, base, row, choice):
        return read_reviewed_pairs(base, row, choice, self)


def attestation(payload, reviewed_sha256):
    if not isinstance(payload, dict) or set(payload) != ROW_KEYS or payload.get('format') != FORMAT:
        raise ValueError('AL30_SPEC_PACKET_INVALID')
    if ((payload['projectId'], payload['runId']) != (PROJECT, RUN)
            or not isinstance(payload['reviewRevision'], str) or not SHA.fullmatch(payload['reviewRevision'])
            or digest(payload) != reviewed_sha256):
        raise ValueError('AL30_SPEC_REVIEW_DIGEST_MISMATCH')
    return digest({'format': FORMAT, 'purpose': 'independent-review', 'payloadSha256': reviewed_sha256})


def _measurement_choices(rows):
    return [{'kind': 'SOURCE_AL', 'requestId': pair['factId']}
            for row in rows for pair in row.get('pairs', ())
            if isinstance(pair, dict) and str(pair.get('factId', '')).startswith('al30-source:')]


def same_measurement_spelling(literal, stored):
    """Match the stored quantity without converting or changing the output text."""
    actual = MEASUREMENT_SPELLING.fullmatch(literal)
    expected = MEASUREMENT_SPELLING.fullmatch(stored)
    if not actual or not expected:
        return False
    unit = MEASUREMENT_UNITS.get(actual[2].lower())
    return (unit is not None and unit == MEASUREMENT_UNITS.get(expected[2].lower())
            and actual[1].replace(',', '.').replace('-', ' ') == expected[1].replace(',', '.').replace('-', ' '))


def checked_pairs(base, row, payload, measurements, root):
    from product_mvp.operator.agent_text_evidence import claim_resolver
    from product_mvp.operator.agent_text_records import _facts
    from product_mvp.operator.al30_source_records import reviewed_source
    from product_mvp.operator.specification_draft import parameter_key

    if (not in_al30_scope(base, row)
            or (is_729_handoff(base) and (payload['projectId'], payload['runId']) != (base['projectId'], base['runId']))
            or (payload['rowId'], payload['partNumber']) != (row['rowId'], row['partNumber'])
            or payload['reviewRevision'] != base['reviewRevision'] or row.get('identityStatus') != 'EXACT'
            or row.get('rowRunStatus') != 'SUCCEEDED' or row.get('status') in {'HOLD', 'STOPPED', 'REJECTED'}):
        raise ValueError('AL30_SPEC_SCOPE_OR_REVISION_CHANGED')
    if not isinstance(payload['pairs'], list) or len(payload['pairs']) > 100:
        raise ValueError('AL30_SPEC_PAIRS_INVALID')
    allowed_facts = _facts(base, row)
    resolve = claim_resolver(base, root)
    keys = set()
    for pair in payload['pairs']:
        if (not isinstance(pair, dict) or set(pair) != PAIR_KEYS
                or any(not isinstance(pair[key], str) or not 1 <= len(pair[key].strip()) <= 2000
                       for key in PAIR_KEYS - {'locator'})
                or not SHA.fullmatch(pair['sourceSha256']) or pair['value'] not in pair['quote']):
            raise ValueError('AL30_SPEC_PAIR_NOT_VERBATIM')
        key = parameter_key(pair['label'])
        if key in keys or re.search(DISPUTED.get(row['partNumber'], r'(?!)'),
                                    pair['label'] + ' ' + pair['quote'], re.I):
            raise ValueError('AL30_SPEC_DUPLICATE_OR_DISPUTED_PARAMETER')
        keys.add(key)
        fact_id = pair['factId']
        if fact_id.startswith('al30-source:'):
            field = (measurements.get(fact_id, {}).get('cell') or {}).get('field')
            choice = {'rowId': row['rowId'], 'field': field, 'kind': 'SOURCE_AL', 'requestId': fact_id}
            _, proof = reviewed_source(base, row, choice, measurements, root)
            source = proof['sourceAL']
            if (field != pair['label'] or not same_measurement_spelling(pair['value'], source['sourceQuantity'])
                    or pair['quote'] not in source['witness']
                    or any(pair[k] != source[k] for k in ('sourceSha256', 'sourceUrl', 'locator'))):
                raise ValueError('AL30_SPEC_MEASUREMENT_MISMATCH')
            continue
        fact = allowed_facts.get(fact_id, {})
        capture = fact.get('sourceCapture') or {}
        if (pair['sourceUrl'] != fact.get('sourceUrl') or not isinstance(pair['locator'], str)
                or type(capture.get('sourceId')) is not int):
            raise ValueError('AL30_SPEC_SOURCE_MISMATCH')
        claim = {key: pair[key] for key in ('factId', 'sourceSha256', 'locator', 'quote')}
        claim.update(claimId='specification', rowId=row['rowId'], projectId=base['projectId'],
                     sourceId=str(capture['sourceId']), sourceBinding=digest(binding(base)))
        if resolve(claim).get('quoteVerified') is not True:
            raise ValueError('AL30_SPEC_QUOTE_NOT_VERIFIED')
    return payload['pairs']


def load_pair_authority(connection, base, root, choices):
    from product_mvp.operator.al30_source_records import load_source_authority

    if (not isinstance(choices, (tuple, list))
            or ((base.get('projectId'), base.get('runId')) != (PROJECT, RUN) and not is_729_handoff(base))):
        return None
    refs = sorted({choice['specPairsRequestId'] for choice in choices
                   if isinstance(choice, dict) and choice.get('kind') == 'SPECIFICATION'
                   and isinstance(choice.get('specPairsRequestId'), str)
                   and re.fullmatch(r'al30-spec:[0-9a-f]{64}', choice['specPairsRequestId'])})
    if not refs:
        return None
    records = dict(connection.execute(
        """SELECT receipt->>'requestId',receipt->'record' FROM operator_review_groups
           WHERE run_id=%s AND request_payload->>'format'=%s AND receipt->>'requestId'=ANY(%s)""",
        (base['runId'], FORMAT, refs)))
    sources = load_source_authority(connection, base, _measurement_choices(r['payload'] for r in records.values()))
    return PairAuthority(records, sources or {}, root)


def read_reviewed_pairs(base, row, choice, authority):
    reference = choice['specPairsRequestId']
    record = authority.records.get(reference) if isinstance(authority, PairAuthority) else None
    if not record or reference != PREFIX + digest(record) or record['sourceBinding'] != binding(base):
        raise ValueError('AL30_SPEC_ATTESTED_RECEIPT_REQUIRED')
    if is_729_handoff(base):
        previous = _predecessor_pairs(record['predecessorReceipt'])
        if (digest(record['payload']) != record['mappedPayloadSha256']
                or len(previous['pairs']) != len(record['payload']['pairs'])
                or any({k: v for k, v in original.items() if k != 'factId'}
                       != {k: v for k, v in current.items() if k != 'factId'}
                       for original, current in zip(previous['pairs'], record['payload']['pairs'], strict=True))):
            raise ValueError('AL30_SPEC_729_ATTESTATION_CHANGED')
    elif record['attestation'] != attestation(record['payload'], record['reviewedSha256']):
        raise ValueError('AL30_SPEC_ATTESTED_RECEIPT_REQUIRED')
    return checked_pairs(base, row, record['payload'], authority.measurements, authority.root)


def stage_pairs(store, payload, reviewed_sha256, independent_attestation):
    from psycopg.types.json import Jsonb
    from product_mvp.inputs.cell_scope import allows, row_scope
    from product_mvp.operator.al30_source_records import load_source_authority
    from product_mvp.operator.review import decorate
    from product_mvp.operator.workflow import lock

    if attestation(payload, reviewed_sha256) != independent_attestation:
        raise ValueError('AL30_SPEC_ATTESTATION_MISMATCH')
    with store.connect() as connection:
        lock(connection, RUN)
        envelope = store._envelope(connection, RUN)
        store._require_current_member(connection, RUN, envelope, head=True)
        base = decorate(envelope, store._events(connection, RUN))
        rows = [row for row in base['rows'] if row['rowId'] == payload['rowId']]
        if len(rows) != 1 or not allows(row_scope(rows[0]), 'Specification'):
            raise ValueError('AL30_SPEC_CELL_OUTSIDE_SCOPE')
        measurements = load_source_authority(connection, base, _measurement_choices([payload]))
        pairs = checked_pairs(base, rows[0], payload, measurements or {}, store.reports.root.parent)
        if not pairs:
            return {'state': 'EMPTY', 'reason': 'NO_VERIFIED_ATOMIC_FACTS', 'rowId': payload['rowId']}
        record = {'sourceBinding': binding(base), 'payload': payload, 'reviewedSha256': reviewed_sha256,
                  'attestation': independent_attestation}
        key = digest(record)
        reference = PREFIX + key
        identity = {'format': FORMAT, 'recordSha256': key, 'attestationSha256': independent_attestation}
        receipt = {'record': record, 'requestId': reference}
        previous = connection.execute(
            'SELECT request_payload,receipt FROM operator_review_groups WHERE run_id=%s AND idempotency_key=%s',
            (RUN, key)).fetchone()
        if previous is None:
            connection.execute('INSERT INTO operator_review_groups (run_id,idempotency_key,request_payload,receipt) VALUES (%s,%s,%s,%s)',
                               (RUN, key, Jsonb(identity), Jsonb(receipt)))
        elif previous != (identity, receipt):
            raise ValueError('AL30_SPEC_RECEIPT_CONTENT_DIFFERS')
        return {'state': 'STAGED', 'requestId': reference, 'rowId': payload['rowId'],
                'pairs': len(pairs), 'idempotentReplay': previous is not None}



def _predecessor_pairs(receipt):
    record = receipt['record']
    if (receipt['requestId'] != PREFIX + digest(record)
            or record['attestation'] != attestation(record['payload'], record['reviewedSha256'])):
        raise ValueError('AL30_SPEC_729_PREDECESSOR_INVALID')
    return record['payload']


def stage_729_pairs(store, raw, expected_revision):
    from hashlib import sha256
    import json

    from psycopg.types.json import Jsonb
    from product_mvp.inputs.cell_scope import allows, row_scope
    from product_mvp.operator.agent_text_records import _facts
    from product_mvp.operator.review import decorate
    from product_mvp.operator.workflow import lock

    if sha256(raw).hexdigest() != _HANDOFF_PACKET_SHA:
        raise ValueError('AL30_SPEC_729_PACKET_REQUIRED')
    packet = json.loads(raw)
    run = packet['destination']['runId']
    if packet['destination']['baseRevision'] != expected_revision:
        raise ValueError('AL30_SPEC_SCOPE_OR_REVISION_CHANGED')
    with store.connect() as connection:
        lock(connection, run)
        envelope = store._envelope(connection, run)
        store._require_current_member(connection, run, envelope, head=True)
        base = decorate(envelope, store._events(connection, run))
        if not is_729_handoff(base):
            raise ValueError('AL30_SPEC_SCOPE_OR_REVISION_CHANGED')
        rows = {row['rowId']: row for row in base['rows']}
        current_binding = binding(base)
        records = []
        for entry in packet['cells']:
            predecessor = entry['receipt']
            previous = _predecessor_pairs(predecessor)
            row = rows[previous['rowId']]
            if (row['sourceRow'] != entry['sourceRow'] or row['partNumber'] != previous['partNumber']
                    or not allows(row_scope(row), 'Specification')):
                raise ValueError('AL30_SPEC_CELL_OUTSIDE_SCOPE')
            facts = _facts(base, row)
            pairs = []
            for pair in previous['pairs']:
                matches = [key for key, fact in facts.items()
                           if (fact.get('sourceUrl'), fact.get('sourceSha256'), fact.get('sourceMethod', fact.get('method')))
                           == (pair['sourceUrl'], pair['sourceSha256'], pair['locator'])
                           and pair['quote'] in (fact.get('excerpt') or '')]
                if len(matches) != 1:
                    raise ValueError(f"AL30_SPEC_729_CURRENT_FACT_UNAVAILABLE:{row['partNumber']}")
                pairs.append({**pair, 'factId': matches[0]})
            payload = {**previous, 'projectId': base['projectId'], 'runId': run,
                       'reviewRevision': expected_revision, 'pairs': pairs}
            checked_pairs(base, row, payload, {}, store.reports.root.parent)
            records.append({'sourceBinding': current_binding, 'payload': payload,
                            'mappedPayloadSha256': digest(payload), 'predecessorReceipt': predecessor})
        if len(records) != 17 or len({r['payload']['rowId'] for r in records}) != 17:
            raise ValueError('AL30_SPEC_729_EXPECTED_17_CELLS')
        choices = []
        for record in records:
            key = digest(record)
            reference = PREFIX + key
            identity = {'format': FORMAT, 'recordSha256': key, 'proofSha256': _HANDOFF_PACKET_SHA}
            receipt = {'requestId': reference, 'record': record}
            saved = connection.execute(
                'SELECT request_payload,receipt FROM operator_review_groups WHERE run_id=%s AND idempotency_key=%s',
                (run, key),
            ).fetchone()
            if saved is None:
                connection.execute('''INSERT INTO operator_review_groups(run_id,idempotency_key,request_payload,receipt)
                                      VALUES (%s,%s,%s,%s)''', (run, key, Jsonb(identity), Jsonb(receipt)))
            elif saved != (identity, receipt):
                raise ValueError('AL30_SPEC_RECEIPT_CONTENT_DIFFERS')
            choices.append({'rowId': record['payload']['rowId'], 'field': 'Specification',
                            'kind': 'SPECIFICATION', 'specPairsRequestId': reference})
        return {'choices': choices, 'withheld': packet['withheld']}
