"""Durable fenced attempts for a fixed synthetic fixture only.

There is no network, subprocess, dynamic import, arbitrary path or provider
selection here. The test profile is 30s lease, 10s heartbeat, 3 attempts and
5s maximum synthetic action. Production limits are not certified by this test.
"""
from __future__ import annotations

import hashlib
from uuid import UUID, uuid4
from .contracts import bounded_json, digest, fail

SOURCE_HASH = hashlib.sha256(b'M02 synthetic source fixture v1').hexdigest()
DERIVED_HASH = hashlib.sha256(b'M02 synthetic structure fixture v1').hexdigest()


class SyntheticFixtureBackend:
    """Fixed test setup injection; never selected through request JSON."""
    def result(self, claim):
        return {'format': 'M02_SYNTHETIC_RESULT_V1', 'namespace': 'SYNTHETIC_TEST_ONLY',
            'requestFingerprint': claim['requestFingerprint'], 'workId': claim['workId'],
            'attemptId': claim['attemptId'], 'assignmentGeneration': claim['assignmentGeneration'],
            'artifactRefs': [{'kind': 'SYNTHETIC_SOURCE', 'sha256': SOURCE_HASH, 'byteLength': 31},
                             {'kind': 'SYNTHETIC_STRUCTURE', 'sha256': DERIVED_HASH, 'byteLength': 34}],
            'progress': {'pages': [1], 'regions': ['fixture-region-1'], 'structure': ['fixture-table-1'],
                         'cellLineage': [{'cell': 'fixture-cell-1', 'sourceSha256': SOURCE_HASH,
                                          'derivedSha256': DERIVED_HASH, 'region': 'fixture-region-1'}]},
            'losses': ['SYNTHETIC_NOT_PRODUCT_EVIDENCE'],
            'resourceActuals': {'networkRequests': 0, 'paidCalls': 0, 'externalProcesses': 0},
            'productionPackageEligible': False}


def _enabled(store):
    if type(store.fixture_backend) is not SyntheticFixtureBackend:
        fail('EXECUTOR_DISABLED', 'No production executor is registered.', 503)


def _uuid(value):
    try: return str(UUID(value))
    except (ValueError, TypeError, AttributeError): fail('INVALID_EVENT_ID', 'Expected UUID event identity.')


def _identity(claim):
    return {key: claim[key] for key in ('projectId', 'requestId', 'requestVersion', 'requestFingerprint',
        'planRevision', 'compatibilityDigest', 'workId', 'attemptId', 'assignmentGeneration', 'workerIdentity')}


def _load(store, connection, claim):
    locked = store._lock(connection, claim['projectId'])
    request = store._request(connection, claim['projectId'], claim['requestId'], claim['requestVersion'])
    projection = store._projection(connection, claim['projectId'], locked, request)
    row = connection.execute('''SELECT state,revision,assignment_generation,worker_identity,attempt_id,
        lease_expires_at>clock_timestamp(),attempt_count,deadline_at>clock_timestamp(),body,plan_revision,
        first_started_at+interval '30 minutes'>clock_timestamp()
        FROM m02_work_items WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s FOR UPDATE''',
        (claim['projectId'], claim['requestId'], claim['requestVersion'], claim['workId'])).fetchone()
    if not row: fail('WORK_NOT_FOUND', 'Claim work does not exist.', 404)
    plan = connection.execute('''SELECT body,body_sha256 FROM m02_plan_versions
        WHERE project_id=%s AND request_id=%s AND request_version=%s AND plan_revision=%s''',
        (claim['projectId'], claim['requestId'], claim['requestVersion'], row[9])).fetchone()
    if not plan or digest(plan[0]) != plan[1]: fail('CORRUPT_PLAN', 'Plan integrity failed.', 503)
    if not any(work == row[8] and work['workId'] == claim['workId'] for work in plan[0]['work']):
        fail('CORRUPT_WORK_BINDING', 'Work scope is not retained by its immutable plan.', 503)
    matches = (row[0] == 'RUNNING' and row[1] == claim['workRevision'] and row[2] == claim['assignmentGeneration']
        and row[3] == claim['workerIdentity'] and str(row[4]) == claim['attemptId'] and row[5] and row[7] and row[10]
        and request['fingerprint'] == claim['requestFingerprint'] and row[9] == claim['planRevision']
        and plan[0]['compatibilityDigest'] == claim['compatibilityDigest'] and projection['currentGate']['allowed'])
    return locked, request, projection, row, bool(matches)


def _where(claim):
    return (claim['projectId'], claim['requestId'], claim['requestVersion'], claim['workId'],
            claim['workRevision'], claim['workerIdentity'], claim['assignmentGeneration'], claim['attemptId'])


