"""Frozen M01 full-copy display rows; no runtime membership or authority.

Only the cabinet table uses these DTOs. Source review, final values, export and
writeback continue consuming the original runtime rows and existing copy-note
proofs. No currentness/approval/scheduling decision is created here.
"""
from copy import deepcopy


class ExcludedCopyProjectionError(ValueError):
    pass


def _require(condition):
    if not condition:
        raise ExcludedCopyProjectionError('EXCLUDED_COPY_PROJECTION_INVALID')


def project_owner_copies(owner):
    from product_mvp.collection.contracts import digest
    from product_mvp.inputs.intake.workflow import selection_snapshot
    from product_mvp.inputs.intake.selection import SelectionState,full_match_clusters
    from product_mvp.runtime.bridge_part_scope import owner_partition,copy_owners
    task,snapshot,ref=owner['task'],owner['snapshot'],owner['ref']
    _require(digest(task)==ref['manifestSha256'] and owner['projectId']==ref['projectId'])
    frozen=owner['runtimeScope']['frozenBridge']
    if 'runPartRef' in frozen:
        return []  # Manual parts own kept rows only; excluded rows are outside.
    _,members=owner_partition(owner)
    projection=selection_snapshot(snapshot,task['appliedContext']['payload']['draft'])
    selection=SelectionState.from_payload(task['selection'],snapshot=projection).to_payload()
    kept={row['rowId'] for row in task['rows']}
    _require(kept==set(selection['keptRowIds']))
    # Exact Part text alone does not establish identical captured cells.
    full_groups=[set(cluster) for duplicate in projection['duplicates']
                 for cluster in full_match_clusters(duplicate)]
    excluded=set(selection['excludedRowIds'])
    copy_ids={mid for group in full_groups if group&kept for mid in group&excluded}
    copies=copy_owners(projection,selection,kept,copy_ids=copy_ids)
    raw={row['rowId']:row for row in snapshot['rows']}
    _require(len(raw)==len(snapshot['rows']))
    part_text={row['rowId']:row['part']['value'] for row in projection['rows'] if row['part']['readable']}
    runtime_rows={row['m01']['rowId']:rid for rid,row in owner['runtimeRows'].items()}
    _require(len(runtime_rows)==len(owner['runtimeRows']) and set(runtime_rows)==members)
    result=[]
    for mid,proof in copies.items():
        keeper=proof['keeperId']
        if keeper not in members:
            continue
        if not any({mid,keeper}<=group for group in full_groups):
            continue  # A valid later partial exclusion does not make a full copy.
        _require(mid in raw and keeper in raw and mid not in kept and mid in part_text
            and keeper in part_text and raw[mid]['sourceRow']!=raw[keeper]['sourceRow'])
        result.append({'rowId':f"excluded-copy-{owner['runtimeId']}-{mid}",
            'sourceRow':raw[mid]['sourceRow'],'part':part_text[mid],'rowState':'excludedCopy',
            'cells':[],'runtimeRunId':owner['runtimeId'],'canMarkNotFound':False,'canLeaveEmpty':False,
            'copyOfSourceRow':raw[keeper]['sourceRow'],'copyOfRowId':runtime_rows[keeper],
            'copyProof':{'format':'M01_EXCLUDED_COPY_DISPLAY_V1','preparedTaskRef':deepcopy(ref),
                'm01RowId':mid,'keptM01RowId':keeper,'selectionDigest':selection['selectionDigest'],
                'selectionReceipt':proof['selectionReceipt'],'selectionReceiptChain':list(proof['chain'])}})
    return sorted(result,key=lambda row:row['sourceRow'])


def read_excluded_copy_rows(connection,project_id,current):
    from product_mvp.collection.contracts import digest
    from product_mvp.writeback.row_notes import frozen_owner
    frozen=current['frozenBridge']
    if 'runPartRef' in frozen:
        return []
    ref=frozen['preparedTaskRef']
    retained=connection.execute("""SELECT manifest,manifest_sha256 FROM m01_prepared_tasks
        WHERE project_id=%s AND task_id=%s""",(project_id,ref['taskId'])).fetchone()
    _require(retained is not None and digest(retained[0])==retained[1]==ref['manifestSha256'])
    excluded=retained[0].get('selection',{}).get('excludedRowIds')
    _require(isinstance(excluded,list))
    if not excluded:
        return []
    owner=frozen_owner(connection,project_id,current['adapterRunId'])
    _require(owner['runtimeScope']['frozenBridge']==frozen and owner['task']==retained[0]
        and owner['runtimeId']==current['adapterRunId'])
    return project_owner_copies(owner)
