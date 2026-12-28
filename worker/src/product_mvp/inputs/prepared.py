"""Lossless adapter from a verified frozen M01 task to existing snapshot storage.

No source read, row search, context approval, or policy inference occurs here.
The caller resolves current producer authority before materializing this plan.
"""
from __future__ import annotations

import hashlib
import json
import pickle
from pathlib import Path
import weakref

import psycopg

from product_mvp.collection.contracts import digest
from product_mvp.collection.validation import validate_prepared
from product_mvp.inputs.intake import workflow as w
from product_mvp.inputs.intake.cells import CellSnapshot, classify_cell, read_part
from product_mvp.inputs.intake.context_card import AppliedContextCard, PROTECTED
from product_mvp.inputs.snapshot import SnapshotColumn, SnapshotPlan, SnapshotProjectConfig, SnapshotRow, SnapshotPersistenceError


def _require(condition):
    if not condition:
        raise ValueError('BRIDGE_FROZEN_M01_BINDING_MISMATCH')


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


_ANSWERS = weakref.WeakKeyDictionary()


def _frozen_snapshot(connection):
    """Identity of a snapshot in which no database read can change, or None.

    REPEATABLE READ or stronger, and this transaction has written nothing: its
    own first write assigns a transaction ID and ends the reuse at once.
    """
    if (not isinstance(connection, psycopg.Connection)
            or connection.info.transaction_status != psycopg.pq.TransactionStatus.INTRANS):
        return None
    isolation, unwritten, *identity = connection.execute(
        "SELECT current_setting('transaction_isolation'), pg_current_xact_id_if_assigned() IS NULL, "
        'pg_backend_pid(), transaction_timestamp()').fetchone()
    return tuple(identity) if isolation in ('repeatable read', 'serializable') and unwritten else None


def once_per_snapshot(connection, key, build):
    """Keep one verified answer for the rest of the caller's frozen snapshot.

    Every caller gets its own copy. The next transaction verifies everything
    again, outside such a snapshot nothing is kept, and a failure never is.
    ``build`` may depend on this snapshot only; anything else, such as a file,
    must be read by the caller every time and be part of ``key``.
    """
    try:
        hash(key)
    except TypeError:
        return build()  # A malformed identity is refused by the reader itself.
    snapshot = _frozen_snapshot(connection)
    if snapshot is None:
        return build()
    kept, answers = _ANSWERS.get(connection, (None, None))
    if kept != snapshot:
        answers = {}
        _ANSWERS[connection] = snapshot, answers
    if key not in answers:
        answers[key] = pickle.dumps(build(), -1)
    return pickle.loads(answers[key])


def resolve_prepared_readonly(connection, project_id, task_id=None):
    """Resolve full M01/mark authority using plain reads on the caller's snapshot.

    Caller owns a REPEATABLE READ (or stronger) transaction, optionally READ
    ONLY. The existing owner verifies frozen inputs, marks and dependency
    admissibility. Explicit guard/head values avoid its mutation-path locks;
    no provider calls, lock acquisition or persistence occurs here.

    One request asks for the same task many times: see ``once_per_snapshot``.
    """
    return once_per_snapshot(connection, ('prepared task', project_id, task_id),
        lambda: _resolve_prepared(connection, project_id, task_id))


def _resolve_prepared(connection, project_id, task_id):
    from product_mvp.inputs.intake.workflow_store import PostgresWorkflowStore
    owner = PostgresWorkflowStore('')
    owner._project(project_id)
    guard = owner._guard(connection, lock=False)
    head = owner._head(connection, project_id, lock=False)
    return owner.resolve_prepared_locked(connection, project_id, task_id,
        guard=guard, head=head)


