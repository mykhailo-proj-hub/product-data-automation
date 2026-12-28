"""Exact member and frozen row/note ownership; no HTTP or approval dependency."""
from copy import deepcopy
import re
from product_mvp.runtime.bridge_parts import plan_bridge_parts,validate_bridge_part,scope_digest
from product_mvp.runtime.bridge_scope import resolve_current_bridge_selection


class BridgePartError(ValueError):
    pass


def runtime_identity(run_id):
    if not isinstance(run_id,str):raise BridgePartError('BRIDGE_PART_NOT_CURRENT')
    match=re.fullmatch(r'([A-Za-z0-9_-]{1,64})-runtime-([1-9][0-9]*)(?:-release-([0-9a-f]{64}))?',run_id)
    if not match or len(match[2])>19:raise BridgePartError('BRIDGE_PART_NOT_CURRENT')
    return match[1],int(match[2]),bool(match[3])


def require_member(connection,settings,project_id,*,runtime_run_id=None,adapter_run_id=None):
    if runtime_run_id is not None:
        project,runtime,release=runtime_identity(runtime_run_id)
        if project!=project_id or release:raise BridgePartError('BRIDGE_PART_NOT_CURRENT')
    selected=resolve_current_bridge_selection(connection,project_id,settings=settings,
        runtime_run_id=runtime_run_id,adapter_run_id=adapter_run_id)
    if selected['selected'] is None:raise BridgePartError(selected['reason'] or 'BRIDGE_PART_NOT_CURRENT')
    return selected['selected']


def owner_partition(owner):
    scope=owner['runtimeScope'];frozen=scope['frozenBridge'];rows=owner['task']['rows']
    parts=plan_bridge_parts(rows,frozen)
    if len(parts)>1:part=validate_bridge_part(scope.get('bridgePart'),rows,frozen)
    else:
        if 'bridgePart' in scope:raise BridgePartError('BRIDGE_PART_CATALOGUE_INVALID')
        part=parts[0]
    group=scope_digest({'format':'M02_BRIDGE_GROUP_REF_V1','projectId':owner['projectId'],'frozenBridge':frozen})
    proof={'groupRef':group,'scopeHash':scope_digest(frozen),
        'partRef':scope_digest({'format':'M02_BRIDGE_PART_REF_V1','groupRef':group,'part':part}),
        'runtimeRunId':f"{owner['projectId']}-runtime-{owner['runtimeId']}",
        'number':part['number'],'count':part['count'],'rowCount':len(part['rows'])}
    return proof,{row['rowId'] for row in part['rows']}


def copy_owners(projection,payload,selected_ids,*,copy_ids=None):
    """Replay every receipt, optionally resolving only named excluded copy roots.

    The default retains writer ownership checks for every duplicate exclusion.
    Read projections may omit unrelated partial exclusions, without narrowing the
    replayed ledger or the intermediate edges required by a selected root.
    """
    from product_mvp.inputs.intake.selection import SelectionState
    try:
        selection=SelectionState.from_payload(payload,snapshot=projection).to_payload()
        kept=set(selection['keptRowIds']);selected=set(selected_ids)
        if not selected<=kept:raise ValueError()
        if copy_ids is not None:
            if (not isinstance(copy_ids,(set,frozenset))
                    or any(not isinstance(mid,str) for mid in copy_ids)
                    or not copy_ids<=set(selection['excludedRowIds'])):raise ValueError()
        groups={group['fingerprint']:group for group in projection['duplicates']}
        history=selection['history'];edges={}
        for index,item in enumerate(history):
            cmd=item['command']
            if cmd['action']!='KEEP_SELECTED':continue
            group=groups[cmd['groupFingerprint']]
            if not set(cmd['scopeRowIds'])<=set(group['rowIds']):raise ValueError()
            for mid in set(cmd['scopeRowIds'])-set(cmd['keepRowIds']):
                if mid in edges:continue
                subgroups=[set(sub['rowIds']) for sub in group['exactSubgroups'] if mid in sub['rowIds']]
                if len(subgroups)>1:raise ValueError()
                candidates=set(cmd['keepRowIds'])&subgroups[0] if subgroups else set()
                if not candidates:candidates=set(cmd['keepRowIds'])&set(group['rowIds'])
                if not candidates:raise ValueError()
                edges[mid]=(index,candidates,item['receipt']['receiptDigest'])
        def resolve(mid,after=-1,seen=frozenset()):
            if mid in selected:return mid,[]
            if mid in kept or mid in seen or mid not in edges:raise ValueError()
            index,targets,receipt=edges[mid]
            if index<=after:raise ValueError()
            answers=[resolve(target,index,seen|{mid}) for target in targets]
            if len({answer[0] for answer in answers})!=1:raise ValueError()
            chain=[receipt]
            for _,proofs in answers:
                for proof in proofs:
                    if proof not in chain:chain.append(proof)
            return answers[0][0],chain
        owners={}
        for mid in selection['excludedRowIds']:
            if copy_ids is not None and mid not in copy_ids:continue
            if selection['exclusionReasons'][mid] not in {'duplicate_full_match','duplicate_not_selected'}:continue
            keeper,chain=resolve(mid)
            owners[mid]={'keeperId':keeper,'selectionReceipt':chain[0],'chain':chain}
        return owners
    except (ValueError,KeyError,TypeError,IndexError):
        raise BridgePartError('COPY_NOTE_LINEAGE_INVALID') from None
