"""A retained-only M03 successor. HTTP scheduling never consumes this mode."""
from copy import deepcopy
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

from psycopg.types.json import Jsonb

from product_mvp.collection import admin, contracts as c, retained_processing
from product_mvp.collection.retained_processing_core import _AL30_727
from product_mvp.collection.retained_successor_metadata import (
    MODE, FORMAT, LIVE02, _reference, _rebase, _lineage, _valid_package, _expected_record, _package_ref, current_metadata,
)
from product_mvp.collection.packages import blob_references
from product_mvp.collection.production_store import ProductionCollectionStore
from product_mvp.collection.package_store import PostgresPackageStore
from product_mvp.inputs.context_resolver import resolve_project_context
from . import bridge_run
from .bridge_parts import bridge_run_label
from .bridge_scope import _current_bridge_scope, load_bridge_parts, resolve_current_bridge_selection
from .m02_bridge_poller import terminal_input
from .retained_source import RetainedSource
from .setup import prepare_runtime


def _create_package(connection, request, plan, parent_package, identity, now, *, verified_pins=None):
    rows = {row['rowId']: row for row in request['rows']}
    content = {'format': 'M02_RETAINED_PACKAGE_CONTENT_V1', 'projectId': request['projectId'],
               'requestRef': _reference(request), 'preparedTaskRef': request['preparedTaskRef'],
               'inputBindingsRef': {'sha256': c.digest(request['inputBindings'])},
               'predecessorPackageRef': _package_ref(parent_package), 'planRef': {'sha256': c.digest(plan)},
               'rows': [{**row, 'inputRowRef': {**row['inputRowRef'], 'sha256': c.digest(rows[row['rowId']])}}
                        for row in parent_package['content']['rows']],
               'materials': parent_package['content']['materials']}
    if verified_pins is not None:
        # Includes document derivatives not exposed in the public material projection.
        content['verifiedBlobRefs'] = verified_pins
    if parent_package['content'].get('materialUses'):
        content['materialUses'] = parent_package['content']['materialUses']
    package = {'format': 'M02_PACKAGE_MANIFEST_V2', 'serialization': c.SERIALIZATION,
               'projectId': request['projectId'], 'packageId': str(uuid5(NAMESPACE_URL, identity + ':package')),
               'revision': 1, 'requestId': request['requestId'], 'requestVersion': 1,
               'content': content, 'contentSha256': c.digest(content), 'publishedAt': now, 'previousRef': None}
    package['fingerprint'] = c.digest(package)
    connection.execute('''INSERT INTO m02_package_revisions
        (project_id,package_id,revision,request_id,request_version,content_sha256,fingerprint,body)
        VALUES (%s,%s,1,%s,1,%s,%s,%s)''',
        (request['projectId'], package['packageId'], request['requestId'], package['contentSha256'],
         package['fingerprint'], Jsonb(package)))
    connection.execute('''INSERT INTO m02_package_heads
        (project_id,request_id,request_version,package_id,revision) VALUES (%s,%s,1,%s,1)''',
        (request['projectId'], request['requestId'], package['packageId']))
    with connection.cursor() as cursor:
        cursor.executemany('''INSERT INTO m02_package_blob_pins(project_id,package_id,revision,
            access_domain_hash,blob_sha256,size_bytes,storage_key) VALUES(%s,%s,1,%s,%s,%s,%s)''',
            [(request['projectId'], package['packageId'], ref['accessDomainHash'], ref['sha256'],
              ref['sizeBytes'], ref['storageKey']) for ref in blob_references(content)])
    return package


def advance(connection, *, settings, project, predecessor_run_id, authorization_ref, blobs, archive,
            renew_expired_run_id=None):
    """Reprocess the sealed predecessor in one administrator transaction.

    A new bounded execution of an expired successor requires its exact run ID.
    This opt-in creates a new immutable request; it never extends an old clock.
    """
    if connection.execute('SHOW transaction_isolation').fetchone()[0] != 'serializable':
        raise ValueError('BRIDGE_SERIALIZABLE_TRANSACTION_REQUIRED')
    with connection.transaction():
        return _advance(connection, settings, project, predecessor_run_id, authorization_ref, blobs, archive,
                        renew_expired_run_id=renew_expired_run_id)


