"""Installation-only, offline regeneration of a whole bridge cohort.

The caller supplies a SERIALIZABLE connection and owns the outer transaction.
Preview, owner authorization and execution each re-derive the source manifest.
"""
from dataclasses import dataclass
from types import SimpleNamespace

from product_mvp.collection import contracts as c, project_retention as authority
from product_mvp.collection.historical_grant import ReviewedCaptures
from product_mvp.collection.package_store import PostgresPackageStore
from product_mvp.collection.production_store import ProductionCollectionStore
from product_mvp.collection.retained_successor_metadata import (
    _expected_record, _package_ref, _reference, current_metadata,
)
from product_mvp.inputs.context_resolver import resolve_project_context
from product_mvp.inputs.store import _snapshot_integrity
from product_mvp.runtime import bridge_run, retained_successor
from product_mvp.runtime.bridge_parts import bridge_run_label, plan_bridge_parts, select_bridge_member
from product_mvp.runtime.bridge_scope import load_bridge_parts, resolve_current_bridge_selection
from product_mvp.runtime.m02_bridge_poller import MODES, terminal_input
from product_mvp.runtime.retained_source import RetainedSource
from product_mvp.runtime.setup import prepare_runtime
from . import row_not_found as evidence


@dataclass(frozen=True)
class _Source:
    manifest: dict
    catalogue: dict
    context: object
    request: dict
    snapshot: dict
    package: dict
    proof: object
    head: dict  # Active request this publication replaces; the collection itself unless it was re-read before.


def _require(ok):
    if not ok:
        raise ValueError('BRIDGE_RETAINED_LINEAGE_INVALID')


def _seal(db, settings, request, plan, frozen):
    project = request['projectId']
    now = db.execute('SELECT transaction_timestamp()').fetchone()[0]
    authority.check_grants(db, project, request, now)
    params = project, request['requestId'], request['requestVersion']
    work, links, events = evidence._read_evidence_graph(db, params, request, plan)
    _require(not evidence._revoked(events) and not evidence._revoked(work))
    read = evidence._UnlockedReads(db)
    packages = {}
    proof = evidence._sealed_proof(db, read, request, plan, links, frozen, now.isoformat(), settings,
                                   packages, verify_bytes=True)
    closure = evidence._field_empty_material_closure(db, project, request, work, links, now.isoformat(),
                                                     authority_read=read, sealed=proof)
    proof.finish(closure, settings, verify_bytes=True)
    dependencies = [{'requestRef': package['content']['requestRef'], 'packageRef': _package_ref(package),
                     'planSha256': package['content']['planRef']['sha256']}
                    for package, _, _ in packages.values() if _package_ref(package) != frozen['packageRef']]
    return proof, now.isoformat(), sorted(dependencies, key=c.digest)


def _catalogue(db, project, run, settings):
    selection = resolve_current_bridge_selection(db, project, settings=settings, adapter_run_id=run)
    _require(selection['selected'] and selection['selected']['adapterRunId'] == run)
    catalogue = selection['catalogue']
    with db.cursor() as cursor:
        _require(_snapshot_integrity(cursor, catalogue['inputSnapshotId'])['verified'])
    return catalogue


def _replaced(db, project, run, active):
    """An earlier re-read is active: return its own sealed collection. Decisions and results never chain."""
    from product_mvp.runtime.bridge_scope import _current_bridge_scope

    inputs = current_metadata(db, project, active, run, _current_bridge_scope(db, project), material_inputs=True)
    _require(isinstance(inputs, authority.ProjectInputs))
    record, = db.execute('''SELECT body FROM m02_retained_successors
        WHERE project_id=%s AND request_id=%s AND request_version=%s''',
        (project, active['requestId'], active['requestVersion'])).fetchone()
    _require(c.digest(record) == inputs.lineage)
    approved = authority.require_current(db, project, record['authorizationRef'])['manifest']
    catalogue = load_bridge_parts(db, project, approved['frozenBridge'], inputs.request['rows'],
                                  context_sha256=approved['contextSha256'])
    _require(catalogue and authority.predecessor_parts(catalogue) == approved['parts'])
    with db.cursor() as cursor:
        _require(_snapshot_integrity(cursor, catalogue['inputSnapshotId'])['verified'])
    return inputs.request, catalogue, {'requestRef': _reference(active),
                                       'runIds': [part['successorRunId'] for part in record['parts']]}