def build_prepared_snapshot_plan(project_id, resolved, *, registry):
    """Preserve every frozen source cell and authorize only explicit row goals."""
    task, snapshot = resolved['task'], resolved['snapshot']
    manifest = task['manifest']
    _require(not validate_prepared(project_id, resolved))
    _require(manifest.get('format') == 'M01_PREPARED_TASK_V2'
        and manifest.get('projectId') == project_id and manifest.get('taskId') == task['taskId']
        and digest(manifest) == task['manifestSha256']
        and manifest['snapshot']['id'] == snapshot['snapshotId']
        and manifest['snapshot']['hash'] == w.snapshot_content_hash(snapshot)
        and snapshot.get('coherence', {}).get('verified') is True
        and manifest['rules'] == {'hash': w.RULES_HASH, 'manifest': w.RULE_MANIFEST})
    applied = manifest['appliedContext']['payload']
    owned = resolved.get('trustedOwnedScope')
    if 'ownedCellScope' in manifest:
        from product_mvp.inputs.intake.owned_scope import VerifiedOwnedScope
        _require(isinstance(owned, VerifiedOwnedScope) and owned.scope == manifest['ownedCellScope']
            and owned.scope['policyBasis']['registry'] == registry)
    # Revalidate the frozen context card, including role overrides and mappings.
    card = AppliedContextCard.from_payload(applied).draft
    bindings = manifest['columnPolicy']['bindings']
    _require(bindings == applied['draft']['columns']
        and manifest['columnPolicy']['hash'] == w.policy_hash(applied['draft'])
        and card.project_id == project_id and len(bindings) == len(snapshot['columns']))
    rows_by_id = {r['rowId']: r for r in snapshot['rows']}
    selected = set(manifest['selection']['keptRowIds'])
    expected_ids = [r['rowId'] for r in snapshot['rows'] if r['rowId'] in selected]
    _require(len(rows_by_id) == len(snapshot['rows']) and selected <= set(rows_by_id)
        and [r['rowId'] for r in manifest['rows']] == expected_ids and bool(expected_ids))
    policies = {}
    for policy in registry['policies']:
        _require(policy['columnName'] not in policies)
        policies[policy['columnName']] = policy
    columns = []
    for position, (binding, raw) in enumerate(zip(bindings, snapshot['columns']), 1):
        _require(binding['columnIndex'] == raw['columnIndex'] == position
            and binding['rawHeader'] == raw['rawHeader'])
        field, role = binding['canonicalField'], binding['effectiveRole']
        preserve = field in PROTECTED or role == 'PRESERVE_ONLY'
        policy = policies.get(field, {})
        _require(preserve or policy.get('automation') in {'A', 'S', 'A/S', 'S+A', 'M'})
        can_propose = not preserve and bool(policy.get('can_propose'))
        columns.append(SnapshotColumn(position, raw['rawHeader'], field,
            'service' if preserve else 'yes', 'PRESERVE' if preserve else policy['automation'],
            True, can_propose, can_propose and bool(policy.get('ai_write_allowed')),
            not preserve and bool(policy.get('human_write_allowed')), True, True, True,
            not preserve and bool(policy.get('can_write_after_approval')), preserve,
            {'m01Binding': binding, 'm01RulesHash': manifest['rules']['hash'],
        'registryPolicy': policy, 'effectiveAction': 'PRESERVE_ONLY' if preserve else 'FILL_EMPTY'}))
    _require(sum(c.canonical_field == 'Part #' for c in columns) == 1)
    part_position = next(c.column_index for c in columns if c.canonical_field == 'Part #')
    source = snapshot['source']
    binding_ref = {'taskId': task['taskId'], 'manifestSha256': task['manifestSha256'],
        'snapshotId': snapshot['snapshotId'], 'snapshotHash': manifest['snapshot']['hash']}
    schema = {'format': 'POSITIONAL_SCHEMA_V1', 'sourceSheetId': source['sheetId'],
        'sourceSheetTitle': source['title'], 'headerRow': source['headerRow'],
        'mappingVersion': registry['version'], 'columns': [c.schema_payload() for c in columns],
        'm01': {'preparedTaskRef': binding_ref, 'columnPolicy': manifest['columnPolicy'],
            'source': source, 'headerCells': [c['cell'] for c in snapshot['columns']]}}
    if owned is not None:
        schema['m01']['ownedCellScope'] = manifest['ownedCellScope']
    if 'cellScopeFormat' in manifest:
        schema['m01']['cellScopeFormat'] = manifest['cellScopeFormat']
    schema_sha = digest(schema)
    pending = []
    for frozen in manifest['rows']:
        raw = rows_by_id[frozen['rowId']]
        _require(frozen['sourceRow'] == raw['sourceRow'] and frozen['cellRefs'] == raw['cells']
            and frozen['source'] == {k: source[k] for k in ('spreadsheetId', 'sheetId')}
            and len(raw['cells']) == len(columns))
        cells = []
        for column, ref in zip(columns, raw['cells']):
            captured = CellSnapshot.from_google(ref['cell'], raw['sourceRow'], column.column_index)
            _require(captured.to_payload() == ref)
            assessment = read_part(captured) if column.column_index == part_position else classify_cell(captured)
            value = assessment.value
            kind = ('formula' if captured.formula is not None else 'boolean' if type(value) is bool
                else 'number' if type(value) in (int, float) else 'blank' if value is None
                else 'text' if isinstance(value, str) else 'unavailable')
            cells.append({'columnIndex': column.column_index, 'rawHeader': column.raw_header,
                'value': value, 'valueType': kind})
        part = read_part(CellSnapshot.from_google(raw['cells'][part_position-1]['cell'],
            raw['sourceRow'], part_position))
        _require(isinstance(part.value, str) and not part.issues and part.value == frozen['partText'])
        goals = frozen['allowedOperationGoals']
        positions = tuple(g['columnIndex'] for g in goals)
        _require(len(set(positions)) == len(positions))
        for goal in goals:
            column = columns[goal['columnIndex']-1]
            _require(column.canonical_field == goal['field'] and not column.immutable
                and column.policy['m01Binding']['effectiveRole'] == goal['role']
                and goal['role'] in {'REQUIRED', 'OPTIONAL'})
            assessment = classify_cell(CellSnapshot.from_google(raw['cells'][column.column_index-1]['cell'],
                raw['sourceRow'], column.column_index))
            if goal['operation'] == 'FILL_EMPTY':
                _require(set(goal) == {'field', 'columnIndex', 'role', 'operation'} and not assessment.occupied)
            else:
                _require(goal['operation'] == 'UPDATE_OWN_UNCHANGED' and owned is not None
                    and set(goal) == {'field', 'columnIndex', 'role', 'operation', 'ownedProofSha256'}
                    and any(p['sha256'] == goal['ownedProofSha256'] and p['canUpdate'] is True
                        and p['rowId'] == frozen['rowId'] and p['columnIndex'] == column.column_index
                        for p in owned.scope['proofs']))
        row_input = {'Part #': part.value, 'format': 'ORDERED_CELLS_V1', 'cells': cells, 'm01': frozen}
        from product_mvp.inputs.cell_scope import scope_for_row
        cell_scope = scope_for_row(schema, frozen)
        if cell_scope is not None:
            row_input['m01CellScope'] = cell_scope
        pending.append((raw['sourceRow'], part.value, row_input, positions))
    dataset = digest({'format': 'ORDERED_CELLS_V1', 'rows': [
        {'sourceRowNumber': r[0], 'inputSnapshot': r[2]} for r in pending]})
    key = digest({'format': 'M01_LEGACY_SNAPSHOT_V1', 'projectId': project_id,
        'preparedTaskRef': binding_ref, 'schemaSha256': schema_sha, 'datasetSha256': dataset})
    rows = tuple(SnapshotRow(number, part, row_input, positions, digest({
        'format': 'INPUT_ROW_IDEMPOTENCY_V1', 'snapshotKey': key,
        'sourceRowNumber': number, 'partNumberSha256': hashlib.sha256(part.encode()).hexdigest()}))
        for number, part, row_input, positions in pending)
    locator = 'm01-intake:' + project_id + ':' + snapshot['snapshotId']
    source_size = len(_json(snapshot).encode())
    config = SnapshotProjectConfig(project_id, project_id, card.fields['manufacturer'].value,
        Path(locator), snapshot['sourceSha256'], source['sheetId'], source['title'], source['headerRow'],
        'LIVE_INPUT', len(rows), tuple(r.source_row_number for r in rows),
        'exact_frozen_m01_rows_v1', 'CUSTOMER_PROVIDED')
    return SnapshotPlan(config, Path(locator), snapshot['sourceSha256'], source_size,
        len(snapshot['rows']), tuple(c.raw_header for c in columns), tuple(columns), rows,
        schema, schema_sha, dataset, registry['version'], 'SAFE_TO_SNAPSHOT', {'codes': []}, key,
        source_kind='GOOGLE_SHEETS', source_hash_kind='CANONICAL_GRID_V1', source_locator=locator)


