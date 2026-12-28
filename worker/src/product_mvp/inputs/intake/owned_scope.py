"""M01's server-only receipt adapter. No source mutation or product approval."""
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass

from .cells import CellSnapshot, classify_cell, read_part
from .context_card import PROTECTED
from .store import snapshot_content_hash
from product_mvp.writeback.ownership import digest, entered, value_sha256, full_part_counts, identity_matches, written_value_matches
from product_mvp.writeback.plan import FIELDS
from product_mvp.writeback.store import read_latest_receipt_proofs, read_exact_receipt_proofs


def require(ok):
    if not ok:
        raise ValueError('M01_OWNED_SCOPE_INTEGRITY_FAILED')


@dataclass(frozen=True)
class VerifiedOwnedScope:
    scope: dict


def raw_snapshot_parts(snapshot, bindings):
    """Complete structural preimage; excluded invalid Parts remain source data.

    This proves coordinate/gap coverage, never OWN eligibility or uniqueness.
    """
    positions = [c['columnIndex'] for c in bindings if c['canonicalField'] == 'Part #']
    require(len(positions) == 1)
    column, header = positions[0], snapshot['source']['headerRow']
    numbers = [row['sourceRow'] for row in snapshot['rows']]
    require(bool(numbers) and numbers == sorted(set(numbers))
            and all(type(n) is int and header < n <= header + 100000 for n in numbers))
    last = numbers[-1]
    expected, previous = [], header
    for number in numbers:
        if number > previous + 1:
            expected.append({'startRow': previous + 1, 'endRow': number - 1})
        previous = number
    require(snapshot.get('blankRowRanges') == expected)
    cells = {str(n): {} for n in range(header + 1, last + 1)}
    for row in snapshot['rows']:
        found = [ref for ref in row['cells'] if ref['columnIndex'] == column]
        require(len(found) == 1)
        cell = CellSnapshot.from_google(found[0]['cell'], row['sourceRow'], column)
        require(cell.to_payload() == found[0])
        cells[str(row['sourceRow'])] = deepcopy(found[0]['cell'])
    return {'headerRow': header, 'lastRow': last, 'partCells': cells}


def full_snapshot_parts(snapshot, bindings):
    """Strict OWN proof, separate from the lossless structural preimage."""
    preimage = raw_snapshot_parts(snapshot, bindings)
    column = next(c['columnIndex'] for c in bindings if c['canonicalField'] == 'Part #')
    for row in snapshot['rows']:
        cell = CellSnapshot.from_google(preimage['partCells'][str(row['sourceRow'])], row['sourceRow'], column)
        assessment = read_part(cell)
        require(cell.formula is None and cell.error is None and not assessment.issues
                and not assessment.warnings and set(entered(cell.to_payload()['cell'])) in (set(), {'stringValue'}, {'numberValue'}))
    counts = full_part_counts(preimage)
    require(counts is not None)
    return preimage, counts


def _eligible(column, assessment, cell, policy, base_fields):
    from product_mvp.inputs.contract import field_contract
    name = column['canonicalField']
    override = base_fields.get(name)
    if (name not in FIELDS or name in PROTECTED
            or column['effectiveRole'] not in {'REQUIRED', 'OPTIONAL'}
            or not override or not policy or policy.get('automation') in {None, 'M', 'PRESERVE', 'UNMAPPED'}
            or policy.get('selected') == 'service'
            or not all(policy.get(k) is True for k in ('can_propose', 'can_write_after_approval'))
            or not (policy.get('human_write_allowed') or policy.get('ai_write_allowed'))
            or override['automation'] in {'M', 'PRESERVE', 'UNMAPPED'}
            or override.get('immutableInput') or override['requirement'] == 'MANUAL_OPTIONAL'):
        return False
    effective = field_contract(policy, override)
    return (effective['automation'] not in {'M', 'PRESERVE', 'UNMAPPED'}
            and effective.get('generator') not in {None, 'NONE'}
            and assessment.occupied and assessment.readable
            and cell.formula is None and cell.error is None
            and set(entered(cell.to_payload()['cell'])) in ({'stringValue'}, {'numberValue'}, {'boolValue'}))


