"""Exact local source and installed document policy for retained successors."""

from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timedelta
import time
from .discovery_store import datetime_deadline
from .production_authority import require_immutable_basis
from .integrity import require_no_integrity_fence

from . import contracts as c
from .discovery_store import checked, scope
from .document_runtime_contract import retained_basis_ref


MODE = 'RETAINED_PROCESSING_V1'
FORMAT = 'M02_RETAINED_DOCUMENT_INPUT_BASIS_V1'


@contextmanager
def document_transaction(store, project, *, retained=False):
    """Keep the HTTP path unchanged and serialize retained publication with revoke."""
    if not retained:
        with store.connect() as connection:
            yield connection
        return

    from psycopg import IsolationLevel
    from psycopg.pq import TransactionStatus
    from . import retained_processing_core as retained_processing
    from .finalization_deadline import FinalizationTimeout, SQL_DEADLINE

    key = retained_processing.document_authority_lock_key(project)
    with store.connect() as connection:
        # psycopg's public setters are forwarded by the runtime proxy. Set the
        # BEGIN mode before its first deadline-clamping SELECT.
        connection.set_autocommit(True)
        acquired = connection.execute('SELECT pg_try_advisory_lock_shared(%s)', (key,)).fetchone()
        if acquired != (True,):
            c.fail('RETAINED_DOCUMENT_AUTHORITY_BUSY', 'Retry after the retained authority transaction closes.', 409)
        interrupted = False
        try:
            connection.set_autocommit(False)
            connection.set_isolation_level(IsolationLevel.REPEATABLE_READ)
            with connection.transaction():
                yield connection
        except FinalizationTimeout:
            interrupted = True
            raise
        finally:
            deadline = SQL_DEADLINE.get()
            if (interrupted or deadline is not None and time.monotonic() >= deadline
                    or connection.info.transaction_status != TransactionStatus.IDLE):
                # Closing the interrupted session releases its advisory lock
                # without a new statement under the already exhausted budget.
                connection.close()
            else:
                connection.set_autocommit(True)
                connection.execute('SELECT pg_advisory_unlock_shared(%s)', (key,))


@contextmanager
def retained_read_transaction(store):
    from psycopg import IsolationLevel

    with store.connect() as connection:
        connection.set_isolation_level(IsolationLevel.REPEATABLE_READ)
        connection.set_read_only(True)
        # require_current expects an active RR snapshot before reading authority.
        connection.execute('SELECT 1').fetchone()
        yield connection


def retained_scope_guard(store, connection, project, request, locked, *, purpose='DISPATCH'):
    guard, producer, _, head, now = locked
    if purpose not in {'DISPATCH', 'PUBLICATION'}:
        c.fail('INVALID_GATE_PURPOSE', 'Unknown retained document gate purpose.', 503)
    if guard.get('status') != 'READY':
        c.fail('RESTORE_NOT_READY', 'Shared restore authority fences document execution.', 409)
    publication = purpose == 'PUBLICATION'
    grace = request['effectiveLimits']['finalizationSeconds'] if publication else 0
    if datetime.fromisoformat(now) >= datetime_deadline(request) + timedelta(seconds=grace):
        c.fail('FINALIZATION_DEADLINE_EXCEEDED' if publication else 'REQUEST_DEADLINE_EXCEEDED',
               'The original retained document request window has ended.', 409)
    resolved, _ = store._resolve(connection, project, request['preparedTaskRef']['taskId'], guard, producer)
    require_immutable_basis(resolved, request, guard,
        active=(head['requestId'], head['requestVersion']) == (request['requestId'], request['requestVersion']))
    return {row['rowId']: row for row in resolved['task']['rows']}


def require_retained_document_rows(connection, project, request, row_ids, admitted):
    if (not row_ids or any(not admitted.get(rid, {}).get('operations', {}).get(operation, {}).get('admissible')
                           for rid in row_ids for operation in ('identity', 'collection'))):
        c.fail('M01_OPERATION_SCOPE_CHANGED', 'Affected rows need current producer evidence.', 409)
    require_no_integrity_fence(connection, project, request['requestId'], request['requestVersion'], row_ids=row_ids)


