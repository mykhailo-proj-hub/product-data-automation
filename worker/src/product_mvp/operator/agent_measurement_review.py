"""Recompute the authority of a worker-staged decision from this exact BASE."""
from decimal import Decimal
import re

from .agent_measurements import (
    AXES, CHOICE, MEASURES, PREFIX, VERSION, cell_proof, require, text,
)
from .source_binding import binding, digest


def verify_retained(base, record, storage_root):
    from product_mvp.evidence.retained import resolve_retained_document
    from .measurement_delegation import verify_order

    rows = [r for r in base['rows'] if r['rowId'] == record['payload']['rowId']]
    require(len(rows) == 1, 'MEASUREMENT_ROW_NOT_CURRENT')
    from .owner_registry import resolve
    order = record['order']
    decision = resolve(storage_root, base, rows[0], 'Weight')
    if decision or (order and order.get('weight')):
        require(decision and order and order['weight'] == dict(
            decisionRef=decision['letter'], ownerWords=decision['words'])
            and decision['value'] == dict(amount=record['payload']['values']['Weight']['value'], unit='lb'),
            'OWNER_MASS_DECISION_REQUIRED')
    # Physical Specification exclusions still need the independent scope file.
    if not decision or order['excludePhysicalSpecification']:
        verify_order(storage_root, base, rows[0], order)
    return verify(base, rows[0], record, read=lambda fact: resolve_retained_document(storage_root, fact))


def _source(base, row, entry, read):
    key = entry['targetKey']
    target = base['reviewTargets'][key]
    fact = target['fact']
    parent = target['sourceTargetKey']
    decision = base['currentDecisions'][parent]
    source = base['reviewTargets'][parent]
    require(target['rowId'] == row['rowId'] == source['rowId']
            and source['kind'] == 'SOURCE_APPLICABILITY' and decision['action'] == 'APPROVE'
            and decision['decisionId'] == target['sourceApprovalId']
            and decision['revisionSha256'] == target['sourceRevisionSha256']
            and target['kind'] == 'SOURCE_FACT' and fact['claimScope'] == 'EXACT_VARIANT'
            and fact['sourceSha256'] == entry['sourceSha256'] == row['sourceSha256']
            and fact['sourceUrl'] == fact['sourceCapture']['sourceUrl']
            and target['evidenceRef'] == entry['locator'] == fact['ref']
            and target['value'] == fact['value'] and fact.get('sourceUrl')
            and entry['quote'] in fact['excerpt'], 'MEASUREMENT_QUOTE_NOT_CURRENT')
    prior = base['currentDecisions'].get(key, {})
    require(prior.get('action') in (None, 'APPROVE'), 'MEASUREMENT_EVIDENCE_REJECTED')
    if read is not None:
        document = read(fact)
        require(document.sha256 == entry['sourceSha256']
                and entry['quote'].encode('utf-8') in document.body, 'MEASUREMENT_QUOTE_NOT_RETAINED')
    return {**entry, 'sourceUrl': fact['sourceUrl'], 'decisionIds': [decision['decisionId']],
            'sourceMethod': fact['method'], 'sourceCapture': fact['sourceCapture']}


def _owner_binding(base, row, payload, order):
    if order is None:
        return
    require(isinstance(order, dict) and order.keys() == {
        'decisionRef', 'projectId', 'runId', 'rowId', 'partNumber', 'sourceSha256',
        'payloadSha256', 'excludePhysicalSpecification', 'weight', 'massConflictRefs'}
        and text(order['decisionRef']) and order['payloadSha256'] == digest(payload)
        and all(order[k] == base[k] for k in ('projectId', 'runId'))
        and all(order[k] == row[k] for k in ('rowId', 'partNumber', 'sourceSha256'))
        and type(order['excludePhysicalSpecification']) is bool,
        'MEASUREMENT_ORDER_MISMATCH')
    mass = order['weight']
    if mass is None:
        require(order['massConflictRefs'] == [])
        return
    weight = payload['values'].get('Weight', {})
    require(weight.get('kind') == 'DELEGATED_WEIGHT' and mass.get('decisionRef') == order['decisionRef'])
    refs = order['massConflictRefs']
    from .owner_registry import _sources
    evidence = weight['evidence']
    require(isinstance(refs, list) and len(refs) == len(set(refs)) == len(evidence)
            and set(refs) == _sources(base, row).keys() == {e['targetKey'] for e in evidence},
            'MASS_CONFLICT_SCOPE_CHANGED')
    found = False
    for item in evidence:
        target = base['reviewTargets'][item['targetKey']]
        value = target['value']
        if target['label'] == 'Description':
            require('RAW_TEXT_REQUIRES_EDITORIAL_REVIEW' in target['fact']['method']
                    and 'descriptionNode' not in target['fact']
                    and re.search(r'\b(?:weighs?|weight|mass)\b', item['quote'], re.I),
                    'MASS_CONFLICT_SCOPE_CHANGED')
            continue
        if target['label'] == 'Specification':
            require(value['parameter'].casefold() == 'weight')
            value = value['value']
        else:
            require(target['label'] == 'Weight')
        require(isinstance(value, str) and value in item['quote'])
        found |= bool(re.fullmatch(re.escape(weight['value']) + r'\s+lbs?\.?', value, re.I))
    require(found, 'OWNER_MASS_READING_CHANGED')


