"""Offline M02-to-M04 bridge queue; no source acquisition or n8n execution."""
from __future__ import annotations

import logging
import re
import threading
from datetime import datetime, timezone
from uuid import NAMESPACE_URL, uuid5

import psycopg

from product_mvp.collection.contracts import digest
from product_mvp.collection.completion import classify_work_completion
from product_mvp.runtime.bridge_parts import serialization_failure

logger = logging.getLogger(__name__)
FAILURE_KIND = 'BRIDGE_ATTEMPT_FAILED'
MODES = {'HTTP_HTML_V1', 'HTTP_DOCUMENT_V2'}


def _unused_robots_hint(record, snapshot, plan, rows, outcomes):
    """C leaves unused bootstrap hints pending after settled COMMENT failure.

    This is control-plane readiness only, after the normal current-rights and
    capture-integrity loader. It neither consumes a hint nor reads its bytes.
    """
    work_id, capture_id = record.get('workId'), record['captureId']
    definitions = [item for item in plan['work'] if item['workId'] == work_id]
    physical = [item for item in snapshot['work'] if item['workId'] == work_id]
    captures = snapshot.get('captures')
    if not isinstance(captures, list):
        return False
    matches = [item for item in captures if isinstance(item, dict) and item.get('captureId') == capture_id]
    if len(definitions) != 1 or len(physical) != 1 or len(matches) != 1:
        return False
    definition, body, capture = definitions[0], physical[0].get('body'), matches[0]
    for work in (definition, body):
        if (not isinstance(work, dict) or work.get('workId') != work_id or work.get('stage') != 'ROBOTS'
                or work.get('materialClass') != 'ROBOTS' or work.get('genericAcquisition')
                or not isinstance(work.get('addressRef'), dict)
                or work.get('addressRef', {}).get('kind') != 'ROBOTS_BOOTSTRAP'):
            return False
    pending = record.get('body')
    captured = capture.get('body')
    if (not isinstance(pending, dict) or not isinstance(captured, dict) or capture.get('workId') != work_id
            or pending.get('workId') != work_id or pending.get('captureId') != capture_id):
        return False
    try:
        if pending.get('captureSha256') != digest(captured) or record.get('sha256') != digest(pending):
            return False
    except (TypeError, ValueError):
        return False
    def row_set(values):
        if not isinstance(values, list) or any(not isinstance(value, str) or not value for value in values):
            return None
        return set(values) if len(values) == len(set(values)) else None
    affected = row_set(definition.get('rowIds'))
    if not affected or not affected <= rows or row_set(plan.get('rowIds')) != rows:
        return False
    bindings = snapshot.get('bindings')
    known_work = {item['workId'] for item in plan['work']}
    if (not isinstance(bindings, list) or any(not isinstance(item, dict)
            or not isinstance(item.get('workId'), str) or not isinstance(item.get('rowId'), str)
            or item.get('workId') not in known_work or item.get('rowId') not in rows for item in bindings)):
        return False
    if row_set([item['rowId'] for item in bindings if item['workId'] == work_id]) != affected:
        return False
    for row_id in affected:
        row = outcomes[row_id]
        stages = row.get('stages')
        if (row.get('format') != 'M02_PRODUCT_DISCOVERY_V1' or row['outcome'] != 'INCOMPLETE'
                or 'selected' not in row or row['selected'] is not None
                or not isinstance(stages, list) or not stages):
            return False
        names = []
        for stage in stages:
            if (not isinstance(stage, dict) or not isinstance(stage.get('stage'), str)
                    or stage.get('status') not in {'PENDING', 'COMPLETED', 'SKIPPED', 'FAILED'}
                    or not isinstance(stage.get('candidates'), list) or any(not isinstance(candidate, dict)
                        or candidate.get('decision') != 'REJECTED' for candidate in stage['candidates'])):
                return False
            names.append(stage['stage'])
        comments = [stage for stage in stages if stage['stage'] == 'COMMENT']
        from product_mvp.collection.discovery import PRODUCT_STAGES
        if tuple(names) != PRODUCT_STAGES or len(comments) != 1 or comments[0]['status'] != 'FAILED':
            return False
    return True


