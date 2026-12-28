"""Read-only exact frozen bridge catalogue and member selection.

Legacy consumers stay singleton-only until their Phase B2 authority adaptation.
"""
from product_mvp.runtime.bridge_parts import BridgeSelection, select_bridge_member


def resolve_current_bridge_run(connection, project_id):
    """Return one exact current run, or None for missing/ambiguous authority.

    Caller owns a repeatable-read (or stronger) transaction. No locks, archive
    reads or writes occur. Run status is returned for the caller's own gates;
    selecting a runtime does not approve review/export/writeback.
    """
    authority = _current_bridge_authority(connection, project_id)
    if authority is None or len(authority['rows']) > 30:
        return None
    from psycopg.types.json import Jsonb
    scope = authority['frozenBridge']
    rows = connection.execute('''SELECT run.id,run.status,count(rr.id),
        count(rr.id) FILTER (WHERE rr.status IN ('SUCCEEDED','FAILED'))
        FROM adapter_runs run LEFT JOIN adapter_row_runs rr ON rr.adapter_run_id=run.id
        WHERE run.project_id=%s AND run.scope->>'orchestrator'='m02-bridge-v1'
        AND run.scope->'frozenBridge'=%s::jsonb
        GROUP BY run.id,run.status ORDER BY run.id DESC LIMIT 2''', (project_id,Jsonb(scope))).fetchall()
    if len(rows) != 1:
        return None
    run_id,status,total,completed = rows[0]
    return {'adapterRunId':int(run_id),'status':status,'rowCount':int(total),
        'completedRowCount':int(completed),'frozenBridge':scope}



def resolve_current_bridge_selection(connection, project_id, *, settings,
        runtime_run_id=None, adapter_run_id=None, bridge_package=None) -> BridgeSelection:
    """Caller owns RR/SERIALIZABLE snapshot; D4 is resolved for the exact task."""
    unavailable={'catalogue':None,'selected':None,'reason':'BRIDGE_PENDING'}
    invalid={'catalogue':None,'selected':None,'reason':'BRIDGE_PART_CATALOGUE_INVALID'}
    if settings is None:return invalid
    from product_mvp.inputs.context_resolver import resolve_project_context
    try:
        authority=(_current_bridge_authority(connection,project_id,bridge_package=bridge_package)
                   if bridge_package is not None else _current_bridge_authority(connection,project_id))
        if authority is None:return unavailable
        context=resolve_project_context(connection,settings,project_id,
            prepared_task_id=authority['frozenBridge']['preparedTaskRef']['taskId'])
        catalogue=load_bridge_parts(connection,project_id,authority['frozenBridge'],authority['rows'],
            manifest_rows=authority['manifestRows'],context_sha256=context.approval.context_sha256)
        if catalogue is None:return unavailable
        return select_bridge_member(project_id,catalogue,rows=authority['rows'],
            runtime_run_id=runtime_run_id,adapter_run_id=adapter_run_id)
    except (ValueError,KeyError,TypeError):
        return invalid


def resolve_current_bridge_parts(connection, project_id, *, settings):
    """Return a complete current-context catalogue, never a usable partial set."""
    return resolve_current_bridge_selection(connection,project_id,settings=settings)['catalogue']


