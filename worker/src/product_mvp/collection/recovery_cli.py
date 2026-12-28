"""Installation recovery diagnostics and owner clock reconciliation."""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import timedelta
import json
from pathlib import Path

import psycopg
from psycopg.pq import TransactionStatus

from product_mvp.db import DatabaseRestoreGuardUnavailable, read_installation_guard
from product_mvp.inputs.prepared import resolve_prepared_readonly
from product_mvp.operator.row_errors import NotFoundError
from product_mvp.operator.row_not_found import _UnlockedReads, _read_evidence_graph

from . import contracts as c
from .admin import require_administrator
from .document_resource_state import reconstruct
from .ledger import ResourceLedger, UNRESOLVED_SQL, WINDOW_MS, clock_delta, uuid, validate_clock_sample
from .sources import _current, text, utc
from .discovery_store import DiscoveryStore
from .production import host_clock_sample
from .production_store import ProductionAuthority, production_gate
from .store import PostgresCollectionStore


ENVELOPE_FORMAT = 'M02_CLOCK_RECONCILIATION_V1'
ENVELOPE_LIMIT = 32_768
ENVELOPE_KEYS = {'format', 'commandId', 'restoreGeneration', 'expectedRevision', 'clock',
                 'elapsedMinMilliseconds', 'elapsedMaxMilliseconds', 'evidenceRefs'}


def _guard(connection, *, lock=False):
    try:
        return read_installation_guard(connection, lock=lock)
    except DatabaseRestoreGuardUnavailable:
        c.fail('RESTORE_AUTHORITY_UNAVAILABLE', 'Installation restore authority is unavailable.', 503)


def _unique_json(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        c.fail('INVALID_CLOCK_ENVELOPE', 'Clock envelope contains duplicate keys.')
    return values


def _validate_envelope(value):
    if (not isinstance(value, dict) or set(value) != ENVELOPE_KEYS or value['format'] != ENVELOPE_FORMAT
            or not text(value['restoreGeneration'], 512) or not c.strict_integer(value['expectedRevision'], 1)
            or not c.strict_integer(value['elapsedMinMilliseconds'])
            or not c.strict_integer(value['elapsedMaxMilliseconds'], value['elapsedMinMilliseconds'])
            or not isinstance(value['evidenceRefs'], list) or not value['evidenceRefs']
            or any(not text(ref, 512) for ref in value['evidenceRefs'])):
        c.fail('CLOCK_EVIDENCE_REQUIRED', 'Exact reconciliation scope and verified evidence bounds are required.')
    if uuid(value['commandId']) != value['commandId']:
        c.fail('INVALID_CLOCK_ENVELOPE', 'Clock command requires a canonical UUID.')
    validate_clock_sample(value['clock'])
    return value


def parse_envelope(raw):
    if not isinstance(raw, bytes) or not raw or len(raw) > ENVELOPE_LIMIT:
        c.fail('INVALID_CLOCK_ENVELOPE', 'A bounded UTF-8 clock envelope is required.')
    try:
        value = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_json)
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        c.fail('INVALID_CLOCK_ENVELOPE', 'A valid UTF-8 clock envelope is required.')
    return _validate_envelope(value)


def at_current_clock(value, now):
    """Carry an envelope written minutes ago to this moment of the same boot.

    The time since its own clock sample is measured, so it widens neither bound.
    """
    value = _validate_envelope(value)
    validate_clock_sample(now)
    passed = now['monotonicMilliseconds'] - value['clock']['monotonicMilliseconds']
    if now['bootId'] != value['clock']['bootId'] or passed < 0:
        c.fail('CLOCK_ENVELOPE_OF_ANOTHER_BOOT', 'The computer was restarted after the preview; prepare a new envelope.', 409)
    return {**value, 'clock': now, 'elapsedMinMilliseconds': value['elapsedMinMilliseconds'] + passed,
            'elapsedMaxMilliseconds': value['elapsedMaxMilliseconds'] + passed}


def apply_clock(connection, envelope):
    value = _validate_envelope(envelope)
    require_administrator(connection)
    guard = _guard(connection, lock=True)
    if guard['status'] != 'READY':
        c.fail('RESTORE_NOT_READY', 'Shared restore authority must be reconciled first.', 409)
    if guard['restoreGeneration'] != value['restoreGeneration']:
        c.fail('RESTORE_GENERATION_MISMATCH', 'Clock command is bound to another restore generation.', 409)
    return ResourceLedger().reconcile_clock(connection, clock=value['clock'],
        expected_revision=value['expectedRevision'], verified_elapsed_min_ms=value['elapsedMinMilliseconds'],
        verified_elapsed_max_ms=value['elapsedMaxMilliseconds'], evidence_refs=value['evidenceRefs'],
        command_id=value['commandId'])


