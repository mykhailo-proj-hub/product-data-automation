"""Owner-operated catalog orchestration over native admission and dispatch."""
import argparse
import json
import os
import time
from uuid import UUID, uuid4

import psycopg
from pydantic import ValidationError

from product_mvp.config import Settings
from product_mvp.db import require_current_schema
from . import contracts as c
from .admin import read_receipt, require_administrator
from .blobs import BlobError, BlobStore
from .catalog_index_runtime import CatalogIndexBootstrapRuntimeStore, CatalogIndexBuildRuntimeStore
from .composition import inspect_composition
from .historical_grant import checked
from .production import ProductionCoordinator
from .runtime import connection_factory, inspect_installation
from .search.catalog_branch_provenance import verify_catalog_branch
from .search.catalog_index import catalog_branch_urls
from .search.catalog_index_build import require_project_bootstrap, run_catalog_index_build
from .search.catalog_index_build_read import _capture_descriptor, build_reference, read_catalog_index_build
from .search.catalog_seed import approved_branch


def refuse(code):
    c.fail(code, 'The authorized catalog operation cannot proceed.', 409)


def require_cap(cap, count):
    if not c.strict_integer(cap, count):
        refuse('CATALOG_GET_CAP')


class _Operation:
    def __init__(self, *args, operation=None, **kwargs):
        self.operation = operation
        super().__init__(*args, **kwargs)

    def _build_request(self, *args, **kwargs):
        request, plan = super()._build_request(*args, **kwargs)
        if self.operation['action'] == 'bootstrap':
            require_cap(self.operation['get_cap'], 2 if plan['projectCatalog'].get('catalogBranch') else 3)
        plan['catalogOperationSha256'] = c.digest(self.operation)
        plan['compatibilityDigest'] = c.digest({key: value for key, value in plan.items()
                                                if key != 'compatibilityDigest'})
        return request, plan


class _Bootstrap(_Operation, CatalogIndexBootstrapRuntimeStore):
    request_ref = None

    def _check_catalog_build_dispatch(self, connection, project_id, request, work, plan, *, worker_identity):
        if (self.request_ref != build_reference(request)
                or plan.get('catalogOperationSha256') != c.digest(self.operation)
                or not work or work['stage'] not in {'ROBOTS', 'SITEMAP'}
                or connection.execute('''SELECT 1 FROM m02_http_dispatches
                    WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s''',
                    (project_id, request['requestId'], request['requestVersion'], work['workId'])).fetchone()):
            refuse('CATALOG_BOOTSTRAP_HOP')


class _Build(_Operation, CatalogIndexBuildRuntimeStore):
    pass


def _operation_request(connection, store, project, operation_id):
    row = connection.execute('''SELECT body,body_sha256 FROM m02_admission_receipts
        WHERE project_id=%s AND command_id=%s''', (project, operation_id)).fetchone()
    if row is None:
        return None
    receipt = checked(*row, 'CORRUPT_RECEIPT')
    ref = receipt['requestRef']
    if not ref:
        refuse('CATALOG_ADMISSION_REFUSED')
    request = store._request(connection, project, ref['requestId'], ref['requestVersion'])
    plan = store.latest_plan(connection, project, request)
    if build_reference(request) != ref or not c.sha256(plan.get('catalogOperationSha256')):
        refuse('COMMAND_KEY_CONFLICT')
    return receipt, request, plan


def _bootstrap_result(connection, store, blobs, project, request, plan):
    ref = build_reference(request)
    scope = plan['projectCatalog']
    choice = scope.get('catalogBranch')
    count = 2 if choice else 3
    params = (project, ref['requestId'], ref['requestVersion'])
    rows = connection.execute('''SELECT capture_id,work_id FROM m02_http_captures
        WHERE project_id=%s AND request_id=%s AND request_version=%s''', params).fetchall()
    sent = connection.execute('''SELECT count(*) FROM m02_http_dispatches
        WHERE project_id=%s AND request_id=%s AND request_version=%s''', params).fetchone()[0]
    result = {'status': 'INCOMPLETE', 'requestRef': ref, 'plannedRequests': count,
              'attemptedRequests': sent, 'retainedRequests': len(rows)}
    if len(rows) != count or sent != count or len(plan['work']) != count:
        return result
    by_work = {work_id: str(capture_id) for capture_id, work_id in rows}
    if any(work['workId'] not in by_work for work in plan['work']):
        return result | {'reason': 'CATALOG_BOOTSTRAP_HOP'}
    try:
        return result | _verify_bootstrap(connection, store, blobs, project, request, plan, by_work)
    except c.CollectionError as error:
        if error.status >= 500:
            raise
        return result | {'reason': error.code}


