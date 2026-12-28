"""Frozen note proofs are separate from product mutation goals."""
from copy import deepcopy
from product_mvp.writeback.plan import digest, PlanError, NF_TEXT, valid_note



def frozen_owner(connection, project_id, runtime):
    from product_mvp.inputs.intake.workflow_store import PostgresWorkflowStore
    from product_mvp.inputs.store import _snapshot_integrity
    run=connection.execute('SELECT input_snapshot_id,scope FROM adapter_runs WHERE id=%s AND project_id=%s',
        (runtime,project_id)).fetchone()
    if not run or run[1].get('orchestrator')!='m02-bridge-v1': raise PlanError('WRITEBACK_SNAPSHOT_BINDING_REQUIRED')
    with connection.cursor() as cursor:
        if not _snapshot_integrity(cursor,run[0])['verified']: raise PlanError('WRITEBACK_SNAPSHOT_BINDING_REQUIRED')
    schema=connection.execute('SELECT schema_payload FROM input_snapshots WHERE id=%s AND project_id=%s',
        (run[0],project_id)).fetchone()[0]
    schema_ref=schema.get('m01',{}).get('preparedTaskRef')
    ref=run[1]['frozenBridge']['preparedTaskRef']
    if not schema_ref or schema_ref!={k:ref.get(k) for k in schema_ref}:
        raise PlanError('WRITEBACK_SNAPSHOT_BINDING_REQUIRED')
    stored=connection.execute('SELECT manifest,manifest_sha256,workflow_revision,created_at FROM m01_prepared_tasks '
        'WHERE project_id=%s AND task_id=%s',(project_id,ref['taskId'])).fetchone()
    if (not stored or digest(stored[0])!=stored[1] or stored[1]!=ref['manifestSha256']
            or stored[0]['snapshot']!={'id':ref['snapshotId'],'hash':ref['snapshotHash'],
                'version':stored[0]['snapshot'].get('version')}): raise PlanError('WRITEBACK_SNAPSHOT_BINDING_REQUIRED')
    task=stored[0]
    snapshot=PostgresWorkflowStore._load_snapshot(connection,project_id,ref['snapshotId'],ref['snapshotHash'])
    workflow=connection.execute('SELECT payload,payload_sha256 FROM m01_workflow_versions WHERE project_id=%s AND revision=%s',
        (project_id,stored[2])).fetchone()
    if not workflow or digest(workflow[0])!=workflow[1] or workflow[0]['selection']!=task['selection']:
        raise PlanError('WRITEBACK_SNAPSHOT_BINDING_REQUIRED')
    from product_mvp.inputs.intake.owned_scope import verify_owned_scope
    owned=verify_owned_scope(connection,project_id,task,snapshot,stored[3])
    if schema['m01'].get('ownedCellScope')!=(owned.scope if owned else None):
        raise PlanError('WRITEBACK_SNAPSHOT_SCHEMA_MISMATCH')
    records=connection.execute('''SELECT rr.id,p.id,p.source_row_number,p.part_number,p.input_snapshot->'m01'
        FROM adapter_row_runs rr JOIN product_rows p ON p.id=rr.product_row_id
        WHERE rr.adapter_run_id=%s AND p.project_id=%s AND p.input_snapshot_id=%s ORDER BY p.source_row_number''',
        (runtime,project_id,run[0])).fetchall()
    from product_mvp.runtime.bridge_part_scope import owner_partition
    owner={'schema':schema,'ref':ref,'task':task,'snapshot':snapshot,'workflow':workflow[0],'owned':owned,
        'runtimeScope':run[1],'runtimeId':runtime,'projectId':project_id,
        'runtimeRows':{'runtime-row-'+str(r[0]):{'productRowId':r[1],'sourceRow':r[2],
            'partNumber':r[3],'m01':r[4]} for r in records}}
    _,members=owner_partition(owner)
    if (len(records)!=len(members) or {r[4].get('rowId') for r in records}!=members
            or any(r[4] not in task['rows'] or r[4].get('sourceRow')!=r[2] or r[4].get('partText')!=r[3] for r in records)):
        raise PlanError('WRITEBACK_SNAPSHOT_ROW_MISMATCH')
    return owner