def _clock_preview(connection, clock):
    checkpoint = connection.execute('''SELECT boot_id,monotonic_ms,last_wall_sample,wall_highwater,
        revision,usage_tick_ms,elapsed_tick_ms,policy_version
        FROM m02_http_clock_head WHERE singleton''').fetchone()
    wall = connection.execute('SELECT clock_timestamp()').fetchone()[0]
    try:
        validate_clock_sample(clock)
    except c.CollectionError:
        return {'status': 'CLOCK_RECONCILIATION_REQUIRED',
                'expectedRevision': checkpoint[4] if checkpoint else None}, 0, wall
    if checkpoint is None:
        history = connection.execute('''SELECT EXISTS(SELECT 1 FROM m02_http_resource_reservations)
            OR EXISTS(SELECT 1 FROM m02_document_resource_reservations)''').fetchone()[0]
        status = 'CLOCK_RECONCILIATION_REQUIRED' if history else 'INITIAL_CHECKPOINT_ABSENT'
        return {'status': status, 'expectedRevision': None}, 0, wall
    boot, mono, last_wall, highwater, revision, usage, elapsed, policy = checkpoint
    status = {'status': 'CLOCK_RECONCILIATION_REQUIRED', 'expectedRevision': revision,
              'usageTick': usage, 'elapsedTick': elapsed}
    if policy != 'M02_DURABLE_CLOCK_V1':
        return status, usage, wall
    try:
        delta = clock_delta(boot, mono, last_wall, clock, wall)
    except c.CollectionError as error:
        if error.code != 'CLOCK_RECONCILIATION_REQUIRED':
            raise
        return status, usage, wall
    return status | {'status': 'CLOCK_CONTINUITY_OBSERVED'}, usage + delta, max(wall, highwater + timedelta(milliseconds=delta))


def _held_rows(connection, params):
    ledger = ResourceLedger()
    usage = ledger._usage(connection, 'r.project_id=%s AND r.request_id=%s AND r.request_version=%s', params)
    charged, unknown = set(), set()
    for row_id, state in connection.execute('''SELECT binding.row_id,head.state
        FROM m02_http_resource_rows binding JOIN m02_http_resource_heads head USING(project_id,reservation_id)
        WHERE binding.project_id=%s AND binding.request_id=%s AND binding.request_version=%s''', params):
        charged.add(row_id)
        if state != 'SETTLED':
            unknown.add(row_id)
    documents = []
    for rid, attempt, job, body, sha in connection.execute('''SELECT reservation_id,attempt_id,job_sha256,body,body_sha256
        FROM m02_document_resource_reservations WHERE project_id=%s AND request_id=%s AND request_version=%s''', params).fetchall():
        scope = (params[0], rid)
        events = connection.execute('''SELECT sequence,body,body_sha256 FROM m02_document_resource_events
            WHERE project_id=%s AND reservation_id=%s ORDER BY sequence''', scope).fetchall()
        rows = dict(connection.execute('''SELECT row_id,event_sequence FROM m02_document_resource_rows
            WHERE project_id=%s AND reservation_id=%s''', scope).fetchall())
        head = connection.execute('''SELECT sequence,event_sha256,state,charges,occupied
            FROM m02_document_resource_heads WHERE project_id=%s AND reservation_id=%s''', scope).fetchone()
        if not head:
            c.fail('CORRUPT_DOCUMENT_RESOURCE_LEDGER', 'Document reservation head is missing.', 503)
        record = reconstruct(body, sha, {'projectId': params[0], 'requestId': str(params[1]),
            'requestVersion': params[2], 'reservationId': str(rid), 'attemptId': str(attempt),
            'jobSha256': job}, events, rows, dict(zip(('sequence','eventSha256','state','charges','occupied'), head)))
        charged.update(record['rows'])
        if record['head']['state'] != 'SETTLED' or record['occupied']:
            unknown.update(record['rows'])
        documents.append({'reservationId': str(rid), 'state': record['head']['state'],
                          'charges': record['charges'], 'occupied': record['occupied']})
    return charged, unknown, usage, documents


