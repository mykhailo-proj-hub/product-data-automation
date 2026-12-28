"""Read exact immutable bridge provenance without SKU or latest-record searches."""
from copy import deepcopy
import re
import psycopg
from product_mvp.collection.bridge_bindings import load_binding
from product_mvp.inputs.intake.cells import CellSnapshot, read_part
from product_mvp.inputs.intake.workflow_store import PostgresWorkflowStore
from product_mvp.writeback.plan import PlanError, digest


def _missing():
    raise PlanError('WRITEBACK_SNAPSHOT_BINDING_REQUIRED')


def _schema_error():
    raise PlanError('WRITEBACK_SNAPSHOT_SCHEMA_MISMATCH')


class PersistedSnapshotLoader:
    def __init__(self, settings):
        self.settings = settings

    def __call__(self, project_id, final_version_ref, plan):
        with psycopg.connect(self.settings.database_url.get_secret_value(), connect_timeout=5) as connection:
            connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            connection.execute("SET LOCAL statement_timeout='30s'")
            return resolve_snapshot(connection, project_id, final_version_ref, plan)


def resolve_snapshot(connection, project_id, final_version_ref, plan):
    """The caller owns the read-only transaction; fixture callers can reuse theirs."""
    final = plan.get('finalReview', {})
    runtime = final.get('adapterRunId')
    if (type(runtime) is not int or runtime <= 0 or final.get('runId') != final_version_ref
            or plan.get('runId') != f'{project_id}-runtime-{runtime}'
            or not final_version_ref.startswith(plan['runId'] + '-release-')):
        _missing()
    run = connection.execute('SELECT input_snapshot_id FROM adapter_runs WHERE id=%s AND project_id=%s',
        (runtime, project_id)).fetchone()
    if run is None:
        _missing()
    schema = connection.execute('SELECT schema_payload FROM input_snapshots WHERE id=%s AND project_id=%s',
        (run[0], project_id)).fetchone()
    if schema is None or digest(schema[0]) != plan.get('schemaSha256'):
        _schema_error()
    if 'm01' not in schema[0]:
        return _resolve_legacy_snapshot(connection, project_id, final_version_ref, plan)
    from product_mvp.inputs.cell_scope import scope_for_row
    from product_mvp.inputs.intake.owned_scope import verify_owned_scope
    verified_owners = {}
    mutation_rows = {}
    legacy = connection.execute('SELECT column_index,raw_header,canonical_field FROM project_fields '
        'WHERE project_id=%s AND input_snapshot_id=%s ORDER BY column_index', (project_id, run[0])).fetchall()
    if [r[1] for r in legacy] != plan.get('headers'):
        _schema_error()
    from product_mvp.writeback.row_notes import frozen_owner, notes_for_owner
    owner = frozen_owner(connection, project_id, runtime)
    if owner['schema'] != schema[0]: _schema_error()
    from product_mvp.runtime.bridge_part_scope import owner_partition
    selection,member_ids=owner_partition(owner)
    if selection['count']>1 and plan.get('selection')!=selection:_missing()
    if selection['count']==1 and 'selection' in plan:_missing()
    note_rows = []
    for rid in plan.get('notFoundRowIds', []):
        match = re.fullmatch(r'runtime-row-([1-9][0-9]*)', str(rid))
        if not match: _missing()
        event = connection.execute('SELECT id,revision_before,cascade_digest FROM operator_row_not_found_events '
            'WHERE project_id=%s AND adapter_run_id=%s AND adapter_row_run_id=%s',
            (project_id, runtime, int(match[1]))).fetchone()
        notes = [n for n in plan.get('rowNotes', []) if n.get('runtimeRowId') == rid and n.get('kind') == 'ROW_NOT_FOUND']
        if not event or len(notes) != 1: _missing()
        resolution = {'decisionId': str(event[0]), 'action': 'ROW_NOT_FOUND',
                      'revisionBefore': event[1], 'cascadeDigest': event[2]}
        if notes[0].get('resolution') != resolution: _missing()
        note_rows.append({'rowId': rid, 'sourceRow': notes[0]['sourceRow'], 'partNumber': notes[0]['partNumber'],
            'rowNotFound': {'valid': True, 'resolution': resolution}})
    specification_notes = []
    if plan.get('ownerSpecificationSelections'):
        from product_mvp.operator.specification_pairs import stored_conflict_notes
        try:
            specification_notes = stored_conflict_notes(connection, plan['runId'], final,
                plan['ownerSpecificationSelections'])
        except (ValueError, KeyError, TypeError):
            _missing()
    description_notes = []
    if plan.get('ownerDescriptionSelections'):
        from product_mvp.operator.specification_pairs import stored_conflict_notes
        try:
            description_notes = stored_conflict_notes(connection, plan['runId'], final,
                plan['ownerDescriptionSelections'], description=True)
        except (ValueError, KeyError, TypeError):
            _missing()
    expected_notes = notes_for_owner(owner, {'rows': note_rows, 'adapterRunId': runtime},
                                     specification_notes=specification_notes, description_notes=description_notes)
    if expected_notes != plan.get('rowNotes', []): _missing()
    proofs = list(plan.get('provenance', []))
    left_empty_rows = plan.get('leftEmptyRows', [])
    report_rows = {}
    for item in left_empty_rows:
        rid=item.get('rowId'); resolution=item.get('rowResolutionProof',{})
        match=re.fullmatch(r'runtime-row-([1-9][0-9]*)',str(rid))
        if not match or resolution.get('action')!='ROW_LEAVE_EMPTY': _missing()
        event=connection.execute('SELECT id,revision_before,cascade_digest,basis_digest,reason_code,authority_payload,m01_row_id,product_row_id '
            'FROM operator_row_leave_empty_events WHERE project_id=%s AND adapter_run_id=%s AND adapter_row_run_id=%s AND id=%s AND basis_digest=%s',
            (project_id,runtime,int(match[1]),resolution.get('decisionId'),resolution.get('basisDigest'))).fetchone()
        if not event: _missing()
        exact={'decisionId':str(event[0]),'action':'ROW_LEAVE_EMPTY','revisionBefore':event[1],
            'cascadeDigest':event[2],'basisDigest':event[3],'reasonCode':event[4]}
        from product_mvp.operator.row_leave_empty import human_reason
        if (resolution!=exact or item.get('reasonCode')!=event[4] or item.get('reason')!=human_reason(event[4],event[5].get('actorKind'))
                or event[5].get('preparedTaskRef')!=owner['ref'] or event[5].get('sourceRow')!=item.get('sourceRow')
                or event[5].get('inputSnapshotId')!=run[0] or str(item.get('sourceRow')) in report_rows): _missing()
        selected=[r for r in owner['task']['rows'] if r['rowId']==event[6]
            and r['sourceRow']==item['sourceRow'] and r['partText']==item['partNumber']]
        if len(selected)!=1: _missing()
        report_rows[str(item['sourceRow'])]=deepcopy(item)
        proofs.append({'rowId':rid,'sourceRow':item['sourceRow'],'partNumber':item['partNumber'],
            'm01CellScope':scope_for_row(schema[0],selected[0]),
            '_leftEmpty':{'m01RowId':event[6],'productRowId':event[7]}})
    for row in note_rows:
        note = next(n for n in expected_notes if n.get('runtimeRowId') == row['rowId'])
        selected = next(r for r in owner['task']['rows'] if r['rowId'] == note['m01RowId'])
        proofs.append({'rowId': row['rowId'], 'sourceRow': row['sourceRow'], 'partNumber': row['partNumber'],
            'm01CellScope': scope_for_row(schema[0], selected), '_negativeNote': note})
    if plan.get('selectedRowIds') is not None:
        partition=[*plan.get('valueRowIds',[]),*plan.get('notFoundRowIds',[]),*[i['rowId'] for i in left_empty_rows]]
        if (not plan['selectedRowIds'] or len(partition)!=len(set(partition))
                or len(plan['selectedRowIds'])!=len(set(plan['selectedRowIds']))
                or len(proofs)!=len({p['rowId'] for p in proofs})
                or set(plan['selectedRowIds']) != set(partition)
                or set(partition)!={p['rowId'] for p in proofs}): _missing()
    if {p['rowId'] for p in proofs}!=set(owner['runtimeRows']):_missing()
    output, seen = None, set()
    for proof in proofs:
        match = re.fullmatch(r'runtime-row-([1-9][0-9]*)', str(proof.get('rowId', '')))
        if not match:
            _missing()
        row = connection.execute('SELECT product_row_id FROM adapter_row_runs WHERE id=%s AND adapter_run_id=%s',
            (int(match[1]), runtime)).fetchone()
        if row is None:
            _missing()
        note = proof.get('_negativeNote')
        left_empty = proof.get('_leftEmpty')
        if left_empty:
            bound={'m01RowId':left_empty['m01RowId'],'sourceRow':proof['sourceRow'],'part':proof['partNumber'],
                'preparedTaskRef':owner['ref'],'m01SnapshotId':owner['ref']['snapshotId']}
            raw=connection.execute('SELECT input_snapshot FROM product_rows WHERE id=%s',(row[0],)).fetchone()
            if row[0]!=left_empty['productRowId'] or not raw or raw[0].get('m01',{}).get('rowId')!=bound['m01RowId']: _missing()
        elif note:
            bound = {'m01RowId': note['m01RowId'], 'sourceRow': note['sourceRow'], 'part': note['partNumber'],
                'preparedTaskRef': owner['ref'], 'm01SnapshotId': owner['ref']['snapshotId']}
            raw = connection.execute('SELECT input_snapshot FROM product_rows WHERE id=%s', (row[0],)).fetchone()
            if not raw or raw[0].get('m01', {}).get('rowId') != bound['m01RowId']: _missing()
        else:
            bound = load_binding(connection, project_id, row[0], runtime_run_id=runtime)
        if bound is None:
            _missing()
        if (bound['sourceRow'] != proof.get('sourceRow') or bound['part'] != proof.get('partNumber')
                or bound['m01RowId'] in seen):
            raise PlanError('WRITEBACK_SNAPSHOT_ROW_MISMATCH')
        seen.add(bound['m01RowId'])
        ref = bound['preparedTaskRef']
        if ref != owner['ref'] or bound['m01SnapshotId'] != owner['ref']['snapshotId']:
            _missing()
        task = (owner['task'], owner['ref']['manifestSha256'])
        snapshot = owner['snapshot']
        cache_key = (ref['taskId'], ref['manifestSha256'])
        verified_owners[cache_key] = owner['owned']
        raw_columns, policy = snapshot['columns'], task[0]['columnPolicy']['bindings']
        if len(raw_columns) != len(legacy) or len(policy) != len(legacy):
            _schema_error()
        columns = []
        for index, (raw, approved, old) in enumerate(zip(raw_columns, policy, legacy, strict=True), 1):
            if (raw.get('columnIndex') != index or approved.get('columnIndex') != index or old[0] != index
                    or raw.get('rawHeader') != old[1] or approved.get('rawHeader') != old[1]
                    or approved.get('canonicalField') != old[2]):
                _schema_error()
            header = raw.get('cell', {}).get('cell', {}).get('userEnteredValue', {})
            allowed = ({'stringValue': old[1]}, {}) if old[1] == '' else ({'stringValue': old[1]},)
            if header not in allowed:
                _schema_error()
            columns.append({'columnIndex': index, 'rawHeader': old[1], 'canonicalField': old[2],
                'writable': approved.get('effectiveRole') in {'REQUIRED', 'OPTIONAL'}})
        rows = [r for r in snapshot['rows'] if r.get('rowId') == bound['m01RowId'] and r.get('sourceRow') == bound['sourceRow']]
        selected = [r for r in task[0].get('rows', []) if r.get('rowId') == bound['m01RowId'] and r.get('sourceRow') == bound['sourceRow']]
        if len(rows) != 1 or len(selected) != 1 or selected[0].get('partText') != bound['part']:
            raise PlanError('WRITEBACK_SNAPSHOT_ROW_MISMATCH')
        cell_scope = scope_for_row(schema[0], selected[0])
        # Compare the independently verified authority to the schema projection;
        # final/export provenance and W must refer to this exact same row scope.
        owned = verified_owners[cache_key]
        if schema[0].get('m01', {}).get('ownedCellScope') != (owned.scope if owned else None):
            _schema_error()
        if proof.get('m01CellScope') != cell_scope:
            _schema_error()
        if cell_scope is not None and not left_empty:
            mutation_rows[str(bound['sourceRow'])] = {'scope': cell_scope,
                'proofs': {str(p['columnIndex']): p['receiptProof'] for p in owned.scope['proofs']
                    if p['rowId'] == bound['m01RowId']} if owned else {}}
        cells = {str(c['columnIndex']): deepcopy(c['cell']) for c in rows[0]['cells']}
        if set(cells) != {str(i) for i in range(1, len(columns) + 1)}:
            _schema_error()
        part_columns = [c['columnIndex'] for c in columns if c['canonicalField'] == 'Part #']
        if len(part_columns) != 1:
            _schema_error()
        number = part_columns[0]
        part = read_part(CellSnapshot.from_google(cells[str(number)], bound['sourceRow'], number))
        if not part.readable or part.value != bound['part']:
            raise PlanError('WRITEBACK_SNAPSHOT_ROW_MISMATCH')
        source = snapshot['source']
        full_part_cells = {}
        for frozen_row in snapshot['rows']:
            part_cells = [cell['cell'] for cell in frozen_row['cells'] if cell['columnIndex'] == number]
            if len(part_cells) != 1 or str(frozen_row['sourceRow']) in full_part_cells:
                _schema_error()
            full_part_cells[str(frozen_row['sourceRow'])] = deepcopy(part_cells[0])
        if cell_scope is not None:
            from product_mvp.inputs.intake.owned_scope import raw_snapshot_parts
            preimage = raw_snapshot_parts(snapshot, task[0]['columnPolicy']['bindings'])
            full_part_cells = preimage['partCells']
        material = {'snapshotRef': bound['m01SnapshotId'], 'spreadsheetId': source['spreadsheetId'],
            'sheetId': source['sheetId'], 'sheetTitle': source['title'], 'headerRow': source['headerRow'],
            'exportSchemaSha256': plan['schemaSha256'], 'columns': columns,
            'lastRow': max(row['sourceRow'] for row in snapshot['rows']), 'partColumnCells': full_part_cells}
        if output is None:
            output = material | {'rows': []}
        elif {k: v for k, v in output.items() if k != 'rows'} != material:
            _schema_error()
        output['rows'].append({'sourceRow': bound['sourceRow'], 'partNumber': bound['part'], 'cells': cells})
    if output is None:
        _missing()
    note_scope_rows = {}
    for note in expected_notes:
        number = str(note['sourceRow'])
        note_scope_rows.setdefault(number, []).append(deepcopy(note))
        if note['kind'] == 'EXCLUDED_COPY':
            raw = next(r for r in owner['snapshot']['rows'] if r['rowId'] == note['m01RowId'])
            output['rows'].append({'sourceRow': note['sourceRow'], 'partNumber': note['partNumber'],
                'cells': {str(c['columnIndex']): deepcopy(c['cell']) for c in raw['cells']}})
    if note_scope_rows:
        scope = {'format': 'M01_NOTE_SCOPE_V1', 'projectId': project_id, 'rows': note_scope_rows}
        output['noteScope'] = {**scope, 'sha256': digest(scope)}
    if mutation_rows:
        scope = {'format': 'M01_WRITE_SCOPE_V1', 'projectId': project_id, 'rows': mutation_rows}
        output['mutationScope'] = {**scope, 'sha256': digest(scope)}
    if report_rows:
        if set(report_rows) & (set(mutation_rows)|set(note_scope_rows)): _missing()
        scope={'format':'M01_REPORT_ONLY_SCOPE_V1','projectId':project_id,'rows':report_rows}
        output['reportOnlyScope']={**scope,'sha256':digest(scope)}
    if selection['count']>1:output['selection']=deepcopy(selection)
    return output