def _stored_plan(cursor, project_id, ref, registry):
    cursor.execute('''SELECT manifest,manifest_sha256,workflow_revision,task_revision
        FROM m01_prepared_tasks WHERE project_id=%s AND task_id=%s''', (project_id, ref['taskId']))
    task = cursor.fetchone()
    _require(task is not None and task[1] == ref['manifestSha256'] and digest(task[0]) == task[1])
    cursor.execute('''SELECT payload,content_sha256 FROM m01_intake_snapshots
        WHERE project_id=%s AND snapshot_id=%s''', (project_id, ref['snapshotId']))
    raw = cursor.fetchone()
    _require(raw is not None and w.snapshot_content_hash(raw[0]) == raw[1] == ref['snapshotHash'])
    cursor.execute('''SELECT payload,payload_sha256 FROM m01_workflow_versions
        WHERE project_id=%s AND revision=%s''', (project_id, task[2]))
    workflow = cursor.fetchone()
    _require(workflow is not None and digest(workflow[0]) == workflow[1])
    marks_verified = not task[0].get('markRequiredGroups')
    bound = task[0].get('markBinding')
    if bound:
        cursor.execute('''SELECT payload,binding_sha256 FROM m01_mark_bindings
            WHERE project_id=%s AND binding_id=%s''', (project_id, bound['bindingId']))
        mark = cursor.fetchone()
        marks_verified = bool(mark and mark[0] == bound and mark[1] == bound['bindingSha256']
            and digest({k: v for k, v in bound.items() if k not in {'bindingId', 'bindingSha256'}}) == mark[1])
    resolved = {'task': {'taskId': ref['taskId'], 'manifest': task[0], 'manifestSha256': task[1],
        'workflowRevision': task[2], 'taskRevision': task[3]}, 'snapshot': raw[0],
        'payload': workflow[0], 'payloadSha256': workflow[1], 'marksVerified': marks_verified}
    if 'ownedCellScope' in task[0]:
        from product_mvp.inputs.intake.owned_scope import verify_owned_scope
        cursor.execute('SELECT created_at FROM m01_prepared_tasks WHERE project_id=%s AND task_id=%s',
            (project_id, ref['taskId']))
        created = cursor.fetchone()
        resolved['trustedOwnedScope'] = verify_owned_scope(cursor, project_id, task[0], raw[0],
            created[0] if created else None)
    return build_prepared_snapshot_plan(project_id, resolved, registry=registry)