def terminal_input(request, snapshot, package):
    """Only settled acquisition may bridge; a published V2 is incremental.

    The caller has already loaded and verified this owner snapshot. Missing,
    active or unknown readiness data means waiting, never a bridge failure.
    """
    def identities(records, key):
        if not isinstance(records, list):
            return None
        values = [item.get(key) if isinstance(item, dict) else None for item in records]
        if any(not isinstance(value, str) or not value for value in values):
            return None
        return set(values) if len(values) == len(set(values)) else None

    if not isinstance(request, dict) or not isinstance(snapshot, dict):
        return False
    rows = identities(request.get('rows'), 'rowId')
    plans = snapshot.get('plans')
    if not rows or not isinstance(plans, list) or not plans or not isinstance(plans[-1], dict):
        return False
    plan = plans[-1]
    outcomes = plan.get('productDiscovery')
    if (not isinstance(outcomes, dict) or set(outcomes) != rows or not all(
            isinstance(item, dict) and item.get('outcome') in
            {'FOUND', 'INCOMPLETE', 'NOT_FOUND_WITHOUT_FALLBACK'} for item in outcomes.values())):
        return False
    completion = classify_work_completion(request, plan, snapshot.get('work'), snapshot.get('bindings'))
    if not completion.valid or not completion.complete:
        return False
    discovery = snapshot.get('discovery')
    if not isinstance(discovery, dict):
        return False
    pending = identities(discovery.get('pendingExpansions'), 'captureId')
    consumed = identities(discovery.get('consumptions'), 'captureId')
    if pending is None or consumed is None:
        return False
    return all(record['captureId'] in consumed or _unused_robots_hint(record, snapshot, plan, rows, outcomes)
        for record in discovery['pendingExpansions'])


def bridge_error_code(error):
    code = getattr(error, 'code', None)
    if code is None and isinstance(error, ValueError):
        code = str(error)
    if not isinstance(code, str) or not re.fullmatch(r'(?:BRIDGE|M01_RUNTIME)_[A-Z0-9_]{1,100}', code):
        return 'BRIDGE_EXECUTION_FAILED'
    return code if code.startswith('BRIDGE_') else 'BRIDGE_' + code


def _failure(connection, project, request_id, version, scope):
    row = connection.execute('''SELECT body,body_sha256 FROM m02_work_events
        WHERE project_id=%s AND request_id=%s AND request_version=%s AND kind=%s
        AND body->>'scopeSha256'=%s ORDER BY sequence DESC LIMIT 1''',
        (project, request_id, version, FAILURE_KIND, digest(scope))).fetchone()
    if row is None:
        return None
    if digest(row[0]) != row[1] or row[0].get('format') != 'M02_BRIDGE_FAILURE_V1':
        raise ValueError('BRIDGE_FAILURE_INTEGRITY_FAILED')
    return row[0]


def _attempt_scope(connection, settings, project):
    from .bridge_scope import _current_bridge_authority
    from product_mvp.inputs.context_resolver import _file_context, ContextResolutionError
    current = _current_bridge_authority(connection, project)
    if current is None:
        return None
    frozen = current['frozenBridge']
    base_id = getattr(settings, 'm01_runtime_base_context', '')
    base = {'id': base_id, 'sha256': None}
    if base_id:
        try:
            base['sha256'] = _file_context(settings, base_id).approval.context_sha256
        except (ContextResolutionError, OSError, ValueError):
            pass  # Invalid/missing base is never promoted; its failure is durable.
    authority = connection.execute('''SELECT a.configuration_revision,a.grant_revision,a.status,
        g.restore_generation,g.reconciliation_status,m.producer_generation
        FROM m02_authority_heads a JOIN m01_workflow_heads m USING(project_id)
        CROSS JOIN installation_restore_guard g WHERE a.project_id=%s''', (project,)).fetchone()
    if authority is None:
        return None
    scope = {'frozenBridge': frozen, 'runtimeBase': base, 'authority': list(authority)}
    if len(current['rows']) > 30:
        # One narrow new capability releases only the historical size-limit
        # failure. Stable failures under this algorithm remain durable.
        scope['bridgeAlgorithm'] = 'bridge-partition-v1'
    return scope


def read_bridge_failure(connection, settings, project, request_id, version):
    """Only the exact current frozen scope can display its durable failure."""
    scope = _attempt_scope(connection, settings, project)
    if scope is None:
        return None
    return _failure(connection, project, request_id, version, scope)