def _verify_bootstrap(connection, store, blobs, project, request, plan, by_work):
    scope = plan['projectCatalog']
    choice = scope.get('catalogBranch')
    captures = [_capture_descriptor(connection, project, by_work[work['workId']])[0]
                for work in plan['work']]
    evidence = dict(zip(('robots', 'branch') if choice else ('robots', 'parent', 'branch'), captures, strict=True))
    evidence.setdefault('parent', None)
    origin = scope['origin']
    if approved_branch(store.runtime_context_settings, request['manufacturer'], origin) != choice:
        refuse('CATALOG_BASE_CHANGED')
    require_project_bootstrap(evidence, lambda capture_id: _capture_descriptor(connection, project, capture_id),
                              lambda _: plan, catalog_branch=choice)
    prefix = choice['productPathPrefix'] if choice else '/product/'
    branch, _, _ = verify_catalog_branch(connection, project, blobs, origin, prefix,
        evidence['robots'], evidence['branch'], evidence['parent'],
        branch_kind=choice['branchKind'] if choice else None)
    branch_ref = {key: branch[key] for key in ('url', 'productPathPrefix', 'captureRef')}
    branch_ref['captureSha256'] = evidence['branch']['captureSha256']
    if choice:
        branch_ref['branchKind'] = choice['branchKind']
    manifest = list(catalog_branch_urls(origin, branch, require_product_leaf=not choice))
    return {'status': 'COMPLETE', 'evidence': evidence, 'spec': {
        'origin': origin, 'branch': branch_ref, 'manifest': manifest}}


def _read_operation(connection, store, blobs, project, record):
    receipt, request, plan = record
    if 'catalogIndexBuild' in plan:
        result = read_catalog_index_build(connection, project, build_reference(request))
        result = result | {'plannedRequests': len(result['manifest']) + 1,
                           'retainedRequests': len(result['captures']),
                           'manifestSha256': c.digest(result['manifest'])}
    else:
        result = _bootstrap_result(connection, store, blobs, project, request, plan)
    return result | {'admissionReceiptId': receipt['receiptId'], 'operationId': receipt['commandId']}


def _build_inputs(connection, store, blobs, project, arguments):
    bootstrap = _operation_request(connection, store, project, arguments.bootstrap_operation_id)
    if bootstrap is None or 'catalogIndexBuild' in bootstrap[2]:
        refuse('CATALOG_BOOTSTRAP_REQUIRED')
    retained = _read_operation(connection, store, blobs, project, bootstrap)
    if retained['status'] != 'COMPLETE':
        refuse('CATALOG_BOOTSTRAP_REQUIRED')
    spec, evidence = retained['spec'], retained['evidence']
    if c.digest(spec['manifest']) != arguments.manifest_sha256 or c.digest(evidence) != arguments.evidence_sha256:
        refuse('CATALOG_PLAN_CHANGED')
    require_cap(arguments.get_cap, len(spec['manifest']) + 1)
    receipt = read_receipt(connection, project, arguments.decision_id)['receipt']
    if receipt.get('kind') != 'SOURCE_DECISION':
        refuse('CATALOG_SOURCE_DECISION_REQUIRED')
    row = connection.execute('''SELECT v.body,v.body_sha256 FROM m02_http_source_heads h
        JOIN m02_http_source_versions v USING(project_id,source_id,version)
        WHERE h.project_id=%s AND h.source_id=%s''', (project, receipt['sourceId'])).fetchone()
    body = checked(*row, 'CORRUPT_SOURCE_DECISION') if row else {}
    if (not row or row[1] != receipt['sha256']
            or any(body.get(key) != expected for key, expected in
                {'origin': spec['origin'], 'manufacturer': bootstrap[1]['manufacturer'],
                 'role': 'MANUFACTURER', 'revoked': False}.items())):
        refuse('CATALOG_SOURCE_DECISION_REQUIRED')
    return {'catalog_build': spec, 'catalog_blob_store': blobs, 'catalog_branch_evidence': evidence}