def validate_prepared_plan(cursor, plan, registry):
    """A source marker alone grants no permission to persist a customer grid."""
    try:
        expected = _stored_plan(cursor, plan.config.project_id,
            plan.schema_payload['m01']['preparedTaskRef'], registry)
        _require(plan == expected)
    except (KeyError, TypeError, ValueError, IndexError) as error:
        raise SnapshotPersistenceError('Frozen M01 snapshot binding failed verification') from error


def verify_prepared_snapshot(cursor, snapshot_id):
    """Rebuild from checksum-verified immutable owners and compare all metadata.

    This branch is exclusive to GOOGLE_SHEETS. CSV's strict negative checks and
    historical-label isolation remain in inputs.store without relaxed schemas.
    """
    return once_per_snapshot(getattr(cursor, 'connection', None), ('input snapshot', snapshot_id),
        lambda: _verify_prepared_snapshot(cursor, snapshot_id))


def _verify_prepared_snapshot(cursor, snapshot_id):
    cursor.execute('''SELECT s.project_id,s.schema_payload,r.payload,
        s.source_kind,s.source_hash_kind,s.source_locator,s.source_sha256,s.dataset_sha256,
        s.schema_sha256,s.mapping_version,s.source_sheet_id,s.source_sheet_title,s.header_row,
        s.scope,s.archive_path,s.archive_byte_size,s.source_data_row_count,s.imported_row_count,
        s.part_number_count,s.duplicate_part_number_count,s.decision,s.issue_summary,s.idempotency_key,
        s.source_modified,s.import_mode,j.status
        FROM input_snapshots s JOIN rule_sets r ON r.id=s.rule_set_id
        JOIN job_runs j ON j.id=s.import_job_run_id WHERE s.id=%s''', (snapshot_id,))
    saved = cursor.fetchone()
    if not saved:
        raise SnapshotPersistenceError('Prepared snapshot not found')
    project_id, schema, registry = saved[:3]
    try:
        plan = _stored_plan(cursor, project_id, schema['m01']['preparedTaskRef'], registry)
        expected = (plan.source_kind, plan.source_hash_kind, plan.source_locator, plan.source_sha256,
            plan.dataset_sha256, plan.schema_sha256, plan.mapping_version, plan.config.source_sheet_id,
            plan.config.source_sheet_title, plan.config.header_row, plan.scope_payload(),
            plan.source_locator, plan.source_byte_size, plan.source_data_row_count, len(plan.rows),
            len(plan.rows), 0, plan.decision, plan.issue_summary, plan.idempotency_key, False,
            plan.config.import_mode, 'SUCCEEDED')
        valid = schema == plan.schema_payload and tuple(saved[3:]) == expected
        cursor.execute('''SELECT column_index,raw_header,canonical_field,selection_mode,automation_mode,
            can_read,can_propose,ai_write_allowed,human_write_allowed,copy_on_snapshot,
            promotion_requires_approval,requires_review,can_write_after_approval,immutable,policy,
            sheet_id,header_row FROM project_fields WHERE input_snapshot_id=%s ORDER BY column_index''', (snapshot_id,))
        fields = cursor.fetchall()
        expected_fields = [(c.column_index,c.raw_header,c.canonical_field,c.selection_mode,c.automation_mode,
            c.can_read,c.can_propose,c.ai_write_allowed,c.human_write_allowed,c.copy_on_snapshot,
            c.promotion_requires_approval,c.requires_review,c.can_write_after_approval,c.immutable,c.policy,
            plan.config.source_sheet_id,plan.config.header_row) for c in plan.columns]
        valid = valid and fields == expected_fields
        cursor.execute('''SELECT source_row_number,part_number,part_number_sha256,schema_sha256,
            input_snapshot,allowed_field_positions,idempotency_key,source_sheet_id
            FROM product_rows WHERE input_snapshot_id=%s ORDER BY source_row_number''', (snapshot_id,))
        rows = cursor.fetchall()
        expected_rows = [(r.source_row_number,r.part_number,hashlib.sha256(r.part_number.encode()).hexdigest(),
            plan.schema_sha256,r.input_snapshot,list(r.allowed_field_positions),r.idempotency_key,
            plan.config.source_sheet_id) for r in sorted(plan.rows,key=lambda r:r.source_row_number)]
        valid = valid and rows == expected_rows
        cursor.execute('''SELECT count(*) FROM product_rows r WHERE input_snapshot_id=%s
            AND EXISTS(SELECT 1 FROM row_state_events e WHERE e.product_row_id=r.id AND e.to_state='INPUT_VALIDATED')''', (snapshot_id,))
        validated = cursor.fetchone()[0]
        valid = valid and validated == len(plan.rows)
        return {'projectId': project_id, 'snapshotId': snapshot_id, 'verified': valid,
            'decision': plan.decision, 'expectedRowCount': len(plan.rows), 'persistedRowCount': len(rows),
            'inputValidatedCount': validated, 'expectedFieldCount': len(plan.columns),
            'persistedFieldCount': len(fields), 'yesFieldCount': plan.yes_count,
            'serviceFieldCount': plan.service_count, 'unmappedFieldCount': plan.unmapped_count,
            'partNumberValuesIncluded': False}
    except (KeyError, TypeError, ValueError, IndexError) as error:
        raise SnapshotPersistenceError('Frozen M01 snapshot integrity failed') from error


