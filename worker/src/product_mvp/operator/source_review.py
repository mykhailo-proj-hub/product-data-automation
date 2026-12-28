"""Current source-review bindings and approved selectors shared by consumers.

These helpers read revision-bound state; they never grant or persist approval.
"""
from __future__ import annotations

from product_mvp.operator.source_binding import binding, digest


def source_options(report, row):
    """Selectors resolve only to current human-approved exact facts or assets."""
    targets = report.get('reviewTargets', {})
    approved = {k: e for k, e in report.get('currentDecisions', {}).items()
                if e.get('action') == 'APPROVE' and targets.get(k, {}).get('canApprove')
                and targets[k].get('rowId') == row['rowId']
                and e.get('revisionSha256') == report['reviewRevision']}
    facts, assets = {}, {}
    # The source selector consumes the authoritative projection as data. Photo
    # policy depends on source selectors; this lower-level module must not import it.
    excluded_assets = set(report.get('photoSelection', {}).get('excludedTargetKeys', []))
    for key, event in approved.items():
        t = targets[key]
        if t['kind'] == 'FIELD':
            f = row['fields'][t['position']]
            if f.get('name') == 'Accessories':
                continue
            from product_mvp.collection.variant_object import tagged
            # Tagged editorial facts use the separately verified SOURCE_FACT
            # route. A historical generic FIELD approval cannot attest M1.
            if tagged(f.get('method')) or tagged(f.get('sourceMethod')):
                continue
            if f.get('claimScope') == 'EXACT_VARIANT' and f.get('claimStatus') == 'SUPPORTED_CURRENT' and not f.get('reviewRequired', True):
                facts[key] = {**f, 'decisionIds': [event['decisionId']]}
        if t['kind'] == 'ASSET' and key not in excluded_assets:
            assets[key] = {**row['assets'][t['position']], 'decisionIds': [event['decisionId']]}
        if t['kind'] == 'PDF_SOURCE' and row.get('fallbackGate', {}).get('eligible'):
            matched = [a for a in row.get('assets', []) if a.get('sha256') == row.get('fallback', {}).get('sourceSha256')]
            if len(matched) == 1:
                assets[key] = {**matched[0], 'decisionIds': [event['decisionId']]}
    ids = {e['decisionId'] for e in approved.values()}
    for i, f in enumerate(row.get('fallbackResolution', {}).get('approvedClaims', [])):
        p = f['provenance']
        if {p['sourceDecisionId'], p['cellDecisionId']} <= ids:
            facts['pdf:' + str(i)] = {**f, **p, 'decisionIds': [p['sourceDecisionId'], p['cellDecisionId']]}
    for i, f in enumerate(row.get('fallbackResolution', {}).get('approvedMeasurements', [])):
        p = f['provenance']
        if row.get('fallbackGate', {}).get('eligible') and {p['sourceDecisionId'], p['cellDecisionId']} <= ids:
            facts['pdf-physical:' + str(i)] = {**f, **p, 'decisionIds': [p['sourceDecisionId'], p['cellDecisionId']]}
    identity = (row.get('identityStatus') == 'EXACT' and any(targets[k]['kind'] == 'IDENTITY' for k in approved)
                or row.get('fallbackGate', {}).get('eligible') and any(targets[k]['kind'] == 'PDF_SOURCE' for k in approved))
    stopped = any(e.get('action') in {'STOP', 'REJECT'} and targets.get(k, {}).get('kind') in {'RUN', 'ROW'}
                  and targets[k].get('rowId') in (None, row['rowId']) for k, e in report.get('currentDecisions', {}).items())
    conflict = row.get('status') == 'HOLD' or any(f.get('claimStatus') == 'CONFLICT' for f in row.get('fields', []))
    alternatives = {}
    for f in row.get('fields', []):
        if f.get('name') == 'Accessories':
            continue
        if f.get('claimStatus') == 'SUPPORTED_CURRENT' and f.get('claimScope') == 'EXACT_VARIANT':
            value = f.get('value')
            # Different specification parameters are separate atomic claims.
            from product_mvp.fields.automatic import specification_key
            parameter = specification_key(f) if isinstance(value, dict) and isinstance(value.get('parameter'), str) and f['name'] == 'Specification' else ''
            alternatives.setdefault((f['name'], parameter), set()).add(digest(value.get('value') if parameter else value))
    eligible = bool(identity and not stopped and not conflict and not any(len(v) > 1 for v in alternatives.values())
                    and row.get('rowRunStatus') == 'SUCCEEDED')
    return facts, assets, approved, eligible