FENCE = ''' WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s
    AND revision=%s AND worker_identity=%s AND assignment_generation=%s AND attempt_id=%s AND state='RUNNING' '''


def _stop_expired_queued(store, connection, project_id, request):
    stopped = connection.execute('''UPDATE m02_work_items SET state='STOPPED_LIMIT',revision=revision+1,
        reason=CASE WHEN deadline_at<=clock_timestamp() THEN 'REQUEST_DEADLINE_EXCEEDED'
                    WHEN first_started_at+interval '30 minutes'<=clock_timestamp() THEN 'ROW_DEADLINE_EXCEEDED'
                    ELSE 'ATTEMPT_LIMIT_EXCEEDED' END
        WHERE project_id=%s AND request_id=%s AND request_version=%s AND state='QUEUED'
        AND (deadline_at<=clock_timestamp() OR first_started_at+interval '30 minutes'<=clock_timestamp()
             OR attempt_count>=3) RETURNING work_id,reason,revision,attempt_count,assignment_generation''',
        (project_id, request['requestId'], request['requestVersion'])).fetchall()
    for work_id, reason, revision, attempts, generation in stopped:
        store._event(connection, project_id, request, 'FIXTURE_WORK_STOPPED_LIMIT',
            {'reason': reason, 'workRevision': revision, 'attemptCount': attempts,
             'assignmentGeneration': generation}, work_id=work_id)


def claim_next(store, project_id, worker_identity, executor_capabilities=None):
    _enabled(store)
    if (not isinstance(worker_identity, str) or not 1 <= len(worker_identity) <= 128
            or executor_capabilities not in (None, ['SYNTHETIC_TEST_ONLY'])):
        fail('INVALID_WORKER', 'Only the fixed synthetic test capability is available.')
    with store.connect() as connection:
        locked = store._lock(connection, project_id)
        head = locked[3]
        if not head['requestId']: return None
        request = store._request(connection, project_id, head['requestId'], head['requestVersion'])
        projection = store._projection(connection, project_id, locked, request)
        # Expired work may be closed under its still-current authority; a
        # deadline never authorizes a new action. Other gate failures block.
        if any(reason != 'REQUEST_DEADLINE_EXCEEDED' for reason in projection['currentGate']['reasonCodes']):
            return None
        # Expiry requires positive fixture isolation before another assignment.
        expired = connection.execute('''UPDATE m02_work_items SET state='RECONCILIATION_REQUIRED',
            reason='LEASE_EXPIRED',revision=revision+1 WHERE project_id=%s AND request_id=%s AND request_version=%s
            AND state='RUNNING' AND (lease_expires_at<=clock_timestamp() OR deadline_at<=clock_timestamp()
              OR first_started_at+interval '30 minutes'<=clock_timestamp()) RETURNING work_id,attempt_id,assignment_generation''',
            (project_id, request['requestId'], request['requestVersion'])).fetchall()
        for work_id, attempt_id, generation in expired:
            store._event(connection, project_id, request, 'LEASE_EXPIRED',
                {'attemptId': str(attempt_id), 'assignmentGeneration': generation, 'unknownExternalResources': False}, work_id=work_id)
        _stop_expired_queued(store, connection, project_id, request)
        if not projection['currentGate']['allowed']: return None
        work = connection.execute('''SELECT work_id,revision,assignment_generation,attempt_count,body,plan_revision
            FROM m02_work_items WHERE project_id=%s AND request_id=%s AND request_version=%s
            AND state='QUEUED' AND not_before<=clock_timestamp() AND deadline_at>clock_timestamp()
            AND (first_started_at IS NULL OR first_started_at+interval '30 minutes'>clock_timestamp())
            AND attempt_count<3 ORDER BY work_id FOR UPDATE SKIP LOCKED''',
            (project_id, request['requestId'], request['requestVersion'])).fetchone()
        if not work: return None
        plan = connection.execute('''SELECT body,body_sha256 FROM m02_plan_versions WHERE project_id=%s
            AND request_id=%s AND request_version=%s AND plan_revision=%s''',
            (project_id, request['requestId'], request['requestVersion'], work[5])).fetchone()
        if not plan or digest(plan[0]) != plan[1]: fail('CORRUPT_PLAN', 'Plan integrity failed.', 503)
        if not any(item == work[4] and item['workId'] == work[0] for item in plan[0]['work']):
            fail('CORRUPT_WORK_BINDING', 'Work scope is not retained by its immutable plan.', 503)
        attempt_id = str(uuid4())
        updated = connection.execute('''UPDATE m02_work_items SET state='RUNNING',reason='SYNTHETIC_FIXTURE_ONLY',
            revision=revision+1,assignment_generation=assignment_generation+1,attempt_count=attempt_count+1,
            worker_identity=%s,attempt_id=%s,lease_expires_at=clock_timestamp()+interval '30 seconds',
            first_started_at=COALESCE(first_started_at,clock_timestamp())
            WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s AND revision=%s AND state='QUEUED'
            AND deadline_at>clock_timestamp() AND attempt_count<3 AND not_before<=clock_timestamp()
            AND (first_started_at IS NULL OR first_started_at+interval '30 minutes'>clock_timestamp())
            RETURNING revision,assignment_generation,lease_expires_at,deadline_at,attempt_count''',
            (worker_identity, attempt_id, project_id, request['requestId'], request['requestVersion'], work[0], work[1])).fetchone()
        if not updated:
            _stop_expired_queued(store, connection, project_id, request)
            return None
        claim = {'format': 'M02_FIXTURE_CLAIM_V1', 'projectId': project_id, 'requestId': request['requestId'],
            'requestVersion': request['requestVersion'], 'requestFingerprint': request['fingerprint'],
            'planRevision': work[5], 'compatibilityDigest': plan[0]['compatibilityDigest'], 'workId': work[0],
            'workScope': work[4], 'workRevision': updated[0], 'assignmentGeneration': updated[1],
            'workerIdentity': worker_identity, 'attemptId': attempt_id, 'attemptNumber': updated[4],
            'leaseExpiresAt': updated[2].isoformat(), 'deadlineAt': updated[3].isoformat(),
            'allowedMethods': ['SYNTHETIC_TEST_ONLY'], 'executorComposition': 'fixed-synthetic-v1',
            'reservationRefs': [], 'gateObservation': projection['currentGate']}
        store._event(connection, project_id, request, 'FIXTURE_ATTEMPT_CLAIMED', claim, work_id=work[0], event_id=attempt_id)
        return claim


