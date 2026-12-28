"""Document reservations and observations under shared HTTP clock/row rules.

Caller holds restore/project admission authority. Known settlement and physical
release remain unavailable until typed dispatch/run/parent termination closure.
"""
import json

from psycopg.types.json import Jsonb
from .contracts import digest, fail, sha256, strict_integer
from .sources import text
from .ledger import ResourceLedger, uuid
from .profiles import RESOURCE_CEILINGS
from .document_resource_state import (COUNTERS, PAGE_LIMITS, RESERVATION, EVENT,
    counters, route_allowance, reconstruct, validate_measured_settlement,
    verified_records, belongs, assert_no_overrun)


def sample_document_clock(ledger, connection, clock):
    """Resolve a document sampler under the resource lock, next to the SQL wall reading."""
    if callable(clock):
        ledger._lock(connection)
        clock = clock()
    return clock, ledger.sample_clock(connection, clock)


class DocumentResourceLedger(ResourceLedger):
    _belongs = staticmethod(belongs)

    def verified_records(self, connection):
        return verified_records(connection)

    def row_usage(self, connection, params, row_id):
        selected = [r for r in self.verified_records(connection)
                    if belongs(r,params) and row_id in r['rows']]
        return {k:sum(r['charges'][k] for r in selected) for k in COUNTERS} | {
            'occupied':sum(r['occupied'] for r in selected)}

    def assert_no_overrun(self, connection, params):
        return assert_no_overrun(connection, params)

    @staticmethod
    def _http_no_overrun(connection, params):
        if connection.execute('''SELECT EXISTS(SELECT 1 FROM m02_http_resource_reservations r
            JOIN m02_http_resource_heads h USING(project_id,reservation_id)
            WHERE r.project_id=%s AND r.request_id=%s AND r.request_version=%s
            AND (GREATEST(h.transferred_bytes,h.expanded_bytes)>r.byte_allowance OR h.active_ms>r.active_ms))''',params).fetchone()[0]:
            fail('RESOURCE_OVERRUN_RECONCILIATION_REQUIRED','HTTP overrun blocks dependent document work.',409)

    def _limits(self,request,retained_limits=None):
        if retained_limits is not None and request.get('executionMode') != 'RETAINED_PROCESSING_V1':
            fail('RETAINED_DOCUMENT_BASIS_REQUIRED', 'Offline limits can only serve a retained successor.', 409)
        limits = request['effectiveLimits'] if retained_limits is None else retained_limits
        required = PAGE_LIMITS + ('requestHeavyPages','requestOcrPages','processMemoryBytes',
            'heavyMemoryBytes','temporaryBytes','heavyJobSeconds','rowActiveSeconds','rowWallSeconds','globalHeavyJobs')
        if (limits.get('clockPolicyVersion') != 'M02_DURABLE_CLOCK_V1' or any(
                not strict_integer(limits.get(k),1,RESOURCE_CEILINGS.get(k,{'requestHeavyPages':2000,
                'requestOcrPages':500}.get(k))) for k in required)):
            fail('PRODUCTION_RESOURCE_PROFILE_REQUIRED', 'Finite explicit document limits within installed ceilings required.',503)
        partition=getattr(self,'partition',None)
        if partition is not None and (limits['processMemoryBytes']>partition['processMemoryBytes'] or any(
                limits[key]>partition[key] for key in ('httpMemoryBytes','documentMemoryBytes','parentMemoryBytes'))):
            fail('DEPLOYMENT_CAPACITY_UNAVAILABLE','Request document pools exceed installed shared memory partition.',503)
        return limits

    def _row_admission(self, connection, params, row, limits, charges, ticks):
        if not connection.execute('''SELECT 1 FROM m02_collection_rows WHERE project_id=%s AND request_id=%s
            AND request_version=%s AND row_id=%s FOR SHARE''',(*params,row)).fetchone():
            fail('ROW_BINDING_MISMATCH','Document consumer is outside immutable request membership.')
        usage = self.row_usage(connection,params,row)
        for counter, limit in zip(COUNTERS[:3],PAGE_LIMITS):
            if usage[counter]+charges[counter] > limits[limit]:
                fail('RESOURCE_LIMIT_EXCEEDED','Document row page-attempt allowance exhausted.',409)
        http = self._usage(connection,'''r.project_id=%s AND r.request_id=%s AND r.request_version=%s
            AND EXISTS(SELECT 1 FROM m02_http_resource_rows b WHERE b.project_id=r.project_id
             AND b.reservation_id=r.reservation_id AND b.row_id=%s)''',(*params,row))
        if http[2]+usage['activeMilliseconds']+charges['activeMilliseconds'] > limits['rowActiveSeconds']*1000:
            fail('RESOURCE_LIMIT_EXCEEDED','Combined HTTP/document row active allowance exhausted.',409)
        row_clock = self._row_clock(connection,params,row)
        if row_clock and (row_clock['pausedAtTick'] is not None or ticks['elapsedTick']-
                row_clock['firstStartTick']-row_clock['humanPauseMilliseconds'] >= limits['rowWallSeconds']*1000):
            fail('ROW_DEADLINE_OR_HUMAN_WAIT','Document work cannot restart a row deadline or human pause.',409)
        remaining_wall = limits['rowWallSeconds']*1000
        if row_clock:
            remaining_wall -= ticks['elapsedTick']-row_clock['firstStartTick']-row_clock['humanPauseMilliseconds']
        if charges['activeMilliseconds'] > remaining_wall:
            fail('RESOURCE_LIMIT_EXCEEDED','Document allowance exceeds the original row wall deadline.',409)
        if not row_clock:
            self._write_row_clock(connection,params,row,{'firstStartTick':ticks['elapsedTick'],
                'pausedAtTick':None,'humanPauseMilliseconds':0,'pauseProofRef':None},ticks=ticks,kind='FIRST_START_DOCUMENT')

    @staticmethod
    def _event(connection, project, rid, *, previous, kind, data):
        sequence = previous['sequence']+1 if previous else 1
        body = {'format':EVENT,'projectId':project,'reservationId':rid,'sequence':sequence,
            'previousSha256':previous['eventSha256'] if previous else None,'kind':kind,'data':data}
        hashed = digest(body)
        connection.execute('''INSERT INTO m02_document_resource_events
            (project_id,reservation_id,sequence,body,body_sha256) VALUES(%s,%s,%s,%s,%s)''',
            (project,rid,sequence,Jsonb(body),hashed))
        return sequence, hashed

    @staticmethod
    def _head(connection, project, rid, sequence, hashed, state, charges, occupied=True):
        connection.execute('''INSERT INTO m02_document_resource_heads
            (project_id,reservation_id,sequence,event_sha256,state,charges,occupied) VALUES(%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT(project_id,reservation_id) DO UPDATE SET sequence=EXCLUDED.sequence,
            event_sha256=EXCLUDED.event_sha256,state=EXCLUDED.state,charges=EXCLUDED.charges,occupied=EXCLUDED.occupied''',
            (project,rid,sequence,hashed,state,Jsonb(charges),occupied))

    def reserve_document(self, connection, project_id, request, *, reservation_id, attempt_id,
                         job_sha256, row_ids, operation, physical_pages, route,
                         active_milliseconds, memory_bytes, temporary_bytes, clock, retained_limits=None):
        rid, attempt = uuid(reservation_id), uuid(attempt_id)
        pages = route_allowance(operation,physical_pages,route)
        limits = self._limits(request, retained_limits)
        if (not sha256(job_sha256) or not isinstance(row_ids,(list,tuple)) or not row_ids
                or any(not text(r) for r in row_ids) or len(set(row_ids)) != len(row_ids)
                or not strict_integer(active_milliseconds,1,limits['heavyJobSeconds']*1000)
                or not strict_integer(memory_bytes,1,limits['heavyMemoryBytes'] if pages[1] else limits['processMemoryBytes'])
                or not strict_integer(temporary_bytes,1,limits['temporaryBytes'])):
            fail('INVALID_DOCUMENT_RESERVATION','Explicit bounded document identity, consumers and physical caps required.')
        allowance = dict(zip(COUNTERS,(*pages,active_milliseconds,memory_bytes,temporary_bytes)))
        identity = {'format':RESERVATION,'projectId':project_id,'reservationId':rid,'requestId':request['requestId'],
            'requestVersion':request['requestVersion'],'attemptId':attempt,'jobSha256':job_sha256,
            'rowIds':sorted(row_ids),'operation':operation,'physicalPages':physical_pages,'route':route,'allowance':allowance}
        records = self.verified_records(connection)
        self._request(connection,project_id,request)
        prior = next((r for r in records if r['reservation']['projectId']==project_id and r['reservation']['reservationId']==rid),None)
        if prior:
            if any(prior['reservation'].get(k)!=v for k,v in identity.items()):
                fail('RESERVATION_KEY_CONFLICT','Document reservation replay changed immutable content.',409)
            return prior['reservation'] | {'replayed':True}
        _, ticks = sample_document_clock(self, connection, clock)
        deadline = self._request(connection,project_id,request)
        if ticks['wall'] >= deadline:
            fail('REQUEST_DEADLINE_EXCEEDED','Absolute request deadline passed.',409)
        if active_milliseconds > int((deadline-ticks['wall']).total_seconds()*1000):
            fail('RESOURCE_LIMIT_EXCEEDED','Document allowance exceeds the remaining absolute request deadline.',409)
        params = (project_id,request['requestId'],request['requestVersion'])
        self.assert_no_overrun(connection,params)
        self._http_no_overrun(connection,params)
        for key, cap in (('peakMemoryBytes','processMemoryBytes'),('temporaryBytes','temporaryBytes')):
            pool=limits.get('documentMemoryBytes',limits[cap]) if key=='peakMemoryBytes' else limits[cap]
            if sum(r['physicalHolds'][key] for r in records)+allowance[key] > pool:
                fail('RESOURCE_LIMIT_EXCEEDED','Global retained document physical capacity exhausted.',409)
        if sum(r['physicalHolds']['heavyJobs'] for r in records)+bool(pages[1]) > limits['globalHeavyJobs']:
            fail('RESOURCE_LIMIT_EXCEEDED','Global document heavy occupancy exhausted.',409)
        for key, cap in (('heavyPageAttempts','requestHeavyPages'),('ocrPageAttempts','requestOcrPages')):
            if sum(r['charges'][key] for r in records if self._belongs(r,params))+allowance[key] > limits[cap]:
                fail('RESOURCE_LIMIT_EXCEEDED','Request physical document page allowance exhausted.',409)
        for row in sorted(row_ids):
            self._row_admission(connection,params,row,limits,allowance,ticks)
        body = identity | {'usageTick':ticks['usageTick'],'elapsedTick':ticks['elapsedTick'],
            'clockPolicyVersion':'M02_DURABLE_CLOCK_V1'}
        connection.execute('''INSERT INTO m02_document_resource_reservations
            (project_id,reservation_id,request_id,request_version,attempt_id,job_sha256,body,body_sha256)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s)''',(*params[:1],rid,*params[1:],attempt,job_sha256,Jsonb(body),digest(body)))
        sequence, hashed = self._event(connection,project_id,rid,previous=None,kind='RESERVATION',data=body)
        for row in sorted(row_ids):
            connection.execute('''INSERT INTO m02_document_resource_rows
                (project_id,reservation_id,request_id,request_version,row_id,event_sequence) VALUES(%s,%s,%s,%s,%s,1)''',
                (project_id,rid,*params[1:],row))
        self._head(connection,project_id,rid,sequence,hashed,'RESERVED',allowance)
        return body | {'replayed':False}

    def _find(self, connection, project_id, request, rid):
        self._request(connection,project_id,request)
        params = (project_id,request['requestId'],request['requestVersion'])
        record = next((r for r in self.verified_records(connection) if self._belongs(r,params)
            and r['reservation']['reservationId']==rid),None)
        if not record:
            fail('RESERVATION_NOT_FOUND','Document reservation belongs to an exact request version.',404)
        return record, params

    def observe_document(self, connection, project_id, request, *, reservation_id, actual, evidence_refs):
        """Retain untrusted measurements, keeping all costs and occupancy held."""
        rid = uuid(reservation_id)
        actual = counters(actual)
        if not isinstance(evidence_refs,list) or not evidence_refs or any(not text(r,512) for r in evidence_refs):
            fail('SETTLEMENT_EVIDENCE_REQUIRED','Retained measurement evidence references required.')
        self._lock(connection)
        record, _ = self._find(connection,project_id,request,rid)
        if record['settlement'] is not None:
            fail('DOCUMENT_ALREADY_SETTLED','Final document measurements cannot be changed.',409)
        if record['actual'] and any(actual[k]<record['actual'][k] for k in COUNTERS):
            fail('RESOURCE_TELEMETRY_INVALID','Observed resource counters cannot decrease.',409)
        data = {'actual':actual,'evidenceRefs':evidence_refs}
        prior = connection.execute('''SELECT body FROM m02_document_resource_events WHERE project_id=%s
            AND reservation_id=%s AND body->>'kind'='OBSERVATION' ORDER BY sequence DESC LIMIT 1''',(project_id,rid)).fetchone()
        if prior and prior[0]['data']==data:
            return validate_measured_settlement(record['reservation'],actual) | {'replayed':True}
        result = validate_measured_settlement(record['reservation'],actual)
        sequence, hashed = self._event(connection,project_id,rid,previous=record['head'],kind='OBSERVATION',data=data)
        self._head(connection,project_id,rid,sequence,hashed,'UNKNOWN',result['charges'],record['occupied'])
        return result | {'replayed':False,'occupied':record['occupied']}

    @staticmethod
    def _retained_stop(connection, project_id, rid, closure):
        if not isinstance(closure,dict):
            fail('DOCUMENT_TERMINATION_PROOF_REQUIRED','Exact retained parent stop closure required.',409)
        row=connection.execute('''SELECT s.body,s.body_sha256 FROM m02_document_physical_stops s
            JOIN m02_document_dispatches d ON d.project_id=s.project_id AND d.dispatch_id=s.dispatch_id
            JOIN m02_supervisor_runs r ON r.project_id=s.project_id AND r.dispatch_id=s.dispatch_id AND r.run_id=s.run_id
            WHERE s.project_id=%s AND s.reservation_id=%s AND d.reservation_id=s.reservation_id''',(project_id,rid)).fetchone()
        if not row or digest(row[0])!=row[1] or closure.get('stopRef')!={'id':rid,'sha256':row[1]}:
            fail('DOCUMENT_TERMINATION_PROOF_REQUIRED','Stop must reopen exact retained dispatch/run evidence.',409)
        return row[0],{'id':rid,'sha256':row[1]}

    def release_document_physical(self,connection,project_id,request,*,reservation_id,closure):
        rid=uuid(reservation_id);self._lock(connection)
        record,_=self._find(connection,project_id,request,rid)
        stop,ref=self._retained_stop(connection,project_id,rid,closure)
        if not record['occupied']:
            if record['stopRef']!=ref:fail('DOCUMENT_STOP_CONFLICT','Physical stop replay changed.',409)
            return record|{'replayed':True}
        sequence,hashed=self._event(connection,project_id,rid,previous=record['head'],kind='PHYSICAL_STOP',data={'stopRef':ref})
        if stop['eventSequence']!=sequence:fail('DOCUMENT_STOP_CONFLICT','Stop event sequence changed.',409)
        self._head(connection,project_id,rid,sequence,hashed,record['head']['state'],record['charges'],False)
        return {'sequence':sequence,'sha256':hashed,'stopRef':ref,'occupied':False,'replayed':False}

    def settle_document(self,connection,project_id=None,request=None,*,reservation_id=None,closure=None,actual=None,completion_ref=None,accounting_ref=None,**unsupported):
        if unsupported or project_id is None or request is None or not isinstance(closure,dict):
            fail('DOCUMENT_TERMINATION_PROOF_REQUIRED','Exact retained parent execution closure is required.',409)
        rid=uuid(reservation_id);actual=counters(actual);self._lock(connection)
        record,_=self._find(connection,project_id,request,rid)
        stop,ref=self._retained_stop(connection,project_id,rid,closure)
        if record['occupied']:fail('DOCUMENT_PHYSICAL_STOP_REQUIRED','Physical stop event must precede known settlement.',409)
        completion=connection.execute('''SELECT canonical_body,body_sha256 FROM m02_document_completions
            WHERE project_id=%s AND dispatch_id=%s AND completion_sha256=%s''',
            (project_id,stop['dispatchId'],completion_ref.get('sha256'))).fetchone()
        accounting=connection.execute('''SELECT body,body_sha256 FROM m02_document_accounting
            WHERE project_id=%s AND dispatch_id=%s AND accounting_sha256=%s''',
            (project_id,stop['dispatchId'],accounting_ref.get('sha256'))).fetchone()
        if (not completion or digest(json.loads(completion[0]))!=completion[1] or not accounting or digest(accounting[0])!=accounting[1]
                or accounting[0].get('clockContinuity')!='SAME_BOOT_MONOTONIC' or accounting[0].get('actual')!=actual):
            fail('DOCUMENT_MEASUREMENTS_REQUIRED','Retained completion and continuous parent accounting required.',409)
        if record['actual'] and any(actual[k]<record['actual'][k] for k in COUNTERS):
            fail('RESOURCE_TELEMETRY_INVALID','Final measurements cannot decrease retained observed maxima.',409)
        data={'actual':actual,'evidenceRefs':[completion[1],accounting[1]],'stopRef':ref,
              'completionRef':completion_ref,'accountingRef':accounting_ref}
        if record['settlement']:
            if digest(record['settlement'])!=digest(data):fail('DOCUMENT_SETTLEMENT_CONFLICT','Known settlement replay changed.',409)
            return {'sequence':record['head']['sequence'],'sha256':record['head']['eventSha256'],'replayed':True}
        sequence,hashed=self._event(connection,project_id,rid,previous=record['head'],kind='SETTLEMENT',data=data)
        self._head(connection,project_id,rid,sequence,hashed,'SETTLED',actual,False)
        return {'sequence':sequence,'sha256':hashed,'actual':actual,'occupied':False,'replayed':False,
                'limitExceeded':any(actual[k]>record['reservation']['allowance'][k] for k in COUNTERS)}

    def attach_document_row(self, connection, project_id, request, *, reservation_id, row_id, clock):
        rid = uuid(reservation_id)
        if not text(row_id):
            fail('INVALID_ROW_BINDING','Exact immutable row identity required.')
        self._lock(connection)
        record, params = self._find(connection,project_id,request,rid)
        if row_id in record['rows']:
            return {'reservationId':rid,'rowId':row_id,'replayed':True}
        self.assert_no_overrun(connection,params)
        self._http_no_overrun(connection,params)
        _, ticks = sample_document_clock(self, connection, clock)
        if ticks['wall'] >= self._request(connection,project_id,request):
            fail('REQUEST_DEADLINE_EXCEEDED','Absolute request deadline passed.',409)
        self._row_admission(connection,params,row_id,self._limits(request),record['charges'],ticks)
        data = {'rowId':row_id,'attributedCharges':record['charges'],'elapsedTick':ticks['elapsedTick']}
        sequence, hashed = self._event(connection,project_id,rid,previous=record['head'],kind='ATTACHMENT',data=data)
        connection.execute('''INSERT INTO m02_document_resource_rows
            (project_id,reservation_id,request_id,request_version,row_id,event_sequence) VALUES(%s,%s,%s,%s,%s,%s)''',
            (project_id,rid,*params[1:],row_id,sequence))
        self._head(connection,project_id,rid,sequence,hashed,record['head']['state'],record['charges'],record['occupied'])
        return data | {'reservationId':rid,'replayed':False}