def _resolve_legacy_snapshot(connection, project_id, final_version_ref, plan):
    """The caller owns the read-only transaction; fixture callers can reuse theirs."""
    final = plan.get('finalReview', {})
    runtime = final.get('adapterRunId')
    if (type(runtime) is not int or runtime <= 0 or final.get('runId') != final_version_ref
            or plan.get('runId') != f'{project_id}-runtime-{runtime}'
            or not final_version_ref.startswith(plan['runId'] + '-release-')):
        _missing()
    run = connection.execute('SELECT input_snapshot_id FROM adapter_runs WHERE id=%s AND project_id=%s',
        (runtime, project_id)).fetchone()
    if run is None:
        _missing()
    schema = connection.execute('SELECT schema_payload FROM input_snapshots WHERE id=%s AND project_id=%s',
        (run[0], project_id)).fetchone()
    if schema is None or digest(schema[0]) != plan.get('schemaSha256'):
        _schema_error()
    from product_mvp.inputs.cell_scope import scope_for_row
    from product_mvp.inputs.intake.owned_scope import verify_owned_scope
    verified_owners = {}
    mutation_rows = {}
    legacy = connection.execute('SELECT column_index,raw_header,canonical_field FROM project_fields '
        'WHERE project_id=%s AND input_snapshot_id=%s ORDER BY column_index', (project_id, run[0])).fetchall()
    if [r[1] for r in legacy] != plan.get('headers'):
        _schema_error()
    output, seen = None, set()
    for proof in plan.get('provenance', []):
        match = re.fullmatch(r'runtime-row-([1-9][0-9]*)', str(proof.get('rowId', '')))
        if not match:
            _missing()
        row = connection.execute('SELECT product_row_id FROM adapter_row_runs WHERE id=%s AND adapter_run_id=%s',
            (int(match[1]), runtime)).fetchone()
        if row is None:
            _missing()
        bound = load_binding(connection, project_id, row[0], runtime_run_id=runtime)
        if bound is None:
            _missing()
        if (bound['sourceRow'] != proof.get('sourceRow') or bound['part'] != proof.get('partNumber')
                or bound['m01RowId'] in seen):
            raise PlanError('WRITEBACK_SNAPSHOT_ROW_MISMATCH')
        seen.add(bound['m01RowId'])
        ref = bound['preparedTaskRef']
        task = connection.execute('SELECT manifest,manifest_sha256 FROM m01_prepared_tasks '
            'WHERE project_id=%s AND task_id=%s', (project_id, ref.get('taskId'))).fetchone()
        if (task is None or digest(task[0]) != task[1] or task[1] != ref.get('manifestSha256')
                or task[0].get('projectId') != project_id or task[0].get('taskId') != ref.get('taskId')
                or task[0].get('snapshot', {}).get('id') != bound['m01SnapshotId']
                or task[0]['snapshot'].get('hash') != ref.get('snapshotHash')):
            _missing()
        snapshot = PostgresWorkflowStore._load_snapshot(connection, project_id, bound['m01SnapshotId'], ref['snapshotHash'])
        if snapshot.get('snapshotId') != bound['m01SnapshotId']:
            _missing()
        cache_key = (ref['taskId'], ref['manifestSha256'])
        if cache_key not in verified_owners:
            created = None
            if 'ownedCellScope' in task[0]:
                created_row = connection.execute('SELECT created_at FROM m01_prepared_tasks WHERE project_id=%s AND task_id=%s',
                    (project_id, ref['taskId'])).fetchone()
                created = created_row[0] if created_row else None
            verified_owners[cache_key] = verify_owned_scope(connection, project_id, task[0], snapshot, created)
        raw_columns, policy = snapshot['columns'], task[0]['columnPolicy']['bindings']
        if len(raw_columns) != len(legacy) or len(policy) != len(legacy):
            _schema_error()
        columns = []
        for index, (raw, approved, old) in enumerate(zip(raw_columns, policy, legacy, strict=True), 1):
            if (raw.get('columnIndex') != index or approved.get('columnIndex') != index or old[0] != index
                    or raw.get('rawHeader') != old[1] or approved.get('rawHeader') != old[1]
                    or approved.get('canonicalField') != old[2]):
                _schema_error()
            header = raw.get('cell', {}).get('cell', {}).get('userEnteredValue', {})
            allowed = ({'stringValue': old[1]}, {}) if old[1] == '' else ({'stringValue': old[1]},)
            if header not in allowed:
                _schema_error()
            columns.append({'columnIndex': index, 'rawHeader': old[1], 'canonicalField': old[2],
                'writable': approved.get('effectiveRole') in {'REQUIRED', 'OPTIONAL'}})
        rows = [r for r in snapshot['rows'] if r.get('rowId') == bound['m01RowId'] and r.get('sourceRow') == bound['sourceRow']]
        selected = [r for r in task[0].get('rows', []) if r.get('rowId') == bound['m01RowId'] and r.get('sourceRow') == bound['sourceRow']]
        if len(rows) != 1 or len(selected) != 1 or selected[0].get('partText') != bound['part']:
            raise PlanError('WRITEBACK_SNAPSHOT_ROW_MISMATCH')
        cell_scope = scope_for_row(schema[0], selected[0])
        # Compare the independently verified authority to the schema projection;
        # final/export provenance and W must refer to this exact same row scope.
        owned = verified_owners[cache_key]
        if schema[0].get('m01', {}).get('ownedCellScope') != (owned.scope if owned else None):
            _schema_error()
        if proof.get('m01CellScope') != cell_scope:
            _schema_error()
        if cell_scope is not None:
            mutation_rows[str(bound['sourceRow'])] = {'scope': cell_scope,
                'proofs': {str(p['columnIndex']): p['receiptProof'] for p in owned.scope['proofs']
                    if p['rowId'] == bound['m01RowId']} if owned else {}}
        cells = {str(c['columnIndex']): deepcopy(c['cell']) for c in rows[0]['cells']}
        if set(cells) != {str(i) for i in range(1, len(columns) + 1)}:
            _schema_error()
        part_columns = [c['columnIndex'] for c in columns if c['canonicalField'] == 'Part #']
        if len(part_columns) != 1:
            _schema_error()
        number = part_columns[0]
        part = read_part(CellSnapshot.from_google(cells[str(number)], bound['sourceRow'], number))
        if not part.readable or part.value != bound['part']:
            raise PlanError('WRITEBACK_SNAPSHOT_ROW_MISMATCH')
        source = snapshot['source']
        full_part_cells = {}
        for frozen_row in snapshot['rows']:
            part_cells = [cell['cell'] for cell in frozen_row['cells'] if cell['columnIndex'] == number]
            if len(part_cells) != 1 or str(frozen_row['sourceRow']) in full_part_cells:
                _schema_error()
            full_part_cells[str(frozen_row['sourceRow'])] = deepcopy(part_cells[0])
        if cell_scope is not None:
            from product_mvp.inputs.intake.owned_scope import raw_snapshot_parts
            preimage = raw_snapshot_parts(snapshot, task[0]['columnPolicy']['bindings'])
            full_part_cells = preimage['partCells']
        material = {'snapshotRef': bound['m01SnapshotId'], 'spreadsheetId': source['spreadsheetId'],
            'sheetId': source['sheetId'], 'sheetTitle': source['title'], 'headerRow': source['headerRow'],
            'exportSchemaSha256': plan['schemaSha256'], 'columns': columns,
            'lastRow': max(row['sourceRow'] for row in snapshot['rows']), 'partColumnCells': full_part_cells}
        if output is None:
            output = material | {'rows': []}
        elif {k: v for k, v in output.items() if k != 'rows'} != material:
            _schema_error()
        output['rows'].append({'sourceRow': bound['sourceRow'], 'partNumber': bound['part'], 'cells': cells})
    if output is None:
        _missing()
    if mutation_rows:
        scope = {'format': 'M01_WRITE_SCOPE_V1', 'projectId': project_id, 'rows': mutation_rows}
        output['mutationScope'] = {**scope, 'sha256': digest(scope)}
    return output