def _request_expired(connection, project, request):
    row = connection.execute('''SELECT fingerprint,deadline_at<=clock_timestamp()
        FROM m02_collection_requests WHERE project_id=%s AND request_id=%s AND request_version=%s''',
        (project, request['requestId'], request['requestVersion'])).fetchone()
    if not row or row[0] != request['fingerprint'] or type(row[1]) is not bool:
        raise ValueError('BRIDGE_RETAINED_LINEAGE_INVALID')
    return row[1]


def _renewal_source(connection, project, store, run_id, predecessor_run_id, authorization_ref, context_sha):
    if not c.strict_integer(run_id, 1):
        raise ValueError('BRIDGE_RETAINED_LINEAGE_INVALID')
    row = connection.execute('''SELECT request_id,request_version FROM m02_retained_successors
        WHERE project_id=%s AND successor_run_id=%s''', (project, run_id)).fetchone()
    if not row:
        raise ValueError('BRIDGE_RETAINED_LINEAGE_INVALID')
    request = store._request(connection, project, str(row[0]), row[1])
    lineage = _lineage(connection, project, request)
    if not lineage:
        raise ValueError('BRIDGE_RETAINED_LINEAGE_INVALID')
    body, _, _, predecessor_id, _, stored_context = lineage[:6]
    if (predecessor_id != predecessor_run_id or stored_context != context_sha
            or body.get('authorizationRef') != authorization_ref
            or not current_metadata(connection, project, request, run_id, lineage[17]['frozenBridge'])):
        raise ValueError('BRIDGE_RETAINED_LINEAGE_INVALID')
    return {'request': request, 'parent': lineage[12], 'parentPackage': lineage[9]}


class _HistoricalPredecessorStore(ProductionCollectionStore):
    """Exact renewal source verifier, restricted to offline producer reads.

    The actual head remains the retained successor. This adapter never grants
    the superseded HTTP request current dispatch/publication authority.
    """
    def __init__(self, renewal, run_id):
        super().__init__('')
        self.renewal, self.retained_run_id = renewal, run_id

    def _basis(self, connection, project_id, request, locked, work=None, *, purpose='DISPATCH', **_):
        from product_mvp.collection.admission import build_request
        from product_mvp.collection.production_authority import require_immutable_basis
        from product_mvp.collection.validation import validate_prepared

        guard, producer, authority, head, now = locked
        current = self.renewal['request']
        if (purpose != 'PRODUCER_READ' or request != self.renewal['parent']
                or work != {'rowIds': [r['rowId'] for r in request['rows']]}
                or (head['requestId'], head['requestVersion']) != (current['requestId'], current['requestVersion'])
                or not current_metadata(connection, project_id, current, self.retained_run_id,
                                        _current_bridge_scope(connection, project_id))):
            raise ValueError('BRIDGE_RETAINED_LINEAGE_INVALID')
        resolved = self.producer.resolve(connection, project_id, current['preparedTaskRef']['taskId'], guard, producer)
        resolved['head'] = producer
        # Check active authority on the actual retained successor, never on the
        # historical HTTP request. Its exact binding equality is proved above.
        require_immutable_basis(resolved, current, guard)
        if validate_prepared(project_id, resolved):
            raise ValueError('BRIDGE_FROZEN_M01_BINDING_MISMATCH')
        scopes = {r['rowId']: r for r in resolved['task']['rows']}
        if any(scopes.get(r['rowId'], {}).get('operations', {}).get(op, {}).get('admissible') is not True
               for r in request['rows'] for op in ('identity', 'collection', 'facts', 'projection')):
            raise ValueError('BRIDGE_M01_OPERATION_SCOPE_CHANGED')
        if (authority.get('status') != 'ENABLED' or authority.get('productionPublication') is not True
                or request.get('executionMode') != 'HTTP_HTML_V1'
                or authority.get('bodies', {}).get('EXECUTOR', {}).get('executor') != 'HTTP_HTML_V1'
                or any(request.get(field) != authority.get('refs', {}).get(kind)
                       for kind, field in (('COLLECTION', 'collectionPolicyRef'), ('RESOURCE', 'resourcePolicyRef'),
                                           ('FRESHNESS', 'freshnessPolicyRef'), ('EXECUTOR', 'executorProfileRef')))):
            raise ValueError('BRIDGE_RETAINED_LINEAGE_INVALID')
        expected, _ = build_request(project_id, resolved, authority, now)
        bridge_run._verify_production_input_binding(connection, project_id, request, expected,
                                                     resolved['task']['manifest']['sourcePolicy'])
        return authority