def scope_snapshot(connection, project, request, settings, *, scan_memo=None, restore_generation=None):
    from product_mvp.inputs.intake.workflow import projection_scope
    from product_mvp.runtime.bridge_scope import resolve_current_bridge_selection
    from .retained_successor_metadata import BridgePackageRead, current_metadata
    from . import retained_processing_core as retained_processing

    key = scope(project, request)
    bindings_key = (*key, 'package-bindings')
    bridge_package = BridgePackageRead(restore_generation)
    if scan_memo is not None and key in scan_memo:
        from product_mvp.inputs.context_resolver import resolve_project_context

        snapshot = scan_memo[key]
        authority = snapshot['authorizationRef']
        try:
            if restore_generation is not None:
                bridge_package.recheck(connection, scan_memo[bindings_key])
            # The installed base context is a file, outside the SQL snapshot.
            context = resolve_project_context(connection, settings, project,
                                              prepared_task_id=request['preparedTaskRef']['taskId'])
            if context.approval.context_sha256 != snapshot['lineage']['contextSha256']:
                c.fail('RETAINED_PROCESSING_DENIED', 'Current retained lineage and authorization are required.', 403)
            retained_processing.require_current(connection, project, authority)
        except (c.CollectionError, ValueError, KeyError, TypeError):
            c.fail('RETAINED_PROCESSING_DENIED', 'Current retained lineage and authorization are required.', 403)
        receipt = retained_processing.require_current(connection, project, authority)
        return deepcopy(snapshot | {'receipt': receipt})

    found = connection.execute('''SELECT s.successor_run_id, s.body, s.body_sha256, r.scope
        FROM m02_retained_successors s JOIN adapter_runs r ON r.id=s.successor_run_id
        JOIN m02_collection_heads h ON h.project_id=s.project_id
            AND h.active_request_id=s.request_id AND h.active_request_version=s.request_version
        WHERE (s.project_id,s.request_id,s.request_version)=(%s,%s,%s)''',
        scope(project, request)).fetchone()
    if not found:
        c.fail('RETAINED_DOCUMENT_SOURCE_UNAVAILABLE', 'The exact active retained successor is required.', 409)
    run_id, lineage, lineage_sha, run_scope = found
    frozen = run_scope.get('frozenBridge')
    with projection_scope():
        selected = resolve_current_bridge_selection(connection, project, settings=settings,
                                                   adapter_run_id=run_id, bridge_package=bridge_package)
        verified = (current_metadata(connection, project, request, run_id, frozen, return_package=True,
                                     bridge_package=bridge_package)
                    if frozen and selected['selected'] and selected['selected']['adapterRunId'] == run_id else None)
    if not verified:
        c.fail('RETAINED_PROCESSING_DENIED', 'Current retained lineage and authorization are required.', 403)
    _, package = verified
    authority = lineage['authorizationRef']
    receipt = retained_processing.require_current(connection, project, authority)
    snapshot = {'lineage': lineage, 'lineageSha256': lineage_sha, 'package': package,
                'authorizationRef': authority, 'receipt': receipt}
    if scan_memo is None:
        return snapshot if restore_generation is None else snapshot | {'package': deepcopy(package)}
    scan_memo[key] = snapshot
    if restore_generation is not None:
        scan_memo[bindings_key] = (bridge_package.binding, bridge_package.predecessor_binding)
    return deepcopy(snapshot)