def _replaced_input(db, project, run, active, request, blobs, replay):
    store = retained_successor._HistoricalPredecessorStore({'request': active, 'parent': request}, run)
    publisher = PostgresPackageStore(store, blobs)
    snapshot = publisher._snapshot(db, project, request['requestId'], request['requestVersion'],
                                   store._lock(db, project), purpose='PRODUCER_READ', retained_read=replay)
    package = publisher._head(db, project, request['requestId'], request['requestVersion'])[2]
    _require(package['content'].get('sourceBindingSha256') == snapshot['semanticHash'])
    return snapshot, package


def _source(db, settings, project, predecessor_run_id, blobs, guard):
    _require(settings.collection_storage_root == blobs.root)
    store = ProductionCollectionStore('')
    head = store._lock(db, project)[3]
    active = request = store._request(db, project, head['requestId'], head['requestVersion'])
    replaces = None
    if active['executionMode'] in MODES:
        catalogue = _catalogue(db, project, predecessor_run_id, settings)
    else:
        request, catalogue, replaces = _replaced(db, project, predecessor_run_id, active)
    frozen = catalogue['frozenBridge']
    task_id = frozen['preparedTaskRef']['taskId']
    context = resolve_project_context(db, settings, project, prepared_task_id=task_id)
    _require(context.payload.project_id == project and context.approval.approved_by.startswith('m01-applied:')
             and context.approval.context_sha256 == catalogue['contextSha256']
             and context.payload.identity.manufacturer == request['manufacturer'])
    plan = store.latest_plan(db, project, request)
    proof, now, dependencies = _seal(db, settings, request, plan, frozen)
    replay = ReviewedCaptures(id(db), now, c.digest(request), proof.verified,
                              (project, predecessor_run_id), frozen['packageRef'], project_successor=True)
    if replaces is None:
        _, source, snapshot, package = bridge_run._load_bridge_input(db, project, task_id, blobs, retained_read=replay)
        _require(source == request)
    else:
        snapshot, package = _replaced_input(db, project, predecessor_run_id, active, request, blobs, replay)
    _require(package and frozen['packageRef'] == _package_ref(package)
             and plan == snapshot['plans'][-1] and terminal_input(request, snapshot, package))
    captures = [authority.capture_ref(item['body'], c.digest(item['body'])) for item in snapshot['captures']]
    _require(len(captures) == len(proof.verified) and {m['captureId'] for m in captures} == proof.verified.keys())
    manifest = {'format': authority.MANIFEST, 'processor': authority.PROCESSOR, 'projectId': project,
                'restoreGeneration': guard['restoreGeneration'], 'contextSha256': catalogue['contextSha256'],
                'inputSnapshotId': catalogue['inputSnapshotId'], 'frozenBridge': frozen,
                'parts': authority.predecessor_parts(catalogue), 'requestRef': _reference(request),
                'sourceBindingSha256': snapshot['semanticHash'], 'rowCount': len(request['rows']),
                'rows': [{k: r[k] for k in ('rowId', 'sourceRow', 'partText')}
                         for r in sorted(request['rows'], key=lambda r: r['sourceRow'])],
                'captures': captures, 'blobRefs': proof.refs, 'dependencies': dependencies,
                'materialUsesSha256': c.digest(package['content'].get('materialUses', []))}
    if replaces is not None:
        # The approval names the re-read it replaces, so an earlier approval can never publish again.
        manifest['replaces'] = replaces
    return _Source(manifest, catalogue, context, request, snapshot, package, proof, active)