def _exclusion(base, row, payload, order, request_id):
    if not order or not order['excludePhysicalSpecification']:
        return None
    from .unconfirmed import _blank, METHOD
    cell = _blank(base, row, 'Specification')
    rid = row['rowId']
    require(cell and base['automaticFieldPolicies']['Specification']['requirement'] == 'CONDITIONAL'
            and row['automaticFields']['Specification']['status'] != 'ACCEPTED'
            and not any(t.get('rowId') == rid and t.get('label') == 'Specification'
                        and (k in base.get('currentDecisions', {}) or t['kind'] not in {'FIELD','SOURCE_FACT'})
                        for k, t in base['reviewTargets'].items()), 'SPECIFICATION_DECISION_PRESENT')
    pairs = [f for f in row['fields'] if f['name'] == 'Specification']
    require(pairs and all(f.get('claimScope') == 'EXACT_VARIANT' and f.get('sourceSha256') == row['sourceSha256']
            and isinstance(f.get('value'), dict) for f in pairs), 'SPECIFICATION_SCOPE_CHANGED')
    labels = [f['value']['parameter'].strip().casefold() for f in pairs]
    require(len(labels) == len(set(labels)) and set(labels) <= {'weight', 'dimensions'},
            'SPECIFICATION_SCOPE_CHANGED')
    for label, pair in zip(labels, pairs, strict=True):
        if label == 'dimensions':
            require(pair['claimStatus'] == 'MISSING' and pair['reviewRequired'] is True
                    and AXES <= payload['values'].keys(), 'DIMENSIONS_ARE_NOT_UNCONFIRMED')
    held = {k for k, names in base.get('sourceConflicts', {}).get(rid, {}).items() if 'Specification' in names}
    require(held.issubset(order['massConflictRefs']), 'SPECIFICATION_CONFLICT_OUT_OF_SCOPE')
    return {'method': METHOD, 'policyVersion': 'EXCLUDED_PHYSICAL_SPECIFICATION_V1', 'actorKind': 'SYSTEM',
            'reason': 'PHYSICAL_PARAMETERS_EXCLUDED', 'rowId': rid, 'field': 'Specification',
            'columnIndex': cell['columnIndex'], 'requestId': request_id, 'decisionRef': order['decisionRef'],
            'inputSha256': digest([base['projectId'], base['inputSnapshotId'], row['sourceRow'],
                                   row['partNumber'], row.get('m01CellScope'), cell]),
            'pairsSha256': digest(pairs), 'orderSha256': digest(order)}


