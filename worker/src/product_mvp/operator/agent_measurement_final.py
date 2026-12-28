"""Project a validated worker record. No user-supplied exemption flag is accepted."""
from product_mvp.fields.measurements.policy import rounded
from .agent_measurements import AXES, CHOICE, PREFIX, require
from .source_binding import binding


def _independent_description(field, rejected_refs):
    """The disputed raw paragraph must never be the source of a mass claim in text."""
    import re

    text = (field.get('finalProof', {}).get('agentText') or {}).get('payload', {})
    if (not text or not field.get('finalEligible') or not field.get('value')
            or text.get('values', {}).get('Description') != field['value']):
        return False
    claims = text.get('claims')
    if not isinstance(claims, list) or not claims:
        return False
    if any(not c.get('factId') or c['factId'] in rejected_refs for c in claims):
        return False
    # Claims about force capacity (lb force) are not mass claims.
    return not re.search(r'\b(?:weigh(?:s|t|ing)?|mass|pounds?|kilograms?|ounces?)\b'
                         r'|[\d.]\s*(?:lbs?\.?|kg|oz)\b(?![\s.]*force)',
                         field['value'], re.I)


def covers_physical_hold(base, rid, name, proof):
    """Letter 914. A reviewed axis can cover a group hold due only to mass."""
    if name not in AXES:
        return proof['conflictRetained']
    if (proof['conflictRetained'] is not False or proof.get('provenance') != 'AI_ESTIMATE'
            or proof.get('netVerified') is not False or base.get('sourceConflicts', {}).get(rid)):
        return False
    from .agent_measurement_review import physical_conflicts

    source, = [r for r in base['rows'] if r['rowId'] == rid]
    return physical_conflicts(source) == {'Weight'}


def covered_fields(base, row, reviewed):
    """Exempt only reviewed projections. All original conflict notes remain current."""
    if not reviewed:
        return set()
    current = base.get('sourceConflicts', {}).get(row['rowId'], {})
    derived = {}
    for f in row['fields']:
        if f.get('finalEligible') and f.get('status') != 'HOLD':
            derived[f['name']] = f
    covered = set()
    for name, expected in reviewed['proofs'].items():
        field = derived.get(name, {})
        actual = field.get('finalProof', {})
        if (not field.get('automaticAccepted') and all(actual.get(k) == v for k, v in expected.items())
                and field.get('value') == rounded(name, expected['unroundedValue'])
                and covers_physical_hold(base, row['rowId'], name, expected)):
            covered.add(name)
    order = reviewed['record']['order']
    if not order:
        return covered
    if 'Weight' in covered and order['weight']:
        raw = {k for k, names in current.items() if 'Description' in names}
        if (raw and raw.issubset(order['massConflictRefs'])
                and _independent_description(derived.get('Description', {}), raw)):
            covered.add('Description')
    if reviewed['omission']:
        field = derived.get('Specification', {})
        proof = field.get('finalProof', {})
        if (field.get('valueNotConfirmed') and field.get('value') == '' and field.get('status') == 'OMITTED'
                and all(proof.get(k) == v for k, v in reviewed['omission'].items())
                and ('Weight' in covered or not order['massConflictRefs'])):
            covered.add('Specification')
    return covered


def requires_replay(row, choices):
    """The absence of a field in a damaged envelope must not disable replay."""
    return ('measurementRecord' in row or
            any(c.get('kind') == CHOICE and c.get('rowId') == row['rowId'] for c in choices) or
            any(str((f.get('finalProof') or {}).get('requestId', '')).startswith(PREFIX)
                or (f.get('finalProof') or {}).get('method') == 'FINAL_DELEGATED_WEIGHT'
                or (f.get('finalProof') or {}).get('policyVersion') == 'EXCLUDED_PHYSICAL_SPECIFICATION_V1'
                for f in row.get('fields', ())))


def replay_projection(base, source_row, row, choices, *, storage_root=None):
    """D5 and policy reads repeat the semantic checks on the server-built envelope."""
    from .agent_measurement_review import choices_for, verify

    selected = [c for c in choices if c.get('kind') == CHOICE and c.get('rowId') == row['rowId']]
    if not requires_replay(row, choices):
        return None
    require(selected and 'measurementRecord' in row, 'MEASUREMENT_RECORD_MISSING')
    require(source_row['rowId'] == row['rowId'] and source_row['partNumber'] == row['partNumber'])
    if storage_root is not None:
        from .agent_measurement_review import verify_retained
        verified = verify_retained(base, row['measurementRecord'], storage_root)
    else:
        verified = verify(base, source_row, row['measurementRecord'])
    require(sorted(selected, key=lambda c: c['field']) == choices_for(verified))
    for name, expected in verified['proofs'].items():
        fields = [f for f in row['fields'] if f['name'] == name]
        require(len(fields) == 1)
        field = fields[0]
        require(field['finalEligible'] is True and field['automaticAccepted'] is False
                and field['value'] == rounded(name, expected['unroundedValue'])
                and all(field['finalProof'].get(k) == v for k, v in expected.items()),
                'MEASUREMENT_PROJECTION_CHANGED')
    return verified


def agent_eligible(report, target, field, base):
    if (not base or not report.get('sourceCurrent') or not field.get('finalEligible')
            or report.get('projectId') != base.get('projectId')
            or field.get('finalProof', {}).get('sourceBinding') != binding(base)):
        return False
    try:
        rid = target['rowId']
        row, = (r for r in report['rows'] if r['rowId'] == rid)
        original, = (r for r in base['rows'] if r['rowId'] == rid)
        record = replay_projection(base, original, row, report['proposal']['choices'])
        if record and target['label'] in record['proofs']:
            return True
        from .agent_measurement_source import final_source
        return final_source(report, base, original, field)
    except (AttributeError, KeyError, IndexError, TypeError, ValueError):
        return False
    return False
