"""Indexed candidate lookup and durable post-capture revalidation recovery."""
import hashlib
from copy import deepcopy
from psycopg.types.json import Jsonb

from . import contracts as c
from .discovery_store import scope, checked


class RevalidationStore:
    @staticmethod
    def current_revalidation_assignment(connection, project_id, request, row, intent, result):
        """Exact current assignment, or one proved unknown supervisor fence."""
        if str(row[7])!=intent['attemptId'] or row[8]!=intent['workerIdentity']:return False,None
        if row[3]==intent['assignmentGeneration']:return True,None
        unknown=bool(result and not result['settlement'].get('outcomeKnown') and result.get('result') is None)
        if not unknown or row[1]!='RECONCILIATION_REQUIRED' or row[3]!=intent['assignmentGeneration']+1:return False,None
        reason=connection.execute('''SELECT reason FROM m02_work_items
            WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s''',
            (*scope(project_id,request),intent['workId'])).fetchone()[0]
        receipts=connection.execute('''SELECT receipt_id,body,body_sha256 FROM m02_supervisor_receipts
            WHERE project_id=%s AND dispatch_id=%s AND kind='FENCED'
            AND body->'evidence'->>'reasonCode'=%s ORDER BY receipt_id LIMIT 8''',
            (project_id,intent['dispatchId'],reason)).fetchall()
        from .revalidation import require_unknown_fence
        for receipt_id,body,sha in receipts:
            checked(body,sha,'CORRUPT_SUPERVISOR_HISTORY')
            proof={'format':'M02_UNKNOWN_ASSIGNMENT_FENCE_V1','receiptId':str(receipt_id),'body':body,'sha256':sha,
                'fencedAssignment':{'state':row[1],'assignmentGeneration':row[3],
                    'attemptId':str(row[7]),'workerIdentity':row[8],'reason':reason}}
            try:require_unknown_fence(proof,intent)
            except c.CollectionError:continue
            return True,proof
        return False,None

    def inspect_revalidation_candidates(self, project_id, candidate):
        with self.connect() as connection:
            locked=self._lock(connection,project_id);request=candidate['request']
            row,_=self._work(connection,project_id,request,candidate['work']['workId'])
            self._basis(connection,project_id,request,locked,row[0])
            head=self.acquisition_head(connection,project_id,request,row[0]['workId'])
            target=self.target_work(row[0],head)
            exact=hashlib.sha256(self._exact_url(connection,project_id,request,target).encode()).hexdigest()
            rows=connection.execute('''SELECT capture_id,body_sha256 FROM m02_http_captures
                WHERE project_id=%s AND body->'requestedAddress'->>'exactSha256'=%s
                AND body->>'status'='200' AND body->>'method'='GET' AND body->>'bodyComplete'='true'
                ORDER BY body->>'acquiredAt' DESC,capture_id DESC LIMIT 32''',(project_id,exact)).fetchall()
            priors=[]
            for capture_id,sha in rows:
                try:
                    prior=self.resolve_prior_capture(connection,project_id,request,target,
                        {'captureId':str(capture_id),'sha256':sha},locked)
                except c.CollectionError as error:
                    if error.code in ('PRIOR_CAPTURE_NOT_REUSABLE','M02_INTEGRITY_RECONCILIATION_REQUIRED'):continue
                    raise
                priors.append(prior)
            return priors

    def inspect_pending_revalidation(self, project_id, *, after_dispatch_id=None):
        """Read a bounded identity before fallible per-material authority checks."""
        with self.connect() as connection:
            locked=self._lock(connection,project_id)
            if not locked[3]['requestId']:return None
            params=(project_id,locked[3]['requestId'],locked[3]['requestVersion'])
            pending=connection.execute('''SELECT dispatch_id FROM m02_revalidation_pending
                WHERE project_id=%s AND request_id=%s AND request_version=%s AND NOT completed
                AND (%s::uuid IS NULL OR dispatch_id>%s::uuid)
                ORDER BY dispatch_id LIMIT 1''',(*params,after_dispatch_id,after_dispatch_id)).fetchone()
            if not pending:return None
            intent=self._dispatch(connection,project_id,str(pending[0]));result=self._result(connection,project_id,str(pending[0]))
            request=self._request(connection,*params)
            row,_=self._work(connection,project_id,request,intent['workId'])
            return {'request':request,'work':row[0],'intent':intent,'result':result}

    def resolve_pending_revalidation(self, project_id, candidate):
        with self.connect() as connection:
            locked=self._lock(connection,project_id);request=candidate['request'];intent=candidate['intent']
            row,_=self._work(connection,project_id,request,intent['workId'])
            self._basis(connection,project_id,request,locked,row[0],purpose='PUBLICATION')
            current,_=self.current_revalidation_assignment(connection,project_id,request,row,intent,candidate['result'])
            if not current or row[1] not in (
                    'WAITING_DEPENDENCY','WAITING_RETRY','FAILED','QUEUED','RECONCILIATION_REQUIRED'):
                c.fail('REVALIDATION_ASSIGNMENT_SUPERSEDED','Pending material belongs to a superseded assignment.',409)
            target={**row[0],**intent.get('acquisitionTarget',{})}
            binding=intent.get('conditionalRevalidation') or intent.get('stalePriorIntent')
            return (self.resolve_prior_capture(connection,project_id,request,target,binding['priorCaptureRef'],locked,purpose='PUBLICATION')
                    if binding else None)

    def abandon_revalidation(self, project_id, candidate, code):
        """Scoped failed evidence cannot block unrelated work or mutate old heads."""
        with self.connect() as connection:
            locked=self._lock(connection,project_id);request=candidate['request'];intent=candidate['intent']
            if locked[0]['status']!='READY':c.fail('RESTORE_NOT_READY','Restore fences material bookkeeping.',503)
            pending=connection.execute('''SELECT completed FROM m02_revalidation_pending
                WHERE project_id=%s AND dispatch_id=%s FOR UPDATE''',(project_id,intent['dispatchId'])).fetchone()
            if not pending or pending[0]:return {'state':'REPLAYED'}
            row,_=self._work(connection,project_id,request,intent['workId'])
            current=((locked[3]['requestId'],locked[3]['requestVersion'])==(request['requestId'],request['requestVersion'])
                and row[3]==intent['assignmentGeneration'] and row[1] in
                ('WAITING_DEPENDENCY','WAITING_RETRY','FAILED','QUEUED','RECONCILIATION_REQUIRED'))
            if current:
                # An uncertain physical request remains reconciliatory, with
                # its ledger reservation intact; only its material is rejected.
                state='RECONCILIATION_REQUIRED' if row[1]=='RECONCILIATION_REQUIRED' else 'FAILED'
                connection.execute('''UPDATE m02_work_items SET state=%s,reason=%s,revision=revision+1
                    WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s
                    AND assignment_generation=%s''',(state,code,*scope(project_id,request),intent['workId'],intent['assignmentGeneration']))
                head=deepcopy(self.acquisition_head(connection,project_id,request,intent['workId']))
                if head and state!='RECONCILIATION_REQUIRED':
                    head.update(state='GAP',decision={'disposition':'GAP','code':code})
                    self.acquisition_event(connection,project_id,request,intent['workId'],head)
                self._event(connection,project_id,request,'PRIOR_MATERIAL_REJECTED',
                    {'dispatchId':intent['dispatchId'],'code':code},work_id=intent['workId'])
            self.close_revalidation(connection,project_id,intent['dispatchId'])
            return {'state':'GAP' if current else 'HISTORICAL','reasonCode':code}

    @staticmethod
    def close_revalidation(connection, project_id, dispatch_id):
        connection.execute('''UPDATE m02_revalidation_pending SET completed=true
            WHERE project_id=%s AND dispatch_id=%s AND NOT completed''',(project_id,dispatch_id))

    def reject_revalidation(self, project_id, candidate, code):
        """Persist a bounded unconditional retry, or a terminal scoped gap."""
        with self.connect() as connection:
            locked=self._lock(connection,project_id);request=candidate['request'];intent=candidate['intent']
            row,_=self._work(connection,project_id,request,intent['workId'])
            self._basis(connection,project_id,request,locked,row[0],purpose='PUBLICATION')
            pending=connection.execute('''SELECT completed FROM m02_revalidation_pending
                WHERE project_id=%s AND dispatch_id=%s FOR UPDATE''',(project_id,intent['dispatchId'])).fetchone()
            if not pending or pending[0]:return {'state':'REPLAYED'}
            if row[3]!=intent['assignmentGeneration'] or row[1]!='WAITING_DEPENDENCY':
                self.close_revalidation(connection,project_id,intent['dispatchId'])
                return {'state':'HISTORICAL'}
            head=deepcopy(self.acquisition_head(connection,project_id,request,intent['workId']))
            ordinal=head['attempt']['attemptOrdinal']
            from datetime import datetime
            retry=(ordinal<3 and datetime.fromisoformat(locked[4])<datetime.fromisoformat(head['attempt']['requestDeadlineAt']))
            decision={'format':'M02_ACQUISITION_DECISION_V1','disposition':'WAITING_RETRY' if retry else 'GAP',
                'code':code,'forceFullGet':True,'attemptOrdinal':ordinal,'hopOrdinal':head['attempt']['hopOrdinal'],
                'attemptId':head['attempt']['attemptId'],'responseRetained':True}
            if retry:decision.update(nextAttemptOrdinal=ordinal+1,dueAt=locked[4],requestDeadlineAt=head['attempt']['requestDeadlineAt'])
            head.update(state=decision['disposition'],decision=decision,forceFullGet=True,dueAt=decision.get('dueAt'))
            self.acquisition_event(connection,project_id,request,intent['workId'],head)
            connection.execute('''UPDATE m02_work_items SET state=%s,reason=%s,revision=revision+1,not_before=clock_timestamp()
                WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s
                AND assignment_generation=%s AND state='WAITING_DEPENDENCY' ''',
                ('WAITING_RETRY' if retry else 'FAILED',code,*scope(project_id,request),intent['workId'],intent['assignmentGeneration']))
            self.close_revalidation(connection,project_id,intent['dispatchId'])
            self._event(connection,project_id,request,'CONDITIONAL_REVALIDATION_REJECTED',
                {'dispatchId':intent['dispatchId'],'decision':decision},work_id=intent['workId'])
            return {'state':'FULL_GET_REQUIRED' if retry else 'GAP','decision':decision}

    def record_stale_material_use(self, project_id, candidate, *, prior_capture_ref, representation,
            prior_headers, current_capture_ref, response_headers, verified_bytes_ref,
            prior_request_headers, current_request_headers):
        """Failed network observation retains dated evidence without validation."""
        from .acquisition import freshness_decision
        from .acquisition_store import capture_representation
        from .revalidation import require_stale_intent
        with self.connect() as connection:
            locked=self._lock(connection,project_id);request=candidate['request'];intent=candidate['intent']
            row,_=self._work(connection,project_id,request,intent['workId']);work=row[0]
            self._basis(connection,project_id,request,locked,work,purpose='PUBLICATION')
            result=self._result(connection,project_id,intent['dispatchId']);dispatch=self._dispatch(connection,project_id,intent['dispatchId'])
            current=result['result']['response'] if result and result.get('admitted') else None
            unknown=bool(result and not result['settlement'].get('outcomeKnown') and result.get('result') is None)
            assignment_current,fence=self.current_revalidation_assignment(connection,project_id,request,row,dispatch,result)
            if ((not current and not unknown) or (current and (current['status'] in (200,304)
                    or current_capture_ref!={'captureId':current['responseId'],'sha256':c.digest(current)}))
                    or not assignment_current
                    or row[1] not in ('WAITING_RETRY','FAILED','QUEUED','RECONCILIATION_REQUIRED')):
                c.fail('MATERIAL_USE_MISMATCH','Stale use requires an exact admitted failed attempt.',409)
            binding=require_stale_intent(dispatch,prior_capture_ref,representation,current_request_headers)
            target={**work,**dispatch.get('acquisitionTarget',{})}
            prior=self.resolve_prior_capture(connection,project_id,request,target,prior_capture_ref,locked,purpose='PUBLICATION')
            if (c.digest(prior_headers)!=prior['body']['responseHeadersRef']['sha256']
                    or (current and c.digest(response_headers)!=current['responseHeadersRef']['sha256'])
                    or capture_representation(prior['body'],representation,prior_request_headers)!=representation
                    or (current and capture_representation(current,representation,current_request_headers)!=representation)
                    or verified_bytes_ref!=(prior['body'].get('decodedBlob') or prior['body'].get('rawBlob'))):
                c.fail('MATERIAL_USE_MISMATCH','Stale bytes and representation differ from retained prior.',409)
            decision=freshness_decision(representation,{'representationKey':representation,'captureRef':prior_capture_ref,
                'verifiedBytesRef':verified_bytes_ref,'acquiredAt':prior['body']['acquiredAt'],
                'requestId':prior['request']['requestId'],'responseHeaders':prior_headers},request_id=request['requestId'],
                current_grant_refs=prior['currentGrantRefs'],status=current['status'] if current else None,response_headers=response_headers,validation_failed=unknown,
                allow_stale=True,private_cache_reuse=locked[2]['bodies']['FRESHNESS']['privateCacheReuse'])
            if decision['disposition']!='STALE_PRIOR_ONLY':
                c.fail('MATERIAL_REVALIDATION_REJECTED','Prior is not permitted stale evidence.',409)
            existing=self.existing_dispatch_material_use(connection,project_id,request,work['workId'],intent['dispatchId'])
            if existing:
                if existing[1].get('decision')!=decision:c.fail('MATERIAL_USE_MISMATCH','Stale material replay differs.',409)
                self.close_revalidation(connection,project_id,intent['dispatchId'])
                return {'kind':'STALE_MATERIAL_USE','useId':existing[0],'sha256':existing[2],'decision':decision,'replayed':True}
            order=self.next_cache_observation(connection)
            policy=self.cache_reuse_policy(connection,project_id,prior_capture_ref,representation,as_of=order)
            body={'format':'M02_STALE_MATERIAL_USE_V1','workId':work['workId'],'decision':decision,
                'reuseObservationSequence':order,'cachePolicyProof':policy['proof'],
                'failedCaptureRef':current_capture_ref,'priorIntent':binding,'dispatchId':intent['dispatchId'],
                'failedDispatchRef':{'dispatchId':intent['dispatchId'],'resultSha256':c.digest(result)} if unknown else None,
                'assignmentFence':fence}
            use_id=c.digest(body)
            inserted=connection.execute('''INSERT INTO m02_material_uses(project_id,request_id,request_version,use_id,work_id,body,body_sha256)
                VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING''',
                (*scope(project_id,request),use_id,work['workId'],Jsonb(body),c.digest(body)))
            self.close_revalidation(connection,project_id,intent['dispatchId'])
            if inserted.rowcount:
                self._event(connection,project_id,request,'STALE_MATERIAL_USE_RECORDED',
                    {'useId':use_id,'failedCaptureRef':current_capture_ref},work_id=work['workId'])
            return {'kind':'STALE_MATERIAL_USE','useId':use_id,'sha256':c.digest(body),'decision':decision}
