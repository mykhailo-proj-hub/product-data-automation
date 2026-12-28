"""Validate delegated physical decisions. Source conflicts remain in the BASE.

Approval-Letter: 20261214-013147-31ced6
Approval-Letter: 20261214-013246-f94f0b
"""
from copy import deepcopy
from decimal import Decimal
import re

from product_mvp.fields.measurements.estimate_proof import DECIMAL, validate_estimate
from product_mvp.fields.measurements.policy import rounded

ESTIMATES = '20261214-013246-f94f0b'
AXES = frozenset(('Length', 'Width', 'Height'))
MEASURES = AXES | {'Weight'}
CHOICE = 'REVIEWED_MEASUREMENT'
PREFIX = 'agent-measure:'
VERSION = '3.6'
SHA = re.compile(r'[0-9a-f]{64}\Z')
ACTOR = re.compile(r'product-approver@3\.6/[\w.-]{1,80}\Z')


def require(test, reason='DELEGATED_MEASUREMENT_INVALID'):
    if not test:
        raise ValueError(reason)


def text(s, n=2000):
    return isinstance(s, str) and 0 < len(s.strip()) <= n and s.strip() == s


def cell_proof(name, item, *, part, model, exact=False, conflict=False, owner=None):
    """Validate the complete original decimal, with no change of source units."""
    require(not exact, 'MEASURED_PHYSICAL_VALUE_TAKES_PRECEDENCE')
    require(name in MEASURES and isinstance(item, dict) and text(part, 120)
            and text(model, 80) and ACTOR.fullmatch(f'product-approver@{VERSION}/{model}'))
    keys = {'kind', 'value', 'unit', 'evidence'}
    require(keys <= item.keys())
    unit = 'lb' if name == 'Weight' else 'in'
    value = item['value']
    evidence = item['evidence']
    require(item['unit'] == unit and text(value) and DECIMAL.fullmatch(value)
            and Decimal(value) > 0 and isinstance(evidence, list) and 1 <= len(evidence) <= 16)
    for e in evidence:
        require(isinstance(e, dict) and set(e) == {'targetKey', 'sourceSha256', 'quote', 'locator'}
                and all(text(e[k]) and SHA.fullmatch(e[k]) for k in ('targetKey', 'sourceSha256', 'locator'))
                and text(e['quote'], 600), 'MEASUREMENT_EVIDENCE_REQUIRED')
    require(len({e['targetKey'] for e in evidence}) == len(evidence))
    common = dict(provenance=item['kind'], netVerified=False, sourceVerified=False,
                  unroundedValue=value, unit=unit, conflictRetained=conflict,
                  evidence=deepcopy(evidence), attribution={'agent': 'product-approver',
                  'actorKind': 'AI_AGENT', 'skillVersion': VERSION, 'model': model})
    if item['kind'] == 'DELEGATED_WEIGHT':
        require(name == 'Weight' and conflict and len(evidence) >= 2
                and item.keys() == keys | {'decisionRef', 'ownerWords'}
                and text(item['ownerWords']) and text(item['decisionRef'])
                and owner == dict(decisionRef=item['decisionRef'], ownerWords=item['ownerWords'],
                                  amount=value, unit=unit),
                'OWNER_MASS_DECISION_REQUIRED')
        # FINAL hashes the serialized excerpt. Preserve the stored JSONB key order.
        return dict(common, method='FINAL_DELEGATED_WEIGHT',
                    ownerWords=item['ownerWords'], decisionRef=item['decisionRef'])
    require(owner is None and item['kind'] == 'AI_ESTIMATE'
            and item.keys() == keys | {'basis', 'method', 'interval', 'confidence'}
            and text(item['method'], 300) and text(item['basis']), 'MEASUREMENT_ESTIMATE_REQUIRED')
    estimate = validate_estimate(name, value, {
        'kind': 'ESTIMATE', 'interval': item['interval'], 'confidence': item['confidence'],
        'basis': item['basis'], 'unit': unit, 'sourceVerified': False, 'evidencePartNumbers': [part],
    })
    lo, hi = map(Decimal, estimate['interval'])
    require(lo <= Decimal(rounded(name, value)) <= hi, 'DISPLAYED_ESTIMATE_OUT_OF_INTERVAL')
    return dict(common, method='FINAL_ESTIMATE', decisionRef=ESTIMATES, estimate=estimate,
                estimateMethod=item['method'])


def physical_fact(target, actor):
    """Eligibility of exact quoted source facts only. Never bless a bare pair."""
    if not ACTOR.fullmatch(str(actor)) or target.get('canApprove') is not True:
        return False
    fact = target.get('fact')
    if not isinstance(fact, dict) or not target.get('sourceApprovalId'):
        return False
    value = fact.get('value')
    name = target['label']
    if name == 'Specification' and isinstance(value, dict):
        from product_mvp.fields.measurements.labels import weight_kind, normalize_label
        key = normalize_label(value.get('parameter', '')).rstrip(':')
        if (weight_kind(key) not in {'NET', 'PLAIN'}
                and key not in {'length', 'width', 'height', 'dimensions', 'product dimensions', 'unit of measure'}):
            return False
        value = value.get('value')
    elif name not in MEASURES | {'Unit of Measure'}:
        return False
    return bool(fact.get('claimScope') == 'EXACT_VARIANT' and fact.get('claimStatus') == 'SUPPORTED_CURRENT'
                and target.get('value') == fact.get('value') and fact.get('name') == name
                and text(value) and text(fact.get('method'), 300) and text(fact.get('excerpt'), 8000)
                and value in fact['excerpt'] and text(fact.get('sourceUrl'))
                and SHA.fullmatch(str(target.get('evidenceRef', '')))
                and SHA.fullmatch(str(fact.get('sourceSha256', '')))
                and fact['sourceSha256'] == target.get('sourceSha256'))
