"""Only a server-projected FINAL veto may open the human action on a found item."""
from product_mvp.fields.automatic import vetoes
from product_mvp.fields.measurements.physical import build_measurement_preview
from product_mvp.inputs.cell_scope import allows, row_scope

from .row_not_found import cascade_material, digest


def blocking_hold(report, row, authority):
    bridge = row.get('bridge', {})
    rid = row['rowId']
    if (bridge.get('format') != 'M02_BRIDGE_ROW_RESULT_V1' or bridge.get('outcome') != 'FOUND'
            or bridge.get('identityStatus') != 'EXACT' or row.get('identityStatus') != 'EXACT'
            or row.get('rowRunStatus') != 'SUCCEEDED' or authority.get('bridge') != bridge
            or rid != authority.get('runtimeRowId') or report.get('automaticContextCurrent') is not True
            or not report.get('reviewRevision') or report['reviewRevision'] != authority.get('sourceReviewRevision')
            or vetoes(report, row)[1]):
        return None
    conflicts = report.get('sourceConflicts', {}).get(rid, {})
    automatic = row.get('automaticFields', {})
    weight = automatic.get('Weight', {})
    mass = weight.get('status') == 'HOLD' and weight.get('reason') == 'PHYSICAL_SOURCE_CONFLICT'
    if not conflicts and not mass:
        return None
    scope = row_scope(row)
    if scope is None:
        return None
    fields = {col['fieldName'] for col in report.get('inputColumns', [])
              if col.get('selection') == 'yes' and col.get('canPropose') is True
              and col.get('immutable') is False and col.get('automation') in ('A', 'S')
              and report.get('automaticFieldPolicies', {}).get(col['fieldName'], {}).get('automation') in ('A', 'S')
              and allows(scope, col['fieldName'], col['columnIndex'])}
    # The source-conflict projection has already checked the revision, receipt,
    # target and any resolving HUMAN decision. A client HOLD label is not proof.
    notes = {key: sorted(fields.intersection(names)) for key, names in conflicts.items()
             if fields.intersection(names) and report['reviewTargets'].get(key, {}).get('rowId') == rid}
    if notes:
        return {'reason': 'SOURCE_CONFLICT', 'targets': notes}
    if mass and 'Weight' in fields:
        full = build_measurement_preview(row)['weightDecision']
        if full.get('status') == 'HOLD' and full.get('reason') == 'WEIGHT_SCOPE_UNRESOLVED':
            return {'reason': full['reason'], 'weightDecisionSha256': full['decisionSha256']}
    return None


def bind_hold(a, hold, predecessor):
    """Keep the successor identity and use only its verified parent discovery graph."""
    if predecessor is not None:
        closure = predecessor['materialClosure']
        if closure.get('integrityReason') or not closure.get('sha256'):
            return
        a.update(cascade_material(predecessor), candidateSources=predecessor['candidateSources'])
        a['currentAuthorityDigest'] = digest({'successor': a['currentAuthorityDigest'],
            'closure': closure['sha256'], 'candidateSources': predecessor['candidateSources']})
    a.update(bridgeVerified=True, rowState='needsDecision', rowReason='BRIDGE_HOLD:' + hold['reason'],
             blockingHold=hold)


def selected_found(state):
    accepted = [{'url': c['url'], 'addressRef': c['addressRef'], 'stage': s['stage']}
                for s in state['stages'] for c in s['candidates'] if c['decision'] == 'ACCEPTED']
    return state.get('outcome') == 'FOUND' and len(accepted) == 1 and state.get('selected') == accepted[0]