def _advance(connection, settings, project, predecessor_run_id, authorization_ref, blobs, archive,
             *, renew_expired_run_id=None):
    admin._lock(connection, project)
    row = connection.execute('''SELECT r.scope,r.input_snapshot_id,r.status,context.context_sha256
        FROM adapter_runs r JOIN project_context_versions context ON context.id=r.project_context_version_id
        WHERE r.id=%s AND r.project_id=%s''', (predecessor_run_id, project)).fetchone()
    if not row or row[2] not in ('SUCCEEDED', 'WAITING_FOR_APPROVAL') or row[0].get('orchestrator') != bridge_run.ORCHESTRATOR:
        raise ValueError('BRIDGE_RETAINED_PREDECESSOR_NOT_APPROVED')
    store = ProductionCollectionStore('')
    original_frozen = row[0]['frozenBridge']
    task_id = original_frozen['preparedTaskRef']['taskId']
    context = resolve_project_context(connection, settings, project, prepared_task_id=task_id)
    context_sha = context.approval.context_sha256
    if (settings.m01_runtime_base_context != 'AL30_BASE389'
            or context.payload.project_id != project
            or not context.approval.approved_by.startswith('m01-applied:')):
        raise ValueError('BRIDGE_RETAINED_CONTEXT_REQUIRED')
    # тимчасовий борг одного запуску, specs/013 §4.2
    if project == _AL30_727.project:
        pinned_context = '6afaf294c526e2a78511cd7799e6e24e4f942752c6f83b5b1d00131f680010f1'
        if (context_sha, row[3], predecessor_run_id, renew_expired_run_id) != (pinned_context, pinned_context, 1, None):
            raise ValueError('BRIDGE_RETAINED_CONTEXT_REQUIRED')
    elif row[3] == context_sha:
        raise ValueError('BRIDGE_RETAINED_CONTEXT_REQUIRED')
    reader = RetainedSource(connection, blobs, project, authorization_ref)
    identity = c.digest({'format': FORMAT, 'projectId': project, 'predecessorRunId': predecessor_run_id,
                         'authorizationRef': authorization_ref, 'contextSha256': context_sha, 'source': original_frozen})
    renewal = None
    if renew_expired_run_id is not None:
        renewal = _renewal_source(connection, project, store, renew_expired_run_id,
                                  predecessor_run_id, authorization_ref, context_sha)
        identity = c.digest({'format': FORMAT, 'originalIdentity': identity,
                             'renewalOf': _reference(renewal['request']),
                             'renewalRunId': renew_expired_run_id})
    new_id = str(uuid5(NAMESPACE_URL, identity + ':request'))
    prior = connection.execute('''SELECT successor_run_id FROM m02_retained_successors
        WHERE project_id=%s AND request_id=%s AND request_version=1''', (project, new_id)).fetchone()
    if prior:
        target = store._request(connection, project, new_id, 1)
        current = resolve_current_bridge_selection(connection, project, settings=settings,
                                                   adapter_run_id=prior[0])['selected']
        if not current or not current_metadata(connection, project, target, prior[0], _current_bridge_scope(connection, project)):
            raise ValueError('BRIDGE_RETAINED_LINEAGE_INVALID')
        if _request_expired(connection, project, target):
            raise ValueError('BRIDGE_RETAINED_REQUEST_EXPIRED')
        return prior[0]
    if renewal is None:
        resolved, parent, old_snapshot, parent_package = bridge_run._load_bridge_input(
            connection, project, task_id, blobs, retained_read=reader)
        expected_head = None
    else:
        if not _request_expired(connection, project, renewal['request']):
            raise ValueError('BRIDGE_RETAINED_RENEWAL_REQUIRES_EXPIRED_REQUEST')
        selected = resolve_current_bridge_selection(connection, project, settings=settings,
                                                     adapter_run_id=renew_expired_run_id)['selected']
        if not selected:
            raise ValueError('BRIDGE_RETAINED_LINEAGE_INVALID')
        locked = store._lock(connection, project)
        guard, producer, _, head, _ = locked
        expected_head = _reference(renewal['request'])
        if (head['requestId'], head['requestVersion']) != (expected_head['requestId'], expected_head['requestVersion']):
            raise ValueError('BRIDGE_RETAINED_LINEAGE_INVALID')
        resolved = store.producer.resolve(connection, project, task_id, guard, producer)
        resolved['head'] = producer
        parent = renewal['parent']
        parent_package = renewal['parentPackage']
        historical = _HistoricalPredecessorStore(renewal, renew_expired_run_id)
        old_snapshot = PostgresPackageStore(historical, blobs)._snapshot(connection, project,
            parent['requestId'], parent['requestVersion'], locked, purpose='PRODUCER_READ', retained_read=reader)
        if parent_package['content'].get('sourceBindingSha256') != old_snapshot['semanticHash']:
            raise ValueError('BRIDGE_RETAINED_LINEAGE_INVALID')
    old_plan = old_snapshot['plans'][-1]
    if (not parent_package or parent['executionMode'] != 'HTTP_HTML_V1' or len(parent['rows']) != 30
            or context.payload.identity.manufacturer != parent.get('manufacturer')
            or original_frozen != {'preparedTaskRef': parent['preparedTaskRef'], 'packageRef': _package_ref(parent_package),
                                  'inputBindingsRef': {'sha256': c.digest(parent['inputBindings'])},
                                  'planRef': {'planRevision': old_plan['planRevision'], 'sha256': c.digest(old_plan)}}
            or not terminal_input(parent, old_snapshot, parent_package)
            or old_snapshot['discovery'].get('materialUses')
            or any(bridge_run._discovery_outcome(old_plan, item['rowId']) != 'FOUND' for item in parent['rows'])):
        raise ValueError('BRIDGE_RETAINED_LINEAGE_INVALID')
    source_parts = load_bridge_parts(connection, project, original_frozen, parent['rows'],
        manifest_rows=resolved['task']['manifest']['rows'], context_sha256=row[3])
    if not source_parts or [part['adapterRunId'] for part in source_parts['parts']] != [predecessor_run_id]:
        raise ValueError('BRIDGE_RETAINED_LINEAGE_INVALID')
    request, plan, package = _stage(connection, store, project, parent, parent_package, old_plan, identity, new_id)
    reader.bind(parent_package, old_snapshot, package)
    frozen = {'preparedTaskRef': request['preparedTaskRef'], 'packageRef': _package_ref(package),
              'inputBindingsRef': package['content']['inputBindingsRef'],
              'planRef': {'planRevision': 1, 'sha256': c.digest(plan)}}
    product_rows = connection.execute('''SELECT product_row_id,m01_row_id FROM bridge_row_bindings
        WHERE project_id=%s AND runtime_run_id=%s''', (project, predecessor_run_id)).fetchall()
    product_map = {row_id: product_id for product_id, row_id in product_rows}
    row_ids = tuple(item['rowId'] for item in request['rows'])
    if len(product_rows) != 30 or set(product_map) != set(row_ids):
        raise ValueError('BRIDGE_RETAINED_ROW_MEMBERSHIP_CHANGED')
    product_ids = tuple(product_map[row_id] for row_id in row_ids)
    runtime = prepare_runtime('', context=context, adapter_version=bridge_run.ADAPTER_VERSION,
        row_limit=len(product_ids), run_label=bridge_run_label(frozen, None, legacy=True), orchestrator=bridge_run.ORCHESTRATOR,
        connection=connection, input_snapshot_id=row[1], product_row_ids=product_ids, frozen_scope=frozen)
    if runtime.idempotent_replay:
        raise ValueError('BRIDGE_RETAINED_LINEAGE_INVALID')
    summary = bridge_run._consume_bridge_runtime(connection, runtime=runtime, project_id=project,
        prepared_task_id=task_id, sealed=SimpleNamespace(snapshot_id=row[1]), product_ids=product_ids,
        part_row_ids=row_ids, product_map=product_map, frozen={item['rowId']: item for item in request['rows']},
        current_plan=plan, request=request, package=package, package_ref=_package_ref(package),
        snapshot=old_snapshot, context=context, settings=settings, storage_root=None,
        blob_store=reader, archive=archive, retained_read=reader)
    if len(summary.rows) != 30 or any(item['identityStatus'] != 'EXACT' for item in summary.rows):
        raise ValueError('BRIDGE_RETAINED_REEXTRACTION_INCOMPLETE')
    run_id = runtime.adapter_run_id
    receipt = retained_processing.require_current(connection, project, authorization_ref)
    record = _expected_record(project, request, package, parent, parent_package, predecessor_run_id,
                              run_id, context_sha, authorization_ref, receipt)
    _publish(connection, record, expected_head or parent)
    if not current_metadata(connection, project, request, run_id, frozen):
        raise ValueError('BRIDGE_RETAINED_LINEAGE_INVALID')
    return run_id