class M02BridgePoller:
    def __init__(self, settings):
        self.settings = settings
        self.stop_event = threading.Event()
        self.thread = None
        self._queue_cursor = ''

    def start(self):
        self.thread = threading.Thread(target=self._loop, name='product-m02-bridge', daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=5)

    def _loop(self):
        while not self.stop_event.is_set():
            try:
                self.tick()
            except Exception:
                logger.warning('M02 bridge queue unavailable')
            self.stop_event.wait(2)

    def tick(self):
        if self.settings.collection_runtime_mode not in MODES or self.stop_event.is_set():
            return
        with psycopg.connect(self.settings.database_url.get_secret_value()) as connection:
            query = '''SELECT h.project_id,h.active_request_id,h.active_request_version
                FROM m02_collection_heads h JOIN m02_collection_requests r ON r.project_id=h.project_id
                    AND r.request_id=h.active_request_id AND r.request_version=h.active_request_version
                JOIN m01_workflow_heads m ON m.project_id=h.project_id AND m.active_task_id=r.m01_task_id
                WHERE r.body->>'executionMode' IN ('HTTP_HTML_V1','HTTP_DOCUMENT_V2')
                    AND h.project_id>%s ORDER BY h.project_id LIMIT 100'''
            candidates = connection.execute(query, (self._queue_cursor,)).fetchall()
            if not candidates and self._queue_cursor:
                # Retained successful/failed heads never drain the queue. Rotate
                # once, keeping at most two bounded reads and 100 visits/tick.
                self._queue_cursor = ''
                candidates = connection.execute(query, (self._queue_cursor,)).fetchall()
        for project, request_id, version in candidates:
            if self.stop_event.is_set():
                break
            self._queue_cursor = project
            try:
                self.process_request(project, str(request_id), int(version))
            except Exception:
                logger.warning('M02 bridge request unavailable')

    def process_request(self, project, request_id, version):
        if self.settings.collection_runtime_mode not in MODES:
            return False
        database_url = self.settings.database_url.get_secret_value()
        # Hold dedicated session locks across all SERIALIZABLE attempts. They
        # coordinate our bridge writers only; restore/producer locks stay intact.
        with psycopg.connect(database_url, autocommit=True) as guard:
            held = []
            try:
                for key in (f'm02-bridge-project:{project}', f'm02-bridge-request:{project}:{request_id}:{version}'):
                    row = guard.execute('SELECT pg_try_advisory_lock(hashtextextended(%s,0))', (key,)).fetchone()
                    if not row or not row[0]:
                        return False
                    held.append(key)
                for attempt in range(3):
                    scopes = []
                    try:
                        result = self._attempt(project, request_id, version, scope_callback=scopes.append)
                        if result is None:
                            return False
                        for part in result.parts:
                            try:
                                self._publish(part.adapter_run_id)
                            except Exception as error:
                                # The rows are committed and stay readable from the database; the next visit retries.
                                logger.warning('M02 bridge report index unavailable run=%s error=%s',
                                               part.adapter_run_id, type(error).__name__)
                        return True
                    except Exception as error:
                        if serialization_failure(error):
                            if attempt < 2:
                                continue
                            self._record_failure(project, request_id, version,
                                'BRIDGE_SERIALIZATION_RETRIES_EXHAUSTED', scopes[0] if scopes else None)
                            return False
                        self._record_failure(project, request_id, version, bridge_error_code(error), scopes[0] if scopes else None)
                        return False
            finally:
                for key in reversed(held):
                    guard.execute('SELECT pg_advisory_unlock(hashtextextended(%s,0))', (key,))

    def _attempt(self, project, request_id, version, *, scope_callback):
        from product_mvp.collection.blobs import BlobStore
        from product_mvp.collection.publication_cadence import snapshot_closed_rows
        from product_mvp.evidence.archive import SourceArchive
        from product_mvp.inputs.policy import build_registry
        from .bridge_run import _load_bridge_source, _load_bridge_input, bridge_prepared_task_parts
        settings = self.settings
        with psycopg.connect(settings.database_url.get_secret_value()) as connection:
            connection.execute('SET TRANSACTION ISOLATION LEVEL SERIALIZABLE')
            row = connection.execute('''SELECT r.m01_task_id FROM m02_collection_heads h
                JOIN m02_collection_requests r ON r.project_id=h.project_id AND r.request_id=h.active_request_id
                    AND r.request_version=h.active_request_version
                WHERE h.project_id=%s AND h.active_request_id=%s AND h.active_request_version=%s
                    AND r.body->>'executionMode' IN ('HTTP_HTML_V1','HTTP_DOCUMENT_V2')''',
                (project, request_id, version)).fetchone()
            if not row:
                return None
            blobs = BlobStore(settings.collection_storage_root)
            try:
                # SET above opened the outer SERIALIZABLE transaction. A
                # savepoint lets a failed SQL source check retain its original
                # refusal while resolving the existing durable failure identity.
                with connection.transaction():
                    _, request, snapshot, publisher = _load_bridge_source(connection, project, row[0], blobs)
                    closed_rows = snapshot_closed_rows(publisher.collection, connection, project, snapshot)
            except Exception as error:
                if not serialization_failure(error):
                    try:
                        scope = _attempt_scope(connection, settings, project)
                        if scope is not None:
                            scope_callback(scope)
                    except Exception:
                        logger.warning('M02 bridge source failure scope unavailable')
                raise
            scope = _attempt_scope(connection, settings, project)
            if scope is not None:
                scope_callback(scope)
                if _failure(connection, project, request_id, version, scope):
                    return None
            if (not terminal_input(request, snapshot, None)
                    or set(closed_rows) != {item['rowId'] for item in request['rows']}):
                return None
            # Never treat the older publication as current while collecting.
            # At terminal, reload all source and package checks afresh, even
            # when corrupt package metadata prevented resolving attempt scope.
            _, request, snapshot, package = _load_bridge_input(connection, project, row[0], blobs)
            if scope is None:
                raise ValueError('BRIDGE_CURRENT_SCOPE_UNAVAILABLE')
            if not terminal_input(request, snapshot, package):
                return None
            return bridge_prepared_task_parts(connection, project_id=project, prepared_task_id=row[0], settings=settings,
                registry=build_registry(settings.rules_xlsx_path, settings.column_selection_csv_path, strict=True),
                blob_store=blobs, archive=SourceArchive(settings.storage_root / 'raw' / 'merrill-runtime'))

    def _record_failure(self, project, request_id, version, code, expected_scope):
        if expected_scope is None:
            # Journal only: this cannot identify a frozen scope or authorize a
            # bridge, persist a failure fence, or change the polling interval.
            project_ref = project if isinstance(project, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,64}', project) else 'UNAVAILABLE'
            request_ref = request_id if isinstance(request_id, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,128}', request_id) else 'UNAVAILABLE'
            request_version = version if type(version) is int and 1 <= version < 2**63 else 0
            logger.warning('M02 bridge blocked project=%s request=%s version=%s reasonCode=%s time=%s',
                project_ref, request_ref, request_version, bridge_error_code(ValueError(code)),
                datetime.now(timezone.utc).isoformat())
            return
        from product_mvp.collection.production_store import ProductionCollectionStore
        with psycopg.connect(self.settings.database_url.get_secret_value()) as connection:
            connection.execute('SET TRANSACTION ISOLATION LEVEL SERIALIZABLE')
            store = ProductionCollectionStore('')
            locked = store._lock(connection, project)
            if (locked[3]['requestId'], locked[3]['requestVersion']) != (request_id, version):
                return
            scope = _attempt_scope(connection, self.settings, project)
            if scope != expected_scope or _failure(connection, project, request_id, version, scope):
                return
            request = store._request(connection, project, request_id, version)
            body = {'format': 'M02_BRIDGE_FAILURE_V1', 'scopeSha256': digest(scope),
                'reasonCode': code, 'retryable': False}
            identity = str(uuid5(NAMESPACE_URL, f'm02-bridge-failure:{project}:{request_id}:{version}:{digest(scope)}'))
            store._event(connection, project, request, FAILURE_KIND, body, event_id=identity)

    def _publish(self, run_id):
        from .reports import build_runtime_report, _write_runtime_report
        with psycopg.connect(self.settings.database_url.get_secret_value()) as connection:
            connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            report = build_runtime_report(connection, adapter_run_id=run_id)
        _write_runtime_report(self.settings.storage_root, report)