def execute(arguments, *, settings, blobs, coordinator_factory, sleep=time.sleep):
    project = arguments.project
    c.project(project)
    common = {'connection_factory': connection_factory(settings.database_url.get_secret_value()),
              'runtime_context_settings': settings}
    store = CatalogIndexBootstrapRuntimeStore('', **common)
    with store.connect() as connection:
        if arguments.action == 'inspect':
            connection.execute('SET TRANSACTION READ ONLY')
        require_administrator(connection)
        require_current_schema(connection.execute('SELECT COALESCE(MAX(version),0) FROM schema_versions').fetchone()[0])
        record = (_operation_request(connection, store, project, arguments.operation_id)
                  if arguments.operation_id else None)
        operation = vars(arguments)
        if arguments.action == 'inspect':
            result = _read_operation(connection, store, blobs, project, record) if record else {}
            if arguments.operation_id and not record:
                refuse('CATALOG_OPERATION_UNKNOWN')
            if 'spec' in result:
                result |= {'manifestSha256': c.digest(result['spec']['manifest']),
                           'evidenceSha256': c.digest(result['evidence'])}
        elif record:
            if c.digest(operation) != record[2]['catalogOperationSha256']:
                refuse('COMMAND_KEY_CONFLICT')
            return _read_operation(connection, store, blobs, project, record) | {'replayed': True}
        else:
            extra = _build_inputs(connection, store, blobs, project, arguments) if arguments.action == 'build' else {}
    view = store.read_project(project)
    if arguments.action == 'inspect':
        return result | {'expected': view['expected'], 'expectedSha256': c.digest(view['expected']),
                         'preparedTask': view['preparedTask']}
    if (view['expected']['collectionHeadRevision'] != arguments.expected_revision
            or c.digest(view['expected']) != arguments.expected_sha256
            or not view['preparedTask'] or view['preparedTask']['taskId'] != arguments.prepared_task):
        refuse('STALE_BASIS')

    kind = _Build if arguments.action == 'build' else _Bootstrap
    store = kind('', **common, **extra, operation=operation)
    coordinator = coordinator_factory(store)
    admission = store.admit_prepared(project, {'commandId': arguments.operation_id,
        'expected': view['expected'], 'preparedTask': view['preparedTask']})
    with store.connect() as connection:
        record = _operation_request(connection, store, project, arguments.operation_id)
        if record[2]['catalogOperationSha256'] != c.digest(operation):
            refuse('COMMAND_KEY_CONFLICT')
        _, request, plan = record
        ref = build_reference(request)
    if admission['replayed']:
        with store.connect() as connection:
            return _read_operation(connection, store, blobs, project, record) | {'replayed': True}
    reason = None
    worker_identity = 'm02-catalog-' + str(uuid4())
    if arguments.action == 'build':
        outcome = run_catalog_index_build(coordinator, project, ref, worker_identity=worker_identity, sleep=sleep)
        reason = outcome.get('reason')
    else:
        store.request_ref = ref
        count = 2 if plan['projectCatalog'].get('catalogBranch') else 3
        interval = request['effectiveLimits']['originStartIntervalMilliseconds']
        for ordinal in range(count):
            if ordinal:
                sleep(interval / 1000)
            try:
                hop = coordinator.run_next_http(project, worker_identity=worker_identity, dispatch_id=str(uuid4()))
            except c.CollectionError as error:
                if error.status >= 500:
                    raise
                reason = error.code
                break
            if hop['state'] != 'CAPTURE_RETAINED' or (hop.get('publication') or {}).get('state') == 'BLOCKED':
                reason = (hop.get('publication') or {}).get('reasonCode', hop.get('reasonCode', hop['state']))
                break
    with store.connect() as connection:
        record = _operation_request(connection, store, project, arguments.operation_id)
        result = _read_operation(connection, store, blobs, project, record)
    return result | {'replayed': False, **({'reason': reason} if reason else {})}


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    for action in ('bootstrap', 'inspect', 'build'):
        command = actions.add_parser(action, allow_abbrev=False)
        command.add_argument('--project', required=True)
        command.add_argument('--operation-id', type=lambda value: str(UUID(value)), required=action != 'inspect')
        if action != 'inspect':
            command.add_argument('--expected-revision', type=int, required=True)
            command.add_argument('--expected-sha256', required=True)
            command.add_argument('--prepared-task', required=True)
            command.add_argument('--get-cap', type=int, required=True)
        if action == 'build':
            command.add_argument('--bootstrap-operation-id', type=lambda value: str(UUID(value)), required=True)
            command.add_argument('--manifest-sha256', required=True)
            command.add_argument('--evidence-sha256', required=True)
            command.add_argument('--decision-id', type=lambda value: str(UUID(value)), required=True)
    return parser


def main(argv=None):
    arguments = _parser().parse_args(argv)
    try:
        settings = Settings()
        root = settings.collection_storage_root
        if not root.is_dir():
            refuse('STORAGE_IDENTITY_MISMATCH')
        blobs = BlobStore(root)
        fd = os.open(root / 'storage-root-id', os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
        with os.fdopen(fd, 'rb') as marker:
            if marker.read(129) != settings.collection_storage_root_id.encode('ascii'):
                refuse('STORAGE_IDENTITY_MISMATCH')

        def coordinator(store):
            if settings.collection_runtime_mode != 'HTTP_HTML_V1':
                refuse('UNSUPPORTED_EXECUTOR')
            return ProductionCoordinator(store, blobs, storage_root_id=settings.collection_storage_root_id,
                deployment=inspect_installation(blobs.root)['deployment'], composition_receipt=inspect_composition())

        result = execute(arguments, settings=settings, blobs=blobs, coordinator_factory=coordinator)
        print(json.dumps(result, ensure_ascii=False))
        return int(result.get('status') == 'INCOMPLETE')
    except c.CollectionError as error:
        print(json.dumps({'status': 'REFUSED', 'reason': error.code}))
        return 1
    except (BlobError, OSError, psycopg.Error, ValidationError):
        print(json.dumps({'status': 'REFUSED', 'reason': 'CATALOG_INSTALLATION_UNAVAILABLE'}))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