def _stage(connection, store, project, parent, parent_package, old_plan, identity, new_id, *, verified_pins=None):
    new_ref = {**parent['privateInputRef'], 'requestId': new_id, 'requestVersion': 1}
    request = _rebase(parent, parent['privateInputRef'], new_ref)
    now = connection.execute('SELECT transaction_timestamp()').fetchone()[0].isoformat()
    request.update(requestId=new_id, requestVersion=1, executionMode=MODE, availableMethods=[],
                   grantRefs=[], createdAt=now, predecessorRef=_reference(parent))
    request['fingerprint'] = c.digest({k: v for k, v in request.items() if k != 'fingerprint'})
    plan = {'format': 'M02_PLAN_V1', 'planRevision': 1, 'requestFingerprint': request['fingerprint'],
            'work': [], 'productDiscovery': deepcopy(old_plan['productDiscovery'])}
    store._insert_request(connection, project, request, plan)
    changed = connection.execute('''INSERT INTO m02_http_private_inputs
        (project_id,request_id,request_version,body,body_sha256)
        SELECT project_id,%s,1,body,body_sha256 FROM m02_http_private_inputs
        WHERE project_id=%s AND request_id=%s AND request_version=%s AND body_sha256=%s''',
        (new_id, project, parent['requestId'], parent['requestVersion'], new_ref['sha256']))
    if changed.rowcount != 1:
        raise ValueError('BRIDGE_RETAINED_LINEAGE_INVALID')
    pins = {} if verified_pins is None else {'verified_pins': verified_pins}
    package = _create_package(connection, request, plan, parent_package, identity, now, **pins)
    return request, plan, package