def source_candidate(connection, project, request, retained, capture_id, profiles, locked, *, store):
    from . import retained_processing_core as retained_processing

    content = retained['package']['content']
    material = next((item for item in content['materials'] if item['captureId'] == capture_id), None)
    member = next((item for item in retained['receipt']['members'] if item['captureId'] == capture_id), None)
    rows = sorted(row['rowId'] for row in content['rows'] if capture_id in row['captureIds'])
    if not material or material['materialClass'] != 'PDF' or not member or not rows:
        c.fail('RETAINED_DOCUMENT_SOURCE_UNAVAILABLE', 'PDF and rows must belong to the sealed package.', 409)
    capture, domain = retained_processing._historical_capture(
        connection, project, member, retained['receipt']['restoreGeneration'], store=store)
    blob = capture['rawBlob']
    if (capture['status'] != 200 or capture['detectedType'] != 'application/pdf'
            or capture.get('decodedBlob') not in (None, blob)):
        c.fail('DOCUMENT_COMPLETE_PDF_REQUIRED', 'The retained input must be the exact complete original PDF.', 409)
    lineage = retained['lineage']
    return {
        'request': request, 'capture': {'captureId': capture_id, 'sha256': member['captureSha256'],
                                        'body': capture, 'accessDomain': domain},
        'captureMember': member, 'rowIds': rows, 'packageRef': lineage['successorPackageRef'],
        'predecessorPackageRef': lineage['predecessorPackageRef'],
        'successorSha256': retained['lineageSha256'], 'contextSha256': lineage['contextSha256'],
        'authorizationRef': retained['authorizationRef'], 'authority': profiles,
        'restoreGeneration': locked[0]['restoreGeneration'],
        'access': None, 'materialUse': None, 'restriction': None, 'grants': {},
        'documentLocatorHints': [],
    }


def input_basis(source, input_id, source_work_id, verification_id):
    member = source['captureMember']
    request = source['request']
    return {
        'format': FORMAT, 'projectId': request['projectId'], 'inputId': input_id,
        'requestId': request['requestId'], 'requestVersion': request['requestVersion'],
        'captureId': member['captureId'], 'captureSha256': member['captureSha256'],
        'blobSha256': member['blobSha256'], 'authorizationId': source['authorizationRef']['authorizationId'],
        'captureRef': member, 'authorizationRef': source['authorizationRef'],
        'packageRef': source['packageRef'], 'predecessorPackageRef': source['predecessorPackageRef'],
        'successorSha256': source['successorSha256'], 'contextSha256': source['contextSha256'],
        'rowIds': source['rowIds'], 'sourceWorkId': source_work_id,
        'inputVerificationRef': {'id': verification_id, 'sha256': verification_id},
        'documentResourceRef': source['authority']['refs']['RESOURCE'],
        'documentExecutorRef': source['authority']['refs']['EXECUTOR'],
    }


def checked_basis(connection, project, request, source, document_input):
    stored = connection.execute('''SELECT body,body_sha256 FROM m02_retained_document_inputs
        WHERE (project_id,request_id,request_version,input_id)=(%s,%s,%s,%s)''',
        (*scope(project, request), document_input['inputId'])).fetchone()
    if not stored:
        c.fail('RETAINED_DOCUMENT_BASIS_REQUIRED', 'Exact retained document basis is missing.', 409)
    basis = checked(*stored, 'CORRUPT_RETAINED_DOCUMENT_BASIS')
    if (basis != input_basis(source, document_input['inputId'], document_input['sourceWorkId'],
                             document_input['verificationId'])
            or retained_basis_ref(basis) != document_input['reuseBasis']):
        c.fail('RETAINED_DOCUMENT_BASIS_CHANGED', 'The exact retained document basis must still match.', 409)
    return basis


def effective_limits(request, source):
    if 'retainedBasis' not in source:
        return request['effectiveLimits']
    limits = dict(request['effectiveLimits'])
    resource = source['authority']['bodies']['RESOURCE']
    limits['format'] = resource['format']
    for key in ('httpMemoryBytes', 'documentMemoryBytes', 'parentMemoryBytes', 'documentJobMemoryBytes'):
        limits[key] = resource[key]
    for key, value in list(limits.items()):
        if type(value) is int and type(resource.get(key)) is int:
            limits[key] = min(value, resource[key])
    return limits