def gallery_source(db, settings, base, blobs):
    """Reopen the owner's sealed predecessor for gallery verification only."""
    from product_mvp.runtime.bridge_scope import _current_bridge_scope

    project, run = base['projectId'], base['adapterRunId']
    record = db.execute('''SELECT s.body FROM m02_collection_heads h JOIN m02_retained_successors s
        ON s.project_id=h.project_id AND s.request_id=h.active_request_id
        AND s.request_version=h.active_request_version WHERE h.project_id=%s''', (project,)).fetchone()
    if not record:
        return None
    store = ProductionCollectionStore('')
    locked = store._lock(db, project)
    head = locked[3]
    request = store._request(db, project, head['requestId'], head['requestVersion'])
    frozen = _current_bridge_scope(db, project)
    inputs = current_metadata(db, project, request, run, frozen, material_inputs=True)
    _require(isinstance(inputs, authority.ProjectInputs) and inputs.lineage == c.digest(record[0])
             and settings.collection_storage_root == blobs.root)
    parent = inputs.request
    reader = RetainedSource(db, blobs, project, record[0]['authorizationRef'], sealed_project=True)
    manifest = reader.authorization['manifest']
    plan = store.latest_plan(db, project, parent)
    proof, now, deps = _seal(db, settings, parent, plan, manifest['frozenBridge'])
    _require(deps == manifest['dependencies'])
    replay = ReviewedCaptures(id(db), now, c.digest(parent), proof.verified,
        (project, base['runId'], run, base['reviewRevision']), frozen['packageRef'], project_successor=True)
    historical = retained_successor._HistoricalPredecessorStore({'request': request, 'parent': parent}, run)
    publisher = PostgresPackageStore(historical, blobs)
    snapshot = publisher._snapshot(db, project, parent['requestId'], parent['requestVersion'], locked,
                                   purpose='PRODUCER_READ', retained_read=replay)
    old = publisher._head(db, project, parent['requestId'], parent['requestVersion'])
    new = publisher._head(db, project, request['requestId'], request['requestVersion'])
    _require(old and new and _package_ref(new[2]) == frozen['packageRef']
             and terminal_input(parent, snapshot, old[2]) and snapshot['plans'][-1] == plan)
    reader.bind_verified(old[2], snapshot, new[2], proof)
    return request, reader


def manifest(connection, *, settings, project, predecessor_run_id, blobs, archive):
    """Read-only preview. Never create a receipt or open the archive for writing."""
    guard = authority.lock(connection, project)
    return _source(connection, settings, project, predecessor_run_id, blobs, guard).manifest


def authorize(connection, *, settings, project, predecessor_run_id, blobs, archive, decision):
    with connection.transaction():
        doc = manifest(connection, settings=settings, project=project, predecessor_run_id=predecessor_run_id,
                       blobs=blobs, archive=archive)
        return authority._install(connection, project, doc, decision)


def revoke(connection, project, authorization_ref):
    return authority.revoke(connection, project, authorization_ref)


def _consume(db, settings, source, request, plan, package, reader, archive):
    project = request['projectId']
    snapshot_id = source.catalogue['inputSnapshotId']
    products = db.execute("""SELECT input_snapshot->'m01'->>'rowId',id FROM product_rows
        WHERE project_id=%s AND input_snapshot_id=%s ORDER BY source_row_number""",
        (project, snapshot_id)).fetchall()
    frozen = {'preparedTaskRef': request['preparedTaskRef'], 'packageRef': _package_ref(package),
              'inputBindingsRef': package['content']['inputBindingsRef'],
              'planRef': {'planRevision': 1, 'sha256': c.digest(plan)}}
    rows = {r['rowId']: r for r in request['rows']}
    product_map = dict(products)
    _require(len(products) == len(rows) and rows.keys() == product_map.keys())
    parts = plan_bridge_parts(request['rows'], frozen)
    runs = []
    for part in parts:
        metadata = part if len(parts) > 1 else None
        row_ids = tuple(row['rowId'] for row in part['rows'])
        ids = tuple(product_map[rid] for rid in row_ids)
        run = prepare_runtime('', context=source.context, adapter_version=bridge_run.ADAPTER_VERSION,
            row_limit=len(ids), run_label=bridge_run_label(frozen, metadata), orchestrator=bridge_run.ORCHESTRATOR,
            connection=db, input_snapshot_id=snapshot_id, product_row_ids=ids, frozen_scope=frozen,
            **({'bridge_part': metadata} if metadata else {}))
        _require(not run.idempotent_replay)
        summary = bridge_run._consume_bridge_runtime(db, runtime=run, project_id=project,
            prepared_task_id=frozen['preparedTaskRef']['taskId'], sealed=SimpleNamespace(snapshot_id=snapshot_id),
            product_ids=ids, part_row_ids=row_ids, product_map=product_map, frozen=rows,
            current_plan=plan, request=request, package=package, package_ref=frozen['packageRef'],
            snapshot=source.snapshot, context=source.context, settings=settings, storage_root=None,
            blob_store=reader, archive=archive, retained_read=reader)
        _require(tuple(r['rowId'] for r in summary.rows) == row_ids and all(
            r['status'] in ('REVIEW', 'HOLD', 'NEEDS_OPERATOR')
            and r['reasonCode'] not in ('BRIDGE_PART_BINDING_MISMATCH', 'BRIDGE_PUBLISHED_PACKAGE_REQUIRED')
            for r in summary.rows))
        runs.append(run.adapter_run_id)
    current = load_bridge_parts(db, project, frozen, request['rows'], context_sha256=source.catalogue['contextSha256'])
    _require(current and runs == [part['adapterRunId'] for part in current['parts']])
    return select_bridge_member(project, current, rows=request['rows'], adapter_run_id=runs[0])['catalogue']