def prepared_template_contract(schema, registry, *, context):
    """Adapt verified frozen positional bindings to the established M05 contract.

    No current column-selection lookup can override M01's applied role or alias.
    Existing final/export logic still enforces all field and duplicate gates.
    """
    from product_mvp.inputs.context import ProjectContextDocument, effective_box_qty_policy
    from product_mvp.inputs.contract import CONTRACT_VERSION, field_contract
    from product_mvp.fields.text.policy import VERSION as TEXT_POLICY_VERSION
    from product_mvp.fields.automatic import VERSION as AUTOMATION_VERSION
    context = ProjectContextDocument.model_validate(context.model_dump(by_alias=True, mode='json'))
    _require(context.payload.variants_policy is None)
    bindings = schema['m01']['columnPolicy']['bindings']
    overrides = {f.name: f.model_dump(by_alias=True, mode='json') for f in context.payload.fields}
    policies = {p['columnName']: p for p in registry['policies']}
    _require(schema['mappingVersion'] == registry['version'] and len(bindings) == len(schema['columns']))
    columns, issues = [], []
    for old, bound in zip(schema['columns'], bindings, strict=True):
        name = bound['canonicalField']
        preserve = bound['effectiveRole'] == 'PRESERVE_ONLY' or name in PROTECTED
        expected_selection = 'service' if preserve else 'yes'
        _require(all(old[k] == bound[k] for k in ('columnIndex', 'rawHeader', 'canonicalField'))
            and old['selectionMode'] == expected_selection)
        policy = {**policies.get(name, {}), 'selected': expected_selection}
        field_policy = field_contract(policy, overrides.get(name))
        required = overrides.get(name, {}).get('requirement') == 'REQUIRED'
        if preserve:
            field_policy.update(automation='PRESERVE', requirement='PRESERVE', missingValueAction='PRESERVE',
                generator='NONE', evidenceRequired=False)
        elif name not in overrides:
            issues.append({'code': 'FIELD_NOT_IN_PROJECT_CONTEXT', 'severity': 'BLOCKER', 'columnIndex': old['columnIndex']})
        if name == 'Box Qty' and effective_box_qty_policy(context.payload)['mode'] == 'PRESERVE':
            field_policy.update(automation='PRESERVE', requirement='REQUIRED' if required else 'PRESERVE',
                missingValueAction='HOLD' if required else 'PRESERVE', generator='NONE')
        column = {'columnIndex': old['columnIndex'], 'rawHeader': old['rawHeader'],
            'canonicalField': name, 'selected': expected_selection, 'fieldPolicy': field_policy}
        if not preserve and bound['effectiveRole'] == 'REQUIRED' and bound['baseRole'] != 'REQUIRED':
            # Only an explicit operator raise adds a gate. The approved context keeps
            # the policy that proofs are bound to, so a base REQUIRED role never overrides it.
            column['appliedRequirement'] = 'REQUIRED'
        columns.append(column)
    seen = {c['canonicalField'] for c in columns}
    from product_mvp.inputs.headers import normalize_header
    physical = {normalize_header(c['rawHeader']) for c in columns}
    absent = {item.field: item for item in context.payload.absent_field_policy or ()
              if normalize_header(item.field) not in physical}
    for name, item in absent.items():
        if name not in seen:
            issues.append({'code': 'ABSENT_FROM_INPUT', 'severity': 'INFO', 'canonicalField': name,
                'reason': item.reason, 'decisionRef': item.decision_ref})
    for name, override in overrides.items():
        if override['requirement'] == 'REQUIRED' and name not in seen and name != 'Keywords' and name not in absent:
            issues.append({'code': 'MISSING_REQUIRED_COLUMN', 'severity': 'BLOCKER', 'canonicalField': name})
    result = {'schemaVersion': CONTRACT_VERSION, 'registryVersion': registry['version'],
        'textPolicyVersion': TEXT_POLICY_VERSION, 'automationPolicyVersion': AUTOMATION_VERSION,
        'sourceHashes': {k: v['sha256'] for k,v in registry['sources'].items()},
        'projectContextSha256': context.approval.context_sha256,
        'sourcePolicy': context.payload.source_policy.model_dump(by_alias=True, mode='json'),
        'boxQtyPolicy': effective_box_qty_policy(context.payload), 'columns': columns, 'issues': issues,
        'decision': 'BLOCKED' if any(i['severity'] != 'INFO' for i in issues) else 'CONTRACT_VALID', 'productReady': False}
    result['contractSha256'] = digest(result)
    return result