def notes_for_owner(owner, report, *, specification_notes=(), description_notes=()):
    from product_mvp.inputs.intake.workflow import selection_snapshot
    from product_mvp.inputs.intake.selection import SelectionState
    from product_mvp.inputs.intake.cells import CellSnapshot, read_part
    from product_mvp.inputs.intake.marks import comment_text
    snapshot,task,ref=owner['snapshot'],owner['task'],owner['ref']
    projection=selection_snapshot(snapshot,task['appliedContext']['payload']['draft'])
    selection=SelectionState.from_payload(task['selection'],snapshot=projection).to_payload()
    raw_rows={r['rowId']:r for r in snapshot['rows']}
    part_by_id={r['rowId']:r['part']['value'] for r in projection['rows'] if r['part']['readable']}
    comment=[c['columnIndex'] for c in task['columnPolicy']['bindings'] if c['canonicalField']=='Comment']
    candidates=[]
    if not task['rows'] and not report['rows'] and not selection['history'] and not (specification_notes or description_notes):return []
    selected={r['rowId']:r for r in task['rows']}
    from product_mvp.runtime.bridge_part_scope import owner_partition,copy_owners
    _,part_members=owner_partition(owner)
    for row in report['rows']:
        p=row.get('rowNotFound',{})
        if row.get('rowLeaveEmpty',{}).get('valid'):
            if p.get('valid'): raise PlanError('ROW_RESOLUTION_PARTITION_INVALID')
            continue
        if not p.get('valid'): continue
        actual=owner['runtimeRows'].get(row['rowId'])
        mid=actual['m01']['rowId'] if actual else None
        if (mid not in part_members or actual['sourceRow']!=row['sourceRow'] or actual['partNumber']!=row['partNumber']):
            raise PlanError('WRITEBACK_SNAPSHOT_ROW_MISMATCH')
        candidates.append((mid,'ROW_NOT_FOUND',NF_TEXT,{'runtimeRowId':row['rowId'],'runtimeRunId':report['adapterRunId'],
            'resolution':p['resolution']}))
    for mid,proof in copy_owners(projection,selection,set(selected)).items():
        keeper=proof['keeperId']
        if keeper not in part_members:continue  # Proven obligation belongs to its other exact part.
        number=raw_rows[keeper]['sourceRow']
        candidates.append((mid,'EXCLUDED_COPY',f'[Note] Повтор рядка {number} — дані в рядку {number}',
            {'selectionDigest':selection['selectionDigest'],'selectionReceipt':proof['selectionReceipt'],
             'keptM01RowId':keeper,'keptSourceRow':number,
             **({'selectionReceiptChain':proof['chain']} if len(proof['chain'])>1 else {})}))
    for kind, entries, ref_key, sha_key in (
        ('SPECIFICATION_SOURCE_CONFLICT', specification_notes, 'specificationRef', 'specificationSha256'),
        ('DESCRIPTION_SOURCE_CONFLICT', description_notes, 'descriptionRef', 'descriptionSha256'),
    ):
        for entry in entries:
            row_id = entry['runtimeRowId']
            actual = owner['runtimeRows'].get(row_id)
            mid = actual['m01']['rowId'] if actual else None
            if (mid not in part_members or actual['sourceRow'] != entry['sourceRow']
                    or actual['partNumber'] != entry['partNumber']):
                raise PlanError('WRITEBACK_SNAPSHOT_ROW_MISMATCH')
            candidates.append((mid, kind, entry['text'],
                {'runtimeRowId': row_id, 'runtimeRunId': owner['runtimeId'],
                 ref_key: entry[ref_key], sha_key: entry[sha_key]}))
    if candidates and len(comment)!=1: raise PlanError('COMMENT_UNSUPPORTED')
    notes = []
    seen = {}
    compatible = {'SPECIFICATION_SOURCE_CONFLICT', 'DESCRIPTION_SOURCE_CONFLICT'}
    for mid,kind,text,proof in candidates:
        prior = seen.setdefault(mid, set())
        if prior and (kind in prior or not (prior | {kind}) <= compatible):
            raise PlanError('COPY_NOTE_LINEAGE_INVALID')
        prior.add(kind)
        raw=raw_rows[mid]; column=comment[0]
        cells=[c['cell'] for c in raw['cells'] if c['columnIndex']==column]
        if len(cells)!=1: raise PlanError('COMMENT_UNSUPPORTED')
        try: comment_text(cells[0])
        except ValueError: raise PlanError('COMMENT_UNSUPPORTED') from None
        material={'kind':kind,'m01RowId':mid,'sourceRow':raw['sourceRow'],'partNumber':part_by_id[mid],
            'preparedTaskRef':ref,'columnIndex':column,'baseSha256':digest(cells[0]),'text':text,**proof}
        notes.append({**material,'proofSha256':digest(material)})
    return notes


def load_notes(connection, project_id, report, *, specification_notes=(), description_notes=()):
    if not any(r.get('bridge',{}).get('format')=='M02_BRIDGE_ROW_RESULT_V1' for r in report.get('rows',[])):
        return []
    return notes_for_owner(frozen_owner(connection,project_id,report['adapterRunId']), report,
                           specification_notes=specification_notes, description_notes=description_notes)
