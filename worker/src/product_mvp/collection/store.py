"""Transactional M02 authority. External work never runs in SQL transactions."""
from __future__ import annotations

from datetime import datetime
import re
from uuid import UUID, uuid4
import psycopg
from psycopg.types.json import Jsonb

from product_mvp.inputs.intake.workflow import WorkflowError
from product_mvp.inputs.intake.marks import MarkError
from . import contracts as c
from .admission import build_request
from .authority import CollectionAuthority
from .producer import M01ProducerReader
from .status import gate, project_status
from .validation import validate_prepared


class PostgresCollectionStore:
    def __init__(self, database_url, *, connection_factory=None, producer_reader=None,
                 authority=None, fixture_backend=None):
        self.connect = connection_factory or (lambda: psycopg.connect(database_url, connect_timeout=5))
        self.producer = producer_reader or M01ProducerReader()
        self.authority = authority or CollectionAuthority()
        if fixture_backend is not None:
            from .execution import SyntheticFixtureBackend
            if type(fixture_backend) is not SyntheticFixtureBackend:
                raise TypeError('Only the fixed synthetic fixture backend may be constructor-injected')
        self.fixture_backend = fixture_backend

    def _gate(self, *args, **kwargs):
        return gate(*args, **kwargs)

    def _build_request(self, *args, **kwargs):
        kwargs.pop('connection', None)
        return build_request(*args, **kwargs)

    def _before_new_admission(self, connection, project_id, resolved):
        """Production subclasses may add deny-only checks after existing guards."""

    def _initial_work_state(self, request, work):
        enabled = self.fixture_backend is not None and work['materialClass'] != 'UNMAPPED'
        return ('QUEUED', 'SYNTHETIC_FIXTURE_ONLY') if enabled else ('WAITING_DEPENDENCY', work['reason'])

    def _lock(self, connection, project_id):
        c.project(project_id)
        connection.execute("SET LOCAL lock_timeout='5s'")
        connection.execute("SET LOCAL statement_timeout='30s'")
        guard, producer_head = self.producer.lock(connection, project_id)
        try:
            authority = self.authority.read_locked(connection, project_id)
        except c.CollectionError as error:
            # Historical replay remains readable when current configuration is
            # unavailable. This explicit failed diagnostic is never executable.
            authority = {'configurationRevision': 0, 'grantRevision': 0, 'refs': {}, 'bodies': {},
                'grantRefs': [], 'status': 'UNAVAILABLE', 'diagnosticCode': error.code}
        row = connection.execute('''SELECT revision,active_request_id,active_request_version,producer_generation
            FROM m02_collection_heads WHERE project_id=%s FOR UPDATE''', (project_id,)).fetchone()
        if not row: c.fail('COLLECTION_NOT_INITIALIZED', 'Collection installation defaults are missing.', 503)
        head = {'revision': row[0], 'requestId': str(row[1]) if row[1] else None,
                'requestVersion': row[2], 'producerGeneration': row[3]}
        now = connection.execute('SELECT clock_timestamp()').fetchone()[0].isoformat()
        return guard, producer_head, authority, head, now

    def _resolve(self, connection, project_id, task_id, guard, producer_head):
        try:
            resolved = self.producer.resolve(connection, project_id, task_id, guard, producer_head)
            resolved['head'] = producer_head
            return resolved, []
        except (c.CollectionError, WorkflowError, MarkError) as error:
            # These are input/reference/producer diagnostics, not SQL failures.
            # A missing installation hook remains retryable infrastructure.
            if error.code.endswith('UNAVAILABLE'):
                raise
            return {'task': None, 'head': producer_head, 'marksVerified': False}, [
                {'path': 'preparedTask', 'code': error.code}]

    @staticmethod
    def _expected(producer_head, authority, head, guard):
        basis = producer_head.get('appliedBasis') or {}
        selection = basis.get('selection') or {}
        return {'activeTaskId': producer_head['activeTaskId'],
            'producerGeneration': producer_head['producerGeneration'], 'restoreGeneration': guard['restoreGeneration'],
            'snapshotId': basis.get('snapshotId'), 'snapshotHash': basis.get('snapshotDigest'),
            'appliedContextVersion': basis.get('contextVersion'), 'selectionVersion': selection.get('selectionVersion'),
            'selectionDigest': selection.get('selectionDigest'), 'columnPolicyHash': basis.get('policyHash'),
            'rulesHash': basis.get('rulesHash'), 'markRevision': producer_head.get('markRevision', 0),
            'collectionHeadRevision': head['revision'], 'configurationRevision': authority['configurationRevision'],
            'grantRevision': authority['grantRevision']}

    @staticmethod
    def _request(connection, project_id, request_id, version):
        row = connection.execute('''SELECT body,fingerprint FROM m02_collection_requests
            WHERE project_id=%s AND request_id=%s AND request_version=%s''',
            (project_id, request_id, version)).fetchone()
        if not row: c.fail('REQUEST_NOT_FOUND', 'Collection request not found in project.', 404)
        if c.digest({key: value for key, value in row[0].items() if key != 'fingerprint'}) != row[1] or row[0].get('fingerprint') != row[1]:
            c.fail('CORRUPT_REQUEST', 'Immutable request integrity check failed.', 503)
        return row[0]

    @staticmethod
    def _counts(connection, project_id, request):
        if not request: return {}
        return dict(connection.execute('''SELECT state,count(*) FROM m02_work_items
            WHERE project_id=%s AND request_id=%s AND request_version=%s GROUP BY state''',
            (project_id, request['requestId'], request['requestVersion'])).fetchall())

    @staticmethod
    def _waiting_reasons(connection, project_id, request):
        if not request: return []
        # Diagnostic codes only: never expose exception messages or private work bodies.
        records = connection.execute("""SELECT
                CASE WHEN reason ~ '^[A-Z][A-Z0-9_]{0,127}$' THEN reason
                    ELSE 'WORK_REASON_UNAVAILABLE' END AS reason_code,count(*)
            FROM m02_work_items
            WHERE project_id=%s AND request_id=%s AND request_version=%s
                AND state IN ('WAITING_DEPENDENCY','WAITING_RETRY','RECONCILIATION_REQUIRED')
            GROUP BY reason_code ORDER BY reason_code""",
            (project_id, request['requestId'], request['requestVersion'])).fetchall()
        return [{'reasonCode': code, 'workCount': count} for code, count in records]

    @staticmethod
    def _waiting_retries(connection, project_id, request):
        records = connection.execute('''SELECT w.work_id,w.reason,h.body,h.body_sha256,e.body,e.body_sha256
            FROM m02_work_items w
            LEFT JOIN m02_acquisition_heads h USING(project_id,request_id,request_version,work_id)
            LEFT JOIN m02_acquisition_events e
              ON (e.project_id,e.request_id,e.request_version,e.work_id,e.sequence)=
                 (h.project_id,h.request_id,h.request_version,h.work_id,h.sequence)
            WHERE w.project_id=%s AND w.request_id=%s AND w.request_version=%s AND w.state='WAITING_RETRY'
            ORDER BY w.work_id''', (project_id, request['requestId'], request['requestVersion'])).fetchall()
        retries = []
        for work, reason, head, head_sha, event, event_sha in records:
            try:
                if (head != event or head_sha != event_sha or c.digest(head) != head_sha
                        or head['state'] != 'WAITING_RETRY'):
                    raise ValueError()
                due = datetime.fromisoformat(head['dueAt'])
                ordinal = head['decision']['nextAttemptOrdinal']
                if due.utcoffset() is None or not c.strict_integer(ordinal, 2, 3):
                    raise ValueError()
                code = head['decision']['code']
                if code != reason or not re.fullmatch(r'[A-Z][A-Z0-9_]{0,127}', code):
                    raise ValueError()
            except (KeyError, TypeError, ValueError):
                c.fail('CORRUPT_ACQUISITION', 'Scheduled retry lacks verified current attempt evidence.', 503)
            retries.append({'workId': work, 'reasonCode': code,
                            'dueAt': due.isoformat(), 'nextAttemptOrdinal': ordinal})
        return retries

    def _projection(self, connection, project_id, locked, request=None, resolved=None):
        guard, producer_head, authority, head, now = locked
        if resolved is None:
            target = request['preparedTaskRef']['taskId'] if request else producer_head['activeTaskId']
            try:
                resolved, defects = self._resolve(connection, project_id, target, guard, producer_head)
            except (c.CollectionError, WorkflowError, MarkError) as error:
                resolved = {'task': None, 'head': producer_head, 'marksVerified': False,
                            'diagnosticCode': error.code}
        current_gate = self._gate(resolved, authority, guard, now, request,
            fixture_enabled=self.fixture_backend is not None,
            active=not request or (head['requestId'], head['requestVersion']) == (request['requestId'], request['requestVersion']))
        status = project_status(request, self._counts(connection, project_id, request), current_gate)
        status.update(manufacturer=request.get('manufacturer') if request else None,
                      waitingReasons=self._waiting_reasons(connection, project_id, request))
        if status['workStates'].get('WAITING_RETRY'):
            status['waitingRetries'] = self._waiting_retries(connection, project_id, request)
        return {'currentStatus': status, 'currentGate': current_gate,
            'expected': self._expected(producer_head, authority, head, guard)}

    def read_project(self, project_id):
        with self.connect() as connection:
            locked = self._lock(connection, project_id)
            head = locked[3]
            request = self._request(connection, project_id, head['requestId'], head['requestVersion']) if head['requestId'] else None
            resolved, _ = self._resolve(connection, project_id, locked[1]['activeTaskId'], locked[0], locked[1])
            task = resolved.get('task')
            projection = self._projection(connection, project_id, locked, request, resolved)
            candidate_gate = self._gate(resolved, locked[2], locked[0], locked[4],
                                  fixture_enabled=self.fixture_backend is not None)
            can_admit = bool(task and candidate_gate['admissionAllowed'] and not
                (request and request['preparedTaskRef']['taskId'] == task['taskId']))
            summary = ({key: request[key] for key in ('requestId', 'requestVersion', 'fingerprint',
                'preparedTaskRef', 'createdAt', 'reason')} | {'rowCount': len(request['rows']),
                    'mappingGapCount': len(request['mappingGaps'])}) if request else None
            return {'projectId': project_id, 'activeRequest': summary,
                'preparedTask': ({key: task[key] for key in ('taskId', 'taskRevision', 'manifestSha256')} if task else None),
                'capabilities': {'canAdmit': can_admit, 'canExecute': False,
                    'reasonCodes': ([] if can_admit else ['ALREADY_ADMITTED'] if request and task and
                        request['preparedTaskRef']['taskId'] == task['taskId'] else candidate_gate['reasonCodes']),
                    'productionExecution': False, 'productionPublication': False,
                    'fixtureExecution': self.fixture_backend is not None}, **projection}

    def get_request(self, project_id, request_id, request_version):
        try: request_id = str(UUID(request_id))
        except (ValueError, TypeError): c.fail('INVALID_REQUEST_REF', 'Expected UUID request identity.')
        if not c.strict_integer(request_version, 1): c.fail('INVALID_REQUEST_REF', 'Expected positive version.')
        with self.connect() as connection:
            locked = self._lock(connection, project_id)
            request = self._request(connection, project_id, request_id, request_version)
            return {'request': request, **self._projection(connection, project_id, locked, request)}

    @staticmethod
    def _event(connection, project_id, request, kind, body, *, work_id=None, event_id=None):
        event_id = event_id or str(uuid4())
        old = connection.execute('SELECT body_sha256,body FROM m02_work_events WHERE project_id=%s AND event_id=%s',
                                 (project_id, event_id)).fetchone()
        if old:
            if old[0] != c.digest(body): c.fail('EVENT_KEY_CONFLICT', 'Event key already has different content.', 409)
            return old[1]
        sequence = connection.execute('''SELECT COALESCE(max(sequence),0)+1 FROM m02_work_events
            WHERE project_id=%s AND request_id=%s AND request_version=%s''',
            (project_id, request['requestId'], request['requestVersion'])).fetchone()[0]
        connection.execute('''INSERT INTO m02_work_events
            (project_id,request_id,request_version,event_id,sequence,work_id,kind,body,body_sha256)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)''', (project_id, request['requestId'], request['requestVersion'],
            event_id, sequence, work_id, kind, Jsonb(body), c.digest(body)))
        return body

    def admit_prepared(self, project_id, body, actor='LOCAL_OPERATOR'):
        c.project(project_id)
        if actor != 'LOCAL_OPERATOR': c.fail('ACTOR_FORBIDDEN', 'Local operator capability required.', 403)
        body = c.command(body)
        command_hash = c.digest({'serialization': c.SERIALIZATION, 'projectId': project_id,
                                 'actorScope': actor, 'command': body})
        with self.connect() as connection:
            locked = self._lock(connection, project_id)
            guard, producer_head, authority, head, now = locked
            previous = connection.execute('''SELECT command_sha256,body,body_sha256 FROM m02_admission_receipts
                WHERE project_id=%s AND command_id=%s''', (project_id, body['commandId'])).fetchone()
            if previous:
                if previous[0] != command_hash: c.fail('COMMAND_KEY_CONFLICT', 'Command key already bound to different content.', 409)
                if c.digest(previous[1]) != previous[2]: c.fail('CORRUPT_RECEIPT', 'Receipt integrity failed.', 503)
                ref = previous[1].get('requestRef')
                request = self._request(connection, project_id, ref['requestId'], ref['requestVersion']) if ref else None
                return {'replayed': True, 'receipt': previous[1], **self._projection(connection, project_id, locked, request)}
            if authority['status'] == 'UNAVAILABLE':
                c.fail(authority['diagnosticCode'], 'Trusted collection configuration is unavailable.', 503)
            if guard['status'] != 'READY': c.fail('RESTORE_NOT_READY', 'Restore reconciliation required.', 503)
            current = self._expected(producer_head, authority, head, guard)
            if body['expected'] != current or any(type(body['expected'][key]) is not type(current[key]) for key in c.EXPECTED_KEYS):
                c.fail('STALE_BASIS', 'Collection basis changed; reload the current view.', 409, currentExpected=current)
            resolved, defects = self._resolve(connection, project_id, body['preparedTask']['taskId'], guard, producer_head)
            task = resolved.get('task')
            if task:
                if any(body['preparedTask'][key] != task[key] or type(body['preparedTask'][key]) is not type(task[key])
                       for key in body['preparedTask']):
                    defects.append({'path': 'preparedTask', 'code': 'TASK_REFERENCE_MISMATCH'})
                defects.extend(validate_prepared(project_id, resolved))
            current_gate = self._gate(resolved, authority, guard, now, fixture_enabled=self.fixture_backend is not None)
            if not current_gate['admissionAllowed']:
                defects.extend({'path': 'currentGate', 'code': reason} for reason in current_gate['reasonCodes']
                               if reason not in {'EXECUTOR_DISABLED', 'PRODUCTION_RESOURCE_LEDGER_UNAVAILABLE'})
            request = plan = None
            disposition = 'REJECTED' if defects else 'NO_ROWS' if not task['manifest']['rows'] else 'ACCEPTED'
            if disposition == 'ACCEPTED':
                if connection.execute('''SELECT 1 FROM m02_collection_requests WHERE project_id=%s AND m01_task_id=%s''',
                                      (project_id, task['taskId'])).fetchone():
                    c.fail('ALREADY_ADMITTED', 'This prepared task already has a collection request. A new collection needs an explicit future version command.', 409)
                self._before_new_admission(connection, project_id, resolved)
                predecessor = ({'requestId': head['requestId'], 'requestVersion': head['requestVersion']} if head['requestId'] else None)
                request, plan = self._build_request(project_id, resolved, authority, now, predecessor=predecessor,
                                              fixture_mode=self.fixture_backend is not None, connection=connection)
                self._insert_request(connection, project_id, request, plan)
                changed = connection.execute('''UPDATE m02_collection_heads SET revision=revision+1,
                    active_request_id=%s,active_request_version=%s,producer_generation=producer_generation+1
                    WHERE project_id=%s AND revision=%s''',
                    (request['requestId'], request['requestVersion'], project_id, head['revision']))
                if changed.rowcount != 1: c.fail('STALE_BASIS', 'Collection head changed.', 409)
                head.update(revision=head['revision']+1, requestId=request['requestId'], requestVersion=1)
            receipt = {'format': 'M02_ADMISSION_RECEIPT_V1', 'serialization': c.SERIALIZATION,
                'receiptId': str(uuid4()), 'commandId': body['commandId'], 'commandHash': command_hash,
                'projectId': project_id, 'actorScope': actor, 'disposition': disposition, 'defects': defects,
                'preparedTaskRef': body['preparedTask'], 'createdAt': now,
                'requestRef': ({'requestId': request['requestId'], 'requestVersion': request['requestVersion'],
                                'fingerprint': request['fingerprint']} if request else None)}
            connection.execute('''INSERT INTO m02_admission_receipts
                (project_id,command_id,command_sha256,disposition,request_id,request_version,body,body_sha256)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s)''', (project_id, body['commandId'], command_hash, disposition,
                request['requestId'] if request else None, request['requestVersion'] if request else None,
                Jsonb(receipt), c.digest(receipt)))
            return {'replayed': False, 'receipt': receipt, **self._projection(connection, project_id, locked, request, resolved)}

    def _insert_request(self, connection, project_id, request, plan):
        ref = request['preparedTaskRef']
        connection.execute('''INSERT INTO m02_collection_requests
            (project_id,request_id,request_version,m01_task_id,workflow_revision,body,fingerprint,deadline_at)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s::timestamptz+interval '24 hours')''',
            (project_id, request['requestId'], request['requestVersion'], ref['taskId'], ref['workflowRevision'],
             Jsonb(request), request['fingerprint'], request['createdAt']))
        with connection.cursor() as cursor:
            cursor.executemany('''INSERT INTO m02_collection_rows
                (project_id,request_id,request_version,row_id,ordinal,snapshot_id,part_text,body,body_sha256)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)''', [(project_id, request['requestId'], 1, row['rowId'],
                    row['ordinal'], row['snapshotId'], row['partText'], Jsonb(row), c.digest(row)) for row in request['rows']])
        connection.execute('''INSERT INTO m02_plan_versions
            (project_id,request_id,request_version,plan_revision,body,body_sha256) VALUES(%s,%s,1,1,%s,%s)''',
            (project_id, request['requestId'], Jsonb(plan), c.digest(plan)))
        with connection.cursor() as cursor:
            cursor.executemany('''INSERT INTO m02_work_items
                (project_id,request_id,request_version,work_id,row_id,plan_revision,body,state,reason,deadline_at)
                VALUES(%s,%s,1,%s,%s,1,%s,%s,%s,%s::timestamptz+interval '24 hours')''', [
                (project_id, request['requestId'], work['workId'], work['rowId'], Jsonb(work),
                 *self._initial_work_state(request, work),
                 request['createdAt']) for work in plan['work']])
        self._event(connection, project_id, request, 'ADMITTED', {'requestFingerprint': request['fingerprint'],
            'planRevision': 1, 'rowCount': len(request['rows']), 'workCount': len(plan['work'])})

    def consume_prepared_event(self, event_id):
        if not c.sha256(event_id): c.fail('INVALID_EVENT_ID', 'Expected authoritative event ID.')
        with self.connect() as connection:
            # Unlocked candidate discovery does not establish authority.
            candidate = connection.execute('SELECT project_id FROM m01_workflow_outbox WHERE event_id=%s', (event_id,)).fetchone()
            if not candidate: c.fail('EVENT_NOT_FOUND', 'Producer event not found.', 404)
            project_id = candidate[0]
            locked = self._lock(connection, project_id)
            guard, producer_head, authority, head, now = locked
            event = connection.execute('''SELECT event_type,task_id,generation,payload FROM m01_workflow_outbox
                WHERE event_id=%s FOR SHARE''', (event_id,)).fetchone()
            payload_hash = c.digest(event[3])
            previous = connection.execute('''SELECT payload_sha256,receipt FROM m02_prepared_inbox
                WHERE consumer_name='M02_AVAILABILITY_V1' AND event_id=%s''', (event_id,)).fetchone()
            if previous:
                if previous[0] != payload_hash: c.fail('EVENT_CONTENT_CONFLICT', 'Producer event content changed.', 409)
                return previous[1]
            resolved, defects = self._resolve(connection, project_id, event[1], guard, producer_head)
            task = resolved.get('task')
            expected = {'format': 'M01_PREPARED_TASK_EVENT_V1', 'type': 'M01_PREPARED_TASK_AVAILABLE',
                'projectId': project_id, 'taskId': event[1], 'workflowRevision': task['workflowRevision'] if task else None,
                'generation': event[2], 'manifestSha256': task['manifestSha256'] if task else None,
                'restoreGeneration': task['manifest']['restoreGeneration'] if task else None, 'dispatchAuthorized': False}
            if (event[0] != 'M01_PREPARED_TASK_AVAILABLE' or payload_hash != c.digest(expected) or
                    task and event[2] != task['manifest']['dependencyGeneration']):
                defects.append({'path': 'event', 'code': 'INVALID_REFERENCE'})
            if task:
                # Delivery evidence remains valid when a previously verified
                # prerequisite is now stale/quarantined. Availability records
                # that state separately from malformed stored references.
                defects.extend(d for d in validate_prepared(project_id, resolved)
                               if d['code'] != 'REQUIRED_MARKS_NOT_VERIFIED')
            state = ('INVALID_REFERENCE' if defects else 'RESTORE_BLOCKED' if guard['status'] != 'READY' or
                task['manifest']['restoreGeneration'] != guard['restoreGeneration'] else
                'AVAILABLE' if task['taskId'] == producer_head['activeTaskId'] and task['admissible'] else 'STALE')
            receipt = {'format': 'M02_PREPARED_AVAILABILITY_RECEIPT_V1', 'receiptId': str(uuid4()),
                'eventId': event_id, 'payloadSha256': payload_hash, 'projectId': project_id, 'taskId': event[1],
                'availability': state, 'defects': defects, 'createdAt': now, 'dispatchAuthorized': False}
            connection.execute('''INSERT INTO m02_prepared_inbox
                (consumer_name,event_id,project_id,task_id,payload_sha256,receipt) VALUES('M02_AVAILABILITY_V1',%s,%s,%s,%s,%s)''',
                (event_id, project_id if task else None, task['taskId'] if task else None, payload_hash, Jsonb(receipt)))
            return receipt

    # No external backend or package publisher is registered by this release.
    def publish_revision(self, *args, **kwargs):
        c.fail('PRODUCTION_PUBLICATION_DISABLED', 'Resource ledger and immutable package closure are not implemented.', 503)

    def claim_next(self, project_id, worker_identity, executor_capabilities=None):
        from .execution import claim_next
        return claim_next(self, project_id, worker_identity, executor_capabilities)

    def heartbeat(self, claim, expected_work_revision):
        from .execution import heartbeat
        return heartbeat(self, claim, expected_work_revision)

    def checkpoint(self, claim, checkpoint_id, body_hash, artifact_refs, resource_actuals):
        from .execution import checkpoint
        return checkpoint(self, claim, checkpoint_id, body_hash, artifact_refs, resource_actuals)

    def commit_result(self, claim, result_id, immutable_result):
        from .execution import commit_result
        return commit_result(self, claim, result_id, immutable_result)

    def reconcile_expired_attempt(self, claim, isolation_evidence):
        from .execution import reconcile_expired_attempt
        return reconcile_expired_attempt(self, claim, isolation_evidence)