def _previous_holds(connection, params, rows):
    scopes = connection.execute('''SELECT request_id,request_version,bool_or(check_work)
        FROM (
            SELECT project_id,request_id,request_version,row_id,false AS check_work
              FROM m02_http_resource_rows
            UNION ALL
            SELECT project_id,request_id,request_version,row_id,false
              FROM m02_document_resource_rows
            UNION ALL
            SELECT b.project_id,b.request_id,b.request_version,b.row_id,true
              FROM m02_http_work_bindings b JOIN m02_work_items w
              USING(project_id,request_id,request_version,work_id)
             WHERE w.state IN ('RUNNING','RECONCILIATION_REQUIRED','STOPPED_OPERATOR')
        ) history WHERE project_id=%s AND (request_id,request_version)<>(%s::uuid,%s)
          AND row_id=ANY(%s) GROUP BY request_id,request_version''', (*params, rows)).fetchall()
    current_rows = set(rows)
    unknown, stopped = set(), set()
    for request_id, version, check_work in scopes:
        scope = (params[0], str(request_id), version)
        _, held, _, _ = _held_rows(connection, scope)
        unknown.update(current_rows.intersection(held))
        if check_work:
            request = PostgresCollectionStore._request(connection, *scope)
            plan = DiscoveryStore.latest_plan(connection, scope[0], request)
            work, bindings, _ = _read_evidence_graph(connection, scope, request, plan)
            states = {job['workId']: job['state'] for job in work}
            for binding in bindings:
                row_id = binding['rowId']
                if row_id not in current_rows:
                    continue
                state = states.get(binding['workId'])
                if state is None:
                    c.fail('CORRUPT_PLAN', 'Work binding has no verified work.', 503)
                if state in ('RUNNING', 'RECONCILIATION_REQUIRED'):
                    unknown.add(row_id)
                elif state == 'STOPPED_OPERATOR':
                    stopped.add(row_id)
    return unknown, stopped


def _sealed_rows(connection, params, request):
    saved = connection.execute('''SELECT p.body,p.fingerprint,p.content_sha256 FROM m02_package_heads h
        JOIN m02_package_revisions p USING(project_id,request_id,request_version,package_id,revision)
        WHERE h.project_id=%s AND h.request_id=%s AND h.request_version=%s''', params).fetchone()
    if not saved:
        return set()
    package, fingerprint, content_sha = saved
    content = package.get('content', {})
    ref = {key: request[key] for key in ('requestId', 'requestVersion', 'fingerprint')}
    if (package.get('fingerprint') != fingerprint or c.digest({k: v for k, v in package.items() if k != 'fingerprint'}) != fingerprint
            or package.get('contentSha256') != content_sha or c.digest(content) != content_sha
            or content.get('requestRef') != ref):
        c.fail('CORRUPT_PACKAGE', 'Published package closure failed verification.', 503)
    return {row['rowId'] for row in content['rows'] if row.get('captureIds')
        and row.get('productDiscovery', {}).get('outcome') == 'FOUND'}


def classify_rows(rows, work, *, charged, unknown, sealed, eligibility_block, previous_stopped=frozenset()):
    def classify(row_id):
        related = work.get(row_id, [])
        states = {state for state, _ in related}
        if row_id in unknown or 'RECONCILIATION_REQUIRED' in states or 'RUNNING' in states:
            return 'UNKNOWN_HOLD', 'UNRESOLVED_DISPATCH_OR_RESERVATION'
        if 'STOPPED_OPERATOR' in states:
            return 'UNKNOWN_HOLD', 'OPERATOR_STOPPED'
        if row_id in sealed and related and states <= {'SUCCEEDED', 'SKIPPED'}:
            return 'CLOSED', 'PUBLISHED_TERMINAL_ROW'
        if (row_id not in charged and related and states <= {'QUEUED', 'WAITING_DEPENDENCY'}
                and all(attempts == 0 for _, attempts in related)):
            if row_id in previous_stopped:
                return 'UNKNOWN_HOLD', 'OPERATOR_STOPPED'
            if eligibility_block:
                return 'UNKNOWN_HOLD', eligibility_block
            return 'OPEN_ELIGIBLE_FOR_NEW_REQUEST', 'UNSTARTED_ROW_PREVIEW_ONLY'
        return 'UNKNOWN_HOLD', 'PRIOR_HISTORY_OR_UNRESOLVED_WORK'

    return [{'rowId': row_id, 'status': status, 'reasonCode': reason}
            for row_id in rows for status, reason in [classify(row_id)]]


def _eligibility(connection, project_id, request, guard, clock, tick, now, usage):
    if guard['status'] != 'READY':
        return 'RESTORE_NOT_READY'
    if clock['status'] == 'CLOCK_RECONCILIATION_REQUIRED':
        return clock['status']
    try:
        resolved = resolve_prepared_readonly(connection, project_id)
        source_read = _UnlockedReads(connection)
        authority = ProductionAuthority().read_locked(source_read, project_id)
        gate = production_gate(resolved, authority, guard, now.isoformat(), request)
    except c.CollectionError as error:
        return error.code
    if not gate['admissionAllowed']:
        return next(iter(gate['reasonCodes']), 'M01_NOT_CURRENT')
    refs = request.get('grantRefs')
    if refs != authority['grantRefs']:
        return 'SOURCE_AUTHORITY_CHANGED'
    if any(grant['revoked'] or not utc(grant['validFrom']) <= now < utc(grant['validUntil'])
           for grant, sha in _current(source_read, project_id, 'access') if
           {'grantId': grant['grantId'], 'version': grant['version'], 'sha256': sha} in refs):
        return 'SOURCE_ACCESS_NOT_CURRENT'
    limits = request['effectiveLimits']
    if usage[0] >= limits['requestRequests'] or usage[1] >= limits['requestBytes']:
        return 'RESOURCE_BUDGET_EXCEEDED'
    total = ResourceLedger._usage(connection, '(r.usage_tick_ms>%s OR '+UNRESOLVED_SQL+')', (tick-WINDOW_MS,))
    if (total[0] >= limits['global24hRequests'] or total[1] >= limits['global24hBytes']
            or total[3] >= limits['globalConcurrentRequests']):
        return 'RESOURCE_BUDGET_EXCEEDED'
    return None


