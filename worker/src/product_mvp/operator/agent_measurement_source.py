"""Exact, non-estimated measurements offered to the local product approver."""
from .agent_measurements import ACTOR, MEASURES, SHA, physical_fact, text


def _quoted(source, row, label, value):
    return (source.get('name') == label and text(value)
            and source.get('claimScope') == 'EXACT_VARIANT'
            and source.get('claimStatus') == 'SUPPORTED_CURRENT'
            and text(source.get('sourceUrl')) and text(source.get('method'), 300)
            and source.get('sourceSha256') == row.get('sourceSha256')
            and SHA.fullmatch(str(source.get('sourceSha256', ''))) is not None
            and text(source.get('excerpt'), 8000) and value in source['excerpt'])


def source_eligible(report, target, actor):
    """Source-conflict annotations are independent of a target's claimStatus."""
    if not ACTOR.fullmatch(str(actor)) or target.get('canApprove') is not True:
        return False
    rid, label = target.get('rowId'), target.get('label')
    if report is None:
        # Standalone syntax check for an unbound fact. Imports always supply a report.
        return not rid and target.get('kind') == 'SOURCE_FACT' and physical_fact(target, actor)
    if not rid or report.get('currentAuthority') is False or report.get('integrityReason'):
        return False
    rows = [r for r in report['rows'] if r['rowId'] == rid]
    if len(rows) != 1 or rows[0].get('identityStatus') != 'EXACT':
        return False
    row = rows[0]
    identities = [k for k, t in report['reviewTargets'].items()
                  if t.get('rowId') == rid and t.get('kind') == 'IDENTITY'
                  and t.get('value') == row.get('partNumber') and t.get('canApprove') is not False
                  and report['currentDecisions'].get(k, {}).get('action') == 'APPROVE']
    if len(identities) != 1:
        return False
    conflicts = report.get('sourceConflicts', {}).get(rid, {})
    affected = {label}
    if label == 'Specification':
        from .source_conflicts import _fields
        affected.update(_fields(target))
    if any(affected.intersection(names) for names in conflicts.values()):
        return False
    if target['kind'] == 'SOURCE_FACT':
        parent = report['currentDecisions'].get(target.get('sourceTargetKey'), {})
        return (parent.get('action') == 'APPROVE' and parent.get('decisionId') == target.get('sourceApprovalId')
                and target.get('sourceSha256') == row.get('sourceSha256') and physical_fact(target, actor))
    if target['kind'] != 'FIELD' or label not in MEASURES | {'Unit of Measure'}:
        return False
    pos = target.get('position')
    if type(pos) != int or not 0 <= pos < len(row.get('fields', ())):
        return False
    raw = row['fields'][pos]
    return raw.get('value') == target.get('value') and _quoted(raw, row, label, target.get('value'))


def final_source(report, base, source_row, field):
    """Only a native exact selection. A shape rule, conversion or estimate cannot enter here."""
    from product_mvp.fields.measurements.physical import build_reviewed_measurements
    from product_mvp.fields.measurements.policy import canonical_unit
    from .source_review import source_options

    name, rid = field['name'], source_row['rowId']
    proof = field['finalProof']
    if any(name in group for group in base.get('sourceConflicts', {}).get(rid, {}).values()):
        return False
    facts, _, _, eligible = source_options(base, source_row)
    if not eligible:
        return False
    choice, = (c for c in report['proposal']['choices'] if c['rowId'] == rid and c['field'] == name)
    physical = build_reviewed_measurements(source_row, facts.values(), identity_approved=True)
    if physical['status'] == 'HOLD':
        return False
    if name == 'Unit of Measure':
        from product_mvp.fields.unit_of_measure import normalize_explicit_unit
        if choice['kind'] != 'SOURCE' or proof.get('method') != 'FINAL_SOURCE':
            return False
        selected = facts[choice['ref']]
        return (proof.get('sources') == [selected] and _quoted(selected, source_row, name, selected.get('value'))
                and normalize_explicit_unit(selected['value']) == physical['unitOfMeasure']['value'] == field['value']
                and proof.get('unitOfMeasureContextSha256') == physical['sourceContextSha256'])
    measured = physical['values'][name]
    if (choice['kind'] != 'PHYSICAL' or proof.get('method') != 'FINAL_PHYSICAL'
            or not measured or measured.get('method') not in {'SOURCE_DECLARED','OBSERVED'}
            or proof.get('physicalMeasurement') != measured or field['value'] != measured['value']
            or proof.get('physicalSourceContextSha256') != physical['sourceContextSha256']):
        return False
    axis = measured.get('manufacturerAxis', name.lower())
    expected_unit = 'lb' if name == 'Weight' else 'in'
    for candidate in physical['proofs'].get(axis, []):
        if (candidate.get('reasons') or not candidate.get('sourceUnit')
                or canonical_unit(candidate['sourceUnit']) != expected_unit
                or candidate['quantity']['value'] != measured['unroundedValue']):
            continue
        for src in facts.values():
            value = src.get('value')
            raw = value.get('value') if isinstance(value,dict) else value
            if (raw == candidate['rawValue'] and candidate['quote'] == src.get('excerpt')
                    and src.get('name') in {name, 'Specification'}
                    and _quoted(src, source_row, src['name'], raw)):
                return True
    return False
