"""Durable physical-request accounting and conservative clocks.

Connection-bound callers MUST first hold shared restore guard -> M01 owner
head/reader -> M02 authority -> M02 collection head, in that order. This module
then takes the installation resource advisory lock -> clock -> origin ->
request -> sorted rows. No external work or file I/O runs under these locks.
Every redirect/robots/retry is a separate reservation. An unresolved dispatch
retains its entire allowance AND slots until verified settlement/isolation.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from uuid import UUID, uuid4
from psycopg.types.json import Jsonb
from .contracts import CollectionError, digest, fail, strict_integer
from .sources import text

RESOURCE_LOCK = 245020021
WINDOW_MS = 86400000
CLOCK_TOLERANCE_MS = 2000
UNRESOLVED_SQL = "(h.state<>'SETTLED' OR h.reservation_id IS NULL OR (latest.sequence IS NOT NULL AND ((latest.body->>'outcomeKnown')::boolean IS NOT TRUE OR m02_http_json_sha256(latest.body) IS DISTINCT FROM latest.body_sha256)))"


def capped_byte_allowance(requested, remaining, **scope):
    if not strict_integer(requested,1) or type(remaining) is not int or remaining<=0:
        fail('RESOURCE_LIMIT_EXCEEDED','No positive byte allowance remains in a required scope.',409,**scope)
    return min(requested,remaining)


def uuid(value):
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        fail('INVALID_RESOURCE_ID', 'A UUID reservation/attempt identity is required.')


def validate_clock_sample(clock):
    if (not isinstance(clock, dict) or set(clock) != {'bootId', 'monotonicMilliseconds'}
            or not text(clock['bootId']) or not strict_integer(clock['monotonicMilliseconds'])):
        fail('CLOCK_RECONCILIATION_REQUIRED', 'Trusted supervisor clock epoch and monotonic telemetry required.', 409)


def clock_delta(previous_boot, previous_mono, previous_wall, clock, wall):
    """Pure decision; wall discontinuity never expires a rolling event."""
    validate_clock_sample(clock)
    mono_delta = clock['monotonicMilliseconds'] - previous_mono
    wall_delta = int((wall - previous_wall).total_seconds() * 1000)
    if (clock['bootId'] != previous_boot or mono_delta < 0 or wall_delta < 0
            or abs(mono_delta - wall_delta) > CLOCK_TOLERANCE_MS):
        fail('CLOCK_RECONCILIATION_REQUIRED', 'Clock epoch or elapsed telemetry changed; preserve charges and deadlines.', 409)
    return mono_delta


def validate_http_allowance(limits, *, byte_allowance, active_milliseconds, material_class='HTML'):
    """The effective installed profile may be stricter than specification ceilings."""
    if (limits.get('clockPolicyVersion') != 'M02_DURABLE_CLOCK_V1'
            or not strict_integer(limits.get('httpAttemptSeconds'),1,30)
            or not strict_integer(limits.get('htmlBytes'),1,10*1024**2)):
        fail('PRODUCTION_RESOURCE_PROFILE_REQUIRED', 'Supported clock policy and finite HTTP limits are required.',503)
    from .acquisition import acquisition_byte_cap
    if (not strict_integer(byte_allowance,1,acquisition_byte_cap(material_class,limits))
            or not strict_integer(active_milliseconds,1,limits['httpAttemptSeconds']*1000)):
        fail('RESOURCE_LIMIT_EXCEEDED', 'Physical HTTP allowance exceeds the effective material or attempt cap.',409)


class ResourceLedger:
    def _lock(self, connection):
        connection.execute('SELECT pg_advisory_xact_lock(%s)', (RESOURCE_LOCK,))

    def sample_reconciled_http_clock(self, connection, clock):
        """Keep legacy HTTP timestamps unless this boot has an ahead reconciliation."""
        self._lock(connection)
        ahead = connection.execute('''SELECT 1 FROM m02_http_clock_head h WHERE h.singleton
            AND h.wall_highwater > h.last_wall_sample AND EXISTS (
                SELECT 1 FROM m02_http_clock_events e
                WHERE e.body->>'format'='M02_CLOCK_RECONCILIATION_V1'
                AND e.body->'clock'->>'bootId'=h.boot_id)''').fetchone()
        return self.sample_clock(connection, clock) if ahead else None

    def sample_clock(self, connection, clock):
        """A rejected sample leaves the old checkpoint, so a rollback cannot reset it."""
        validate_clock_sample(clock); self._lock(connection)
        wall = connection.execute('SELECT clock_timestamp()').fetchone()[0]
        previous = connection.execute('''SELECT boot_id,monotonic_ms,usage_tick_ms,elapsed_tick_ms,
            wall_highwater,last_wall_sample,revision FROM m02_http_clock_head WHERE singleton FOR UPDATE''').fetchone()
        if not previous:
            if connection.execute('''SELECT EXISTS(SELECT 1 FROM m02_http_resource_reservations)
                OR EXISTS(SELECT 1 FROM m02_document_resource_reservations)''').fetchone()[0]:
                fail('CLOCK_RECONCILIATION_REQUIRED', 'Clock checkpoint missing for existing resource history.', 409)
            connection.execute('''INSERT INTO m02_http_clock_head
                (singleton,boot_id,monotonic_ms,usage_tick_ms,elapsed_tick_ms,wall_highwater,last_wall_sample,revision,policy_version)
                VALUES(true,%s,%s,0,0,%s,%s,1,'M02_DURABLE_CLOCK_V1')''',
                (clock['bootId'], clock['monotonicMilliseconds'], wall, wall))
            return {'usageTick': 0, 'elapsedTick': 0, 'wall': wall, 'revision': 1}
        delta = clock_delta(previous[0], previous[1], previous[5], clock, wall)
        highwater = max(wall, previous[4] + timedelta(milliseconds=delta))
        connection.execute('''UPDATE m02_http_clock_head SET monotonic_ms=%s,usage_tick_ms=%s,
            elapsed_tick_ms=%s,wall_highwater=%s,last_wall_sample=%s,revision=revision+1 WHERE singleton''',
            (clock['monotonicMilliseconds'], previous[2]+delta, previous[3]+delta, highwater, wall))
        return {'usageTick': previous[2]+delta, 'elapsedTick': previous[3]+delta,
                'wall': highwater, 'revision': previous[6]+1}

    def reconcile_clock(self, connection, *, clock, expected_revision, verified_elapsed_min_ms,
                        verified_elapsed_max_ms, evidence_refs, command_id):
        """Owner records verified bounds; quotas age by MIN, deadlines by MAX.

        This is deliberately not an automatic restart reset. Evidence must
        establish safe bounds including the entire unobserved interval.
        """
        from .admin import require_administrator
        from product_mvp.inputs.intake.workflow_store import PostgresWorkflowStore
        require_administrator(connection)
        guard = PostgresWorkflowStore('')._guard(connection, lock=True)
        if guard['status'] != 'READY':
            fail('RESTORE_NOT_READY', 'Shared restore authority must be reconciled first.', 409)
        validate_clock_sample(clock)
        if (not strict_integer(expected_revision, 1) or not strict_integer(verified_elapsed_min_ms)
                or not strict_integer(verified_elapsed_max_ms, verified_elapsed_min_ms)
                or not isinstance(evidence_refs, list) or not evidence_refs
                or any(not text(ref, 512) for ref in evidence_refs)):
            fail('CLOCK_EVIDENCE_REQUIRED', 'Verified lower/upper elapsed bounds and evidence required.')
        event_id = uuid(command_id); self._lock(connection)
        body = {'format': 'M02_CLOCK_RECONCILIATION_V1', 'clock': clock,
            'expectedRevision': expected_revision, 'elapsedMinMilliseconds': verified_elapsed_min_ms,
            'elapsedMaxMilliseconds': verified_elapsed_max_ms, 'evidenceRefs': evidence_refs,
            'restoreGeneration': guard['restoreGeneration']}
        old_event = connection.execute('SELECT body_sha256 FROM m02_http_clock_events WHERE event_id=%s', (event_id,)).fetchone()
        if old_event:
            if old_event[0] != digest(body):
                fail('COMMAND_KEY_CONFLICT', 'Clock command has different content.', 409)
            return body
        old = connection.execute('''SELECT revision,usage_tick_ms,elapsed_tick_ms,wall_highwater
            FROM m02_http_clock_head WHERE singleton FOR UPDATE''').fetchone()
        if not old or old[0] != expected_revision:
            fail('STALE_CLOCK_REVISION', 'Clock checkpoint changed.', 409)
        wall = connection.execute('SELECT clock_timestamp()').fetchone()[0]
        connection.execute('''UPDATE m02_http_clock_head SET boot_id=%s,monotonic_ms=%s,usage_tick_ms=%s,
            elapsed_tick_ms=%s,wall_highwater=%s,last_wall_sample=%s,revision=revision+1 WHERE singleton''',
            (clock['bootId'], clock['monotonicMilliseconds'], old[1]+verified_elapsed_min_ms,
             old[2]+verified_elapsed_max_ms, max(wall, old[3]+timedelta(milliseconds=verified_elapsed_max_ms)), wall))
        connection.execute('INSERT INTO m02_http_clock_events(event_id,body,body_sha256) VALUES(%s,%s,%s)',
            (event_id, Jsonb(body), digest(body)))
        return body

    @staticmethod
    def _request(connection, project_id, request):
        stored = connection.execute('''SELECT body,fingerprint,deadline_at FROM m02_collection_requests
            WHERE project_id=%s AND request_id=%s AND request_version=%s FOR SHARE''',
            (project_id, request['requestId'], request['requestVersion'])).fetchone()
        if (not stored or stored[0] != request or request.get('fingerprint') != stored[1]
                or digest({k: v for k, v in request.items() if k != 'fingerprint'}) != stored[1]):
            fail('CORRUPT_REQUEST', 'Resource authority requires the exact immutable admitted request.', 503)
        return stored[2]

    @staticmethod
    def _usage(connection, where, params):
        result = connection.execute('''SELECT COALESCE(sum(h.charged_requests),0),
            COALESCE(sum(GREATEST(h.transferred_bytes,h.expanded_bytes)),0),
            COALESCE(sum(h.active_ms),0),count(*) FILTER(WHERE h.state<>'SETTLED' AND physical_stop.reservation_id IS NULL
                AND never_released.reservation_id IS NULL),
            COALESCE(bool_or(
                h.reservation_id IS NULL
                OR ((stop_event.sequence IS NULL)<>(physical_stop.reservation_id IS NULL))
                OR (physical_stop.reservation_id IS NOT NULL AND NOT m02_http_physical_stop_valid(r.project_id,r.reservation_id))
                OR (never_released.reservation_id IS NOT NULL AND NOT m02_http_never_released_valid(never_released))
                OR m02_http_json_sha256(r.body) IS DISTINCT FROM r.body_sha256
                OR r.body->>'format' IS DISTINCT FROM 'M02_RESOURCE_RESERVATION_V1'
                OR r.body->>'projectId' IS DISTINCT FROM r.project_id
                OR r.body->>'requestId' IS DISTINCT FROM r.request_id::text
                OR (r.body->>'requestVersion')::bigint IS DISTINCT FROM r.request_version
                OR r.body->>'reservationId' IS DISTINCT FROM r.reservation_id::text
                OR r.body->>'attemptId' IS DISTINCT FROM r.attempt_id::text
                OR r.body->>'originGroup' IS DISTINCT FROM r.origin_group
                OR (r.body->>'byteAllowance')::bigint IS DISTINCT FROM r.byte_allowance
                OR (r.body->>'activeMilliseconds')::bigint IS DISTINCT FROM r.active_ms
                OR (r.body->>'usageTick')::bigint IS DISTINCT FROM r.usage_tick_ms
                OR (r.body->>'elapsedTick')::bigint IS DISTINCT FROM r.elapsed_tick_ms
                OR NOT EXISTS(SELECT 1 FROM m02_http_resource_events initial
                    WHERE initial.project_id=r.project_id AND initial.reservation_id=r.reservation_id
                      AND initial.sequence=1 AND initial.body_sha256=r.body_sha256 AND initial.body=r.body)
                OR EXISTS(SELECT 1 FROM m02_http_resource_events e
                    WHERE e.project_id=r.project_id AND e.reservation_id=r.reservation_id
                    AND e.body->>'format'='M02_SHARED_RESOURCE_ATTACHMENT_V1'
                    AND m02_http_json_sha256(e.body) IS DISTINCT FROM e.body_sha256)
                OR EXISTS(SELECT 1 FROM jsonb_array_elements_text(r.body->'rowIds') expected(row_id)
                    WHERE NOT EXISTS(SELECT 1 FROM m02_http_resource_rows binding
                        WHERE binding.project_id=r.project_id AND binding.reservation_id=r.reservation_id
                          AND binding.row_id=expected.row_id))
                OR EXISTS(SELECT 1 FROM m02_http_resource_events attachment
                    WHERE attachment.project_id=r.project_id AND attachment.reservation_id=r.reservation_id
                      AND attachment.body->>'format'='M02_SHARED_RESOURCE_ATTACHMENT_V1'
                      AND NOT EXISTS(SELECT 1 FROM m02_http_resource_rows binding
                          WHERE binding.project_id=r.project_id AND binding.reservation_id=r.reservation_id
                            AND binding.row_id=attachment.body->>'rowId'))
                OR (h.state='RESERVED' AND (latest.sequence IS NOT NULL OR h.charged_requests<>1 OR h.transferred_bytes<>r.byte_allowance
                    OR h.expanded_bytes<>r.byte_allowance OR h.active_ms<>r.active_ms OR h.settlement_sha256 IS NOT NULL))
                OR (latest.sequence IS NOT NULL AND m02_http_json_sha256(latest.body) IS DISTINCT FROM latest.body_sha256)
                OR (h.state<>'RESERVED' AND (latest.sequence IS NULL
                      OR latest.body_sha256 IS DISTINCT FROM h.settlement_sha256
                      OR h.state IS DISTINCT FROM CASE WHEN (latest.body->>'outcomeKnown')::boolean THEN 'SETTLED' ELSE 'UNKNOWN' END
                      OR h.charged_requests IS DISTINCT FROM CASE WHEN (latest.body->>'outcomeKnown')::boolean
                          THEN ((latest.body->>'dispatched')::boolean)::integer ELSE 1 END
                      OR h.transferred_bytes IS DISTINCT FROM CASE WHEN (latest.body->>'outcomeKnown')::boolean
                          THEN (latest.body->>'transferredBytes')::bigint ELSE GREATEST(r.byte_allowance,(latest.body->>'transferredBytes')::bigint) END
                      OR h.expanded_bytes IS DISTINCT FROM CASE WHEN (latest.body->>'outcomeKnown')::boolean
                          THEN (latest.body->>'expandedBytes')::bigint ELSE GREATEST(r.byte_allowance,(latest.body->>'expandedBytes')::bigint) END
                      OR h.active_ms IS DISTINCT FROM CASE WHEN (latest.body->>'outcomeKnown')::boolean
                          THEN (latest.body->>'activeMilliseconds')::bigint ELSE GREATEST(r.active_ms,(latest.body->>'activeMilliseconds')::bigint) END
                ))),false)
            FROM m02_http_resource_reservations r LEFT JOIN m02_http_resource_heads h USING(project_id,reservation_id)
            LEFT JOIN m02_http_physical_stops physical_stop USING(project_id,reservation_id)
            LEFT JOIN m02_http_never_released never_released USING(project_id,reservation_id)
            LEFT JOIN LATERAL(SELECT sequence FROM m02_http_resource_events e
                WHERE e.project_id=r.project_id AND e.reservation_id=r.reservation_id
                  AND e.body->>'format'='M02_RESOURCE_PHYSICAL_STOP_V1' LIMIT 1) stop_event ON true
            LEFT JOIN LATERAL(SELECT e.sequence,e.body,e.body_sha256 FROM m02_http_resource_events e
                WHERE e.project_id=r.project_id AND e.reservation_id=r.reservation_id
                  AND e.body->>'format'='M02_RESOURCE_SETTLEMENT_V1' ORDER BY e.sequence DESC LIMIT 1) latest ON true
            WHERE ''' + where, params).fetchone()
        if result[4]:
            fail('CORRUPT_RESOURCE_LEDGER', 'Resource projection disagrees with immutable reservation or settlement events.',503)
        # PostgreSQL SUM(bigint) is numeric, returned by psycopg as Decimal.
        # Normalize exact nonnegative integral aggregates at the SQL boundary;
        # never silently truncate a fractional/corrupt counter or accept bool.
        usage=[]
        for value in result[:4]:
            if isinstance(value,Decimal) and value.is_finite() and value==value.to_integral_value():
                value=int(value)
            if type(value) is not int or value<0:
                fail('CORRUPT_RESOURCE_LEDGER','Resource aggregates must be exact nonnegative integers.',503)
            usage.append(value)
        return tuple(usage)

    def _target(self, connection, project_id, reservation_id):
        """Validate required target closure before counters, settlement or replay."""
        return self._usage(connection,'r.project_id=%s AND r.reservation_id=%s',(project_id,reservation_id))

    @staticmethod
    def _row_clock(connection, params, row_id):
        row = connection.execute('''SELECT first_start_tick_ms,paused_at_tick_ms,human_pause_ms,
            pause_proof_ref,event_sequence,event_sha256 FROM m02_http_row_clocks
            WHERE project_id=%s AND request_id=%s AND request_version=%s AND row_id=%s FOR UPDATE''',
            (*params,row_id)).fetchone()
        event = connection.execute('''SELECT sequence,body,body_sha256 FROM m02_http_row_clock_events
            WHERE project_id=%s AND request_id=%s AND request_version=%s AND row_id=%s
            ORDER BY sequence DESC LIMIT 1''',(*params,row_id)).fetchone()
        if not row and not event:
            # Only a verified, explicitly typed host precheck can precede first start.
            # Missing/legacy/corrupt reservations still require clock reconciliation.
            used = connection.execute('''SELECT EXISTS(SELECT 1 FROM m02_http_resource_rows binding
                LEFT JOIN m02_http_resource_reservations reservation
                    USING(project_id,reservation_id,request_id,request_version)
                WHERE binding.project_id=%s AND binding.request_id=%s AND binding.request_version=%s AND binding.row_id=%s
                AND (reservation.reservation_id IS NULL OR NOT (
                    reservation.body->>'materialClass' IS NOT DISTINCT FROM 'ROBOTS'
                    AND reservation.body->>'format' IS NOT DISTINCT FROM 'M02_RESOURCE_RESERVATION_V1'
                    AND reservation.body->>'projectId' IS NOT DISTINCT FROM reservation.project_id
                    AND reservation.body->>'requestId' IS NOT DISTINCT FROM reservation.request_id::text
                    AND reservation.body->>'requestVersion' IS NOT DISTINCT FROM reservation.request_version::text
                    AND reservation.body->>'reservationId' IS NOT DISTINCT FROM reservation.reservation_id::text
                    AND reservation.body->>'attemptId' IS NOT DISTINCT FROM reservation.attempt_id::text
                    AND m02_http_json_sha256(reservation.body)=reservation.body_sha256
                    AND EXISTS(SELECT 1 FROM m02_http_resource_events initial
                        WHERE initial.project_id=reservation.project_id AND initial.reservation_id=reservation.reservation_id
                        AND initial.sequence=1 AND initial.body=reservation.body AND initial.body_sha256=reservation.body_sha256))))
                OR EXISTS(SELECT 1 FROM m02_document_resource_rows
                    WHERE project_id=%s AND request_id=%s AND request_version=%s AND row_id=%s)
                OR EXISTS(SELECT 1 FROM m02_http_clock_events WHERE body->>'format'='M02_ROW_HUMAN_WAIT_V1'
                    AND body->>'projectId'=%s AND body->>'requestId'=%s AND body->>'requestVersion'=%s
                    AND body->>'rowId'=%s)''',(*params,row_id,*params,row_id,params[0],str(params[1]),str(params[2]),row_id)).fetchone()[0]
            if not used:
                return None
        if not row or not event:
            fail('CLOCK_RECONCILIATION_REQUIRED','Required first-start/pause projection or history is missing; row deadline cannot restart.',409)
        body = event[1]
        expected = {'projectId':params[0],'requestId':str(params[1]),'requestVersion':params[2],'rowId':row_id,
            'format':'M02_ROW_CLOCK_STATE_V1','sequence':event[0],'firstStartTick':row[0],
            'pausedAtTick':row[1],'humanPauseMilliseconds':row[2],'pauseProofRef':row[3]}
        if (digest(body)!=event[2] or row[4:]!=(event[0],event[2])
                or any(body.get(k)!=v or type(body.get(k)) is not type(v) for k,v in expected.items())):
            fail('CLOCK_RECONCILIATION_REQUIRED','Row clock projection disagrees with latest immutable first-start/pause state.',409)
        return {'firstStartTick':row[0],'pausedAtTick':row[1],'humanPauseMilliseconds':row[2],
            'pauseProofRef':row[3],'sequence':row[4],'sha256':row[5]}

    @staticmethod
    def _write_row_clock(connection,params,row_id,state,*,ticks,kind):
        previous_sequence = state.get('sequence',0)
        body = {'format':'M02_ROW_CLOCK_STATE_V1','projectId':params[0],'requestId':str(params[1]),
            'requestVersion':params[2],'rowId':row_id,'sequence':previous_sequence+1,'kind':kind,
            'firstStartTick':state['firstStartTick'],'pausedAtTick':state['pausedAtTick'],
            'humanPauseMilliseconds':state['humanPauseMilliseconds'],'pauseProofRef':state['pauseProofRef'],
            'previousSha256':state.get('sha256'),'elapsedTick':ticks['elapsedTick'],
            'checkedAt':ticks['wall'].isoformat(),'clockPolicyVersion':'M02_DURABLE_CLOCK_V1'}
        body_hash=digest(body)
        connection.execute('''INSERT INTO m02_http_row_clock_events
            (project_id,request_id,request_version,row_id,sequence,body,body_sha256) VALUES(%s,%s,%s,%s,%s,%s,%s)''',
            (*params,row_id,previous_sequence+1,Jsonb(body),body_hash))
        connection.execute('''INSERT INTO m02_http_row_clocks
            (project_id,request_id,request_version,row_id,first_start_tick_ms,paused_at_tick_ms,human_pause_ms,
             pause_proof_ref,event_sequence,event_sha256) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT(project_id,request_id,request_version,row_id) DO UPDATE SET
                first_start_tick_ms=EXCLUDED.first_start_tick_ms,paused_at_tick_ms=EXCLUDED.paused_at_tick_ms,
                human_pause_ms=EXCLUDED.human_pause_ms,pause_proof_ref=EXCLUDED.pause_proof_ref,
                event_sequence=EXCLUDED.event_sequence,event_sha256=EXCLUDED.event_sha256''',
            (*params,row_id,state['firstStartTick'],state['pausedAtTick'],state['humanPauseMilliseconds'],
             state['pauseProofRef'],previous_sequence+1,body_hash))
        return state | {'sequence':previous_sequence+1,'sha256':body_hash}

    @staticmethod
    def _origin(connection,origin_group):
        row = connection.execute('''SELECT next_start_tick_ms,retry_after_tick_ms,revision,event_sha256
            FROM m02_http_origin_heads WHERE origin_group=%s FOR UPDATE''',(origin_group,)).fetchone()
        event = connection.execute('''SELECT sequence,body,body_sha256 FROM m02_http_origin_events
            WHERE origin_group=%s ORDER BY sequence DESC LIMIT 1''',(origin_group,)).fetchone()
        if not row and not event:
            used = connection.execute('''SELECT EXISTS(SELECT 1 FROM m02_http_resource_reservations WHERE origin_group=%s)
                OR EXISTS(SELECT 1 FROM m02_http_clock_events WHERE body->>'format'='M02_ORIGIN_RETRY_AFTER_V1'
                    AND body->>'originGroup'=%s)''',(origin_group,origin_group)).fetchone()[0]
            if not used:
                return {'nextStartTick':0,'retryAfterTick':0,'sequence':0,'sha256':None}
        if not row or not event:
            fail('ORIGIN_RECONCILIATION_REQUIRED','Required origin throttle projection or history is missing.',409)
        expected={'format':'M02_ORIGIN_STATE_V1','originGroup':origin_group,'sequence':event[0],
            'nextStartTick':row[0],'retryAfterTick':row[1]}
        if (digest(event[1])!=event[2] or row[2:]!=(event[0],event[2])
                or any(event[1].get(k)!=v or type(event[1].get(k)) is not type(v) for k,v in expected.items())):
            fail('ORIGIN_RECONCILIATION_REQUIRED','Origin projection disagrees with latest immutable throttle state.',409)
        return {'nextStartTick':row[0],'retryAfterTick':row[1],'sequence':row[2],'sha256':row[3]}

    @staticmethod
    def _write_origin(connection,origin_group,state,*,ticks,kind,proof_ref):
        sequence=state['sequence']+1
        body={'format':'M02_ORIGIN_STATE_V1','originGroup':origin_group,'sequence':sequence,'kind':kind,
            'nextStartTick':state['nextStartTick'],'retryAfterTick':state['retryAfterTick'],
            'previousSha256':state['sha256'],'proofRef':proof_ref,'usageTick':ticks['usageTick'],
            'checkedAt':ticks['wall'].isoformat(),'clockPolicyVersion':'M02_DURABLE_CLOCK_V1'}
        body_hash=digest(body)
        connection.execute('INSERT INTO m02_http_origin_events(origin_group,sequence,body,body_sha256) VALUES(%s,%s,%s,%s)',
            (origin_group,sequence,Jsonb(body),body_hash))
        connection.execute('''INSERT INTO m02_http_origin_heads(origin_group,next_start_tick_ms,retry_after_tick_ms,revision,event_sha256)
            VALUES(%s,%s,%s,%s,%s) ON CONFLICT(origin_group) DO UPDATE SET next_start_tick_ms=EXCLUDED.next_start_tick_ms,
                retry_after_tick_ms=EXCLUDED.retry_after_tick_ms,revision=EXCLUDED.revision,event_sha256=EXCLUDED.event_sha256''',
            (origin_group,state['nextStartTick'],state['retryAfterTick'],sequence,body_hash))
        return state | {'sequence':sequence,'sha256':body_hash}

    @staticmethod
    def _check(usage, *, requests=None, bytes_=None, active=None, concurrent=None, **scope):
        if (requests is not None and usage[0] + 1 > requests or bytes_ is not None and usage[1] > bytes_
                or active is not None and usage[2] > active or concurrent is not None and usage[3] + 1 > concurrent):
            fail('RESOURCE_LIMIT_EXCEEDED', 'The next physical request exceeds an effective resource scope.', 409, **scope)

    @staticmethod
    def _document_row_usage(connection, params, row_id):
        # Lazy import keeps the shared clock/HTTP ledger independent of engine
        # contracts while enforcing the same active budget in both directions.
        from .document_resource_state import row_usage
        return row_usage(connection,params,row_id)

    @staticmethod
    def _document_no_overrun(connection, params):
        from .document_resource_state import assert_no_overrun
        assert_no_overrun(connection,params)

    def reserve(self, connection, project_id, request, *, reservation_id, attempt_id, row_ids,
                origin_group, byte_allowance, active_milliseconds=30000, clock, cap_to_remaining=False,
                material_class='HTML', origin_guard=None, _sampled_clock=None):
        """Reserve one physical request and its full attribution to every row.

        The returned caps must be enforced independently by the transport and
        supervisor. Caller persists dispatch intent in this same transaction.
        """
        reservation_id, attempt_id = uuid(reservation_id), uuid(attempt_id)
        if (not isinstance(row_ids, (list, tuple)) or not row_ids or len(set(row_ids)) != len(row_ids)
                or any(not text(rid) for rid in row_ids) or not text(origin_group, 256)
                or not strict_integer(byte_allowance, 1) or not strict_integer(active_milliseconds, 1, 30000)
                or type(cap_to_remaining) is not bool):
            fail('INVALID_RESERVATION', 'Finite physical-request caps and distinct row bindings required.')
        row_ids = sorted(row_ids)
        self._lock(connection)
        prior = connection.execute('''SELECT body,body_sha256 FROM m02_http_resource_reservations
            WHERE project_id=%s AND reservation_id=%s''', (project_id, reservation_id)).fetchone()
        identity = {'projectId': project_id, 'requestId': request['requestId'], 'requestVersion': request['requestVersion'],
            'reservationId': reservation_id, 'attemptId': attempt_id, 'rowIds': row_ids,
            'originGroup': origin_group, 'byteAllowance': byte_allowance, 'activeMilliseconds': active_milliseconds}
        if material_class!='HTML':identity['materialClass']=material_class
        if cap_to_remaining:
            identity['requestedByteAllowance']=byte_allowance
            if prior: identity['byteAllowance']=prior[0]['byteAllowance']
        if prior:
            if digest(prior[0]) != prior[1]:
                fail('CORRUPT_RESOURCE_LEDGER', 'Reservation history failed verification.', 503)
            if any(prior[0].get(k) != v for k, v in identity.items()):
                fail('RESERVATION_KEY_CONFLICT', 'Reservation identity has different content.', 409)
            self._target(connection,project_id,reservation_id)
            # Historical replay is never another dispatch permission.
            return prior[0] | {'replayed': True}
        if _sampled_clock is None:
            ticks = self.sample_clock(connection, clock)
        else:
            ticks = _sampled_clock
            validate_clock_sample(clock)
            saved = connection.execute('''SELECT boot_id,monotonic_ms,usage_tick_ms,elapsed_tick_ms,
                wall_highwater,revision FROM m02_http_clock_head WHERE singleton''').fetchone()
            if saved != (clock['bootId'],clock['monotonicMilliseconds'],ticks['usageTick'],ticks['elapsedTick'],
                         ticks['wall'],ticks['revision']):
                fail('CLOCK_RECONCILIATION_REQUIRED','Reservation requires the same sampled clock checkpoint.',409)
        deadline = self._request(connection, project_id, request)
        if ticks['wall'] >= deadline:
            fail('REQUEST_DEADLINE_EXCEEDED', 'The absolute request deadline has passed.', 409)
        limits = request['effectiveLimits']
        required = {'rowRequests', 'rowBytes', 'requestRequests', 'requestBytes', 'global24hRequests',
            'global24hBytes', 'globalConcurrentRequests', 'originConcurrentRequests',
            'rowActiveSeconds', 'rowWallSeconds', 'originStartIntervalMilliseconds', 'htmlBytes'}
        if not required <= set(limits) or any(not strict_integer(limits[k], 1) for k in required):
            fail('PRODUCTION_RESOURCE_PROFILE_REQUIRED', 'A complete effective production profile is required.', 503)
        validate_http_allowance(limits,byte_allowance=byte_allowance,active_milliseconds=active_milliseconds,material_class=material_class)
        if connection.execute('''SELECT EXISTS(SELECT 1 FROM m02_http_resource_reservations r
            JOIN m02_http_resource_heads h USING(project_id,reservation_id)
            WHERE r.project_id=%s AND r.request_id=%s AND r.request_version=%s
            AND (GREATEST(h.transferred_bytes,h.expanded_bytes)>r.byte_allowance OR h.active_ms>r.active_ms))''',
            (project_id, request['requestId'], request['requestVersion'])).fetchone()[0]:
            fail('RESOURCE_OVERRUN_RECONCILIATION_REQUIRED', 'A supervisor resource overrun must be reconciled before dependent starts.', 409)
        # Unresolved charges never leave the rolling window, irrespective of age.
        global_usage = self._usage(connection, '(r.usage_tick_ms>%s OR '+UNRESOLVED_SQL+')',
            (ticks['usageTick']-WINDOW_MS,))
        if cap_to_remaining:
            byte_allowance=capped_byte_allowance(byte_allowance,limits['global24hBytes']-global_usage[1])
        self._check(global_usage, requests=limits['global24hRequests'],
            bytes_=limits['global24hBytes']-byte_allowance, concurrent=limits['globalConcurrentRequests'])
        origin=self._origin(connection,origin_group)
        throttle_remaining = max(origin['nextStartTick'], origin['retryAfterTick']) - ticks['usageTick']
        if origin_guard is not None:
            try:
                origin_guard(ticks['usageTick'])
            except CollectionError as error:
                if throttle_remaining > 0:
                    error.details['legacyThrottleMilliseconds'] = throttle_remaining
                raise
        if throttle_remaining > 0:
            fail('ORIGIN_THROTTLED', 'Origin group remains throttled or waiting for Retry-After.', 409,
                 retryAfterMilliseconds=throttle_remaining)
        self._check(self._usage(connection, 'r.origin_group=%s AND '+UNRESOLVED_SQL, (origin_group,)), concurrent=limits['originConcurrentRequests'])
        if not origin['sequence']:
            origin=self._write_origin(connection,origin_group,origin,ticks=ticks,kind='INITIALIZED',proof_ref='NO_PRIOR_HISTORY')
        params = (project_id, request['requestId'], request['requestVersion'])
        self._document_no_overrun(connection,params)
        request_usage=self._usage(connection, 'r.project_id=%s AND r.request_id=%s AND r.request_version=%s', params)
        # limitScope marks a budget spent for good: an open reservation may still return its allowance.
        scope={} if request_usage[3] else {'limitScope':'REQUEST'}
        if cap_to_remaining:
            byte_allowance=capped_byte_allowance(byte_allowance,limits['requestBytes']-request_usage[1],**scope)
        self._check(request_usage,
            requests=limits['requestRequests'], bytes_=limits['requestBytes']-byte_allowance, **scope)
        for row_id in row_ids:
            if not connection.execute('''SELECT 1 FROM m02_collection_rows WHERE project_id=%s AND request_id=%s
                AND request_version=%s AND row_id=%s FOR SHARE''', (*params, row_id)).fetchone():
                fail('ROW_BINDING_MISMATCH', 'Every shared consumer must belong to the immutable request.')
            row_usage = self._usage(connection, '''r.project_id=%s AND r.request_id=%s AND r.request_version=%s
                AND EXISTS(SELECT 1 FROM m02_http_resource_rows b WHERE b.project_id=r.project_id
                    AND b.reservation_id=r.reservation_id AND b.row_id=%s)''', (*params, row_id))
            document_usage=self._document_row_usage(connection,params,row_id)
            # One product's spent budget may not end a material that another product shares.
            scope={} if len(row_ids)>1 or row_usage[3] or document_usage['occupied'] else {'limitScope':'ROW'}
            if cap_to_remaining:
                byte_allowance=capped_byte_allowance(byte_allowance,limits['rowBytes']-row_usage[1],**scope)
            self._check(row_usage, requests=limits['rowRequests'], bytes_=limits['rowBytes']-byte_allowance,
                active=limits['rowActiveSeconds']*1000-active_milliseconds-document_usage['activeMilliseconds'], **scope)
            row_clock=self._row_clock(connection,params,row_id)
            if row_clock:
                if row_clock['pausedAtTick'] is not None:
                    fail('ROW_WAITING_HUMAN', 'Explicit human wait must close before starting dependent work.', 409)
                if ticks['elapsedTick']-row_clock['firstStartTick']-row_clock['humanPauseMilliseconds'] >= limits['rowWallSeconds']*1000:
                    fail('ROW_DEADLINE_EXCEEDED', 'The first-start row deadline has passed.', 409)
            elif material_class != 'ROBOTS':
                # Host prechecks retain full row charges without starting queued rows.
                self._write_row_clock(connection,params,row_id,{'firstStartTick':ticks['elapsedTick'],
                    'pausedAtTick':None,'humanPauseMilliseconds':0,'pauseProofRef':None},ticks=ticks,kind='FIRST_START')
        identity['byteAllowance']=byte_allowance
        body = {'format': 'M02_RESOURCE_RESERVATION_V1', **identity,
            'clockPolicyVersion': limits.get('clockPolicyVersion'), 'usageTick': ticks['usageTick'],
            'elapsedTick': ticks['elapsedTick'], 'reservedAt': ticks['wall'].isoformat(),
            'clockSample': dict(clock),'originStartIntervalMilliseconds':limits['originStartIntervalMilliseconds']}
        connection.execute('''INSERT INTO m02_http_resource_reservations
            (project_id,reservation_id,request_id,request_version,attempt_id,origin_group,byte_allowance,
             active_ms,usage_tick_ms,elapsed_tick_ms,body,body_sha256) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
            (project_id, reservation_id, request['requestId'], request['requestVersion'], attempt_id,
             origin_group, byte_allowance, active_milliseconds, ticks['usageTick'], ticks['elapsedTick'], Jsonb(body), digest(body)))
        for row_id in row_ids:
            connection.execute('''INSERT INTO m02_http_resource_rows
                (project_id,reservation_id,request_id,request_version,row_id) VALUES(%s,%s,%s,%s,%s)''',
                (project_id, reservation_id, request['requestId'], request['requestVersion'], row_id))
        connection.execute('''INSERT INTO m02_http_resource_heads
            (project_id,reservation_id,state,transferred_bytes,expanded_bytes,active_ms)
            VALUES(%s,%s,'RESERVED',%s,%s,%s)''', (project_id, reservation_id, byte_allowance, byte_allowance, active_milliseconds))
        self._event(connection, project_id, reservation_id, body)
        origin['nextStartTick']=ticks['usageTick']+limits['originStartIntervalMilliseconds']
        self._write_origin(connection,origin_group,origin,ticks=ticks,kind='REQUEST_RESERVED',proof_ref=reservation_id)
        return body | {'replayed': False}

    @staticmethod
    def _event(connection, project_id, reservation_id, body):
        sequence = connection.execute('''SELECT COALESCE(max(sequence),0)+1 FROM m02_http_resource_events
            WHERE project_id=%s AND reservation_id=%s''', (project_id, reservation_id)).fetchone()[0]
        connection.execute('''INSERT INTO m02_http_resource_events
            (project_id,reservation_id,sequence,body,body_sha256) VALUES(%s,%s,%s,%s,%s)''',
            (project_id, reservation_id, sequence, Jsonb(body), digest(body)))
        return sequence

    def settle(self, connection, project_id, *, reservation_id, transferred_bytes, expanded_bytes,
               active_milliseconds, outcome_known, dispatched=True, evidence_refs=None):
        """Known settlement includes proven stopped socket/process and actual totals.

        Failure/cancellation consumes actual costs. UNKNOWN keeps the full
        reservation; it can later transition to verified known settlement.
        """
        reservation_id = uuid(reservation_id)
        if (any(not strict_integer(v) for v in (transferred_bytes, expanded_bytes, active_milliseconds))
                or type(outcome_known) is not bool or type(dispatched) is not bool
                or not isinstance(evidence_refs, list) or not evidence_refs
                or any(not text(ref, 512) for ref in evidence_refs)):
            fail('SETTLEMENT_EVIDENCE_REQUIRED', 'Actual counters and verified execution/isolation evidence required.')
        self._lock(connection)
        reservation = connection.execute('''SELECT byte_allowance,active_ms FROM m02_http_resource_reservations
            WHERE project_id=%s AND reservation_id=%s''', (project_id, reservation_id)).fetchone()
        head = connection.execute('''SELECT state,settlement_sha256 FROM m02_http_resource_heads
            WHERE project_id=%s AND reservation_id=%s FOR UPDATE''', (project_id, reservation_id)).fetchone()
        if not reservation:
            fail('RESERVATION_NOT_FOUND', 'No project-scoped physical reservation exists.', 404)
        if not head:
            fail('CORRUPT_RESOURCE_LEDGER', 'Required resource projection is missing; retain immutable consumption history.',503)
        self._target(connection,project_id,reservation_id)
        prior_sample = connection.execute('''SELECT body,body_sha256 FROM m02_http_resource_events
            WHERE project_id=%s AND reservation_id=%s AND body->>'format'='M02_RESOURCE_SETTLEMENT_V1'
            ORDER BY sequence DESC LIMIT 1''', (project_id,reservation_id)).fetchone()
        if prior_sample:
            sample,sample_hash=prior_sample
            if digest(sample) != sample_hash:
                fail('CORRUPT_RESOURCE_LEDGER', 'Prior consumption telemetry failed verification.',503)
            if any(actual < sample[key] for actual,key in ((transferred_bytes,'transferredBytes'),
                    (expanded_bytes,'expandedBytes'),(active_milliseconds,'activeMilliseconds'))):
                fail('RESOURCE_TELEMETRY_INVALID', 'Verified observed consumption cannot decrease.',409)
        if not dispatched and any((transferred_bytes, expanded_bytes, active_milliseconds)):
            fail('RESOURCE_TELEMETRY_INVALID', 'Actual consumption contradicts proven non-dispatch.', 409)
        body = {'format': 'M02_RESOURCE_SETTLEMENT_V1', 'reservationId': reservation_id,
            'transferredBytes': transferred_bytes, 'expandedBytes': expanded_bytes,
            'activeMilliseconds': active_milliseconds, 'outcomeKnown': outcome_known,
            'dispatched': dispatched, 'evidenceRefs': evidence_refs,
            'limitExceeded': max(transferred_bytes, expanded_bytes) > reservation[0] or active_milliseconds > reservation[1]}
        body_hash = digest(body)
        if head[0] == 'SETTLED':
            if head[1] != body_hash:
                fail('SETTLEMENT_KEY_CONFLICT', 'Settled consumption is immutable.', 409)
            return body
        if head[0] == 'UNKNOWN' and head[1] == body_hash:
            return body
        state = 'SETTLED' if outcome_known else 'UNKNOWN'
        connection.execute('''UPDATE m02_http_resource_heads SET state=%s,charged_requests=%s,
            transferred_bytes=%s,expanded_bytes=%s,active_ms=%s,settlement_sha256=%s,revision=revision+1
            WHERE project_id=%s AND reservation_id=%s''',
            (state, int(dispatched) if outcome_known else 1,
             transferred_bytes if outcome_known else max(transferred_bytes, reservation[0]),
             expanded_bytes if outcome_known else max(expanded_bytes, reservation[0]),
             active_milliseconds if outcome_known else max(active_milliseconds, reservation[1]), body_hash, project_id, reservation_id))
        self._event(connection, project_id, reservation_id, body)
        return body

    def impose_retry_after(self, connection, origin_group, *, delay_milliseconds, clock):
        """The coordinator parses Retry-After without shortening it before this call."""
        if not text(origin_group, 256) or not strict_integer(delay_milliseconds):
            fail('INVALID_RETRY_AFTER', 'A finite nonnegative origin delay is required.')
        ticks = self.sample_clock(connection, clock)
        origin=self._origin(connection,origin_group)
        body = {'format':'M02_ORIGIN_RETRY_AFTER_V1','originGroup':origin_group,
            'delayMilliseconds':delay_milliseconds,'notBeforeUsageTick':ticks['usageTick']+delay_milliseconds,
            'clockSample':dict(clock),'checkedAt':ticks['wall'].isoformat(),
            'clockPolicyVersion':'M02_DURABLE_CLOCK_V1'}
        event_id=str(uuid4())
        connection.execute('INSERT INTO m02_http_clock_events(event_id,body,body_sha256) VALUES(%s,%s,%s)',
            (event_id,Jsonb(body),digest(body)))
        origin['retryAfterTick']=max(origin['retryAfterTick'],ticks['usageTick']+delay_milliseconds)
        self._write_origin(connection,origin_group,origin,ticks=ticks,kind='RETRY_AFTER',proof_ref=event_id)
        return ticks

    def attach_row(self, connection, project_id, request, *, reservation_id, row_id, clock):
        """Attach a shared fetch only after checking the new row's full charge.

        Physical request/global counters remain unchanged. Attachment is an
        append-only attribution event, distinct from the original reservation.
        """
        reservation_id = uuid(reservation_id)
        if not text(row_id):
            fail('INVALID_ROW_BINDING', 'An exact immutable row identity is required.')
        ticks = self.sample_clock(connection, clock)
        if ticks['wall'] >= self._request(connection, project_id, request):
            fail('REQUEST_DEADLINE_EXCEEDED', 'The absolute request deadline has passed.', 409)
        params = (project_id, request['requestId'], request['requestVersion'])
        self._target(connection,project_id,reservation_id)
        value = connection.execute('''SELECT h.charged_requests,GREATEST(h.transferred_bytes,h.expanded_bytes),h.active_ms,r.body
            FROM m02_http_resource_reservations r JOIN m02_http_resource_heads h USING(project_id,reservation_id)
            WHERE r.project_id=%s AND r.request_id=%s AND r.request_version=%s AND r.reservation_id=%s FOR UPDATE OF h''',
            (*params, reservation_id)).fetchone()
        if not value:
            if connection.execute('''SELECT 1 FROM m02_http_resource_reservations WHERE project_id=%s
                AND request_id=%s AND request_version=%s AND reservation_id=%s''',(*params,reservation_id)).fetchone():
                fail('CORRUPT_RESOURCE_LEDGER', 'Required shared-resource projection is missing.',503)
            fail('RESERVATION_NOT_FOUND', 'Shared material must belong to this exact request version.', 404)
        row_clock=self._row_clock(connection,params,row_id)
        if connection.execute('''SELECT 1 FROM m02_http_resource_rows
            WHERE project_id=%s AND reservation_id=%s AND row_id=%s''', (project_id,reservation_id,row_id)).fetchone():
            return {'reservationId':reservation_id,'rowId':row_id,'replayed':True}
        if not connection.execute('''SELECT 1 FROM m02_collection_rows WHERE project_id=%s AND request_id=%s
            AND request_version=%s AND row_id=%s FOR SHARE''', (*params,row_id)).fetchone():
            fail('ROW_BINDING_MISMATCH', 'Shared consumer is outside immutable request membership.')
        if not value[0]:
            fail('SHARED_FETCH_NOT_DISPATCHED', 'A proven unused reservation cannot supply a shared fetch.')
        limits = request['effectiveLimits']
        self._document_no_overrun(connection,params)
        document_usage=self._document_row_usage(connection,params,row_id)
        usage = self._usage(connection, '''r.project_id=%s AND r.request_id=%s AND r.request_version=%s
            AND EXISTS(SELECT 1 FROM m02_http_resource_rows b WHERE b.project_id=r.project_id
                AND b.reservation_id=r.reservation_id AND b.row_id=%s)''', (*params,row_id))
        self._check(usage, requests=limits['rowRequests'], bytes_=limits['rowBytes']-value[1],
            active=limits['rowActiveSeconds']*1000-value[2]-document_usage['activeMilliseconds'])
        if row_clock and (row_clock['pausedAtTick'] is not None or
                ticks['elapsedTick']-row_clock['firstStartTick']-row_clock['humanPauseMilliseconds'] >= limits['rowWallSeconds']*1000):
            fail('ROW_DEADLINE_OR_HUMAN_WAIT', 'Shared work cannot bypass row clock or human-only wait.',409)
        if not row_clock and value[3].get('materialClass') != 'ROBOTS':
            # _target verified this immutable reservation before classification.
            self._write_row_clock(connection,params,row_id,{'firstStartTick':ticks['elapsedTick'],
                'pausedAtTick':None,'humanPauseMilliseconds':0,'pauseProofRef':None},ticks=ticks,kind='FIRST_START_SHARED')
        connection.execute('''INSERT INTO m02_http_resource_rows
            (project_id,reservation_id,request_id,request_version,row_id) VALUES(%s,%s,%s,%s,%s)''',
            (project_id,reservation_id,request['requestId'],request['requestVersion'],row_id))
        body = {'format':'M02_SHARED_RESOURCE_ATTACHMENT_V1','reservationId':reservation_id,'rowId':row_id,
            'attributedRequests':value[0],'attributedBytes':value[1],'attributedActiveMilliseconds':value[2],
            'elapsedTick':ticks['elapsedTick']}
        self._event(connection,project_id,reservation_id,body)
        return body | {'replayed':False}

    def human_wait(self, connection, project_id, request, *, row_ids, waiting, proof_ref, clock):
        """Caller proves ALL remaining work awaits the named human decision.

        Active/unknown dispatches prevent a human pause. This does not pause
        the absolute request deadline or refund any active interval.
        """
        if type(waiting) is not bool or not text(proof_ref, 512) or not row_ids:
            fail('HUMAN_WAIT_PROOF_REQUIRED', 'Human-wait scope and decision reference required.')
        ticks = self.sample_clock(connection, clock)
        self._request(connection, project_id, request)
        params = (project_id, request['requestId'], request['requestVersion'])
        for row_id in sorted(set(row_ids)):
            usage = self._usage(connection, '''r.project_id=%s AND r.request_id=%s AND r.request_version=%s
                AND EXISTS(SELECT 1 FROM m02_http_resource_rows b WHERE b.project_id=r.project_id
                    AND b.reservation_id=r.reservation_id AND b.row_id=%s)''', (*params, row_id))
            document_usage=self._document_row_usage(connection,params,row_id)
            if waiting and (usage[3] or document_usage['occupied']):
                fail('ACTIVE_WORK_CANNOT_PAUSE', 'An active or unresolved dispatch cannot be a human-only pause.', 409)
            row=self._row_clock(connection,params,row_id)
            if not row:
                continue  # The row wall clock does not start during the initial queue.
            if waiting and row['pausedAtTick'] is None:
                row.update(pausedAtTick=ticks['elapsedTick'],pauseProofRef=proof_ref)
                row=self._write_row_clock(connection,params,row_id,row,ticks=ticks,kind='HUMAN_WAIT_STARTED')
            elif row['pausedAtTick'] is not None:
                if row['pauseProofRef'] != proof_ref:
                    fail('HUMAN_WAIT_PROOF_MISMATCH', 'Close the recorded human question scope.', 409)
                if not waiting:
                    row['humanPauseMilliseconds']+=ticks['elapsedTick']-row['pausedAtTick']
                    row.update(pausedAtTick=None,pauseProofRef=None)
                    row=self._write_row_clock(connection,params,row_id,row,ticks=ticks,kind='HUMAN_WAIT_CLOSED')
            event = {'format': 'M02_ROW_HUMAN_WAIT_V1', 'projectId': project_id,
                'requestId': request['requestId'], 'requestVersion': request['requestVersion'],
                'rowId': row_id, 'waiting': waiting, 'proofRef': proof_ref,
                'elapsedTick': ticks['elapsedTick'], 'clockPolicyVersion': 'M02_DURABLE_CLOCK_V1',
                'clockSample':dict(clock),'checkedAt':ticks['wall'].isoformat(),
                'rowClockSequence':row['sequence'],'rowClockSha256':row['sha256']}
            connection.execute('INSERT INTO m02_http_clock_events(event_id,body,body_sha256) VALUES(%s,%s,%s)',
                (str(uuid4()), Jsonb(event), digest(event)))
