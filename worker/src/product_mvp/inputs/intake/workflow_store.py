"""Transactional M01 workflow authority over immutable raw store 017.

All mutators lock the shared restore authority then the project head. Successful
receipts are replayed before any freshness/restore checks. No network IO occurs
inside these transactions, and neither the outbox nor a prepared task dispatches.
"""
from __future__ import annotations

import copy
import json
import re
from typing import Callable
from uuid import UUID, uuid4

import psycopg
from psycopg.types.json import Jsonb
from product_mvp.db import DatabaseRestoreGuardUnavailable, read_installation_guard

from . import workflow as core
from .context_card import ContextCardError
from .selection import SelectionError
from .store import digest, snapshot_content_hash

MAX_COMMAND_BYTES = 1024 * 1024
ACTIVE_ROWS_PAGE = 50
# Owner decision 2026-11-01 (design 3.1): verified snapshots and manifests are
# shared across requests; full hash once per process, saved digest every request.
SHARE_VERIFIED_SNAPSHOTS = True
ACTIVE_ROWS_MAX_PAGE = 200


class PostgresWorkflowStore:
    def __init__(self, database_url: str, *, connection_factory: Callable | None = None,
                 owned_policy_provider: Callable | None = None):
        self.connect = connection_factory or (lambda: psycopg.connect(database_url, connect_timeout=5))
        self.owned_policy_provider = owned_policy_provider

    @property
    def mark_store(self):
        from .mark_store import PostgresMarkStore
        return PostgresMarkStore(self)

    @staticmethod
    def _project(project_id):
        if not isinstance(project_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', project_id):
            core.fail('INVALID_PROJECT', 'Invalid project identifier.')

    @staticmethod
    def _body(body, keys):
        if not isinstance(body, dict) or set(body) != set(keys):
            core.fail('INVALID_COMMAND', 'Supply exactly the command fields in the workflow contract.')
        try:
            body = json.loads(json.dumps(body, allow_nan=False))
            # A legal 2,000-row KEEP_SELECTED carries both complete 64-hex-ID
            # lists. Keep a finite bound that accommodates that full command.
            if not isinstance(body['requestId'], str) or len(json.dumps(body).encode()) > MAX_COMMAND_BYTES:
                raise ValueError()
            request_id = str(UUID(body['requestId']))
        except (TypeError, ValueError, KeyError):
            core.fail('INVALID_COMMAND', 'Command must contain bounded JSON and a UUID requestId.')
        return {**body, 'requestId': request_id}

    @staticmethod
    def _guard(connection, *, lock=False):
        try:
            return read_installation_guard(connection, lock=lock)
        except DatabaseRestoreGuardUnavailable:
            core.fail('RESTORE_AUTHORITY_UNAVAILABLE', 'Shared restore authority is unavailable.', 503)

    @staticmethod
    def _timeouts(connection):
        connection.execute("SET LOCAL lock_timeout='5s'")
        connection.execute("SET LOCAL statement_timeout='30s'")

    @staticmethod
    def _head(connection, project_id, *, lock=False):
        row = connection.execute('''SELECT revision,active_task_id,producer_generation,applied_basis,mark_revision
            FROM m01_workflow_heads WHERE project_id=%s''' + (' FOR UPDATE' if lock else ''), (project_id,)).fetchone()
        if not row:
            core.fail('WORKFLOW_NOT_FOUND', 'Initialize the workflow with a saved snapshot first.', 404)
        return {'revision': row[0], 'activeTaskId': row[1], 'producerGeneration': row[2], 'appliedBasis': row[3],
                'markRevision': row[4]}

    @staticmethod
    def _snapshot(connection, project_id, snapshot_id):
        if not isinstance(snapshot_id, str) or not re.fullmatch(r'[0-9a-f]{64}', snapshot_id):
            core.fail('INVALID_SNAPSHOT', 'Snapshot must be a saved SHA-256 identifier.')
        row = connection.execute('''SELECT content_sha256 FROM m01_intake_snapshots
            WHERE project_id=%s AND snapshot_id=%s''', (project_id, snapshot_id)).fetchone()
        if row is None:
            core.fail('SNAPSHOT_NOT_FOUND', 'Snapshot not found in this project.', 404)
        if not SHARE_VERIFIED_SNAPSHOTS:
            return core.scoped(('snapshot', project_id, snapshot_id, row[0]),
                               lambda: PostgresWorkflowStore._load_snapshot(connection, project_id, snapshot_id, row[0]))
        # The table is append-only; a payload is hashed in full the first time
        # this process loads it, and the saved digest is re-read every request.
        return core.shared(('snapshot', project_id, snapshot_id, row[0]), lambda: core.VerifiedSnapshot(
            PostgresWorkflowStore._load_snapshot(connection, project_id, snapshot_id, row[0]), row[0])).snapshot

    @staticmethod
    def _load_snapshot(connection, project_id, snapshot_id, expected_sha256):
        row = connection.execute('''SELECT content_sha256,payload FROM m01_intake_snapshots
            WHERE project_id=%s AND snapshot_id=%s''', (project_id, snapshot_id)).fetchone()
        if row is None:
            core.fail('SNAPSHOT_NOT_FOUND', 'Snapshot not found in this project.', 404)
        if row[0] != expected_sha256 or snapshot_content_hash(row[1]) != row[0]:
            core.fail('CORRUPT_SNAPSHOT', 'Saved snapshot integrity check failed.', 503)
        return row[1]

    @staticmethod
    def _payload(connection, project_id, revision):
        if revision is None:
            core.fail('WORKFLOW_NOT_FOUND', 'Initialize the workflow with a saved snapshot first.', 404)
        row = connection.execute('''SELECT payload,payload_sha256 FROM m01_workflow_versions
            WHERE project_id=%s AND revision=%s''', (project_id, revision)).fetchone()
        if row is None:
            core.fail('WORKFLOW_VERSION_NOT_FOUND', 'Workflow version is unavailable.', 404)
        if digest(row[0]) != row[1] or row[0].get('format') != core.SERIALIZATION:
            core.fail('CORRUPT_WORKFLOW', 'Workflow integrity check failed.', 503)
        return row[0]

    def _active(self, connection, project_id, head, guard):
        if not head['activeTaskId']:
            return None
        meta = connection.execute('''SELECT manifest_sha256,workflow_revision,task_revision FROM m01_prepared_tasks
            WHERE project_id=%s AND task_id=%s''', (project_id, head['activeTaskId'])).fetchone()
        if not meta:
            core.fail('CORRUPT_TASK', 'Prepared task integrity check failed.', 503)

        def load_manifest():
            saved = connection.execute('''SELECT manifest,manifest_sha256 FROM m01_prepared_tasks
                WHERE project_id=%s AND task_id=%s''', (project_id, head['activeTaskId'])).fetchone()
            if not saved or saved[1] != meta[0] or digest(saved[0]) != saved[1]:
                core.fail('CORRUPT_TASK', 'Prepared task integrity check failed.', 503)
            return saved[0]
        # Like snapshots: hashed in full on the first load in this process; the
        # saved digest is re-read on every request.
        manifest = (core.shared(('manifest', project_id, head['activeTaskId'], meta[0]), load_manifest)
                    if SHARE_VERIFIED_SNAPSHOTS else core.scoped(('manifest', project_id, head['activeTaskId'], meta[0]),
                                                                  load_manifest))
        row = (manifest, meta[0], meta[1], meta[2])
        bound = row[0].get('markBinding')
        if bound:
            saved_binding = connection.execute('''SELECT payload,binding_sha256 FROM m01_mark_bindings
                WHERE project_id=%s AND binding_id=%s''', (project_id, bound.get('bindingId'))).fetchone()
            if (not saved_binding or saved_binding[0] != bound or saved_binding[1] != bound.get('bindingSha256')
                    or digest({k: v for k, v in bound.items() if k not in {'bindingId', 'bindingSha256'}}) != saved_binding[1]):
                core.fail('CORRUPT_MARK_BINDING', 'Prepared mark binding is missing or corrupt.', 503)
        events = connection.execute('''SELECT generation,affected_scope FROM m01_dependency_events
            WHERE project_id=%s AND generation>%s ORDER BY generation''',
            (project_id, row[0]['dependencyGeneration'])).fetchall()
        historical_payload = self._payload(connection, project_id, row[2])
        historical_snapshot = self._snapshot(connection, project_id, historical_payload['snapshotId'])
        state = {'projectId': project_id, 'guard': guard, 'head': head, 'payload': historical_payload,
                 'snapshot': historical_snapshot, 'revision': row[2]}
        mark_state = self.mark_store.resolve_locked(connection, state)
        # Historical manifests cannot invent current mark prerequisites.
        has_required = bool(mark_state['requirements'])
        admissibility = core.task_admissibility(row[0], [{'generation': e[0], 'affectedScope': e[1]} for e in events],
                                                guard, head['appliedBasis'], mark_state)
        if has_required and row[0].get('markBinding') is None:
            admissibility['admissible'] = admissibility['marksVerified'] = False
            for item in admissibility['rows']:
                item['admissible'] = False
                for operation in item['operations'].values():
                    operation['admissible'] = False
        return {'taskId': head['activeTaskId'], 'taskRevision': row[3], 'workflowRevision': row[2],
                'manifest': row[0], 'manifestSha256': row[1], **admissibility}

    def _view(self, connection, project_id, head, guard, payload=None):
        payload = payload or self._payload(connection, project_id, head['revision'])
        snapshot = self._snapshot(connection, project_id, payload['snapshotId'])
        state = {'projectId': project_id, 'guard': guard, 'head': head, 'payload': payload,
                 'snapshot': snapshot, 'revision': head['revision']}
        mark_state = self.mark_store.resolve_locked(connection, state)
        mark_state['capability'] = {'state': 'UNAVAILABLE', 'code': 'CAPABILITY_UNAVAILABLE', 'providerId': 'google-sheets'}
        return core.view(project_id, head['revision'], payload, snapshot, head, guard,
                         self._active(connection, project_id, head, guard), mark_state,
                         self.mark_store.projection_locked(connection, state))

    @core.with_projection_scope
    def resolve_prepared_locked(self, connection, project_id, task_id=None, *, guard=None, head=None):
        """M02's connection-bound authority: restore -> M01 head -> M02 locks.

        No provider work occurs here. The caller owns the surrounding transaction.
        Exact historical product inputs and current ledger validity are resolved
        together; caller-supplied manifest JSON cannot grant current admission.
        """
        guard = guard or self._guard(connection, lock=True)
        head = head or self._head(connection, project_id, lock=True)
        chosen = task_id or head['activeTaskId']
        if not chosen:
            core.fail('PREPARED_TASK_NOT_FOUND', 'No prepared task is available.', 404)
        row = connection.execute('''SELECT workflow_revision,manifest,manifest_sha256 FROM m01_prepared_tasks
            WHERE project_id=%s AND task_id=%s''', (project_id, chosen)).fetchone()
        if not row or digest(row[1]) != row[2]:
            core.fail('CORRUPT_TASK', 'Prepared task integrity check failed.', 503)
        payload = self._payload(connection, project_id, row[0])
        snapshot = self._snapshot(connection, project_id, payload['snapshotId'])
        task = self._active(connection, project_id, {**head, 'activeTaskId': chosen}, guard)
        if chosen != head['activeTaskId']:
            task['admissible'] = False
        # M02 receives detached copies: the snapshot and manifest objects are
        # shared read-only across M01 requests.
        snapshot = json.loads(json.dumps(snapshot, ensure_ascii=False))
        task = {**task, 'manifest': json.loads(json.dumps(task['manifest'], ensure_ascii=False))}
        trusted_owned_scope = None
        if 'ownedCellScope' in task['manifest']:
            from .owned_scope import verify_owned_scope
            created = connection.execute('SELECT created_at FROM m01_prepared_tasks WHERE project_id=%s AND task_id=%s',
                (project_id, chosen)).fetchone()
            trusted_owned_scope = verify_owned_scope(connection, project_id, task['manifest'], snapshot,
                created[0] if created else None)
        return {'guard': guard, 'head': head, 'payload': payload, 'payloadSha256': digest(payload),
                'snapshot': snapshot, 'task': task, 'markRevision': head['markRevision'],
                'marksVerified': task['marksVerified'], 'trustedOwnedScope': trusted_owned_scope}

    @core.with_projection_scope
    def read_workflow(self, project_id):
        self._project(project_id)
        with self.connect() as connection:
            self._timeouts(connection)
            # Read one consistent state while producers use this same lock order.
            guard = self._guard(connection, lock=True)
            head = self._head(connection, project_id, lock=True)
            return self._view(connection, project_id, head, guard)

    @core.with_projection_scope
    def read_active_task(self, project_id, *, offset=0, limit=ACTIVE_ROWS_PAGE):
        self._project(project_id)
        if type(offset) is not int or type(limit) is not int or offset < 0 or not 1 <= limit <= ACTIVE_ROWS_MAX_PAGE:
            core.fail('INVALID_PAGE', 'Use offset >= 0 and 1 <= limit <= %d.' % ACTIVE_ROWS_MAX_PAGE)
        with self.connect() as connection:
            self._timeouts(connection)
            guard = self._guard(connection, lock=True)
            head = self._head(connection, project_id, lock=True)
            task = self._active(connection, project_id, head, guard)
            if task:
                # Manifest rows carry every source cell; page them. manifestSha256
                # still binds the complete stored manifest.
                rows = task['manifest']['rows']
                task = {**task, 'manifest': {**task['manifest'], 'rows': rows[offset:offset + limit]},
                        'manifestRowsPage': {'offset': offset, 'limit': limit, 'total': len(rows)}}
            return {'projectId': project_id, 'task': task,
                    'restoreState': guard['status'], 'restoreGeneration': guard['restoreGeneration']}

    @staticmethod
    def _append(connection, project_id, revision, payload):
        connection.execute('''INSERT INTO m01_workflow_versions
            (project_id,revision,snapshot_id,payload,payload_sha256) VALUES(%s,%s,%s,%s,%s)''',
            (project_id, revision, payload['snapshotId'], Jsonb(payload), digest(payload)))

    def _fence(self, connection, project_id, head, payload, snapshot, reason):
        before = head['appliedBasis']
        after = core.applied_basis(payload)
        if before == after:
            return
        old_snapshot = self._snapshot(connection, project_id, before['snapshotId']) if before else None
        scope = core.affected_scope(before, after, old_snapshot, snapshot)
        generation = head['producerGeneration'] + 1
        event = {'format': 'M01_DEPENDENCY_EVENT_V1', 'type': 'M01_APPLIED_BASIS_CHANGED',
            'projectId': project_id, 'generation': generation, 'taskId': head['activeTaskId'],
            'affectedScope': scope, 'reasonCodes': [reason]}
        connection.execute('''INSERT INTO m01_dependency_events
            (project_id,generation,task_id,affected_scope,reason_codes) VALUES(%s,%s,%s,%s,%s)''',
            (project_id, generation, head['activeTaskId'], Jsonb(scope), Jsonb([reason])))
        self._outbox(connection, project_id, generation, event['type'], head['activeTaskId'], event)
        head.update(producerGeneration=generation, appliedBasis=after)

    def _adopt_mark_binding_locked(self, connection, project_id, head, mark_state, active):
        """An adopted required binding is a dependency, not ledger progress."""
        binding = mark_state['binding']
        previous = active['manifest'].get('markBinding') if active else None
        if binding == previous or not mark_state['requirements'] and not (previous or {}).get('receipts'):
            return
        old_receipts = {r['rowId']: r for r in (previous or {}).get('receipts', [])}
        new_receipts = {r['rowId']: r for r in (binding or {}).get('receipts', [])}
        affected = {rid for rid in old_receipts.keys() | new_receipts.keys()
                    if old_receipts.get(rid) != new_receipts.get(rid)}
        # Rebinding the same receipts to a new raw source/projection is also an
        # adopted dependency change, with its exact duplicate relation closure.
        if not affected:
            affected = {r['rowId'] for r in mark_state['requirements']}
        seen_descriptors = set()
        for goal in mark_state['goals']:
            g = goal.to_payload()
            if g['rowId'] in affected:
                for descriptor in goal.descriptors:
                    if id(descriptor) in seen_descriptors:
                        continue
                    seen_descriptors.add(id(descriptor))
                    d = descriptor.to_payload()
                    if d['format'] == 'M01_MARK_GROUP_DESCRIPTOR_V1':
                        affected.update(m['rowId'] for m in d['members'])
        for group in (active or {}).get('manifest', {}).get('markRequiredGroups', []):
            if affected & set(group['rowIds']):
                affected.update(group['rowIds'])
        scope = [{'rowId': rid, 'operation': operation, 'fields': ['*']} for rid in sorted(affected)
                 for operation in ('identity', 'collection', 'facts', 'projection', 'variants')]
        generation = head['producerGeneration'] + 1
        event = {'format': 'M01_DEPENDENCY_EVENT_V1', 'type': 'M01_MARK_BINDING_ADOPTED',
            'projectId': project_id, 'generation': generation, 'taskId': head['activeTaskId'],
            'affectedScope': scope, 'reasonCodes': ['MARK_BINDING_ADOPTED'],
            'previousBindingId': previous['bindingId'] if previous else None,
            'bindingId': binding['bindingId'] if binding else None}
        connection.execute('''INSERT INTO m01_dependency_events(project_id,generation,task_id,affected_scope,reason_codes)
            VALUES(%s,%s,%s,%s,%s)''', (project_id, generation, head['activeTaskId'], Jsonb(scope), Jsonb(event['reasonCodes'])))
        self._outbox(connection, project_id, generation, event['type'], head['activeTaskId'], event)
        head['producerGeneration'] = generation

    @staticmethod
    def _outbox(connection, project_id, generation, event_type, task_id, payload):
        event_id = digest({'type': event_type, 'project': project_id, 'generation': generation, 'taskId': task_id})
        connection.execute('''INSERT INTO m01_workflow_outbox
            (event_id,project_id,generation,event_type,task_id,payload) VALUES(%s,%s,%s,%s,%s,%s)''',
            (event_id, project_id, generation, event_type, task_id, Jsonb(payload)))

    @core.with_projection_scope
    def _mutate(self, project_id, body, kind, fields):
        self._project(project_id)
        body = self._body(body, fields)
        command_hash = digest({'format': core.SERIALIZATION, 'actorScope': 'LOCAL_OPERATOR',
                               'projectId': project_id, 'commandKind': kind, 'body': body})
        try:
            with self.connect() as connection:
                self._timeouts(connection)
                guard = self._guard(connection, lock=True)
                if kind == 'initialize':
                    connection.execute('''INSERT INTO m01_workflow_heads(project_id) VALUES(%s)
                        ON CONFLICT(project_id) DO NOTHING''', (project_id,))
                head = self._head(connection, project_id, lock=True)
                receipt = connection.execute('''SELECT command_sha256,receipt FROM m01_workflow_receipts
                    WHERE project_id=%s AND request_id=%s''', (project_id, body['requestId'])).fetchone()
                if receipt:
                    if receipt[0] != command_hash:
                        core.fail('REQUEST_KEY_CONFLICT', 'Request key is already bound to another command.', 409)
                    return {'replayed': True, 'receipt': receipt[1],
                            'workflow': self._view(connection, project_id, head, guard)}
                if guard['status'] != 'READY':
                    core.fail('RESTORE_NOT_READY', 'Shared restore reconciliation is required.', 503)
                previous_revision = head['revision']
                if kind == 'initialize':
                    if previous_revision is not None:
                        core.fail('WORKFLOW_ALREADY_INITIALIZED', 'Use explicit recheck to adopt another saved snapshot.', 409)
                    snapshot = self._snapshot(connection, project_id, body['snapshotId'])
                    payload = core.new_workflow(project_id, snapshot)
                    revision = 1
                else:
                    payload = self._payload(connection, project_id, previous_revision)
                    current_expected = core.expected(payload, previous_revision, head, guard)
                    core.check_expected(body['expected'], current_expected)
                    snapshot = self._snapshot(connection, project_id, payload['snapshotId'])
                    mark_basis = {'projectId': project_id, 'guard': guard, 'head': head, 'payload': payload,
                                  'snapshot': snapshot, 'revision': previous_revision}
                    trusted_projection = self.mark_store.projection_locked(connection, mark_basis)
                    revision = previous_revision + 1
                    if kind == 'context/draft':
                        payload = core.edit_workflow(project_id, payload, snapshot, body['changes'], body['requestId'], trusted_projection)
                    elif kind == 'context/apply':
                        payload = core.apply_context(payload, body['requestId'])
                        self._fence(connection, project_id, head, payload, snapshot, 'CONTEXT_APPLIED')
                    elif kind == 'selection/apply':
                        payload = core.apply_selection(payload, snapshot, body, trusted_projection)
                        self._fence(connection, project_id, head, payload, snapshot, 'SELECTION_APPLIED')
                    elif kind == 'recheck':
                        target = self._snapshot(connection, project_id, body['snapshotId'])
                        target_projection = self.mark_store.projection_locked(connection, mark_basis, target)
                        payload = core.recheck(project_id, payload, snapshot, target,
                            (trusted_projection, target_projection) if trusted_projection and target_projection else None)
                        snapshot = target
                    elif kind == 'activate':
                        # Reusing unchanged settings needs no second confirmation;
                        # this explicit source adoption still fences atomically.
                        adopted = core.adopt_reusable_context(payload, body['requestId'])
                        if adopted is not payload:
                            payload = adopted
                            self._fence(connection, project_id, head, payload, snapshot, 'REUSED_SOURCE_APPLIED')
                        mark_basis.update(payload=payload)
                        mark_state = self.mark_store.resolve_locked(connection, mark_basis)
                        blocked = core.blockers(payload, snapshot, head['appliedBasis'], trusted_mark_state=mark_state)
                        if blocked and payload['selection']['keptRowIds']:
                            core.fail('HANDOFF_BLOCKED', 'Resolve input workflow blockers before preparation.', 422, blockers=blocked)
                        if payload['selection']['keptRowIds']:
                            active = self._active(connection, project_id, head, guard)
                            if active and active['admissible'] and active['manifest']['snapshot']['id'] == payload['snapshotId'] and \
                                    active['manifest']['appliedContext']['version'] == payload['appliedContext']['appliedVersion'] and \
                                    active['manifest']['selection']['selectionDigest'] == payload['selection']['selectionDigest'] and \
                                    active['manifest'].get('markBinding') == mark_state['binding']:
                                revision = previous_revision
                            else:
                                task_id = 'm01-' + uuid4().hex
                                from .owned_scope import resolve_new_owned_scope
                                try:
                                    owned = resolve_new_owned_scope(connection, project_id, payload, snapshot,
                                        lambda: self.owned_policy_provider(project_id, payload)
                                        if self.owned_policy_provider else None)
                                except (ValueError, OSError) as error:
                                    core.fail(getattr(error, 'code', 'M01_OWNED_SCOPE_UNAVAILABLE'),
                                        'Verified ownership policy or receipt authority is unavailable.', 503)
                                self._adopt_mark_binding_locked(connection, project_id, head, mark_state, active)
                                # Append version before task to satisfy exact revision FK.
                                self._append(connection, project_id, revision, payload)
                                mark_basis['revision'] = revision
                                mark_state = self.mark_store.resolve_locked(connection, mark_basis, persist=True)
                                manifest = core.prepared_manifest(project_id, task_id, revision, payload, snapshot, head, guard,
                                    mark_state, trusted_projection, trusted_owned_scope=owned,
                                    cell_scope_format='M01_CELL_SCOPE_V1')
                                connection.execute('''INSERT INTO m01_prepared_tasks
                                    (project_id,task_id,task_revision,workflow_revision,manifest,manifest_sha256)
                                    VALUES(%s,%s,1,%s,%s,%s)''',
                                    (project_id, task_id, revision, Jsonb(manifest), digest(manifest)))
                                self._outbox(connection, project_id, head['producerGeneration'],
                                    'M01_PREPARED_TASK_AVAILABLE', task_id, {
                                        'format': 'M01_PREPARED_TASK_EVENT_V1', 'type': 'M01_PREPARED_TASK_AVAILABLE',
                                        'projectId': project_id, 'taskId': task_id, 'workflowRevision': revision,
                                        'generation': head['producerGeneration'], 'manifestSha256': digest(manifest),
                                        'restoreGeneration': guard['restoreGeneration'], 'dispatchAuthorized': False})
                                head['activeTaskId'] = task_id
                        else:
                            # No task and no collection/outbox dispatch for zero rows.
                            head['activeTaskId'] = None
                if kind != 'activate' or not payload['selection']['keptRowIds']:
                    self._append(connection, project_id, revision, payload)
                if kind in {'context/apply', 'selection/apply'}:
                    mark_basis = {'projectId': project_id, 'guard': guard, 'head': head, 'payload': payload,
                                  'snapshot': snapshot, 'revision': revision}
                    _, mark_changed, _ = self.mark_store.ensure_plans_locked(connection, mark_basis)
                    if mark_changed:
                        self.mark_store._bump(connection, mark_basis)
                updated = connection.execute('''UPDATE m01_workflow_heads SET revision=%s,active_task_id=%s,
                    producer_generation=%s,applied_basis=%s WHERE project_id=%s AND revision IS NOT DISTINCT FROM %s''',
                    (revision, head['activeTaskId'], head['producerGeneration'], Jsonb(head['appliedBasis']),
                     project_id, previous_revision))
                if updated.rowcount != 1:
                    core.fail('STALE_BASIS', 'Workflow changed concurrently.', 409)
                head['revision'] = revision
                receipt = {'format': 'M01_WORKFLOW_RECEIPT_V1', 'projectId': project_id,
                    'requestId': body['requestId'], 'commandKind': kind, 'commandSha256': command_hash,
                    'actorScope': 'LOCAL_OPERATOR', 'workflowRevision': revision,
                    'taskId': head['activeTaskId'], 'producerGeneration': head['producerGeneration'],
                    'restoreGeneration': guard['restoreGeneration'], 'markRevision': head['markRevision']}
                connection.execute('''INSERT INTO m01_workflow_receipts
                    (project_id,request_id,command_kind,command_sha256,receipt) VALUES(%s,%s,%s,%s,%s)''',
                    (project_id, body['requestId'], kind, command_hash, Jsonb(receipt)))
                return {'replayed': False, 'receipt': receipt,
                        'workflow': self._view(connection, project_id, head, guard, payload)}
        except ContextCardError as error:
            core.fail('INVALID_CONTEXT', str(error))
        except SelectionError as error:
            core.fail(error.code, str(error), 409 if error.code.startswith('STALE') else 422)

    def initialize_workflow(self, project_id, body):
        return self._mutate(project_id, body, 'initialize', {'requestId', 'snapshotId'})

    def edit_context(self, project_id, body):
        return self._mutate(project_id, body, 'context/draft', {'requestId', 'expected', 'changes'})

    def apply_context(self, project_id, body):
        return self._mutate(project_id, body, 'context/apply', {'requestId', 'expected'})

    def apply_selection(self, project_id, body):
        return self._mutate(project_id, body, 'selection/apply', {'requestId', 'expected', 'command', 'previewDigest'})

    def recheck_workflow(self, project_id, body):
        return self._mutate(project_id, body, 'recheck', {'requestId', 'expected', 'snapshotId'})

    def activate_prepared_task(self, project_id, body):
        return self._mutate(project_id, body, 'activate', {'requestId', 'expected'})

    @core.with_projection_scope
    def preview_selection(self, project_id, body):
        self._project(project_id)
        body = self._body(body, {'requestId', 'expected', 'command'})
        try:
            with self.connect() as connection:
                self._timeouts(connection)
                guard = self._guard(connection, lock=True)
                head = self._head(connection, project_id, lock=True)
                if guard['status'] != 'READY':
                    core.fail('RESTORE_NOT_READY', 'Shared restore reconciliation is required.', 503)
                payload = self._payload(connection, project_id, head['revision'])
                current = core.expected(payload, head['revision'], head, guard)
                core.check_expected(body['expected'], current)
                snapshot = self._snapshot(connection, project_id, payload['snapshotId'])
                mark_basis = {'projectId': project_id, 'guard': guard, 'head': head, 'payload': payload,
                              'snapshot': snapshot, 'revision': head['revision']}
                return {**core.selection_preview(payload, snapshot, body,
                    self.mark_store.projection_locked(connection, mark_basis)), 'expected': current}
        except SelectionError as error:
            core.fail(error.code, str(error), 409 if error.code.startswith('STALE') else 422)
