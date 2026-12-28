"""Persist logical attempts separately from one-use transport dispatch UUIDs."""
from copy import deepcopy
import hashlib
from datetime import datetime, timedelta
from psycopg.types.json import Jsonb

from . import contracts as c
from .acquisition import start_attempt, response_decision, representation_key, freshness_decision
from .discovery_store import scope, checked, datetime_deadline
from .item_data import method_for
from .planner import _work


class AcquisitionStore:
    @staticmethod
    def acquisition_head(connection, project_id, request, work_id):
        row=connection.execute('''SELECT body,body_sha256,sequence FROM m02_acquisition_heads
            WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s FOR UPDATE''',
            (*scope(project_id,request),work_id)).fetchone()
        if not row:return None
        body=checked(row[0],row[1],'CORRUPT_ACQUISITION')
        event=connection.execute('''SELECT body,body_sha256 FROM m02_acquisition_events
            WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s AND sequence=%s''',
            (*scope(project_id,request),work_id,row[2])).fetchone()
        if not event or checked(*event)!=body:c.fail('CORRUPT_ACQUISITION','Attempt projection lacks immutable event.',503)
        return body

    @staticmethod
    def acquisition_event(connection, project_id, request, work_id, body):
        params=(*scope(project_id,request),work_id)
        seq=connection.execute('''SELECT COALESCE(max(sequence),0)+1 FROM m02_acquisition_events
            WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s''',params).fetchone()[0]
        connection.execute('''INSERT INTO m02_acquisition_events
            (project_id,request_id,request_version,work_id,sequence,body,body_sha256) VALUES(%s,%s,%s,%s,%s,%s,%s)''',
            (*params,seq,Jsonb(body),c.digest(body)))
        connection.execute('''INSERT INTO m02_acquisition_heads
            (project_id,request_id,request_version,work_id,sequence,body,body_sha256) VALUES(%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT(project_id,request_id,request_version,work_id) DO UPDATE
            SET sequence=EXCLUDED.sequence,body=EXCLUDED.body,body_sha256=EXCLUDED.body_sha256''',
            (*params,seq,Jsonb(body),c.digest(body)))
        return {'kind':'ACQUISITION_EVENT','workId':work_id,'sequence':seq,'sha256':c.digest(body)}

    @staticmethod
    def target_work(work, head):
        return {**work,**deepcopy(head.get('target',{}))} if head else work

    @staticmethod
    def dispatch_target(head):
        """Pure preview shared with attempt creation; does not admit an attempt.

        A retry starts at the original work address. Only a retained hop can
        override it. Due/state/chain/clock errors remain in preparation below.
        """
        return deepcopy(head.get('target', {})) if head and head['state'] != 'WAITING_RETRY' else {}

    def prepare_logical_attempt(self, connection, project_id, request, work, *, now, clock, retry_not_before_wall=None):
        head=self.acquisition_head(connection,project_id,request,work['workId'])
        current=datetime.fromisoformat(now)
        if (head and head['state']=='WAITING_RETRY'
                and datetime.fromisoformat(retry_not_before_wall or now)<datetime.fromisoformat(head['dueAt'])):
            c.fail('ACQUISITION_NOT_DUE','Retry retains its persisted due time.',409)
        new_attempt=head is None or head['state']=='WAITING_RETRY'
        if head and head['state'] not in ('WAITING_RETRY','PROPOSE_HOP'):
            c.fail('ACQUISITION_NOT_DISPATCHABLE','Attempt outcome must be resolved before another dispatch.',409)
        target=self.dispatch_target(head)
        if new_attempt:
            request_deadline = datetime_deadline(request)
            if retry_not_before_wall is not None and current >= request_deadline:
                c.fail('REQUEST_DEADLINE_EXCEEDED', 'The absolute request deadline has passed.', 409)
            ordinal=1 if head is None else head['decision']['nextAttemptOrdinal']
            attempt=start_attempt(c.digest({'request':request['fingerprint'],'workId':work['workId']}),
                ordinal=ordinal,started_at=current,request_deadline=request_deadline,
                attempt_seconds=request['effectiveLimits']['httpAttemptSeconds'])
            force_full=bool(head and head.get('forceFullGet'))
            head={'format':'M02_DURABLE_ACQUISITION_V1','logicalAcquisitionId':attempt['acquisitionId'],
                  'attempt':attempt,'target':target,'forceFullGet':force_full,'state':'RUNNING','decision':None,
                  'hostBootId':clock['bootId'],
                  'attemptDeadlineMonotonicMilliseconds':clock['monotonicMilliseconds']+
                      int((datetime.fromisoformat(attempt['deadlineAt'])-current).total_seconds()*1000)}
        else:
            head=deepcopy(head);head['attempt']=head['decision']['attempt'];head['state']='RUNNING'
            head['target']=target
            if head['hostBootId']!=clock['bootId']:
                c.fail('CLOCK_RECONCILIATION_REQUIRED','Redirect cannot reset a persisted attempt clock.',409)
        remaining=min(int((datetime.fromisoformat(head['attempt']['deadlineAt'])-current).total_seconds()*1000),
                      head['attemptDeadlineMonotonicMilliseconds']-clock['monotonicMilliseconds'])
        if remaining<=0:c.fail('HTTP_CHAIN_DEADLINE','The whole logical HTTP chain deadline has passed.',409)
        return head,remaining

    def ensure_redirect_robots(self, connection, project_id, request, work, origin, parent_ref, *, clock=None):
        plan=deepcopy(self.latest_plan(connection,project_id,request))
        previous_ref={'planRevision':plan['planRevision'],'sha256':c.digest(plan)}
        robots=next((w for w in plan['work'] if w.get('stage')=='ROBOTS' and w['origin']==origin),None)
        created=robots is None
        if created:
            robots=_work(request,work['rowIds'],origin+'/robots.txt',origin,'ROBOTS',[],
                         {'kind':'REDIRECT_ROBOTS','parentRef':parent_ref})
            plan['work'].append(robots)
        attached=self.stage_dependency_rows(connection,project_id,request,plan,robots,work['rowIds'],clock=clock)
        if not created and not attached:return robots['workId']
        revision=plan['planRevision']+1
        plan.update(previousRef=previous_ref,planRevision=revision)
        plan.pop('compatibilityDigest');plan['compatibilityDigest']=c.digest(plan)
        params=scope(project_id,request)
        connection.execute('''INSERT INTO m02_plan_versions(project_id,request_id,request_version,plan_revision,body,body_sha256)
            VALUES(%s,%s,%s,%s,%s,%s)''',(*params,revision,Jsonb(plan),c.digest(plan)))
        if created:
            connection.execute('''INSERT INTO m02_work_items
                (project_id,request_id,request_version,work_id,row_id,plan_revision,body,state,reason,deadline_at)
                VALUES(%s,%s,%s,%s,%s,%s,%s,'QUEUED','SOURCE_ACCESS_CHECK_REQUIRED',%s)''',
                (*params,robots['workId'],robots['rowId'],revision,Jsonb(robots),datetime_deadline(request)))
        for row_id in work['rowIds']:
            connection.execute('''INSERT INTO m02_http_work_bindings(project_id,request_id,request_version,work_id,row_id)
                VALUES(%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING''',(*params,robots['workId'],row_id))
        return robots['workId']

    def finish_logical_attempt(self, connection, project_id, request, work, intent, response, *, headers=(), redirect_address=None, clock=None):
        head=self.acquisition_head(connection,project_id,request,work['workId'])
        if not head or head['state']!='RUNNING' or head['attempt']!=intent['logicalAttempt']:
            c.fail('ACQUISITION_ASSIGNMENT_CHANGED','Logical attempt changed before settlement.',409)
        now=connection.execute('SELECT clock_timestamp()').fetchone()[0].isoformat()
        retry_wall = None
        if intent.get('reconciledClock'):
            from .ledger import validate_clock_sample
            validate_clock_sample(clock)
            reserved = intent['reservation']
            elapsed = clock['monotonicMilliseconds'] - reserved['clockSample']['monotonicMilliseconds']
            if clock['bootId'] != intent['hostBootId'] or elapsed < 0:
                c.fail('CLOCK_RECONCILIATION_REQUIRED', 'Completion cannot reset a reconciled attempt clock.', 409)
            retry_wall = now
            now = max(datetime.fromisoformat(now), datetime.fromisoformat(reserved['reservedAt'])
                      + timedelta(milliseconds=elapsed)).isoformat()
        error=None
        if response:
            for gap in response.get('gaps',[]):
                if gap.get('code') in ('BODY_SIZE_LIMIT','EXPANDED_SIZE_LIMIT','DECOMPRESSION_LIMIT'):
                    error='SIZE_LIMIT'
            if response.get('bodyComplete') is False:error='CORRUPT_BODY'
            if response.get('materialStatus') in ('TYPE_MISMATCH','CORRUPT_BODY','UNSUPPORTED_TYPE','CHALLENGE','LOGIN_REQUIRED'):
                error=response['materialStatus']
        complete=bool(response and response.get('bodyComplete') is True
            and not any(gap.get('scope')=='CONTENT_DECODING' for gap in response.get('gaps',[])))
        if (error is None and complete and (work['stage'],work['materialClass'])==('ROBOTS','ROBOTS')
                and response['status'] in (404,410) and response.get('challengeDetected') is True):
            error='CHALLENGE'
        decision=response_decision(head['attempt'],now=now,status=response['status'] if response else None,
            error=error,headers=headers,redirect_ref=response.get('redirectProposal') if response else None,
            current_grant_refs=[intent['access']],outcome_verified=bool(response),
            work_stage=work['stage'],material_class=work['materialClass'],
            response_complete=complete,retry_wall=retry_wall,retry_safe=method_for(work['materialClass'])=='GET')
        if (method_for(work['materialClass']) != 'GET'
                and decision['disposition'] not in {'VERIFY_NEW_CAPTURE', 'GAP', 'RECONCILIATION_REQUIRED'}):
            # No answer leads to a second POST: neither a redirect nor an unsolicited 304.
            decision = {**decision, 'disposition': 'GAP', 'code': 'ITEM_DATA_ANSWER_NOT_USABLE'}
        bounded_navigation = (work['stage'], work['materialClass']) in {('ROBOTS', 'ROBOTS'), ('SITEMAP', 'SITEMAP')}
        if (decision['disposition'] == 'PROPOSE_HOP' and work.get('locator', {}).get('kind') == 'PASSPORT_ROUTE'
                and work['locator'].get('route') in {'site_search_get', 'site_search_get_product'}):
            decision = {**decision, 'disposition': 'GAP', 'code': 'REVIEW_SEARCH_REDIRECT'}
        if decision['disposition'] == 'PROPOSE_HOP' and bounded_navigation and head['attempt']['hopOrdinal'] >= 3:
            decision = {**decision, 'disposition': 'GAP', 'code': 'REDIRECT_REVIEW_LIMIT'}
        if decision['disposition']=='PROPOSE_HOP':
            if not redirect_address or hashlib.sha256(redirect_address.encode()).hexdigest()!=response['redirectProposal']['exactSha256']:
                decision={**decision,'disposition':'GAP','code':'VERIFIED_REDIRECT_ADDRESS_REQUIRED'}
            else:
                from urllib.parse import urlsplit, urljoin
                from .discovery import split_address
                from .http_transport import TransportError
                try:
                    # Validate the retained Location above, then resolve it
                    # against this exact hop. Preserve query order/signatures.
                    base=self._exact_url(connection,project_id,request,self.target_work(work,head))
                    if bounded_navigation:
                        location = urlsplit(redirect_address)
                        if ((location.scheme and not location.netloc)
                                or any(ord(char) <= 32 or ord(char) == 127 or char == '\\'
                                       for char in redirect_address)):
                            raise ValueError('Malformed Location')
                    redirect_address,_=split_address(urljoin(base,redirect_address))
                except (TransportError,ValueError,TypeError):
                    code = 'REDIRECT_REVIEW_UNSUPPORTED_ADDRESS' if bounded_navigation else 'UNSUPPORTED_REDIRECT_ADDRESS'
                    decision={**decision,'disposition':'GAP','code':code}
                else:
                    if bounded_navigation:
                        from .domain_boundary import PSL_SHA256, PSL_VERSION, common_registered_domain
                        registered = common_registered_domain(base, redirect_address)
                        hop = head['attempt']['hopOrdinal']
                        base_sha = c.digest(base)
                        history = head.get('boundedRedirectHistory', [base_sha] if hop == 0 else None)
                        target_sha = c.digest(redirect_address)
                        if not registered:
                            code = 'REDIRECT_REVIEW_FOREIGN_DOMAIN'
                        elif (not isinstance(history, list) or len(history) != hop + 1
                              or history[-1] != base_sha or any(not c.sha256(value) for value in history)):
                            code = 'REDIRECT_REVIEW_HISTORY_UNAVAILABLE'
                        elif target_sha in history:
                            code = 'REDIRECT_REVIEW_CYCLE'
                        else:
                            code = None
                        decision['redirectPolicy'] = {
                            'version': 'M02_BOUND_SITEMAP_REDIRECT_V1', 'pslVersion': PSL_VERSION,
                            'pslSha256': PSL_SHA256, 'registeredDomain': registered}
                        if code:
                            decision.update(disposition='GAP', code=code)
                        else:
                            head['boundedRedirectHistory'] = [*history, target_sha]
            if decision['disposition']=='PROPOSE_HOP':
                address={'format':'M02_PRIVATE_DISCOVERED_ADDRESS_V1','exactUrl':redirect_address,'exactSha256':c.digest(redirect_address)}
                connection.execute('''INSERT INTO m02_discovery_addresses
                    (project_id,request_id,request_version,exact_sha256,body,body_sha256) VALUES(%s,%s,%s,%s,%s,%s)
                    ON CONFLICT DO NOTHING''',(*scope(project_id,request),address['exactSha256'],Jsonb(address),c.digest(address)))
                origin='https://'+urlsplit(redirect_address).netloc
                parent={'captureId':response['responseId'],'sha256':c.digest(response)}
                parents=[] if work['stage']=='ROBOTS' else [self.ensure_redirect_robots(connection,project_id,request,work,origin,parent,clock=clock)]
                head['target']={'addressRef':{'kind':'DISCOVERED_ADDRESS','exactSha256':address['exactSha256']},
                                'origin':origin,'resourceId':c.digest({'url':redirect_address}),'parents':parents,
                                'dependencyRefs':[{'kind':'ACQUISITION','ref':parent}]+[
                                    {'kind':'ROBOTS','ref':{'workId':p}} for p in parents]}
        state={'PROPOSE_HOP':'QUEUED','WAITING_RETRY':'WAITING_RETRY','VERIFY_NEW_CAPTURE':'SUCCEEDED',
               'VALIDATE_PRIOR_REPRESENTATION':'WAITING_DEPENDENCY','GAP':'FAILED',
               'RECONCILIATION_REQUIRED':'RECONCILIATION_REQUIRED'}[decision['disposition']]
        reason=decision['code']
        if state=='SUCCEEDED' and work['materialClass'] in ('PDF','IMAGE'):
            reason='MATERIAL_ACQUIRED_REMAINING_UNREAD'
        head.update(state=decision['disposition'],decision=decision,dueAt=decision.get('dueAt'),lastCaptureId=response['responseId'] if response else None)
        ref=self.acquisition_event(connection,project_id,request,work['workId'],head)
        return {'state':state,'reason':reason,'decision':decision,'ref':ref}

    def resolve_prior_capture(self, connection, project_id, request, current_work, prior_capture_ref, locked, *,
                              purpose='DISPATCH', retained=False, resolved=None):
        """Prior capture closure under CURRENT work rights, never prior active basis."""
        basis_work = {'rowIds': current_work['rowIds']} if retained and purpose != 'DISPATCH' else current_work
        self._basis(connection,project_id,request,locked,basis_work,purpose=purpose,
                    **({'_resolved': resolved} if resolved is not None else {}))
        access=self._access(connection,project_id,request,current_work,locked[4])
        row=connection.execute('''SELECT body,body_sha256,response_ref,request_id,request_version,dispatch_id
            FROM m02_http_captures WHERE project_id=%s AND capture_id=%s''',(project_id,prior_capture_ref['captureId'])).fetchone()
        if not row or checked(row[0],row[1]) is None or row[1]!=prior_capture_ref['sha256']:
            c.fail('PRIOR_CAPTURE_MISMATCH','Prior capture reference failed integrity.',503)
        body=row[0];dispatch=self._dispatch(connection,project_id,str(row[5]));result=self._result(connection,project_id,str(row[5]))
        prior_request=self._request(connection,project_id,str(row[3]),row[4])
        original_work,_=self._work(connection,project_id,prior_request,body['workId'])
        from .sources import source_role
        from urllib.parse import urlsplit
        exact = self._exact_url(connection,project_id,request,current_work)
        current_role=source_role(connection,project_id,manufacturer=request['manufacturer'],origin=current_work['origin'],
            path=urlsplit(exact).path or '/',resource_id=current_work['resourceId'])
        lineage={'projectId':project_id,'requestId':prior_request['requestId'],'requestVersion':prior_request['requestVersion'],
                 'requestFingerprint':prior_request['fingerprint'],'workId':body['workId'],
                 'attemptId':dispatch['attemptId'] if dispatch else None,
                 'assignmentGeneration':dispatch['assignmentGeneration'] if dispatch else None,
                 'reservationRef':dispatch['reservationId'] if dispatch else None,
                 'grantRef':dispatch['access'] if dispatch else None,'sourceRoleRef':dispatch['sourceRole'] if dispatch else None}
        if (not dispatch or not result or result.get('admitted') is not True
                or result.get('result',{}).get('response')!=body or result['result']['responseRef']!=row[2]
                or result.get('captureId')!=body['responseId']
                or dispatch['requestFingerprint']!=prior_request['fingerprint']
                or dispatch.get('workDefinitionSha256',original_work[0]['workDefinitionSha256'])!=original_work[0]['workDefinitionSha256']
                or dispatch['restoreGeneration']!=prior_request['preparedTaskRef']['restoreGeneration']
                or any(body.get(k)!=v or type(body.get(k)) is not type(v) for k,v in lineage.items())
                or body['requestedAddress']['exactSha256']!=hashlib.sha256(exact.encode()).hexdigest()
                or (not retained and body['grantRef']!=access) or body.get('acquisitionIdentity',{}).get('region')!=request.get('region')
                or body.get('acquisitionIdentity',{}).get('language')!=request.get('language')
                or body.get('status')!=200 or body.get('bodyComplete') is not True or body.get('method')!='GET'
                or body['sourceRoleRef']!=current_role
                or not (body.get('decodedBlob') or body.get('rawBlob'))):
            c.fail('PRIOR_CAPTURE_NOT_REUSABLE','Prior capture lacks matching current scoped authority/representation.',409)
        from .integrity import require_no_blob_integrity_fence
        from .packages import blob_references
        require_no_blob_integrity_fence(connection,project_id,blob_references(body))
        if retained:
            from .historical_grant import validate_historical_grant
            from .packages import validate_capture
            target = {**dispatch['work'], **dispatch.get('acquisitionTarget', {})}
            if (dispatch.get('hopOrdinal') != 0 or result.get('settlement', {}).get('dispatched') is not True
                    or target.get('origin') != current_work['origin']
                    or target.get('addressRef', {}).get('exactSha256') != c.digest(exact)
                    or target.get('materialClass') != current_work['materialClass']):
                c.fail('PRIOR_CAPTURE_NOT_REUSABLE', 'Retained original must be a direct stock dispatch.', 409)
            try:
                validate_capture(body, prior_request)
                validate_historical_grant(connection,project_id,prior_request,target,body,exact)
            except c.CollectionError as error:
                c.fail('PRIOR_CAPTURE_NOT_REUSABLE', 'Original capture or historical grant could not be verified.',
                       409, rejectedProof=error.code)
        key=representation_key(project_id=project_id,access_scope_ref=access,
            exact_address_sha256=body['requestedAddress']['exactSha256'],method=body['method'],
            language=body['acquisitionIdentity'].get('language'),region=body['acquisitionIdentity'].get('region'))
        return {'captureId':body['responseId'],'workId':body['workId'],'body':body,'sha256':row[1],
                'responseRef':row[2],'request':prior_request,'accessDomain':dispatch['accessDomain'],
                'currentGrantRefs':[access],'representationKey':key,
                **({'dispatchSha256':c.digest(dispatch),'resultSha256':c.digest(result)} if retained else {})}

    def record_material_use(self, project_id, candidate, *, prior_capture_ref, representation, prior_headers,
                            current_capture_ref, response_headers, verified_bytes_ref,
                            prior_request_headers=None, current_request_headers=None):
        """Coordinator verifies bytes/headers outside SQL before this seam.

        No boolean byte-verification token exists. The admitted ref must equal
        retained prior bytes; the package reader independently reopens it.
        """
        with self.connect() as connection:
            locked=self._lock(connection,project_id);request=candidate['request'];params=scope(project_id,request)
            row,_=self._work(connection,project_id,request,candidate['work']['workId']);work=row[0]
            current=connection.execute('''SELECT body,body_sha256 FROM m02_http_captures
                WHERE project_id=%s AND capture_id=%s AND request_id=%s AND request_version=%s AND work_id=%s''',
                (project_id,current_capture_ref['captureId'],request['requestId'],request['requestVersion'],work['workId'])).fetchone()
            if not current or checked(*current) is None or current[1]!=current_capture_ref['sha256']:
                c.fail('MATERIAL_USE_MISMATCH','Network validation must bind the exact retained capture.',409)
            target=self.captured_work(connection,project_id,request,work,current[0])
            prior=self.resolve_prior_capture(connection,project_id,request,target,prior_capture_ref,locked,purpose='PUBLICATION')
            if (current[0]['status']!=304 or current[0]['grantRef']!=prior['body']['grantRef']
                    or current[0]['acquisitionIdentity']['accessDomainHash']!=prior['body']['acquisitionIdentity']['accessDomainHash']
                    or c.digest(prior_headers)!=prior['body']['responseHeadersRef']['sha256']
                    or c.digest(response_headers)!=current[0]['responseHeadersRef']['sha256']
                    or capture_representation(prior['body'],representation,prior_request_headers)!=representation
                    or capture_representation(current[0],representation,current_request_headers)!=representation
                    or verified_bytes_ref!=(prior['body'].get('decodedBlob') or prior['body'].get('rawBlob'))):
                c.fail('MATERIAL_USE_MISMATCH','Verified bytes and network validation must bind exact retained captures.',409)
            dispatch_row=connection.execute('''SELECT dispatch_id FROM m02_http_captures WHERE project_id=%s AND capture_id=%s''',
                (project_id,current_capture_ref['captureId'])).fetchone()
            dispatch=self._dispatch(connection,project_id,str(dispatch_row[0]))
            admitted=self._result(connection,project_id,str(dispatch_row[0]))
            from .revalidation import require_intent, validator
            conditional=require_intent(dispatch,prior_capture_ref,representation,current_request_headers,response_headers)
            if validator(prior_headers)!=conditional['validator']:
                c.fail('CONDITIONAL_INTENT_REQUIRED','Selected validator differs from verified prior headers.',409)
            if (not admitted or not admitted.get('admitted') or admitted.get('captureId')!=current_capture_ref['captureId']
                    or admitted['result']['response']!=current[0] or row[3]!=dispatch['assignmentGeneration']
                    or row[1] not in ('WAITING_DEPENDENCY','SUCCEEDED')):
                c.fail('MATERIAL_USE_MISMATCH','304 acceptance requires its current admitted assignment.',409)
            validation={'format':'M02_REPRESENTATION_VALIDATION_V1','captureId':current[0]['responseId'],
                        'priorCaptureRef':prior_capture_ref,'representationKey':representation,
                        'representationKeySha256':representation['keySha256'],
                        'conditionalIntent':conditional,'dispatchId':str(dispatch_row[0])}
            validation_id=c.digest(validation);validation_ref={'validationId':validation_id,'sha256':c.digest(validation)}
            prior_body={'representationKey':representation,'captureRef':prior_capture_ref,'verifiedBytesRef':verified_bytes_ref,
                        'acquiredAt':prior['body']['acquiredAt'],'requestId':prior['request']['requestId'],'responseHeaders':prior_headers}
            decision=freshness_decision(representation,prior_body,request_id=request['requestId'],current_grant_refs=prior['currentGrantRefs'],
                status=current[0]['status'],response_headers=response_headers,validation_ref=validation_ref,
                private_cache_reuse=locked[2]['bodies']['FRESHNESS']['privateCacheReuse'])
            if decision['disposition']!='USE_VALIDATED_PRIOR':c.fail('MATERIAL_REVALIDATION_REJECTED','Representation cannot reuse prior bytes.',409,decision=decision)
            existing=self.existing_dispatch_material_use(connection,project_id,request,work['workId'],str(dispatch_row[0]))
            if existing:
                if existing[1].get('decision')!=decision:c.fail('MATERIAL_USE_MISMATCH','Material replay differs.',409)
                self.close_revalidation(connection,project_id,str(dispatch_row[0]))
                return {'kind':'MATERIAL_USE','useId':existing[0],'sha256':existing[2],'decision':decision,'replayed':True}
            order=self.next_cache_observation(connection)
            policy=self.cache_reuse_policy(connection,project_id,prior_capture_ref,representation,as_of=order)
            body={'format':'M02_MATERIAL_USE_V1','workId':work['workId'],'decision':decision,
                'dispatchId':str(dispatch_row[0]),'reuseObservationSequence':order,'cachePolicyProof':policy['proof']};use_id=c.digest(body)
            previous=connection.execute('''SELECT body,body_sha256 FROM m02_material_uses
                WHERE project_id=%s AND request_id=%s AND request_version=%s AND use_id=%s''',(*params,use_id)).fetchone()
            if previous:
                if checked(*previous)!=body:c.fail('MATERIAL_USE_MISMATCH','Material replay differs.',503)
                self.close_revalidation(connection,project_id,str(dispatch_row[0]))
                return {'kind':'MATERIAL_USE','useId':use_id,'sha256':c.digest(body),'decision':decision,'replayed':True}
            if row[1]!='WAITING_DEPENDENCY':c.fail('ASSIGNMENT_CHANGED','Material use is no longer pending.',409)
            for table,id_column,key,value in [('m02_representation_validations','validation_id',validation_id,validation),
                                              ('m02_material_uses','use_id',use_id,body)]:
                connection.execute(f'''INSERT INTO {table}(project_id,request_id,request_version,{id_column},work_id,body,body_sha256)
                    VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING''',(*params,key,work['workId'],Jsonb(value),c.digest(value)))
            connection.execute('''UPDATE m02_work_items SET state='SUCCEEDED',reason='NETWORK_VALIDATED_PRIOR',revision=revision+1
                WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s AND state='WAITING_DEPENDENCY' ''',(*params,work['workId']))
            head=deepcopy(self.acquisition_head(connection,project_id,request,work['workId']))
            head.update(state='USE_VALIDATED_PRIOR',decision=decision,
                materialUseRef={'useId':use_id,'sha256':c.digest(body)},validationRef=validation_ref)
            self.acquisition_event(connection,project_id,request,work['workId'],head)
            self.close_revalidation(connection,project_id,str(dispatch_row[0]))
            self._event(connection,project_id,request,'MATERIAL_USE_RECORDED',{'useId':use_id,'validationId':validation_id},work_id=work['workId'])
            return {'kind':'MATERIAL_USE','useId':use_id,'sha256':c.digest(body),'decision':decision}


def capture_representation(capture, representation, request_headers=None):
    """Derive representation identity from one retained hop and exact Vary inputs."""
    identity=capture['acquisitionIdentity'];vary={}
    if identity.get('body')!={'kind':'NONE'}:
        c.fail('MATERIAL_USE_MISMATCH','Only retained bodyless acquisition identity is supported.',409)
    names=representation.get('varyRequestValues',{})
    if names or request_headers is not None:
        if not isinstance(request_headers,dict) or c.digest(request_headers)!=identity['representationHeadersRef']['sha256']:
            c.fail('MATERIAL_USE_MISMATCH','Request headers must match their retained exact artifact.',409)
        normalized={key.lower():value for key,value in request_headers.items()}
        if any(name not in normalized for name in names):
            c.fail('MATERIAL_USE_MISMATCH','Every Vary dimension requires its original request value.',409)
        vary={name:normalized[name] for name in names}
    return representation_key(project_id=capture['projectId'],access_scope_ref=capture['grantRef'],
        exact_address_sha256=capture['requestedAddress']['exactSha256'],method=capture['method'],
        language=identity.get('language'),region=identity.get('region'),vary_request_values=vary)