def heartbeat(store, claim, expected_work_revision):
    _enabled(store)
    if type(expected_work_revision) is not int or expected_work_revision != claim['workRevision']:
        fail('ASSIGNMENT_FENCED', 'Heartbeat must echo the exact claim revision.', 409)
    with store.connect() as connection:
        locked, request, projection, row, matches = _load(store, connection, claim)
        if not matches: fail('ASSIGNMENT_FENCED', 'Attempt expired, superseded or no longer authorized.', 409)
        updated = connection.execute('''UPDATE m02_work_items SET revision=revision+1,
            lease_expires_at=LEAST(clock_timestamp()+interval '30 seconds',deadline_at,first_started_at+interval '30 minutes')'''
            + FENCE + ' RETURNING revision,lease_expires_at', _where(claim)).fetchone()
        if not updated: fail('ASSIGNMENT_FENCED', 'Attempt changed.', 409)
        new_claim = {**claim, 'workRevision': updated[0], 'leaseExpiresAt': updated[1].isoformat()}
        store._event(connection, claim['projectId'], request, 'FIXTURE_HEARTBEAT',
                     {**_identity(claim), 'workRevision': updated[0]}, work_id=claim['workId'])
        return new_claim


def _existing(store, connection, claim, event_id, body):
    previous = connection.execute('SELECT body,body_sha256 FROM m02_work_events WHERE project_id=%s AND event_id=%s',
                                 (claim['projectId'], event_id)).fetchone()
    if previous:
        if digest(previous[0]) != previous[1]: fail('CORRUPT_WORK_EVENT', 'Stored work event integrity failed.', 503)
        # stored acceptance is deliberately outside the command hash projection
        if previous[0].get('commandHash') != digest(body):
            fail('EVENT_KEY_CONFLICT', 'Checkpoint/result identity is bound to another body.', 409)
        return previous[0]


def checkpoint(store, claim, checkpoint_id, body_hash, artifact_refs, resource_actuals):
    _enabled(store); checkpoint_id = _uuid(checkpoint_id)
    expected_result = store.fixture_backend.result(claim)
    expected_body = {'artifactRefs': expected_result['artifactRefs'], 'progress': expected_result['progress'],
                     'resourceActuals': expected_result['resourceActuals']}
    if (body_hash != digest(expected_body) or artifact_refs != expected_body['artifactRefs']
            or resource_actuals != expected_body['resourceActuals']):
        fail('INVALID_FIXTURE_CHECKPOINT', 'Checkpoint must bind exact synthetic bytes, structure and lineage.')
    body = {**_identity(claim), 'bodyHash': body_hash, **expected_body}
    with store.connect() as connection:
        locked, request, projection, row, matches = _load(store, connection, claim)
        old = _existing(store, connection, claim, checkpoint_id, body)
        if old: return old
        receipt = {**body, 'commandHash': digest(body), 'accepted': matches,
            'lastOrderedEvent': connection.execute('''SELECT COALESCE(max(sequence),0) FROM m02_work_events
            WHERE project_id=%s AND request_id=%s AND request_version=%s''',
            (claim['projectId'], claim['requestId'], claim['requestVersion'])).fetchone()[0]}
        return store._event(connection, claim['projectId'], request, 'FIXTURE_CHECKPOINT', receipt,
                            work_id=claim['workId'], event_id=checkpoint_id)