def reconstruct_owned_scope(project_id, payload, snapshot, policy_basis, receipt_proofs):
    from product_mvp.inputs.context_policy import verify_owned_policy
    base = verify_owned_policy(policy_basis, project_id, payload['appliedContext'])
    bindings = payload['contextDraft']['columns']
    preimage, counts = full_snapshot_parts(snapshot, bindings)
    require(snapshot.get('coherence', {}).get('verified') is True)
    by_coordinate = {(p['row'], p['columnIndex']): p for p in receipt_proofs}
    require(len(by_coordinate) == len(receipt_proofs))
    policies = {p['columnName']: p for p in policy_basis['registry']['policies']}
    require(len(policies) == len(policy_basis['registry']['policies']))
    fields = {f.name: f.model_dump(by_alias=True, mode='json') for f in base.payload.fields}
    canonical_counts = Counter(c['canonicalField'] for c in bindings)
    selected = set(payload['selection']['keptRowIds'])
    proofs = []
    for row in snapshot['rows']:
        if row['rowId'] not in selected:
            continue
        part_col = next(c['columnIndex'] for c in bindings if c['canonicalField'] == 'Part #')
        part = read_part(CellSnapshot.from_google(row['cells'][part_col-1]['cell'], row['sourceRow'], part_col))
        require(part.readable and isinstance(part.value, str))
        for column, ref in zip(bindings, row['cells'], strict=True):
            index, name = column['columnIndex'], column['canonicalField']
            prior = by_coordinate.get((row['sourceRow'], index))
            identity = {'projectId': project_id, **{k: snapshot['source'][k] for k in ('spreadsheetId', 'sheetId')},
                'row': row['sourceRow'], 'columnIndex': index, 'field': name, 'part': part.value,
                'snapshotRef': snapshot['snapshotId'], 'partUnique': counts[part.value] == 1}
            if (canonical_counts[name] != 1 or not identity_matches(prior, identity, strict=True)):
                continue
            cell = CellSnapshot.from_google(ref['cell'], row['sourceRow'], index)
            assessment = classify_cell(cell)
            grant = (_eligible(column, assessment, cell, policies.get(name), fields)
                     and written_value_matches(prior, ref['cell']))
            proof = {'rowId': row['rowId'], 'sourceRow': row['sourceRow'], 'partText': part.value,
                'columnIndex': index, 'field': name, 'currentValueSha256': value_sha256(entered(ref['cell'])),
                'receiptProof': deepcopy(prior), 'canUpdate': grant}
            proofs.append({**proof, 'sha256': digest(proof)})
    scope = {'format': 'M01_OWNED_CELL_SCOPE_V1', 'projectId': project_id,
        'target': {k: snapshot['source'][k] for k in ('spreadsheetId', 'sheetId')},
        'snapshotId': snapshot['snapshotId'], 'snapshotHash': snapshot_content_hash(snapshot),
        'policyBasis': deepcopy(policy_basis), 'partPreimageSha256': digest(preimage), 'proofs': proofs}
    return VerifiedOwnedScope({**scope, 'sha256': digest(scope)})


def resolve_new_owned_scope(connection, project_id, payload, snapshot, policy_basis):
    coordinates = [(r['sourceRow'], c['columnIndex']) for r in snapshot['rows']
        if r['rowId'] in payload['selection']['keptRowIds'] for c in payload['contextDraft']['columns']
        if c['canonicalField'] in FIELDS]
    proofs = read_latest_receipt_proofs(connection, project_id, snapshot['source'], coordinates)
    if not proofs:
        return None
    # A potential receipt plus unavailable policy must block activation. Loading
    # policy lazily preserves foundation/no-receipt compatibility.
    basis = policy_basis() if callable(policy_basis) else policy_basis
    if basis is None:
        raise ValueError('M01_OWNED_POLICY_REQUIRED')
    return reconstruct_owned_scope(project_id, payload, snapshot, basis, proofs)


def verify_owned_scope(connection, project_id, manifest, snapshot, task_created_at):
    if 'ownedCellScope' not in manifest:
        return None
    scope = manifest['ownedCellScope']
    require(manifest.get('cellScopeFormat') == 'M01_CELL_SCOPE_V1'
            and isinstance(scope, dict) and scope.get('format') == 'M01_OWNED_CELL_SCOPE_V1'
            and digest({k: v for k, v in scope.items() if k != 'sha256'}) == scope.get('sha256'))
    pins = [p['receiptProof'] for p in scope['proofs']]
    actual = read_exact_receipt_proofs(connection, pins, task_created_at=task_created_at)
    payload = {'contextDraft': manifest['appliedContext']['payload']['draft'],
        'appliedContext': manifest['appliedContext']['payload'], 'selection': manifest['selection']}
    verified = reconstruct_owned_scope(project_id, payload, snapshot, scope['policyBasis'], actual)
    require(verified.scope == scope)
    return verified