def load_bridge_parts(connection, project_id, frozen_scope, rows, *, manifest_rows=None, context_sha256):
    """Shared writer/replay preflight; raises on a stored incomplete/corrupt set.

    Empty catalogue is allowed only to the creator, which creates every part in
    its one transaction. An existing set is never repaired/adopted piecemeal.
    """
    from psycopg.types.json import Jsonb
    from product_mvp.runtime.bridge_parts import validate_bridge_catalogue
    runs = connection.execute('''SELECT run.id,run.status,run.input_snapshot_id,
        context.context_sha256,run.adapter_version,run.scope,
        snapshot.source_kind,snapshot.decision,import_run.status
        FROM adapter_runs run JOIN project_context_versions context ON context.id=run.project_context_version_id
        JOIN input_snapshots snapshot ON snapshot.id=run.input_snapshot_id AND snapshot.project_id=run.project_id
        JOIN job_runs import_run ON import_run.id=snapshot.import_job_run_id
        WHERE run.project_id=%s AND run.scope->>'orchestrator'='m02-bridge-v1'
        AND run.scope->'frozenBridge'=%s::jsonb ORDER BY run.id''', (project_id, Jsonb(frozen_scope))).fetchall()
    if not runs:
        return None
    if any(run[3] != context_sha256 for run in runs):
        raise ValueError('BRIDGE_CURRENT_CONTEXT_MISMATCH')
    records = []
    manifests = {row['rowId']: row for row in manifest_rows} if manifest_rows is not None else None
    verified_snapshots = set()
    for run_id, status, snapshot_id, context_sha, version, scope, kind, decision, import_status in runs:
        if (kind, decision, import_status) != ('GOOGLE_SHEETS', 'SAFE_TO_SNAPSHOT', 'SUCCEEDED'):
            raise ValueError('BRIDGE_TRUSTED_PRODUCT_ROW_MISMATCH')
        if snapshot_id not in verified_snapshots:
            full = connection.execute('''SELECT source_row_number,input_snapshot->'m01'
                FROM product_rows WHERE project_id=%s AND input_snapshot_id=%s
                ORDER BY source_row_number''', (project_id, snapshot_id)).fetchall()
            actual = []
            for source_row, m01 in full:
                if (not isinstance(m01, dict) or m01.get('sourceRow') != source_row
                        or (manifests is not None and manifests.get(m01.get('rowId')) != m01)):
                    raise ValueError('BRIDGE_TRUSTED_PRODUCT_ROW_MISMATCH')
                actual.append({'rowId': m01.get('rowId'), 'sourceRow': source_row})
            from product_mvp.runtime.bridge_parts import plan_bridge_parts
            if plan_bridge_parts(actual, frozen_scope) != plan_bridge_parts(rows, frozen_scope):
                raise ValueError('BRIDGE_EXACT_PRODUCT_MEMBERSHIP_REQUIRED')
            verified_snapshots.add(snapshot_id)
        stored = connection.execute('''SELECT product.id,product.source_row_number,
            product.input_snapshot->'m01',rr.status,product.input_snapshot_id,product.project_id
            FROM adapter_row_runs rr JOIN product_rows product ON product.id=rr.product_row_id
            WHERE rr.adapter_run_id=%s ORDER BY product.source_row_number''', (int(run_id),)).fetchall()
        members = []
        for product_id, source_row, m01, row_status, product_snapshot, product_project in stored:
            if (product_snapshot != snapshot_id or product_project != project_id or not isinstance(m01, dict)
                    or m01.get('sourceRow') != source_row
                    or (manifests is not None and manifests.get(m01.get('rowId')) != m01)):
                raise ValueError('BRIDGE_TRUSTED_PRODUCT_ROW_MISMATCH')
            members.append({'productRowId': int(product_id), 'sourceRow': source_row,
                'rowId': m01.get('rowId'), 'status': row_status})
        records.append({'adapterRunId': int(run_id), 'status': status, 'inputSnapshotId': int(snapshot_id),
            'contextSha256': context_sha, 'adapterVersion': version, 'scope': scope, 'rows': members})
    return validate_bridge_catalogue(frozen_scope, rows, records, context_sha256=context_sha256)



def _current_bridge_scope(connection, project_id):
    authority = _current_bridge_authority(connection, project_id)
    return authority['frozenBridge'] if authority is not None else None