def _repeat(db, project, run_id, settings, receipt, request, predecessor_run_id):
    catalogue = _catalogue(db, project, run_id, settings)
    old = receipt['manifest']
    _require(predecessor_run_id in {item['predecessorRunId'] for item in old['parts']}
             | set(old.get('replaces', {}).get('runIds', ())))
    result = current_metadata(db, project, request, run_id, catalogue['frozenBridge'], material_inputs=True)
    _require(result)
    parent = result[1]
    proof, _, deps = _seal(db, settings, parent, ProductionCollectionStore.latest_plan(db, project, parent),
                     old['frozenBridge'])
    _require(proof.refs == old['blobRefs'] and deps == old['dependencies'])
    return tuple(part['adapterRunId'] for part in catalogue['parts'])


def advance(connection, *, settings, project, predecessor_run_id, authorization_ref, blobs, archive):
    """Publish all validated parts once, or roll back the entire cohort. No decisions are copied."""
    with connection.transaction():
        _require(settings.collection_storage_root == blobs.root)
        guard = authority.lock(connection, project)
        receipt = authority.require_current(connection, project, authorization_ref)
        key = authority.identity(authorization_ref, receipt['manifest'])
        request_id = authority.request_id(key)
        store = ProductionCollectionStore('')
        existing = connection.execute('''SELECT successor_run_id FROM m02_retained_successors
            WHERE project_id=%s AND request_id=%s AND request_version=1''', (project, request_id)).fetchone()
        if existing:
            request = store._request(connection, project, request_id, 1)
            runs = _repeat(connection, project, existing[0], settings, receipt, request, predecessor_run_id)
            authority.require_current(connection, project, authorization_ref)
            return runs
        source = _source(connection, settings, project, predecessor_run_id, blobs, guard)
        _require(c.digest(source.manifest) == receipt['decision']['manifestSha256'])
        request, plan, package = retained_successor._stage(connection, store, project, source.request, source.package,
                                                          source.snapshot['plans'][-1], key, request_id,
                                                          verified_pins=source.proof.refs)
        reader = RetainedSource(connection, blobs, project, authorization_ref, sealed_project=True)
        reader.bind_verified(source.package, source.snapshot, package, source.proof)
        target = _consume(connection, settings, source, request, plan, package, reader, archive)
        parts = authority.pairs(source.catalogue, target)
        first = parts[0]
        record = _expected_record(project, request, package, source.request, source.package,
            first['predecessorRunId'], first['successorRunId'], target['contextSha256'], authorization_ref, receipt)
        record['parts'] = parts
        retained_successor._publish(connection, record, source.head)
        _require(_catalogue(connection, project, first['successorRunId'], settings) == target
                 and current_metadata(connection, project, request, first['successorRunId'], target['frozenBridge']))
        authority.require_current(connection, project, authorization_ref)
        return tuple(p['successorRunId'] for p in parts)