def verify(base, row, record, *, read=None):
    """Validate the full coverage again on every use, including the order and both votes."""
    from product_mvp.fields.automatic import vetoes, conflict_fields
    from .unconfirmed import _blank
    from .source_review import source_options

    require(record.keys() == {'payload', 'order', 'passes'})
    payload, order = record['payload'], record['order']
    require(payload.keys() == {'projectId', 'runId', 'rowId', 'partNumber', 'sourceBinding', 'values'}
            and all(base[k] == payload[k] for k in ('projectId', 'runId'))
            and all(row[k] == payload[k] for k in ('rowId', 'partNumber'))
            and payload['sourceBinding'] == binding(base), 'MEASUREMENT_BINDING_CHANGED')
    blocked, veto = vetoes(base, row)
    require(not veto and base.get('currentAuthority') is not False and not base.get('integrityReason')
            and base['automaticContextCurrent'] is True and not row.get('errorCode')
            and row.get('rowRunStatus') == 'SUCCEEDED' and row['identityStatus'] == 'EXACT'
            and row.get('bridge', {}).get('outcome') == 'FOUND' and source_options(base, row)[3]
            and not row.get('rowLeaveEmpty', {}).get('valid') and not row.get('rowNotFound', {}).get('valid'),
            'MEASUREMENT_ROW_NOT_CURRENT')
    values = payload['values']
    require(isinstance(values, dict) and values and values.keys() <= MEASURES and not blocked.intersection(values))
    _owner_binding(base, row, payload, order)
    payload_hash = digest([payload, order])
    votes = record['passes']
    require(isinstance(votes, list) and len(votes) == 2)
    for role, vote in zip(('evaluator', 'checker'), votes, strict=True):
        require(text(vote.get('model'), 80) and vote == {
            'role': role, 'actor': 'AI_AGENT', 'agent': 'product-approver', 'skillVersion': VERSION,
            'model': vote['model'], 'verdict': 'APPROVE', 'reviewedSha256': payload_hash},
            'MEASUREMENT_REVIEW_REQUIRED')
    rid = row['rowId']
    request_id = PREFIX + digest(record)
    conflicts = conflict_fields(base, row)
    unresolved = physical_conflicts(row)
    require(unresolved <= values.keys(), 'UNRESOLVED_PHYSICAL_FIELD')
    proofs = {}
    for name, item in values.items():
        require(_blank(base, row, name), 'MEASUREMENT_CELL_NOT_EMPTY')
        auto = row['automaticFields'][name]
        held = name in conflicts or name in unresolved
        require(auto['status'] != 'HOLD' or
                (auto['reason'] == 'SOURCE_CONFLICT' and name in conflicts) or
                (auto['reason'] == 'PHYSICAL_SOURCE_CONFLICT' and unresolved),
                'MEASUREMENT_UNRELATED_HOLD')
        exact = auto['status'] == 'ACCEPTED' or (not held and has_current_value(row, name))
        owner = order.get('weight') if name == 'Weight' and order else None
        if owner:
            owner = dict(owner, amount=item['value'], unit=item['unit'])
        proof = cell_proof(name, item, part=row['partNumber'], model=votes[0]['model'],
                           exact=exact, conflict=held, owner=owner)
        sources = [_source(base, row, entry, read) for entry in proof['evidence']]
        covered = {k for k, names in base.get('sourceConflicts', {}).get(rid, {}).items() if name in names}
        require(covered <= {e['targetKey'] for e in sources}, 'MEASUREMENT_HOLD_NOT_CITED')
        proofs[name] = dict(proof, sources=sources, requestId=request_id, reviewedSha256=payload_hash,
                            sourceBinding=payload['sourceBinding'], rowId=rid, field=name,
                            conflictTargets=sorted(covered))
    if values.keys() & AXES:
        axes = []
        for name in ('Length', 'Width', 'Height'):
            auto = row['automaticFields'][name]
            require(name in values or auto['status'] == 'ACCEPTED', 'MEASUREMENT_AXES_INCOMPLETE')
            axes.append(Decimal(values.get(name, auto)['value']))
        require(axes[0] >= axes[1] >= axes[2] > 0, 'MEASUREMENT_AXES_INVALID')
    if order and order['excludePhysicalSpecification']:
        require('Specification' not in blocked, 'SPECIFICATION_DECISION_PRESENT')
    return {'requestId': request_id, 'proofs': proofs, 'record': record,
            'omission': _exclusion(base, row, payload, order, request_id)}


def physical_conflicts(row):
    """The physical preview suppresses the whole group. Only exempt the actual disputed fields."""
    current = row.get('physicalMeasurements') or {}
    if current.get('status') != 'HOLD':
        return set()
    require((current.get('bundle') or {}).get('sourceRowStatus') != 'HOLD',
            'MEASUREMENT_UNRELATED_HOLD')
    mass = current.get('weightDecision') or {}
    result = set()
    for code in current.get('conflicts', []):
        candidates = [c for c in current.get('candidates', ()) if c.get('evidenceId') == code]
        axes = {c.get('axis') for c in candidates} if candidates else {code}
        if mass.get('status') == 'HOLD' and code == mass.get('reason') and code != 'SOLD_UNIT_CONFLICT':
            axes = {'weight'}
        for axis in axes:
            require(axis in {'length', 'width', 'height', 'weight'}, 'MEASUREMENT_UNRELATED_HOLD')
            result.add(axis.title())
    require(result, 'MEASUREMENT_UNRELATED_HOLD')
    return result


def has_current_value(row, name):
    native = row.get('physicalMeasurements') or {}
    if native.get('status') == 'HOLD':
        if any(not c.get('reasons') for c in native.get('proofs', {}).get(name.lower(), [])):
            return True
        proposal = (native.get('autoDimensionDecision') or {}).get('proposedDimensions', {}).get(name)
        if proposal and native['autoDimensionDecision'].get('allSourcesApproved'):
            return True
    for key in ('physicalMeasurements', 'physicalFinalPreview'):
        value = row.get(key, {}).get('values', {}).get(name)
        if value and value.get('method') not in {'ENGINEERING_ESTIMATE', 'DERIVED_NET'}:
            return True
    return any(f['name'] == name and f.get('claimStatus') == 'SUPPORTED_CURRENT'
               and f.get('claimScope') == 'EXACT_VARIANT' and f.get('value') not in ('', None)
               for f in row.get('fields', []))


def choices_for(result):
    rid = result['record']['payload']['rowId']
    return [{'kind': CHOICE, 'requestId': result['requestId'], 'field': name, 'rowId': rid}
            for name in sorted(result['proofs'])]
