"""Deterministic subdivisions of one full frozen M01 scope (stdlib only).

The descriptor never grants authority. Writers/readers must first verify the
complete frozen selection, then compare every descriptor and actual DB row.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import TypedDict, NotRequired

PART_SIZE = 30
FROZEN_KEYS = {'preparedTaskRef', 'packageRef', 'inputBindingsRef', 'planRef'}




class BridgePart(TypedDict):
    partRef: NotRequired[str]
    number: int
    adapterRunId: int
    status: str
    rowCount: int
    completedRowCount: int
    firstSourceRow: int
    lastSourceRow: int
    frozenBridge: dict
    bridgePart: dict | None
    runLabel: str


class BridgeCatalogue(TypedDict):
    groupRef: NotRequired[str]
    scopeHash: str
    selectedRowCount: int
    partCount: int
    inputSnapshotId: int
    contextSha256: str
    frozenBridge: dict
    parts: tuple[BridgePart, ...]


class BridgeSelectionProof(TypedDict):
    groupRef: str
    scopeHash: str
    partRef: str
    runtimeRunId: str
    number: int
    count: int
    rowCount: int


class SelectedBridgeMember(BridgePart):
    selection: BridgeSelectionProof


class BridgeSelection(TypedDict):
    catalogue: BridgeCatalogue | None
    selected: SelectedBridgeMember | None
    reason: str | None


def scope_digest(value):
    # Same canonical serialization as collection.contracts.digest; kept pure so
    # the partition proof has no model/database dependency.
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
        separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def plan_bridge_parts(rows, frozen_scope):
    if not isinstance(frozen_scope, dict) or set(frozen_scope) != FROZEN_KEYS:
        raise ValueError('BRIDGE_FROZEN_SCOPE_INVALID')
    if not isinstance(rows, (list, tuple)) or not rows:
        raise ValueError('BRIDGE_EXACT_PRODUCT_MEMBERSHIP_REQUIRED')
    selected = []
    row_ids, coordinates = set(), set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('BRIDGE_TRUSTED_PRODUCT_ROW_MISMATCH')
        row_id, source_row = row.get('rowId'), row.get('sourceRow')
        if (not isinstance(row_id, str) or not row_id or row_id in row_ids
                or type(source_row) is not int or source_row < 1 or source_row in coordinates):
            raise ValueError('BRIDGE_TRUSTED_PRODUCT_ROW_MISMATCH')
        row_ids.add(row_id)
        coordinates.add(source_row)
        selected.append({'rowId': row_id, 'sourceRow': source_row})
    selected.sort(key=lambda row: row['sourceRow'])
    count = (len(selected) + PART_SIZE - 1) // PART_SIZE
    return tuple({'format': 'M02_BRIDGE_PART_V1', 'number': number + 1,
        'count': count, 'size': PART_SIZE, 'totalRows': len(selected),
        'frozenScopeSha256': scope_digest(frozen_scope),
        'rows': selected[start:start + PART_SIZE]}
        for number, start in enumerate(range(0, len(selected), PART_SIZE)))


def validate_bridge_part(part, rows, frozen_scope):
    expected = plan_bridge_parts(rows, frozen_scope)
    if (not isinstance(part, dict) or type(part.get('number')) is not int
            or len(expected) == 1 or not 1 <= part['number'] <= len(expected)
            or part != expected[part['number'] - 1]):
        raise ValueError('BRIDGE_PART_BINDING_MISMATCH')
    # Equality alone accepts bool == int. Canonical JSON also proves types.
    if scope_digest(part) != scope_digest(expected[part['number'] - 1]):
        raise ValueError('BRIDGE_PART_BINDING_MISMATCH')
    return expected[part['number'] - 1]


def bridge_run_label(frozen_scope, part=None, *, legacy=False):
    if part is None:
        return 'm02-' + scope_digest(frozen_scope)[:60]
    suffix=f"-p{part['number']:03d}" + ('' if legacy else f"of{part['count']:03d}")
    return 'm02-' + scope_digest({'frozenBridge': frozen_scope, 'bridgePart': part})[:48] + suffix


def validate_bridge_catalogue(frozen_scope, rows, records, *, context_sha256=None) -> BridgeCatalogue:
    """Validate all current DB runs, with their joined immutable product rows.

    Missing or mixed parts raise; callers translate integrity errors to a closed
    unavailable result. An empty set is bridge-pending, never a partial catalogue.
    No status here grants review/final authority; existing callers retain gates.
    """
    expected = plan_bridge_parts(rows, frozen_scope)
    if not isinstance(records, (list, tuple)) or len(records) != len(expected):
        raise ValueError('BRIDGE_PART_CATALOGUE_INCOMPLETE')
    by_number, run_ids, product_ids = {}, set(), set()
    shared = None
    for record in records:
        scope = record['scope']
        descriptor = scope.get('bridgePart')
        if len(expected) > 1:
            part = validate_bridge_part(descriptor, rows, frozen_scope)
        else:
            if 'bridgePart' in scope:
                raise ValueError('BRIDGE_PART_BINDING_MISMATCH')
            part = expected[0]
        number = part['number']
        run_id = record['adapterRunId']
        binding = (record['inputSnapshotId'], record['contextSha256'], record['adapterVersion'])
        if context_sha256 is not None and binding[1] != context_sha256:
            raise ValueError('BRIDGE_CURRENT_CONTEXT_MISMATCH')
        if (type(run_id) is not int or run_id < 1 or run_id in run_ids or number in by_number
                or type(binding[0]) is not int or binding[0] < 1
                or record['adapterVersion'] != 'm02-html-bridge-v1'
                or (shared is not None and shared != binding)
                or scope.get('orchestrator') != 'm02-bridge-v1'
                or scope.get('frozenBridge') != frozen_scope
                or scope_digest(scope.get('frozenBridge')) != scope_digest(frozen_scope)
                or type(scope.get('rowLimit')) is not int or scope['rowLimit'] != len(part['rows'])
                or scope.get('runLabel') not in {bridge_run_label(frozen_scope, descriptor),
                    bridge_run_label(frozen_scope, descriptor, legacy=True)}):
            raise ValueError('BRIDGE_PART_CATALOGUE_INVALID')
        shared = binding
        run_ids.add(run_id)
        members = sorted(record['rows'], key=lambda row: row['sourceRow'])
        member_ids = [row['productRowId'] for row in members]
        if (len(members) != len(part['rows'])
                or any(type(row['sourceRow']) is not int for row in members)
                or [{k:row[k] for k in ('rowId', 'sourceRow')} for row in members] != part['rows']
                or any(type(pid) is not int or pid < 1 or pid in product_ids for pid in member_ids)
                or len(set(member_ids)) != len(member_ids)
                or any(type(pid) is not int for pid in scope.get('productRowIds', []))
                or scope.get('productRowIds') != member_ids):
            raise ValueError('BRIDGE_EXACT_PRODUCT_MEMBERSHIP_REQUIRED')
        product_ids.update(member_ids)
        by_number[number] = {'number': number, 'adapterRunId': run_id, 'status': record['status'],
            'rowCount': len(members), 'completedRowCount': sum(row['status'] in {'SUCCEEDED', 'FAILED'} for row in members),
            'runLabel': scope['runLabel'], 'firstSourceRow': part['rows'][0]['sourceRow'], 'lastSourceRow': part['rows'][-1]['sourceRow'],
            'frozenBridge': frozen_scope, 'bridgePart': descriptor}
    return {'scopeHash': scope_digest(frozen_scope), 'selectedRowCount': len(rows),
        'partCount': len(expected), 'inputSnapshotId': shared[0], 'frozenBridge': frozen_scope,
        'contextSha256': shared[1],
        'parts': tuple(by_number[number] for number in range(1, len(expected) + 1))}


def select_bridge_member(project_id, catalogue, *, rows, runtime_run_id=None, adapter_run_id=None) -> BridgeSelection:
    """Select only from a server-validated complete catalogue; never grants gates."""
    group=scope_digest({'format':'M02_BRIDGE_GROUP_REF_V1','projectId':project_id,
        'frozenBridge':catalogue['frozenBridge']})
    descriptors=plan_bridge_parts(rows,catalogue['frozenBridge'])
    projected=[]
    for part,descriptor in zip(catalogue['parts'],descriptors,strict=True):
        ref=scope_digest({'format':'M02_BRIDGE_PART_REF_V1','groupRef':group,'part':descriptor})
        projected.append({**part,'partRef':ref})
    public={**catalogue,'groupRef':group,'parts':tuple(projected)}
    denied={'catalogue':public,'selected':None,'reason':'BRIDGE_PART_NOT_CURRENT'}
    external=None
    if runtime_run_id is not None:
        if not isinstance(runtime_run_id,str):return denied
        match=re.fullmatch(re.escape(project_id)+r'-runtime-([1-9][0-9]*)',runtime_run_id)
        if match is None:return denied
        external=int(match[1])
    if adapter_run_id is not None and (type(adapter_run_id) is not int or adapter_run_id<1):return denied
    if external is not None and adapter_run_id is not None and external!=adapter_run_id:return denied
    chosen=external if external is not None else adapter_run_id
    if chosen is None:
        if catalogue['partCount']!=1:
            return {'catalogue':public,'selected':None,'reason':'BRIDGE_PART_SELECTION_REQUIRED'}
        chosen=projected[0]['adapterRunId']
    matches=[p for p in projected if p['adapterRunId']==chosen]
    if len(matches)!=1:return denied
    part=matches[0]
    proof={'groupRef':group,'scopeHash':catalogue['scopeHash'],'partRef':part['partRef'],
        'runtimeRunId':f'{project_id}-runtime-{chosen}','number':part['number'],
        'count':catalogue['partCount'],'rowCount':part['rowCount']}
    return {'catalogue':public,'selected':{**part,'selection':proof},'reason':None}


def serialization_failure(error):
    """Recognize wrapped PostgreSQL serialization failures, never message text."""
    seen=set();pending=[error]
    while pending:
        current=pending.pop()
        if current is None or id(current) in seen:continue
        seen.add(id(current))
        if getattr(current,'sqlstate',None)=='40001':return True
        # Suppressed display context still carries typed PostgreSQL metadata.
        pending.extend((current.__cause__,current.__context__))
    return False