def commit_result(store, claim, result_id, immutable_result):
    _enabled(store); result_id = _uuid(result_id)
    result = bounded_json(immutable_result, maximum=64_000)
    if result != store.fixture_backend.result(claim):
        fail('INVALID_FIXTURE_RESULT', 'Only fixed synthetic results with complete fixture lineage are admissible.')
    body = {**_identity(claim), 'result': result}
    with store.connect() as connection:
        locked, request, projection, row, matches = _load(store, connection, claim)
        old = _existing(store, connection, claim, result_id, body)
        if old: return old
        # Completion requires a previously committed accepted exact checkpoint.
        checkpoint_row = connection.execute('''SELECT body FROM m02_work_events WHERE project_id=%s
            AND request_id=%s AND request_version=%s AND work_id=%s AND kind='FIXTURE_CHECKPOINT'
            AND body->>'attemptId'=%s AND body->>'accepted'='true' ORDER BY sequence DESC''',
            (claim['projectId'], claim['requestId'], claim['requestVersion'], claim['workId'], claim['attemptId'])).fetchone()
        accepted = bool(matches and checkpoint_row)
        if accepted:
            changed = connection.execute("UPDATE m02_work_items SET state='FIXTURE_COMPLETED',reason='SYNTHETIC_NOT_PRODUCT_EVIDENCE',revision=revision+1" + FENCE,
                                         _where(claim))
            accepted = changed.rowcount == 1
        receipt = {**body, 'commandHash': digest(body), 'accepted': accepted, 'historical': not accepted,
                   'productionPackageEligible': False}
        return store._event(connection, claim['projectId'], request, 'FIXTURE_RESULT', receipt,
                            work_id=claim['workId'], event_id=result_id)


def reconcile_expired_attempt(store, claim, isolation_evidence):
    _enabled(store)
    expected = {'kind': 'SYNTHETIC_NO_EXTERNAL_ACTION', 'attemptId': claim['attemptId'],
                'assignmentGeneration': claim['assignmentGeneration']}
    if isolation_evidence != expected:
        fail('ISOLATION_EVIDENCE_REQUIRED', 'Only the fixed synthetic isolation proof is supported.')
    with store.connect() as connection:
        locked, request, projection, row, matches = _load(store, connection, claim)
        if row[0] == 'RUNNING' and not row[5]:
            connection.execute("UPDATE m02_work_items SET state='RECONCILIATION_REQUIRED',reason='LEASE_EXPIRED',revision=revision+1" + FENCE,
                               _where(claim))
        if row[2] != claim['assignmentGeneration'] or str(row[4]) != claim['attemptId']:
            fail('ASSIGNMENT_FENCED', 'Another assignment owns this work.', 409)
        current = connection.execute('''SELECT state FROM m02_work_items WHERE project_id=%s AND request_id=%s
            AND request_version=%s AND work_id=%s''', _where(claim)[:4]).fetchone()[0]
        if current != 'RECONCILIATION_REQUIRED': fail('RECONCILIATION_NOT_REQUIRED', 'Attempt is not expired.', 409)
        retry = row[6] < 3 and row[7] and row[10] and projection['currentGate']['allowed']
        state = 'QUEUED' if retry else 'STOPPED_LIMIT'
        connection.execute('''UPDATE m02_work_items SET state=%s,reason=%s,revision=revision+1,
            lease_expires_at=NULL,not_before=clock_timestamp()+make_interval(secs=>%s)
            WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s''',
            (state, 'FIXTURE_ISOLATION_VERIFIED' if retry else 'ATTEMPT_OR_DEADLINE_OR_GATE_LIMIT',
             5 if row[6] == 1 else 20, *_where(claim)[:4]))
        receipt = {**_identity(claim), 'isolationEvidence': expected, 'retryPermitted': retry, 'state': state}
        return store._event(connection, claim['projectId'], request, 'FIXTURE_RECONCILED', receipt, work_id=claim['workId'])