def _publish(connection, record, expected_head):
    project, new_id = record['projectId'], record['successorRequestRef']['requestId']
    parent, parent_package = record['predecessorRequestRef'], record['predecessorPackageRef']
    package, authorization_ref = record['successorPackageRef'], record['authorizationRef']
    context_sha = record['contextSha256']
    predecessor_run_id, run_id = record['predecessorRunId'], record['successorRunId']
    connection.execute('''INSERT INTO m02_retained_successors
        (project_id,request_id,request_version,package_id,package_revision,predecessor_request_id,
         predecessor_request_version,predecessor_package_id,predecessor_package_revision,
         authorization_id,context_sha256,predecessor_run_id,successor_run_id,body,body_sha256)
        VALUES (%s,%s,1,%s,1,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
        (project, new_id, package['packageId'], parent['requestId'], parent['requestVersion'],
         parent_package['packageId'], parent_package['revision'], authorization_ref['authorizationId'],
         context_sha, predecessor_run_id, run_id, Jsonb(record), c.digest(record)))
    using = connection.execute('''UPDATE m02_collection_heads SET active_request_id=%s,active_request_version=1,
        revision=revision+1,producer_generation=producer_generation+1
        WHERE project_id=%s AND active_request_id=%s AND active_request_version=%s''',
        (new_id, project, expected_head['requestId'], expected_head['requestVersion']))
    if using.rowcount != 1:
        raise ValueError('BRIDGE_RETAINED_LINEAGE_INVALID')