def preview(connection, project_id, *, clock=None):
    c.project(project_id)
    if connection.info.transaction_status != TransactionStatus.IDLE:
        c.fail('RECOVERY_PREVIEW_REQUIRES_IDLE_CONNECTION', 'Preview requires a fresh read-only snapshot.', 409)
    with connection.transaction():
        connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        guard = _guard(connection)
        head = connection.execute('''SELECT active_request_id,active_request_version FROM m02_collection_heads
            WHERE project_id=%s''', (project_id,)).fetchone()
        if not head:
            c.fail('COLLECTION_NOT_INITIALIZED', 'Project has no collection head.', 404)
        if clock is None:
            try:
                clock = host_clock_sample()
            except c.CollectionError as error:
                if error.code != 'TRUSTED_CLOCK_UNAVAILABLE':
                    raise
        clock_info, tick, now = _clock_preview(connection, clock)
        result = {'format': 'M02_RECOVERY_PREVIEW_V1', 'projectId': project_id,
                  'restoreGeneration': guard['restoreGeneration'], 'clock': clock_info, 'rows': []}
        if clock is not None:
            result['currentClock'] = clock  # Goes into the reconciliation envelope as it is.
        if not head[0]:
            return result
        params = (project_id, str(head[0]), head[1])
        request = PostgresCollectionStore._request(connection, *params)
        plan = DiscoveryStore.latest_plan(connection, project_id, request)
        work, bindings, _ = _read_evidence_graph(connection, params, request, plan)
        jobs = {job['workId']: job for job in work}
        related = defaultdict(list)
        for binding in bindings:
            if binding['workId'] not in jobs:
                c.fail('CORRUPT_PLAN', 'Work binding has no verified work.', 503)
            job = jobs[binding['workId']]
            # Capability placeholders have no dispatch path and do not
            # reopen a sealed, already found product. Real reservations are
            # checked independently, including unresolved document jobs.
            if job['body']['stage'] != 'UNAVAILABLE':
                related[binding['rowId']].append((job['state'], job['attemptCount']))
        charged, unknown, usage, documents = _held_rows(connection, params)
        rows = [row['rowId'] for row in request['rows']]
        previous_unknown, previous_stopped = _previous_holds(connection, params, rows)
        unknown.update(previous_unknown)
        sealed = _sealed_rows(connection, params, request)
        eligibility = _eligibility(connection, project_id, request, guard, clock_info, tick, now, usage)
        result.update(requestRef={key: request[key] for key in ('requestId', 'requestVersion', 'fingerprint')},
            accounting={'http': dict(zip(('requests','bytes','activeMilliseconds','unresolvedOccupancy'), usage)),
                        'documents': documents},
            rows=classify_rows(rows, related, charged=charged, unknown=unknown, sealed=sealed,
                               eligibility_block=eligibility, previous_stopped=previous_stopped))
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description='Inspect H9 recovery state or reconcile the installation clock')
    commands = parser.add_subparsers(dest='command', required=True)
    inspect = commands.add_parser('preview')
    inspect.add_argument('--database-url', required=True)
    inspect.add_argument('--project', required=True)
    reconcile = commands.add_parser('apply-clock')
    reconcile.add_argument('--database-url', required=True)
    reconcile.add_argument('--envelope', type=Path, required=True)
    reconcile.add_argument('--now', action='store_true', help='carry the envelope to the current moment of the same boot')
    options = parser.parse_args(argv)
    try:
        if options.command == 'apply-clock':
            with options.envelope.open('rb') as stream:
                envelope = parse_envelope(stream.read(ENVELOPE_LIMIT + 1))
        with psycopg.connect(options.database_url, connect_timeout=5) as connection:
            payload = (preview(connection, options.project) if options.command == 'preview'
                       else apply_clock(connection, at_current_clock(envelope, host_clock_sample()) if options.now else envelope))
        print(json.dumps(payload, ensure_ascii=False))
        return 0
    except (c.CollectionError, NotFoundError, OSError, psycopg.Error) as error:
        print(json.dumps({'status': 'UNKNOWN_HOLD', 'reasonCode': getattr(error, 'code', 'RECOVERY_UNAVAILABLE')}))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