def _current_bridge_authority(connection, project_id, *, bridge_package=None):
    """Read exact active authority in the caller's repeatable read snapshot."""
    from product_mvp.collection.contracts import digest
    query = '''/* BRIDGE_CURRENT_AUTHORITY */
        SELECT request.body,request.fingerprint,m01.active_task_id,task.manifest_sha256,
            plan.body,plan.body_sha256,package.body,package.fingerprint,package.content_sha256
        FROM m02_collection_heads head JOIN m01_workflow_heads m01 USING(project_id)
        JOIN m02_collection_requests request ON request.project_id=head.project_id
            AND request.request_id=head.active_request_id AND request.request_version=head.active_request_version
        JOIN m01_prepared_tasks task ON task.project_id=m01.project_id AND task.task_id=m01.active_task_id
        JOIN LATERAL (SELECT body,body_sha256 FROM m02_plan_versions
            WHERE project_id=head.project_id AND request_id=head.active_request_id
            AND request_version=head.active_request_version
            AND (request.body->>'executionMode' IS DISTINCT FROM 'RETAINED_PROCESSING_V1' OR plan_revision=1)
            ORDER BY plan_revision DESC LIMIT 1) plan ON true
        LEFT JOIN m02_package_heads published ON published.project_id=head.project_id
            AND published.request_id=head.active_request_id AND published.request_version=head.active_request_version
        LEFT JOIN m02_package_revisions package ON package.project_id=published.project_id
            AND package.package_id=published.package_id AND package.revision=published.revision
        WHERE head.project_id=%s'''
    process_cache = bridge_package is not None and bridge_package.restore_generation is not None
    if bridge_package is not None:
        query = query.replace('package.content_sha256',
                              'package.content_sha256,package.project_id,package.package_id,package.revision')
    if process_cache:
        query = query.replace('package.body,', 'NULL,')
    row = connection.execute(query, (project_id,)).fetchone()
    if not row:
        return None
    request, fingerprint, task_id, task_hash, plan, plan_hash, package, package_hash, content_hash = row[:9]
    if (digest({k:v for k,v in request.items() if k != 'fingerprint'}) != fingerprint
            or request.get('fingerprint') != fingerprint
            or request.get('preparedTaskRef', {}).get('taskId') != task_id
            or request.get('preparedTaskRef', {}).get('manifestSha256') != task_hash
            or digest(plan) != plan_hash or plan.get('requestFingerprint') != fingerprint):
        return None
    from product_mvp.inputs.prepared import resolve_prepared_readonly
    from product_mvp.inputs.intake.workflow import WorkflowError
    from product_mvp.collection.contracts import CollectionError
    from product_mvp.collection.production_authority import require_immutable_basis
    try:
        resolved = resolve_prepared_readonly(connection, project_id, task_id)
        require_immutable_basis(resolved, request, resolved['guard'])
    except (WorkflowError, CollectionError):
        return None
    task = resolved['task']
    from product_mvp.runtime.bridge_parts import plan_bridge_parts
    manifest_rows = task['manifest']['rows']
    try:
        # This proof includes all selected rows irrespective of discovery/facts.
        left = sorted((r['rowId'], r['sourceRow'], r['partText']) for r in request['rows'])
        right = sorted((r['rowId'], r['sourceRow'], r['partText']) for r in manifest_rows)
        if left != right:
            return None
    except (TypeError, KeyError):
        return None
    row_scopes = {r['rowId']:r for r in task['rows']}
    if (task.get('admissible') is not True or resolved.get('marksVerified') is not True
            or any(row_scopes.get(r['rowId'], {}).get('operations', {}).get(op, {}).get('admissible') is not True
                for r in request['rows'] for op in ('identity','collection','facts','projection'))):
        return None
    package_ref = None
    package_digests = None
    if process_cache and row[9] is not None:
        package, package_digests = bridge_package.load_successor(
            connection, (*row[9:12], package_hash, content_hash))
    if package is not None:
        content = package['content']
        if bridge_package is not None and not process_cache:
            package_digests = bridge_package.verify((*row[9:12], package_hash, content_hash), package, digest)
        if ((package_digests[0] if package_digests is not None else
             digest({k:v for k,v in package.items() if k != 'fingerprint'})) != package_hash
                or package.get('fingerprint') != package_hash
                or (package_digests[1] if package_digests is not None else digest(content)) != content_hash
                or content.get('requestRef') != {k:request[k] for k in ('requestId','requestVersion','fingerprint')}
                or (request.get('executionMode') == 'RETAINED_PROCESSING_V1'
                    and content.get('planRef', {}).get('sha256') != plan_hash)
                or content.get('preparedTaskRef') != request['preparedTaskRef']
                or content.get('inputBindingsRef', {}).get('sha256') != digest(request['inputBindings'])):
            return None
        package_ref = {k:package[k] for k in ('packageId','revision','fingerprint')}
    frozen = {'preparedTaskRef':request['preparedTaskRef'], 'packageRef':package_ref,
        'inputBindingsRef':{'sha256':digest(request['inputBindings'])},
        'planRef':{'planRevision':plan['planRevision'], 'sha256':plan_hash}}
    try:
        plan_bridge_parts(request['rows'], frozen)
    except ValueError:
        return None
    return {'frozenBridge': frozen, 'rows': request['rows'], 'manifestRows': manifest_rows}
