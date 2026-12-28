"""Durable discovery coordinator boundary. No network or blob I/O in SQL locks."""
from copy import deepcopy
import re
from urllib.parse import urlsplit
from psycopg.types.json import Jsonb

from . import contracts as c
from .historical_grant import checked, validate_historical_grant
from .discovery import propose_expansion, policy_continuation_ref, MATERIAL_QUOTAS
from .planner import _work
from . import discovery_input as inputs


def scope(project_id, request):
    return project_id, request['requestId'], request['requestVersion']




class DiscoveryStore:
    @staticmethod
    def latest_plan(connection, project_id, request):
        row=connection.execute('''SELECT body,body_sha256 FROM m02_plan_versions
            WHERE project_id=%s AND request_id=%s AND request_version=%s ORDER BY plan_revision DESC LIMIT 1''',
            scope(project_id,request)).fetchone()
        if not row: c.fail('CORRUPT_PLAN','Immutable plan missing.',503)
        return checked(*row,'CORRUPT_PLAN')

    @staticmethod
    def mark_discovery_pending(connection, project_id, request, work, response):
        if response.get('status') in {301,302,303,307,308,304}: return
        if (response['status'] >= 400 and not response.get('extractionRef')
                and (work['stage'], work['materialClass']) != ('ROBOTS', 'ROBOTS')): return
        if not response.get('extractionRef') and work['stage'] not in {'ROBOTS','HTML','SITEMAP','CATALOG'}: return
        body={'format':'M02_DISCOVERY_PENDING_V1','captureId':response['responseId'],
              'captureSha256':c.digest(response),'workId':work['workId'],
              'extractionRef':response.get('extractionRef'),'materialClass':work['materialClass']}
        connection.execute('''INSERT INTO m02_discovery_pending
            (project_id,request_id,request_version,capture_id,work_id,body,body_sha256)
            VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING''',
            (*scope(project_id,request),response['responseId'],work['workId'],Jsonb(body),c.digest(body)))

    def inspect_pending_expansion(self, project_id):
        with self.connect() as connection:
            locked=self._lock(connection,project_id)
            if not locked[3]['requestId']: return None
            request=self._request(connection,project_id,locked[3]['requestId'],locked[3]['requestVersion'])
            self._basis(connection,project_id,request,locked)
            plan = self.latest_plan(connection, project_id, request)
            items=connection.execute('''SELECT p.work_id,p.capture_id,p.body,p.body_sha256 FROM m02_discovery_pending p
                WHERE p.project_id=%s AND p.request_id=%s AND p.request_version=%s
                AND NOT EXISTS(SELECT 1 FROM m02_discovery_consumptions x WHERE
                    (x.project_id,x.request_id,x.request_version,x.capture_id)=
                    (p.project_id,p.request_id,p.request_version,p.capture_id))
                AND NOT EXISTS(SELECT 1 FROM m02_work_events e WHERE
                    (e.project_id,e.request_id,e.request_version,e.work_id)=
                    (p.project_id,p.request_id,p.request_version,p.work_id)
                    AND e.kind='DISCOVERY_SOURCE_UNRESOLVED'
                    AND e.body->>'captureId'=CAST(p.capture_id AS text)
                    AND e.body->>'reasonCode'='SOURCE_ACCESS_REVOKED')
                ORDER BY p.work_id,p.capture_id LIMIT 128''',
                scope(project_id,request)).fetchall()
            # Verify the entire bounded page before deferring any item. A
            # corrupt deferred ROBOTS/capture must still fence the whole call.
            validated=[]
            from .packages import validate_capture
            for item in items:
                checked(item[2],item[3])
                if (item[2].get('format')!='M02_DISCOVERY_PENDING_V1' or item[2].get('workId')!=item[0]
                        or item[2].get('captureId')!=str(item[1])):
                    c.fail('CORRUPT_DISCOVERY_PARENT','Pending identity differs from its immutable scope.',503)
                row,_=self._work(connection,project_id,request,item[0])
                self._basis(connection,project_id,request,locked,row[0])
                capture=connection.execute('''SELECT body,body_sha256,response_ref FROM m02_http_captures
                    WHERE project_id=%s AND capture_id=%s AND request_id=%s AND request_version=%s AND work_id=%s''',
                    (project_id,item[1],request['requestId'],request['requestVersion'],item[0])).fetchone()
                retained = None
                if not capture and row[1] == 'SUCCEEDED':
                    retained = self.read_retained_association(connection, project_id, request, row[0], locked,
                                                              capture_id=str(item[1]), purpose='DISPATCH')
                    if retained:
                        capture = (retained['body'], retained['sha256'], retained['responseRef'])
                if not capture or checked(capture[0],capture[1])['responseId']!=str(item[1]) or capture[1]!=item[2]['captureSha256']:
                    c.fail('CORRUPT_DISCOVERY_PARENT','Pending expansion capture differs.',503)
                body=capture[0]
                if not retained and any(body.get(key)!=value or type(body.get(key)) is not type(value) for key,value in {
                        'projectId':project_id,'requestId':request['requestId'],'requestVersion':request['requestVersion'],
                        'requestFingerprint':request['fingerprint'],'workId':row[0]['workId']}.items()):
                    c.fail('CORRUPT_DISCOVERY_PARENT','Pending capture scope differs.',503)
                if retained:
                    target = row[0]
                else:
                    validate_capture(body,request)
                    target=self.captured_work(connection,project_id,request,row[0],body)
                    self.validate_discovery_grant(connection,project_id,request,target,body)
                validated.append((item,row,capture,target,retained))
            for item,row,capture,target,retained in validated:
                try:
                    access=self._access(connection,project_id,request,target,locked[4])
                except c.CollectionError as error:
                    if error.code!='SOURCE_ACCESS_DENIED': raise
                    access=None
                if not retained and access!=capture[0]['grantRef']:
                    if access is not None:
                        from .sources import _current
                        heads={body['grantId']:sha for body,sha in _current(connection,project_id,'access')}
                        if all(heads.get(ref['grantId'])==ref['sha256'] for ref in
                               (capture[0]['grantRef']['read'],capture[0]['grantRef']['archive'])):
                            c.fail('SOURCE_AUTHORITY_CHANGED','Unexplained discovery grant mismatch.',409)
                    from uuid import uuid5,NAMESPACE_URL
                    reason='SOURCE_ACCESS_REVOKED'
                    self._event(connection,project_id,request,'DISCOVERY_SOURCE_UNRESOLVED',
                        {'captureId':str(item[1]),'reasonCode':reason},work_id=row[0]['workId'],
                        event_id=str(uuid5(NAMESPACE_URL,'M02_DISCOVERY_SOURCE_UNRESOLVED:'+project_id+':'+str(item[1]))))
                    self.fail_product_work(connection,project_id,request,row[0],reason)
                    continue
                if row[0]['stage']=='ROBOTS':
                    comment_statuses=[plan.get('productDiscovery',{}).get(rid,{}).get(
                        'stages',[{'status':'SKIPPED'}])[0]['status'] for rid in row[0]['rowIds']]
                    # Shared hints wait for all active COMMENT acquisitions,
                    # then require an eligible row. All-failed/UNKNOWN rows
                    # cannot release hints; expansion excludes failed rows.
                    if (any(status in {'PENDING','RUNNING'} for status in comment_statuses)
                            or not any(status in {'COMPLETED','SKIPPED'} for status in comment_statuses)):
                        continue
                context = self.catalog_context(connection, project_id, request, plan, locked, route_work=row[0])
                deferred = catalog_capture_deferred(row[0], row[1], capture[0],
                    self.acquisition_head(connection, project_id, request, row[0]['workId'])) if row[0]['stage'] == 'CATALOG' else False
                return {'request':request,'work':row[0],'workState':row[1],'pending':item[2], **context,
                        'itemDataSites': locked[2].get('bodies', {}).get('COLLECTION', {}).get('verifiedItemData', {}),
                        'catalogDeferred': deferred,
                        **({'searchGetDeferred': search_capture_deferred(row[0], row[1], capture[0],
                            self.acquisition_head(connection, project_id, request, row[0]['workId']))}
                            if row[0].get('locator', {}).get('route') == 'site_search_get' else {}),
                        'capture':{'body':capture[0],'sha256':capture[1],'responseRef':capture[2]},
                        'plan':self.latest_plan(connection,project_id,request),
                        'sourcePolicy':self.product_source_policy(connection,project_id,request),
                        'exactUrl':self._exact_url(connection,project_id,request,target),
                        'originalExactUrl':self._exact_url(connection,project_id,request,row[0])}
            return None

    def validate_discovery_grant(self,connection,project_id,request,target,capture):
        return validate_historical_grant(connection,project_id,request,target,capture,
            self._exact_url(connection,project_id,request,target))

    @staticmethod
    def product_source_policy(connection, project_id, request):
        from .exact_url import checked_source_policy
        return checked_source_policy(connection, project_id, request)

    def catalog_context(self, connection, project_id, request, plan, locked, *, include_history=True, route_work=None):
        """SQL envelopes only; restricted body reads occur after this lock closes."""
        if not plan.get('productDiscovery'):
            return {'catalogFeeds': {}, 'catalogHistory': [], 'catalogBaseDigest': c.digest({})}
        item = connection.execute('SELECT body,body_sha256 FROM m02_http_private_inputs WHERE project_id=%s AND request_id=%s AND request_version=%s', scope(project_id, request)).fetchone()
        if not item or checked(*item, 'CORRUPT_PRIVATE_INPUT') is None or item[1] != request['privateInputRef']['sha256']:
            c.fail('CORRUPT_PRIVATE_INPUT', 'Catalog requires the canonical protected input.', 503)
        from .search.profile_installation import verify_private_pin
        passports = verify_private_pin(connection, project_id, request, item[0])
        from .catalog_profile import verify_private_pin as verify_catalog_pin
        feeds = verify_catalog_pin(connection, project_id, request, item[0])
        if not include_history:
            return {'catalogFeeds': feeds}
        history, failure = [], None
        for identity, feed in plan.get('catalogFeedsById', {}).items():
            for ref in feed['pages']:
                capture = connection.execute('''SELECT body,body_sha256,response_ref FROM m02_http_captures
                    WHERE project_id=%s AND request_id=%s AND request_version=%s AND capture_id=%s AND work_id=%s''',
                    (*scope(project_id, request), ref['captureId'], ref['workId'])).fetchone()
                if not capture or checked(capture[0], capture[1]) is None or capture[1] != ref['captureSha256']:
                    c.fail('CORRUPT_CATALOG_HISTORY', 'Catalog page capture changed.', 503)
                workrow, _ = self._work(connection, project_id, request, ref['workId'])
                work = workrow[0]
                self._basis(connection, project_id, request, locked, work)
                target = self.captured_work(connection, project_id, request, work, capture[0])
                self.validate_discovery_grant(connection, project_id, request, target, capture[0])
                from .integrity import require_no_blob_integrity_fence
                from .packages import blob_references
                require_no_blob_integrity_fence(connection, project_id, blob_references(capture[0]))
                try:
                    if capture[0]['grantRef'] != self._access(connection, project_id, request, target, locked[4]):
                        failure = 'CATALOG_INCOMPLETE'
                except c.CollectionError as error:
                    if error.code != 'SOURCE_ACCESS_DENIED':
                        raise
                    failure = 'CATALOG_INCOMPLETE'
                history.append({'feedId': identity, 'ref': deepcopy(ref), 'work': work,
                    'capture': {'body': capture[0], 'sha256': capture[1], 'responseRef': capture[2]},
                    'exactUrl': self._exact_url(connection, project_id, request, target)})
        visible_rows = ()
        if route_work is not None:
            from .search.visible_label import verified_visible_rows
            visible_rows = verified_visible_rows(passports, route_work, request['rows'])
        return {'catalogFeeds': feeds, 'catalogHistory': history, 'catalogFailure': failure,
                **({'visibleLabelRows': visible_rows} if visible_rows else {}),
                'catalogBaseDigest': c.digest(plan.get('catalogFeedsById', {}))}

    def inspect_catalog_html(self, project_id, request, urls, *, current_capture_id, deadline_monotonic=None):
        """Bounded SQL envelopes for row-specific retained HTML reconsumption."""
        if not isinstance(urls, list) or len(urls) > 2000:
            c.fail('CATALOG_INCOMPLETE', 'Partition retained HTML replay scope.')
        with self.connect() as connection:
            locked = self._lock(connection, project_id)
            current = self._request(connection, project_id, request['requestId'], request['requestVersion'])
            self._basis(connection, project_id, current, locked)
            if current['fingerprint'] != request['fingerprint']:
                c.fail('CATALOG_HISTORY_CHANGED', 'Replay request changed.', 409)
            plan = self.latest_plan(connection, project_id, current)
            charges = {c.digest({'requestFingerprint': request['fingerprint'], 'materialClass': 'HTML',
                'exactAddressSha256': c.digest(url)}): url for url in urls}
            found = {}
            from .catalog import check_deadline
            for definition in plan['work']:
                check_deadline(deadline_monotonic)
                url = charges.get(definition.get('logicalChargeKey'))
                if definition.get('materialClass') != 'HTML' or not url:
                    continue
                row, _ = self._work(connection, project_id, current, definition['workId'])
                if row[1] not in {'SUCCEEDED','FAILED','STOPPED_LIMIT','STOPPED_OPERATOR','RECONCILIATION_REQUIRED'}:
                    continue
                capture = self._capture(connection, project_id, current, row[0]['workId'])
                if not capture:
                    continue
                consumed = connection.execute('''SELECT EXISTS(SELECT 1 FROM m02_discovery_consumptions
                    WHERE project_id=%s AND request_id=%s AND request_version=%s AND capture_id=%s)''',
                    (*scope(project_id, current), capture['body']['responseId'])).fetchone()[0]
                if not consumed and capture['body']['responseId'] != current_capture_id:
                    continue
                self._validate_catalog_html(connection, project_id, current, locked, row[0], capture)
                found[url] = {'work': row[0], 'workState': row[1], 'capture': capture,
                    'exactUrl': self._exact_url(connection, project_id, current,
                        self.captured_work(connection, project_id, current, row[0], capture['body']))}
            return found

    def _validate_catalog_html(self, connection, project_id, request, locked, work, capture):
        from .packages import validate_capture
        expected = {'projectId': project_id, 'requestId': request['requestId'], 'requestVersion': request['requestVersion'],
            'requestFingerprint': request['fingerprint'], 'workId': work['workId']}
        if any(capture['body'].get(key) != value or type(capture['body'].get(key)) is not type(value) for key, value in expected.items()):
            c.fail('CORRUPT_CATALOG_REPLAY', 'Retained HTML is outside the exact request/work scope.', 503)
        validate_capture(capture['body'], request)
        self._basis(connection, project_id, request, locked, work)
        target = self.captured_work(connection, project_id, request, work, capture['body'])
        self.validate_discovery_grant(connection, project_id, request, target, capture['body'])
        if capture['body']['grantRef'] != self._access(connection, project_id, request, target, locked[4]):
            c.fail('SOURCE_AUTHORITY_CHANGED', 'Retained HTML replay requires current captured access.', 409)
        from .integrity import require_no_blob_integrity_fence
        from .packages import blob_references
        require_no_blob_integrity_fence(connection, project_id, blob_references(capture))

    def fail_product_work(self, connection, project_id, request, work, reason):
        from .discovery import transition_product_discovery
        if work['stage'] not in {'ROBOTS','HTML','SITEMAP','CATALOG'} or work.get('genericAcquisition'): return
        if work.get('locator', {}).get('kind') == 'PASSPORT_ROUTE':
            from .search.examination import reason as search_reason
            reason = search_reason(reason)
        if work['stage'] == 'CATALOG' and reason == 'LOGICAL_ATTEMPT_LIMIT':
            reason = 'CATALOG_INCOMPLETE'
        plan = self.latest_plan(connection,project_id,request)
        updated = deepcopy(plan)
        changed = False
        for rid in work['rowIds']:
            state = updated.get('productDiscovery',{}).get(rid)
            if not state or state['outcome'] != 'RUNNING': continue
            active = next(s['stage'] for s in state['stages'] if s['status'] in {'PENDING','RUNNING'})
            if work.get('productDiscoveryStage') not in (None,active): continue
            updated['productDiscovery'][rid] = transition_product_discovery(state,active,status='FAILED',reason=reason)
            changed = True
        if not changed: return
        updated.update(planRevision=plan['planRevision']+1,
            previousRef={'planRevision':plan['planRevision'],'sha256':c.digest(plan)})
        updated.pop('compatibilityDigest',None);updated['compatibilityDigest']=c.digest(updated)
        connection.execute('INSERT INTO m02_plan_versions(project_id,request_id,request_version,plan_revision,body,body_sha256) VALUES(%s,%s,%s,%s,%s,%s)',
            (*scope(project_id,request),updated['planRevision'],Jsonb(updated),c.digest(updated)))
        self._event(connection,project_id,request,'PRODUCT_DISCOVERY_INCOMPLETE',{'reason':reason,'rowIds':work['rowIds']},work_id=work['workId'])

    def refresh_product_failure(self, project_id, request, work_id):
        """Mirror terminal revalidation failure; never alter the acquisition."""
        with self.connect() as connection:
            locked=self._lock(connection,project_id)
            if locked[0]['status']!='READY' or (locked[3]['requestId'],locked[3]['requestVersion'])!=(request['requestId'],request['requestVersion']): return
            current=self._request(connection,project_id,request['requestId'],request['requestVersion'])
            if current['fingerprint']!=request['fingerprint']: return
            row,_=self._work(connection,project_id,current,work_id)
            if row[1] not in {'FAILED','STOPPED_LIMIT','STOPPED_OPERATOR','RECONCILIATION_REQUIRED'}: return
            reason=connection.execute('SELECT reason FROM m02_work_items WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s',(*scope(project_id,current),work_id)).fetchone()[0]
            self.fail_product_work(connection,project_id,current,row[0],reason)

    @staticmethod
    def _charge(connection, project_id, request, row_id, charge, material):
        body={'format':'M02_LOGICAL_ROW_CHARGE_V1','rowId':row_id,
              'logicalChargeKey':charge,'materialClass':material}
        connection.execute('''INSERT INTO m02_discovery_charges
            (project_id,request_id,request_version,row_id,logical_charge_key,material_class,body,body_sha256)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING''',
            (*scope(project_id,request),row_id,charge,material,Jsonb(body),c.digest(body)))

    def _history_plan(self, connection, project_id, request):
        plan=deepcopy(self.latest_plan(connection,project_id,request))
        usage={r['rowId']:{key:0 for key in ('rowCandidates','rowSearches',*MATERIAL_QUOTAS.values())}
               for r in request['rows']}
        charges={r['rowId']:[] for r in request['rows']}
        for row_id,key,kind,body,sha in connection.execute('''SELECT row_id,logical_charge_key,material_class,body,body_sha256
            FROM m02_discovery_charges WHERE project_id=%s AND request_id=%s AND request_version=%s
            ORDER BY row_id,logical_charge_key''',scope(project_id,request)):
            checked(body,sha)
            if body['rowId']!=row_id or body['logicalChargeKey']!=key or body['materialClass']!=kind:
                c.fail('CORRUPT_DISCOVERY_HISTORY','Logical charge columns disagree with evidence.',503)
            usage[row_id]['rowCandidates']+=1
            if kind in MATERIAL_QUOTAS: usage[row_id][MATERIAL_QUOTAS[kind]]+=1
            charges[row_id].append(key)
        if plan.get('usageByRow')!=usage or plan.get('chargedKeysByRow')!={r:sorted(v) for r,v in charges.items()}:
            # Seed ordering is retained for serializer compatibility; compare sets.
            if plan.get('usageByRow')!=usage or any(set(plan.get('chargedKeysByRow',{}).get(r,()))!=set(v) for r,v in charges.items()):
                c.fail('CORRUPT_DISCOVERY_QUOTAS','Plan projection differs from immutable logical charges.',503)
        return plan

    def stage_dependency_rows(self, connection, project_id, request, plan, dependency, row_ids, *, clock):
        """Stage additive dependency consumers and attribute all historical hops.

        Caller persists SQL bindings after inserting any new work, together with
        this immutable plan projection. Bootstrap ROBOTS is a dependency rather
        than a new logical candidate/material charge.
        """
        params=scope(project_id,request);work_id=dependency['workId']
        history=plan.setdefault('dependencyBindingsByWorkId',{})
        existing=set(dependency['rowIds'])|set(history.get(work_id,{}).get('rowIds',[]))
        added=set(row_ids)-existing
        if not added:return False
        reservations=connection.execute('''SELECT reservation_id FROM m02_http_dispatches
            WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s ORDER BY reservation_id''',
            (*params,work_id)).fetchall()
        if reservations and clock is None:
            c.fail('DISCOVERY_CLOCK_REQUIRED','Shared dependency attachment requires trusted attribution clock.',409)
        for row_id in sorted(added):
            for (reservation,) in reservations:
                self.ledger.attach_row(connection,project_id,request,reservation_id=str(reservation),row_id=row_id,clock=clock)
        history[work_id]={'kind':'ROBOTS','rowIds':sorted(existing|set(row_ids))}
        return True

    @staticmethod
    def historical_robots_parents(connection, project_id, request, work):
        """All dependency consumers shared by the original work and its hops.

        A later retry/head can forget an earlier redirect target. Immutable
        dispatches retain executed hops; acquisition events also retain a
        proposed hop whose ROBOTS was fetched before material dispatch.
        """
        parents=set(work.get('parents',[]));params=(*scope(project_id,request),work['workId'])
        for table,code in [('m02_http_dispatches','CORRUPT_DISPATCH'),('m02_acquisition_events','CORRUPT_ACQUISITION')]:
            for body,sha in connection.execute(f'''SELECT body,body_sha256 FROM {table}
                WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s''',params):
                checked(body,sha,code)
                target=body.get('acquisitionTarget',{}) if table=='m02_http_dispatches' else body.get('target',{})
                parents.update(target.get('parents',[]))
        return sorted(parents)

    def media_alias_history(self, connection, project_id, request, plan):
        """Current locked immutable IMAGE work/terminal index, built once per page.

        Earlier retries never outrank the head. Byte hashes are taken only from
        admitted complete terminal envelopes; the bridge still validates bytes.
        No history/work/charge is rewritten or refunded.
        """
        from .media_alias import VERSION
        from .packages import validate_capture
        records = connection.execute('''SELECT h.work_id,h.body,h.body_sha256,c.body,c.body_sha256
            FROM m02_acquisition_heads h LEFT JOIN m02_http_captures c
            ON c.project_id=h.project_id AND c.request_id=h.request_id AND c.request_version=h.request_version
            AND c.capture_id::text=h.body->>'lastCaptureId'
            WHERE h.project_id=%s AND h.request_id=%s AND h.request_version=%s''', scope(project_id, request)).fetchall()
        terminal = {}
        for wid, head, sha, capture, capture_sha in records:
            checked(head, sha)
            if capture is not None:
                checked(capture, capture_sha)
                validate_capture(capture, request)
                if capture.get('workId') != wid or capture.get('responseId') != head.get('lastCaptureId'):
                    c.fail('CORRUPT_ACQUISITION', 'Media terminal capture is outside its immutable work.', 503)
            terminal[wid] = (head, capture)
        revisions = dict(connection.execute('SELECT work_id,plan_revision FROM m02_work_items WHERE project_id=%s AND request_id=%s AND request_version=%s',scope(project_id,request)))
        bound_rows = {}
        for binding in plan.get('bindingsByProposalId',{}).values():
            bound_rows.setdefault(binding.get('workRef',{}).get('workId'),set()).update(binding.get('rowIds',[]))
        result = []
        for item in plan['work']:
            if item.get('materialClass') != 'IMAGE' or not item.get('logicalChargeKey'):
                continue
            url = self._exact_url(connection, project_id, request, item)
            head, capture = terminal.get(item['workId'], ({}, None))
            valid = bool(capture and head.get('state') == 'VERIFY_NEW_CAPTURE'
                and capture.get('status') == 200 and capture.get('bodyComplete') is True
                and capture.get('validationRequired') is False
                and capture.get('materialStatus') in {'ACQUIRED', 'ACQUIRED_READER_PENDING'}
                and capture.get('rawBlob'))
            # A current admitted 304 use remains a terminal acquisition. Its
            # retained prior bytes will be verified by the existing _prior path.
            prior = bool(capture and head.get('state') == 'USE_VALIDATED_PRIOR'
                         and capture.get('status') == 304 and head.get('materialUseRef') and head.get('validationRef'))
            record = {'url': url, 'rowIds': sorted(set(item['rowIds'])|bound_rows.get(item['workId'],set())), 'workId': item['workId'],
                'admissionRevision':revisions.get(item['workId'],2**63),
                'logicalChargeKey': item['logicalChargeKey'], 'validTerminal': valid or prior,
                'captureId': capture['responseId'] if valid or prior else '',
                'specificRefusal': head.get('state') in {'GAP','RECONCILIATION_REQUIRED'}, 'validatedPrior':prior}
            if valid:
                record['verifiedSha256'] = (capture.get('decodedBlob') or capture['rawBlob'])['sha256']
            elif prior:
                verified = head.get('decision', {}).get('verifiedBytesRef') or {}
                if verified.get('sha256'): record['verifiedSha256'] = verified['sha256']
            result.append(record)
        prior_rows = {rid for item in plan['work'] if terminal.get(item['workId'],({},None))[0].get('state')=='USE_VALIDATED_PRIOR'
            for rid in set(item['rowIds'])|bound_rows.get(item['workId'],set())}
        return result, prior_rows

    def append_plan_expansion(self, project_id, candidate, verified_result, *, clock=None):
        """Installed coordinator only; verified_result closure is read outside SQL.

        Recompute proposals under producer/authority/request lock. A stale plan
        cannot weaken limits. Capture marker + receipt + new plan commit together.
        """
        unversioned_input=verified_result if isinstance(verified_result,dict) and 'inputFormat' not in verified_result else None
        if unversioned_input is not None and not unversioned_input.get('rowIds'):
            c.fail('DISCOVERY_PARENT_CHANGED','Expansion must retain exact verified capture/extraction/scope.',409)
        try:
            if isinstance(verified_result, dict) and 'inputFormat' in verified_result:
                compact_input=inputs.validate_input(verified_result)
            else:
                compact_input=inputs.encode_input(verified_result)
            verified_result=inputs.decode_input(compact_input, source_input=True)
            input_hash=inputs.input_digest(compact_input)
        except inputs.DiscoveryInputError as error:
            c.fail(error.code, str(error), **error.details)
        with self.connect() as connection:
            locked=self._lock(connection,project_id)
            request=self._request(connection,project_id,candidate['request']['requestId'],candidate['request']['requestVersion'])
            params=scope(project_id,request);capture_id=candidate['pending']['captureId']
            previous=connection.execute('''SELECT body,body_sha256,input_sha256 FROM m02_discovery_consumptions
                WHERE project_id=%s AND request_id=%s AND request_version=%s AND capture_id=%s''',(*params,capture_id)).fetchone()
            if previous:
                receipt=checked(previous[0],previous[1])
                try:
                    saved_format=inputs.receipt_input_format(receipt)
                except inputs.DiscoveryInputError as error:
                    c.fail(error.code, str(error), **error.details)
                if saved_format is None:
                    # Immutable legacy receipts retain the old pre-expansion
                    # JSON normalization/hash and never run the V2 algorithm.
                    legacy={**compact_input['metadata'], 'linkProposals': [
                        dict(edge) for edge in inputs.LinkViews(compact_input)]}
                    replay_hash=c.digest(c.bounded_json(unversioned_input if unversioned_input is not None else legacy,
                                                        maximum=4_000_000))
                else:
                    replay_hash=input_hash
                if previous[2]!=replay_hash:
                    c.fail('EXPANSION_KEY_CONFLICT','Capture expansion already has different input.',409)
                if receipt.get('inputDigest')!=previous[2]:
                    c.fail('CORRUPT_DISCOVERY_HISTORY','Receipt input digest differs from immutable consumption.',503)
                return {'replayed':True,'receipt':receipt}
            workrow,_=self._work(connection,project_id,request,candidate['work']['workId'])
            work=workrow[0];self._basis(connection,project_id,request,locked,work)
            pending=connection.execute('''SELECT body,body_sha256 FROM m02_discovery_pending
                WHERE project_id=%s AND request_id=%s AND request_version=%s AND capture_id=%s''',(*params,capture_id)).fetchone()
            capture=connection.execute('''SELECT body,body_sha256 FROM m02_http_captures
                WHERE project_id=%s AND capture_id=%s AND request_id=%s AND request_version=%s AND work_id=%s''',
                (project_id,capture_id,request['requestId'],request['requestVersion'],work['workId'])).fetchone()
            retained = None
            if not capture and workrow[1] == 'SUCCEEDED':
                retained = self.read_retained_association(connection, project_id, request, work, locked,
                                                          capture_id=capture_id, purpose='DISPATCH')
                if retained:
                    capture = (retained['body'], retained['sha256'])
            expected_parent={'captureId':capture_id,'sha256':capture[1]} if capture else None
            robots_work=(work['stage'],work['materialClass'])==('ROBOTS','ROBOTS')
            expected_extraction=capture[0].get('extractionRef') if capture else None
            if expected_extraction is None and robots_work:
                expected_extraction=candidate['capture']['responseRef']
            no_extraction=expected_extraction is None and not robots_work
            if (not pending or checked(*pending)!=candidate['pending'] or not capture
                    or checked(*capture)!=candidate['capture']['body']
                    or verified_result.get('parentRef')!=expected_parent
                    or (capture[0]['status'] >= 400 and not capture[0].get('extractionRef')
                        and (work['stage'], work['materialClass']) != ('ROBOTS', 'ROBOTS'))
                    or 'extractionRef' not in verified_result
                    or verified_result['extractionRef']!=expected_extraction
                    or 'policyContinuationRef' in verified_result
                    or (no_extraction and (verified_result.get('discoveryOutcome')!='NO_EXTRACTION'
                        or len(verified_result['linkProposals'])!=0
                        or (unversioned_input is not None and 'linkProposals' not in unversioned_input)))
                    or (not no_extraction and 'discoveryOutcome' in verified_result)
                    or sorted(verified_result.get('rowIds',[]))!=sorted(work['rowIds'])
                    or verified_result.get('navigationDepth',0)!=work.get('navigationDepth',0)
                    or verified_result.get('productLinkDepth',0)!=work.get('productLinkDepth',0)):
                c.fail('DISCOVERY_PARENT_CHANGED','Expansion must retain exact verified capture/extraction/scope.',409)
            if not retained:
                target=self.captured_work(connection,project_id,request,work,capture[0])
                if capture[0]['grantRef']!=self._access(connection,project_id,request,target,locked[4]):
                    c.fail('SOURCE_AUTHORITY_CHANGED','Expansion requires current captured access.',409)
            else:
                target = work
            from .integrity import require_no_blob_integrity_fence
            from .packages import blob_references
            require_no_blob_integrity_fence(connection,project_id,blob_references(candidate['capture']))
            plan=self._history_plan(connection,project_id,request)
            from .search.visible_label import METHOD
            visible_rows = {rid for rid, decision in verified_result.get('productDecisions', {}).items()
                            if decision.get('reason') == METHOD}
            context = self.catalog_context(connection, project_id, request, plan, locked,
                                           route_work=work if visible_rows else None)
            if not visible_rows.issubset(context.get('visibleLabelRows', ())):
                c.fail('SEARCH_PASSPORT_REGISTRY_CHANGED', 'Visible label route no longer binds the exact row.', 409)
            if (verified_result.get('catalogBaseDigest', c.digest({})) != context['catalogBaseDigest']):
                c.fail('CATALOG_HISTORY_CHANGED', 'Catalog proof must be rebuilt against current immutable history.', 409)
            if context.get('catalogFailure'):
                verified_result = deepcopy(verified_result)
                verified_result['productFailure'] = 'CATALOG_INCOMPLETE'
            catalog_deferred = catalog_capture_deferred(work, workrow[1], capture[0],
                self.acquisition_head(connection, project_id, request, work['workId'])) if work['stage'] == 'CATALOG' else False
            if verified_result.get('catalogDeferred', False) != catalog_deferred:
                c.fail('CATALOG_WORK_STATE_CHANGED', 'Catalog retry state changed before proof admission.', 409)
            from .search.get_result import search_work
            if search_work(work):
                search_deferred = search_capture_deferred(work, workrow[1], capture[0],
                    self.acquisition_head(connection, project_id, request, work['workId']))
                if verified_result.get('searchGetDeferred') is not search_deferred:
                    c.fail('SEARCH_GET_WORK_STATE_CHANGED', 'Latest query capture changed before proof admission.', 409)
            from .catalog import feed_id, effective_cap
            descriptors = {feed_id(request, descriptor): descriptor for descriptor in context['catalogFeeds'].values()}
            if set(verified_result.get('catalogEvidence', {})) != set(descriptors):
                c.fail('CATALOG_PROOF_CHANGED', 'Proof must cover the complete protected feed scope.', 409)
            # Every prior page in a completion proof must equal current history.
            for identity, proof in verified_result.get('catalogEvidence', {}).items():
                descriptor = descriptors[identity]
                expected = [item['ref'] for item in context['catalogHistory'] if item['feedId'] == identity]
                if work['stage'] == 'CATALOG' and work.get('catalogFeedId') == identity and not catalog_deferred:
                    expected.append(catalog_page_reference(work, capture[0], capture[1]))
                if (proof.get('pages') != expected or proof.get('descriptorSha256') != c.digest(descriptor)
                        or len(expected) > effective_cap(descriptor, request['effectiveLimits'])
                        or any(ref['pageNumber'] != index for index, ref in enumerate(expected, 1))
                        or type(proof.get('complete')) is not bool
                        or proof.get('failureCode') not in (None, 'CATALOG_INCOMPLETE')
                        or (proof['complete'] and (not expected or proof.get('nextPage') is not None or proof['failureCode']))
                        or (not proof['complete'] and not proof['failureCode'] and proof.get('nextPage') != len(expected) + 1)):
                    c.fail('CATALOG_PROOF_CHANGED', 'Catalog proof does not close over every immutable page.', 409)
            if plan.get('productDiscovery'):
                from .http_transport import validate_url
                safe_url=validate_url(self._exact_url(connection,project_id,request,target)).safe_url
                original_safe=validate_url(self._exact_url(connection,project_id,request,work)).safe_url
                for decision in verified_result.get('productDecisions',{}).values():
                    expected=original_safe if decision.get('reason')=='NOT_OFFICIAL_DOMAIN' else safe_url
                    if decision.get('url')!=expected or decision.get('addressRef')!=work['addressRef']:
                        c.fail('PRODUCT_ADDRESS_EVIDENCE_MISMATCH','Candidate must retain its original attempt and captured address provenance.',503)
            for rid, replay in verified_result.get('catalogReplays', {}).items():
                row = next((row for row in request['rows'] if row['rowId'] == rid), None)
                replay_work, _ = self._work(connection, project_id, request, replay['workId'])
                replay_capture = self._capture(connection, project_id, request, replay['workId'])
                identity = {'requestFingerprint': request['fingerprint'], 'rowId': rid, 'stage': 'CATALOG',
                    'partSha256': c.digest(row['partText']) if row else None, 'workId': replay['workId'],
                    'captureRef': replay.get('captureRef')}
                if (not row or replay.get('replayId') != c.digest(identity)
                        or any(replay.get(key) != value for key, value in identity.items()) or not replay_capture
                        or replay['captureRef'] != {'captureId': replay_capture['body']['responseId'], 'sha256': replay_capture['sha256']}
                        or replay_work[0]['materialClass'] != 'HTML'
                        or replay_work[1] not in {'SUCCEEDED','FAILED','STOPPED_LIMIT','STOPPED_OPERATOR','RECONCILIATION_REQUIRED'}
                        or replay['decision']['addressRef'] != replay_work[0]['addressRef']
                        or c.digest(replay['url']) != replay_work[0]['addressRef']['exactSha256']):
                    c.fail('CATALOG_REPLAY_CHANGED', 'Retained HTML replay lineage changed.', 409)
                self._validate_catalog_html(connection, project_id, request, locked, replay_work[0], replay_capture)
                from .http_transport import validate_url
                replay_target = self.captured_work(connection, project_id, request, replay_work[0], replay_capture['body'])
                if replay['decision']['url'] != validate_url(self._exact_url(connection, project_id, request, replay_target)).safe_url:
                    c.fail('CATALOG_REPLAY_CHANGED', 'Replay decision does not bind its retained final address.', 409)
            from .discovery import preflight_input
            preflight_input(request,verified_result)
            initial_limit=None
            try:
                inputs.enforce_limits(compact_input)
            except inputs.DiscoveryInputError as error:
                if error.code not in inputs.LIMIT_CODES:
                    c.fail(error.code,str(error),**error.details)
                initial_limit=error
            statuses={str(identity):state for identity,state in connection.execute(
                'SELECT work_id,state FROM m02_work_items WHERE project_id=%s AND request_id=%s AND request_version=%s',params)}
            unprocessed={str(identity) for (identity,) in connection.execute('''SELECT p.work_id FROM m02_discovery_pending p
                WHERE p.project_id=%s AND p.request_id=%s AND p.request_version=%s AND p.capture_id<>%s
                AND NOT EXISTS(SELECT 1 FROM m02_discovery_consumptions x WHERE
                    (x.project_id,x.request_id,x.request_version,x.capture_id)=(p.project_id,p.request_id,p.request_version,p.capture_id))''',(*params,capture_id))}
            terminal={'SUCCEEDED','FAILED','STOPPED_LIMIT','STOPPED_OPERATOR','RECONCILIATION_REQUIRED'}
            completed={identity for identity,state in statuses.items() if state in terminal and identity not in unprocessed}
            working_input={**compact_input,'metadata':{key:value for key,value in verified_result.items()
                if key!='linkProposals'}}
            policy=self.product_source_policy(connection,project_id,request)
            from .sources import CurrentSourceSnapshot
            link_authority=CurrentSourceSnapshot.load(connection,project_id)
            if initial_limit is not None:
                # Run the exact state-dependent semantic guards before a limit
                # receipt, without retaining generic/index fanout output.
                product_expansion(request,plan,work,capture[0],working_input,policy,completed,
                    work_states=statuses,catalog_feeds=context['catalogFeeds'],_validation_only=True)
                return self._append_discovery_input_limit(connection,project_id,request,work,capture[0],
                    plan,verified_result,input_hash,initial_limit,phase='PRE_EXPANSION')
            projected_input, product_states = product_expansion(request,plan,work,capture[0],working_input,
                policy, completed, work_states=statuses,catalog_feeds=context['catalogFeeds'])
            verified_result=inputs.decode_input(projected_input)
            # Preserve the original POST overflow boundary before filtering.
            # No typed exclusion can hide an oversized/invalid projected input.
            try:
                preflight_input(request,verified_result)
                inputs.enforce_limits(projected_input)
            except inputs.DiscoveryInputError as error:
                if error.code not in inputs.LIMIT_CODES:
                    c.fail(error.code,str(error),**error.details)
                return self._append_discovery_input_limit(connection,project_id,request,work,capture[0],
                    plan,verified_result,input_hash,error,phase='POST_EXPANSION')
            html_rejections=[];html_admission=None
            if not no_extraction:
                from .link_admission import filter_projection
                projected_input,html_rejections,html_admission=filter_projection(projected_input,
                    request=request,official_domains=policy.get('officialDomains',[]),authority=link_authority,
                    now=locked[4],input_digest=input_hash)
                verified_result=inputs.decode_input(projected_input)
            policy_ref=policy_continuation_ref(request,plan,expected_parent) if no_extraction else None
            from .profiles import SITE_PARSERS
            from .media_alias import VERSION as MEDIA_ALIAS_VERSION
            source_host=urlsplit(self._exact_url(connection,project_id,request,target)).hostname
            media_policy=MEDIA_ALIAS_VERSION if work['stage']=='HTML' and not no_extraction and not SITE_PARSERS.get(source_host) else None
            media_history,prior_rows=self.media_alias_history(connection,project_id,request,plan) if media_policy else ((),set())
            alias_rows={rid for b in plan.get('bindingsByProposalId',{}).values() if b.get('mediaAliasIsAlias') for rid in b['rowIds']}
            media_rows=set(work['rowIds'])-(prior_rows-alias_rows)
            if not media_rows: media_policy=None
            def image_has_access(url):
                target = urlsplit(url)
                if target.scheme != 'https':
                    return False
                return link_authority.evaluate(manufacturer=request['manufacturer'],
                    origin='https://'+target.netloc, path=target.path or '/', resource_id=c.digest({'url':url}),
                    purpose='CANDIDATE_RESEARCH', material_type='IMAGE', now=locked[4],
                    exact_resource=request.get('requiresExactResourceGrants', False))['access'] is not None
            try:
                expansion=propose_expansion(request,plan,projected_input,policy_continuation=policy_ref,
                    media_history=media_history, media_alias_policy=media_policy, media_alias_rows=media_rows,
                    image_has_access=(image_has_access if request.get('manufacturer')
                                      and work['stage']=='HTML' and not no_extraction else None))
            except c.CollectionError as error:
                if error.code not in inputs.LIMIT_CODES:
                    raise
                return self._append_discovery_input_limit(connection,project_id,request,work,capture[0],
                    plan,verified_result,input_hash,error,phase='POST_EXPANSION')
            expansion['rejectedEdges']=html_rejections+expansion['rejectedEdges']
            expansion['remainder']['prunedEdges']=len(expansion['rejectedEdges'])
            product_states = product_admission_states(product_states, expansion, verified_result)
            revision=plan['planRevision']+1
            next_plan=deepcopy(plan)
            for identity, proof in verified_result.get('catalogEvidence', {}).items():
                next_plan.setdefault('catalogFeedsById', {})[identity] = {key: deepcopy(proof[key]) for key in
                    ('descriptorSha256', 'pages', 'complete', 'nextPage', 'failureCode')}
            if product_states is not None: next_plan['productDiscovery']=product_states
            if verified_result.get('unofficialCapture') or work.get('productSourceStatus')=='UNOFFICIAL_SOURCE':
                next_plan.setdefault('productSourceStatusByCaptureId',{})[capture_id]='UNOFFICIAL_SOURCE'
            next_plan.update(planRevision=revision,previousRef={'planRevision':plan['planRevision'],'sha256':c.digest(plan)},
                             discoveryState='DURABLE_BOUNDED')
            by_id={w['workId']:w for w in next_plan['work']}
            by_charge={w.get('logicalChargeKey'):w for w in next_plan['work'] if w.get('logicalChargeKey')}
            addresses={a['exactSha256']:a for a in expansion['restrictedAddresses']}
            new_work=[];attachments=[];dependency_attachments={};dependency_cache={};bindings=next_plan.setdefault('bindingsByProposalId',{})
            def attach_dependencies(target, row_ids):
                work_id=target['workId']
                if work_id not in dependency_cache:
                    dependency_cache[work_id]=self.historical_robots_parents(connection,project_id,request,target)
                for parent_id in dependency_cache[work_id]:
                    parent=by_id.get(parent_id)
                    if not parent or parent.get('stage')!='ROBOTS':
                        c.fail('CORRUPT_ACQUISITION','Historical hop requires a retained ROBOTS work definition.',503)
                    self.stage_dependency_rows(connection,project_id,request,next_plan,parent,row_ids,clock=clock)
                    dependency_attachments.setdefault(parent_id,set()).update(row_ids)
            for proposal in expansion['proposals']:
                exact=addresses[proposal['addressRef']['exactSha256']]['exactUrl']
                address={'format':'M02_PRIVATE_DISCOVERED_ADDRESS_V1',**addresses[proposal['addressRef']['exactSha256']]}
                connection.execute('''INSERT INTO m02_discovery_addresses
                    (project_id,request_id,request_version,exact_sha256,body,body_sha256) VALUES(%s,%s,%s,%s,%s,%s)
                    ON CONFLICT DO NOTHING''',(*params,address['exactSha256'],Jsonb(address),c.digest(address)))
                target=by_charge.get(proposal['logicalChargeKey'])
                passport_locator = None
                if proposal.get('passportRoute'):
                    from .search.get_result import product_locator
                    passport_locator = product_locator(work, proposal, verified_result['parentRef'])
                    if target is not None and target.get('locator') != passport_locator:
                        c.fail('REVIEW_SEARCH_RESULT_CONTEXT', 'Existing work needs independent exact search-result review.', 409)
                if target is None:
                    origin='https://'+urlsplit(exact).netloc
                    robots=next((w for w in by_id.values() if w['stage']=='ROBOTS' and w['origin']==origin),None)
                    if proposal['materialClass']!='ROBOTS' and robots is None:
                        robots=_work(request,proposal['rowIds'],origin+'/robots.txt',origin,'ROBOTS',[],
                                     {'kind':'DISCOVERY_ROBOTS','parentRef':verified_result['parentRef']})
                        if proposal.get('genericAcquisition'): robots['genericAcquisition']=True
                        by_id[robots['workId']]=robots;new_work.append(robots)
                    target={**deepcopy(proposal),'workId':c.digest({'logicalChargeKey':proposal['logicalChargeKey']}),
                            'rowId':proposal['rowIds'][0],'stage':'CATALOG' if proposal['materialClass']=='CATALOG_JSON' else proposal['materialClass'],'operation':'collection',
                            'origin':origin,'resourceId':c.digest({'url':exact}),
                            'purpose':'CATALOG' if proposal['materialClass']=='CATALOG_JSON' else 'SITEMAP' if proposal['materialClass']=='SITEMAP' else 'CANDIDATE_RESEARCH',
                            'parents':[robots['workId']] if robots and proposal['materialClass']!='ROBOTS' else [],
                            'sourceRef':{'kind':'DISCOVERED','parentRef':verified_result['parentRef'],'locator':proposal['locator']},
                            'reason':'SOURCE_ACCESS_CHECK_REQUIRED'}
                    if passport_locator is not None:
                        # The extraction locator remains unchanged in sourceRef.
                        # The work locator adds the independently pinned route so
                        # current pin checks and the strict EXACT gate both run.
                        target['locator'] = passport_locator
                    target['dependencyRefs'] += [{'kind':'ROBOTS','ref':{'workId':p}} for p in target['parents']]
                    by_id[target['workId']]=target;by_charge[proposal['logicalChargeKey']]=target;new_work.append(target)
                attach_dependencies(target,proposal['rowIds'])
                attachments.append((target,proposal))
                bindings[proposal['proposalId']]={k:deepcopy(proposal[k]) for k in
                    ('rowIds','goalRefs','logicalChargeKey','paginationChainId')}
                bindings[proposal['proposalId']]['workRef']={'workId':target['workId']}
                if 'mediaAliasPolicyVersion' in proposal:
                    bindings[proposal['proposalId']]['mediaAliasPolicyVersion']=proposal['mediaAliasPolicyVersion']
                    bindings[proposal['proposalId']]['mediaAliasIsAlias']=proposal.get('mediaAliasBinding',{}).get('isAlias',False)
            for proposal in expansion['bindingProposals']:
                target=by_id[proposal['targetProposalRef']['workId']]
                attach_dependencies(target,proposal['rowIds'])
                attachments.append((target,proposal))
                history=bindings[proposal['proposalId']]
                history['rowIds']=sorted(set(history['rowIds'])|set(proposal['rowIds']))
                history['goalRefs']=list({(g['rowId'],g['goalId']):g for g in history['goalRefs']+proposal['goalRefs']}.values())
            # Stage all historical resource attribution before appending bindings.
            for target,proposal in attachments:
                old_rows={r[0] for r in connection.execute('''SELECT row_id FROM m02_http_work_bindings
                    WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s''',(*params,target['workId']))}
                for row_id in sorted(set(proposal['rowIds'])-old_rows):
                    reservations=connection.execute('''SELECT reservation_id FROM m02_http_dispatches
                        WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s ORDER BY reservation_id''',
                        (*params,target['workId'])).fetchall()
                    if reservations and clock is None:c.fail('DISCOVERY_CLOCK_REQUIRED','Shared attachment requires trusted physical attribution clock.',409)
                    for (reservation,) in reservations:
                        self.ledger.attach_row(connection,project_id,request,reservation_id=str(reservation),row_id=row_id,clock=clock)
                    if hasattr(self,'attach_document_descendants'):
                        self.attach_document_descendants(connection,project_id,request,next_plan,target,row_id,clock=clock)
                for row_id in proposal['rowIds']:
                    self._charge(connection,project_id,request,row_id,proposal['logicalChargeKey'],target['materialClass'])
            if product_states is not None:
                next_plan['productDiscovery'] = finalize_catalog_replays(product_states, verified_result)
                for rid, replay in verified_result.get('catalogReplayOutcomes', {}).items():
                    if next_plan['productDiscovery'][rid]['outcome'] != 'INCOMPLETE':
                        next_plan.setdefault('catalogReconsumptionsById', {})[replay['replayId']] = {
                            key: deepcopy(value) for key, value in replay.items() if key != 'url'} | {
                                'addressSha256': c.digest(replay['url']),
                                'consumptionRef': {'captureId': capture_id, 'inputDigest': input_hash, 'planRevision': revision}}
            next_plan['work']+=new_work
            next_plan['usageByRow']=expansion['projectedUsageByRow']
            next_plan['chargedKeysByRow']=expansion['projectedChargedKeysByRow']
            next_plan['listingPagesByChainId']=expansion['projectedListingPagesByChainId']
            next_plan['discoveryRemainders'].append({'captureId':capture_id,**expansion['remainder']})
            receipt={'format':'M02_DISCOVERY_CONSUMPTION_V1','inputFormat':inputs.VERSION,
                     'captureId':capture_id,'inputDigest':input_hash,
                     'parentRef':verified_result['parentRef'],'extractionRef':verified_result['extractionRef'],
                     'planRevision':revision,'proposals':expansion['proposals'],'bindingProposals':expansion['bindingProposals'],
                     'rejectedEdges':expansion['rejectedEdges'],'remainder':expansion['remainder'],
                     **({'mediaAliasPolicyVersion':media_policy,'mediaAliasRowIds':sorted(media_rows)} if media_policy else {}),
                     **({'photoPolicyVersion':verified_result['photoPolicyVersion']} if 'photoPolicyVersion' in verified_result else {})}
            if html_admission is not None:
                from .link_admission import VERSION as HTML_POLICY, validate_receipt
                receipt.update(htmlPlanAdmissionPolicyVersion=HTML_POLICY,htmlPlanAdmission=html_admission)
                validate_receipt(receipt,row_ids={r['rowId'] for r in request['rows']})
            if no_extraction:
                # Preserve the same atomic plan/work/consumption transaction.
                # Policy work is separate from the capture's empty content edges.
                receipt.update(format='M02_DISCOVERY_NO_EXPANSION_V1',outcome='NO_EXTRACTION',
                    requestRef=policy_ref['requestRef'],basisPlanRef=policy_ref['basisPlanRef'],
                    rowIds=verified_result['rowIds'],proposals=[],bindingProposals=[],rejectedEdges=[],
                    remainder={'unknown':True,'extractorRemainder':deepcopy(verified_result.get('remainder')),
                               'prunedEdges':0},
                    policyContinuation={'format':'M02_POLICY_CONTINUATION_V1','ref':policy_ref,
                        'extractionRef':None,'rowIds':verified_result['rowIds'],
                        'proposals':expansion['proposals'],'bindingProposals':expansion['bindingProposals'],
                        'rejectedEdges':expansion['rejectedEdges'],'remainder':expansion['remainder']})
            next_plan['expansionRefs'].append({'kind':'DISCOVERY_CONSUMPTION','captureId':capture_id,'sha256':c.digest(receipt)})
            next_plan.pop('compatibilityDigest',None);next_plan['compatibilityDigest']=c.digest(next_plan)
            connection.execute('''INSERT INTO m02_plan_versions(project_id,request_id,request_version,plan_revision,body,body_sha256)
                VALUES(%s,%s,%s,%s,%s,%s)''',(*params,revision,Jsonb(next_plan),c.digest(next_plan)))
            for item in new_work:
                schedule_parent = capture[0]
                if item['materialClass'] == 'CATALOG_JSON' and item.get('catalogPage', 1) > 1:
                    previous_page = item['catalogPage'] - 1
                    if not (work['stage'] == 'CATALOG' and work.get('catalogFeedId') == item['catalogFeedId']
                            and work.get('catalogPage') == previous_page):
                        previous = next((record for record in context['catalogHistory']
                            if record['feedId'] == item['catalogFeedId'] and record['ref']['pageNumber'] == previous_page), None)
                        if previous is None:
                            c.fail('CATALOG_INCOMPLETE', 'Pacing requires the previous verified feed page.')
                        schedule_parent = previous['capture']['body']
                connection.execute('''INSERT INTO m02_work_items
                    (project_id,request_id,request_version,work_id,row_id,plan_revision,body,state,reason,deadline_at,not_before)
                    VALUES(%s,%s,%s,%s,%s,%s,%s,'QUEUED',%s,%s,COALESCE(%s,clock_timestamp()))''',
                    (*params,item['workId'],item['rowId'],revision,Jsonb(item),item['reason'],
                     datetime_deadline(request), catalog_not_before(item, schedule_parent, locked[2]['bodies']['COLLECTION'])))
                for row_id in item['rowIds']:
                    connection.execute('''INSERT INTO m02_http_work_bindings(project_id,request_id,request_version,work_id,row_id)
                        VALUES(%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING''',(*params,item['workId'],row_id))
            for target,proposal in attachments:
                for row_id in proposal['rowIds']:
                    connection.execute('''INSERT INTO m02_http_work_bindings(project_id,request_id,request_version,work_id,row_id)
                        VALUES(%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING''',(*params,target['workId'],row_id))
            for work_id,row_ids in dependency_attachments.items():
                for row_id in sorted(row_ids):
                    connection.execute('''INSERT INTO m02_http_work_bindings(project_id,request_id,request_version,work_id,row_id)
                        VALUES(%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING''',(*params,work_id,row_id))
            connection.execute('''INSERT INTO m02_discovery_consumptions
                (project_id,request_id,request_version,capture_id,input_sha256,plan_revision,body,body_sha256)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s)''',(*params,capture_id,input_hash,revision,Jsonb(receipt),c.digest(receipt)))
            self._event(connection,project_id,request,'PLAN_EXPANDED',{'planRevision':revision,'consumptionSha256':c.digest(receipt)},work_id=work['workId'])
            return {'replayed':False,'receipt':receipt}


    def _append_discovery_input_limit(self, connection, project_id, request, work, capture,
                                     plan, verified, input_hash, error, *, phase):
        """After every existing closure guard: consume atomically, admit no prefix.

        A completed HTTP capture/work remains completed. Only affected product
        discovery rows become incomplete; other rows retain their exact state.
        """
        from .discovery import new_product_discovery
        capture_id=capture['responseId'];revision=plan['planRevision']+1
        following=deepcopy(plan)
        states=following.setdefault('productDiscovery',{})
        for rid in work['rowIds']:
            state=deepcopy(states.get(rid) or new_product_discovery(has_comment=False))
            stage=next((item for item in state['stages'] if item['status'] in {'PENDING','RUNNING'}),None)
            if stage is None:
                chosen=(state.get('selected') or {}).get('stage') or work.get('productDiscoveryStage')
                stage=next((item for item in state['stages'] if item['stage']==chosen),state['stages'][-1])
            stage.update(status='FAILED',reason='DISCOVERY_INPUT_LIMIT')
            state['outcome']='INCOMPLETE'
            states[rid]=state
        remainder={'unknown':True,'prunedEdges':0,'reasonCode':'DISCOVERY_INPUT_LIMIT'}
        following.update(planRevision=revision,previousRef={'planRevision':plan['planRevision'],'sha256':c.digest(plan)},
                         discoveryState='DURABLE_BOUNDED')
        following.setdefault('discoveryRemainders',[]).append({'captureId':capture_id,**remainder})
        receipt={'format':inputs.LIMIT_RECEIPT,'inputFormat':inputs.VERSION,'outcome':'DISCOVERY_INPUT_LIMIT',
            'captureId':capture_id,'inputDigest':input_hash,'parentRef':verified['parentRef'],
            'extractionRef':verified['extractionRef'],'planRevision':revision,'rowIds':deepcopy(work['rowIds']),
            'requestRef':{key:request[key] for key in ('requestId','requestVersion','fingerprint')},
            'basisPlanRef':{'planRevision':plan['planRevision'],'sha256':c.digest(plan)},
            'proposals':[],'bindingProposals':[],'rejectedEdges':[],'remainder':remainder,
            'limit':{**error.details,'reasonCode':error.code,'phase':phase}}
        following.setdefault('expansionRefs',[]).append({'kind':'DISCOVERY_CONSUMPTION','captureId':capture_id,
                                                       'sha256':c.digest(receipt)})
        following.pop('compatibilityDigest',None);following['compatibilityDigest']=c.digest(following)
        inputs.validate_limit_receipt(receipt,request=request,work=work,capture=capture,basis=plan,consumed_plan=following)
        params=scope(project_id,request)
        connection.execute('INSERT INTO m02_plan_versions(project_id,request_id,request_version,plan_revision,body,body_sha256) VALUES(%s,%s,%s,%s,%s,%s)',
            (*params,revision,Jsonb(following),c.digest(following)))
        connection.execute('INSERT INTO m02_discovery_consumptions(project_id,request_id,request_version,capture_id,input_sha256,plan_revision,body,body_sha256) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)',
            (*params,capture_id,input_hash,revision,Jsonb(receipt),c.digest(receipt)))
        self._event(connection,project_id,request,'PLAN_EXPANDED',{'planRevision':revision,'consumptionSha256':c.digest(receipt)},
                    work_id=work['workId'])
        return {'replayed':False,'receipt':receipt}


def datetime_deadline(request):
    from datetime import datetime, timedelta
    return datetime.fromisoformat(request['createdAt'])+timedelta(seconds=request['effectiveLimits']['requestWallSeconds'])


def catalog_page_reference(work, response, capture_sha):
    return {'captureId': response['responseId'], 'captureSha256': capture_sha, 'workId': work['workId'],
        'extractionRef': deepcopy(response.get('extractionRef')), 'addressRef': deepcopy(work['addressRef']),
        'pageNumber': work['catalogPage'], 'descriptorSha256': work['catalogDescriptorSha256'],
        'bodySha256': (response.get('decodedBlob') or response.get('rawBlob') or {}).get('sha256')}


def catalog_not_before(work, response, profile):
    if work.get('materialClass') != 'CATALOG_JSON' or work.get('catalogPage', 1) <= 1:
        return None
    from datetime import datetime, timedelta
    pause = profile.get('catalog', {}).get('pagePauseSeconds')
    if not c.strict_integer(pause, 65, 86400):
        c.fail('CATALOG_PROFILE_REQUIRED', 'Explicit installed catalog pacing is required.')
    return datetime.fromisoformat(response['acquiredAt']) + timedelta(seconds=pause)


def catalog_capture_deferred(work, state, capture, head):
    if work['stage'] != 'CATALOG':
        return False
    return bool(state in {'QUEUED','RUNNING','WAITING_RETRY','WAITING_DEPENDENCY'} or (
        (capture['status'] in {408,429} or 500 <= capture['status'] <= 599)
        and head and head.get('lastCaptureId') != capture['responseId']))


def search_capture_deferred(work, state, capture, head):
    from .search.get_result import search_work
    if not search_work(work):
        return False
    return bool(state in {'QUEUED', 'RUNNING', 'WAITING_RETRY', 'WAITING_DEPENDENCY'}
        or not head or head.get('lastCaptureId') != capture['responseId'])


def product_admission_states(states, expansion, verified):
    if states is None:
        return None
    from .discovery import transition_product_discovery
    states = deepcopy(states)
    for rejection in expansion['rejectedEdges']:
        if 'LIMIT' not in rejection['code'] and rejection['code'] != 'REVIEW_SITEMAP_SLUG_CONTEXT':
            continue
        for rid in rejection.get('rowIds', verified.get('rowIds', [])):
            state = states[rid]
            if rejection.get('galleryRepresentation'):
                proof = rejection['galleryRepresentation']
                question = {'status': 'REVIEW', 'code': rejection['code'], 'url': proof['original'],
                            'locator': proof['anchor'], 'parentRef': proof['parentRef']}
                questions = state.setdefault('mediaReviewQuestions', [])
                if question not in questions:
                    questions.append(question)
            required = rid in verified.get('catalogRequiredRows', []) and rejection.get('locator', {}).get('kind') in {'CATALOG_PAGE','CATALOG_MATCH'}
            if required and state['outcome'] in {'RUNNING','NOT_FOUND_WITHOUT_FALLBACK'}:
                states[rid] = transition_product_discovery(state, 'CATALOG', status='FAILED', reason=rejection['code'])
            elif state['outcome'] == 'RUNNING':
                active = next(s['stage'] for s in state['stages'] if s['status'] in {'PENDING','RUNNING'})
                states[rid] = transition_product_discovery(state, active, status='FAILED', reason=rejection['code'])
    return states


def finalize_catalog_replays(states, verified):
    from .discovery import transition_product_discovery
    result = deepcopy(states)
    for rid, replay in verified.get('catalogReplayOutcomes', {}).items():
        state = result[rid]
        if state['outcome'] != 'RUNNING' or replay['decision']['decision'] != 'ACCEPTED':
            continue
        result[rid] = transition_product_discovery(state, 'CATALOG', status='COMPLETED', candidates=[replay['decision']])
    return result


def product_seed_plan(request, source_policy, *, catalog_feeds=None, search_passports=None):
    """Prepare row-bound Comment seeds for the existing HTTP planner/ledger.

    Exact URLs remain in controlled private inputs. No new execution stage or
    access authority is introduced; shared robots and URLs retain shared IDs.
    """
    from .planner import seed_plan, _plan
    from .discovery import official_candidate
    from .catalog import snapshot, validate_snapshot, page_link
    from .profiles import VERIFIED_CATALOG_FEED
    feeds = validate_snapshot(catalog_feeds) if catalog_feeds is not None else snapshot(
        source_policy.get('officialDomains', []), VERIFIED_CATALOG_FEED)
    if 'officialDomains' not in source_policy:
        return seed_plan(request, source_policy=source_policy), source_policy['sourceUrls']['value']
    domains = source_policy['officialDomains']
    from .search.installation import snapshot as search_snapshot
    from .search.seeding import is_home, row_seed, legacy_seed_urls
    from .sitemap import SLUG_POLICY
    passports = search_snapshot(domains) if search_passports is None else search_passports
    domain_only = (bool(domains) and not feeds and not passports
        and all(is_home(url) for url in source_policy['sourceUrls']['value'])
        and all(is_home(url) for values in source_policy.get('commentUrlsByRow', {}).values() for url in values))
    search_states = {}
    home_input = any(is_home(url) for url in source_policy['sourceUrls']['value']) or any(
        is_home(url) for values in source_policy.get('commentUrlsByRow', {}).values() for url in values)
    urls = legacy_seed_urls(request, source_policy, feeds) if home_input else []
    by_id, gaps = {}, []
    for row in request['rows']:
        if not row['goals']:
            continue
        comments = [url for url in source_policy.get('commentUrlsByRow', {}).get(row['rowId'], []) if not is_home(url)]
        context_urls=[url for url in source_policy['sourceUrls']['value'] if not is_home(url)]
        entry_urls=list(dict.fromkeys([*comments,*context_urls]))
        if not entry_urls and not feeds and passports:
            row_work, state, row_urls = row_seed(request, row, passports)
            search_states[row['rowId']] = state
            for url in row_urls:
                if url not in urls: urls.append(url)
            for item in row_work:
                if item['workId'] in by_id:
                    by_id[item['workId']]['rowIds'] = sorted(set(by_id[item['workId']]['rowIds']) | set(item['rowIds']))
                else:
                    by_id[item['workId']] = item
            continue
        feed_links = [page_link(request, descriptor, 1, [row['rowId']]) for descriptor in feeds.values()]
        candidates = [url for url in (entry_urls or [link['resolvedUrl'] for link in feed_links]
                                      or ['https://'+host+'/sitemap.xml' for host in domains])
                      if official_candidate(url, domains)]
        policy = deepcopy(source_policy)
        policy['sourceUrls'] = {**policy['sourceUrls'], 'value': candidates}
        plan = seed_plan({**request, 'rows': [row]}, source_policy=policy)
        gaps.extend(plan['gaps'])
        for work in plan['work']:
            if work.get('addressRef', {}).get('kind') == 'SOURCE_URL':
                url = candidates[work['addressRef']['ordinal']]
                if url not in urls:
                    urls.append(url)
                ordinal = urls.index(url)
                work['addressRef']['ordinal'] = ordinal
                work['sourceRef']['ordinal'] = ordinal
                work['discoveryRoute'] = 'COMMENT' if url in comments else 'PROVIDED_DOMAIN'
                feed_link = next((link for link in feed_links if link['resolvedUrl'] == url), None)
                if not entry_urls and feed_link:
                    work = _work(request, [row['rowId']], url, work['origin'], 'CATALOG', work['parents'], work['sourceRef'])
                    work.update({key: deepcopy(value) for key, value in feed_link.items()
                        if key in {'catalogFeedId','catalogDescriptorSha256','catalogPage',
                                   'paginationPage','productDiscoveryStage','productCandidate'}})
                    work['paginationChainId'] = c.digest(feed_link['listingRef'])
                elif not comments and urlsplit(url).path.lower().endswith(('.xml','.xml.gz')):
                    work=_work(request,[row['rowId']],url,work['origin'],'SITEMAP',work['parents'],work['sourceRef'])
                    work['productDiscoveryStage']='SITEMAP';work['productCandidate']=False
                    work['purpose']='SITEMAP'
                    if domain_only:
                        work['locator'] = {'sitemapSelectionPolicyVersion': SLUG_POLICY}
            if work['workId'] in by_id:
                existing = by_id[work['workId']]
                existing['rowIds'] = sorted(set(existing['rowIds']) | set(work['rowIds']))
            else:
                by_id[work['workId']] = work
    plan = _plan(request, list(by_id.values()), gaps)
    for work in plan['work']:
        if work['stage'] in {'SITEMAP', 'CATALOG'}:
            for rid in work['rowIds']:
                plan['usageByRow'][rid]['rowCandidates']+=1
                plan['chargedKeysByRow'][rid].append(work['logicalChargeKey'])
            if work['stage'] == 'CATALOG':
                plan['listingPagesByChainId'].setdefault(work['paginationChainId'], []).append(work['logicalChargeKey'])
    if domains:
        from .discovery import new_product_discovery, transition_product_discovery
        plan['productDiscovery'] = {}
        for row in request['rows']:
            if not row['goals']: continue
            if row['rowId'] in search_states:
                plan['productDiscovery'][row['rowId']] = search_states[row['rowId']]
                continue
            has_comment = any(work['stage']=='HTML' and row['rowId'] in work['rowIds'] for work in plan['work'])
            state = new_product_discovery(has_comment=has_comment)
            stage = 'COMMENT' if has_comment else 'CATALOG' if feeds else 'SITEMAP'
            if not has_comment and not feeds:
                state = transition_product_discovery(state, 'CATALOG', status='SKIPPED', reason='NO_VERIFIED_CATALOG')
            plan['productDiscovery'][row['rowId']] = transition_product_discovery(state,stage,status='RUNNING')
        for work in plan['work']:
            if work['stage']=='HTML' and work.get('locator', {}).get('kind') != 'PASSPORT_ROUTE':
                work['productDiscoveryStage']='COMMENT'
                work['productCandidate']=True
        plan['catalogFeedsById'] = {}
        plan.pop('compatibilityDigest',None);plan['compatibilityDigest']=c.digest(plan)
    return plan, urls



class _GuardOnlyLinks(list):
    """Discard scheduling outputs during the same semantic projection walk."""
    def append(self, value):
        pass

    def extend(self, values):
        pass


def product_expansion(request, plan, work, response, verified, policy, completed_work_ids, *, work_states=None,
                      catalog_feeds=None, _validation_only=False):
    """Project product stages without owning admitted acquisition lifecycles.

    Terminal identities are supplied from current logical states, with pending
    captures excluded until their evidence has been consumed. Generic collection
    keeps existing source/grant/robots/resource admission and never selects.
    """
    from .discovery import transition_product_discovery, official_candidate, PRODUCT_STAGES, split_address
    from .profiles import site_search_url
    from .catalog import page_link, feed_id, snapshot, validate_snapshot
    from .profiles import VERIFIED_CATALOG_FEED
    from .jsonld_media import applies as image_applies, scope_links
    compact = verified if verified.get('inputFormat') == inputs.VERSION else None
    if 'inputFormat' in verified and compact is None:
        c.fail('UNKNOWN_DISCOVERY_INPUT_FORMAT', 'Unsupported discovery input format.')
    if compact is not None:
        try:
            verified = inputs.decode_input(compact)
        except inputs.DiscoveryInputError as error:
            c.fail(error.code, str(error), **error.details)

    if _validation_only:
        scope_links(verified['linkProposals'],request['rows'],work['rowIds'])

    def finish(result, states):
        if _validation_only or compact is None:
            return result, states
        try:
            return inputs.compact_projection(compact, result), states
        except inputs.DiscoveryInputError as error:
            c.fail(error.code, str(error), **error.details)

    feeds = validate_snapshot(catalog_feeds) if catalog_feeds is not None else snapshot(
        policy.get('officialDomains', []), VERIFIED_CATALOG_FEED)
    states=deepcopy(plan.get('productDiscovery'))
    if 'projectCatalog' in plan:
        from .search.catalog_seed import catalog_links
        links = catalog_links(plan['projectCatalog'], work, response,
                              verified['linkProposals'], verified.get('remainder'),
                              sitemap_proof=verified.get('catalogSitemapProof'))
        return finish({**verified, 'linkProposals': links}, None)
    if states is None:
        return finish({**verified, 'linkProposals': scope_links(
            verified['linkProposals'], request['rows'], work['rowIds'])}, None)
    result=deepcopy({key: value for key, value in verified.items() if key != 'linkProposals'})
    result['linkProposals']=_GuardOnlyLinks() if _validation_only else []
    result['catalogRequiredRows'] = []
    result['catalogReplayOutcomes'] = {}
    domains=policy.get('officialDomains',[])
    work_states=work_states or {}
    row_parts = {row['rowId']: row['partText'] for row in request['rows']}
    current_status=work_states.get(work['workId'],'SUCCEEDED' if work['workId'] in completed_work_ids else 'RUNNING')
    explicit=work.get('sourceRef',{}).get('kind')=='M01_SOURCE_URL' or work.get('addressRef',{}).get('kind')=='SOURCE_URL'
    generic=bool(work.get('genericAcquisition'))

    def kind(link):
        return link.get('materialClass') or {'document_links':'PDF','media_links':'IMAGE'}.get(link.get('kind'),'HTML')

    passport_route = work.get('locator', {}).get('kind') == 'PASSPORT_ROUTE'
    from .search.get_result import search_work
    search_result = search_work(work)
    if search_result and verified.get('searchGetDeferred') is not False:
        return finish(result, states)
    if passport_route and not search_result:
        verified = {**verified, 'linkProposals': [link for link in verified['linkProposals'] if kind(link) != 'HTML']}

    def applies_to_row(link, part, rid):
        # A generic DOM edge may already have a narrower producer-owned scope.
        # Check it before copying; fanout must never widen that association.
        return rid in link.get('rowIds', work['rowIds']) and image_applies(link, part, rid)

    def generic_link(link,rid):
        if isinstance(link, inputs.EdgeView):
            changes={'rowIds':[rid],'genericAcquisition':True,'productCandidate':False}
            if kind(link)=='HTML' and not official_candidate(link.get('resolvedUrl'),domains):
                changes['productSourceStatus']='UNOFFICIAL_SOURCE'
            return inputs.overlay_link(link, changes, ('productDiscoveryStage',))
        proposal={**deepcopy(link),'rowIds':[rid],'genericAcquisition':True,'productCandidate':False}
        proposal.pop('productDiscoveryStage',None)
        if kind(link)=='HTML' and not official_candidate(link.get('resolvedUrl'),domains):
            proposal['productSourceStatus']='UNOFFICIAL_SOURCE'
        return proposal

    def catalog_result(rid, *, attach_history=False):
        evidence = verified.get('catalogEvidence', {})
        expected = {feed_id(request, descriptor): descriptor for descriptor in feeds.values()}
        if any(evidence.get(identity, {}).get('failureCode') for identity in expected):
            return False, [], [], 'CATALOG_INCOMPLETE'
        complete = bool(expected) and all(evidence.get(identity, {}).get('complete') is True for identity in expected)
        matches, links, attachments = {}, [], []
        for identity, descriptor in expected.items():
            proof = evidence.get(identity, {})
            if attach_history:
                attachments.extend(page_link(request, descriptor, ref['pageNumber'], [rid]) for ref in proof.get('pages', []))
            if complete:
                for match in proof['matchesByRow'].get(rid, []):
                    matches[match['identitySha256']] = (identity, match)
            elif not proof.get('complete'):
                links.append(page_link(request, descriptor, proof.get('nextPage', 1), [rid]))
        if len(matches) > 1:
            return complete, [], attachments, 'CATALOG_AMBIGUOUS_SKU'
        for identity, match in matches.values():
            if not official_candidate(match['url'], domains):
                c.fail('CATALOG_INCOMPLETE', 'Catalog candidate is outside approved scope.')
            links.append({'resolvedUrl': match['url'], 'materialClass': 'HTML', 'route': 'CATALOG',
                'rowIds': [rid], 'productDiscoveryStage': 'CATALOG', 'productCandidate': True, 'productLink': True,
                'locator': {'kind': 'CATALOG_MATCH', 'feedId': identity,
                    'pageNumber': match['pageNumber'], **match['locator']}})
        if attachments or links:
            result['catalogRequiredRows'].append(rid)
        return complete, links, attachments, None

    def apply_replay(state, rid, links):
        replay = verified.get('catalogReplays', {}).get(rid)
        if not replay or not any(link['materialClass'] == 'HTML' and link['resolvedUrl'] == replay['url'] for link in links):
            return state, False
        result['catalogReplayOutcomes'][rid] = deepcopy(replay)
        decision = replay['decision']
        if decision['reason'] in {'FETCH_FAILED','EXTRACTION_INCOMPLETE'}:
            return transition_product_discovery(state, 'CATALOG', status='FAILED', reason=decision['reason']), True
        if decision['decision'] == 'REJECTED':
            return transition_product_discovery(state, 'CATALOG', status='RUNNING', candidates=[decision]), True
        # Accepted retained bytes become FOUND only after all required ledger
        # attribution/admissions succeeded in the surrounding SQL transaction.
        return state, True

    if 'productDecisions' not in verified:
        # Historical verified callers retain graph discovery, without acceptance
        # or a transition of the new product stage projection.
        for link in verified['linkProposals']:
            for rid in link.get('rowIds',work['rowIds']):
                if rid not in work['rowIds'] or not applies_to_row(link, row_parts[rid], rid): continue
                comment_open=states.get(rid,{}).get('stages',[{'status':'SKIPPED'}])[0]['status'] in {'PENDING','RUNNING'}
                if comment_open and (link.get('route') in {'CATALOG','SITEMAP','DECLARED_GET_SEARCH'}
                        or link.get('materialClass') in {'SITEMAP','CATALOG_JSON'}
                        or link.get('productDiscoveryStage') in {'CATALOG','SITEMAP','SITE_SEARCH'}):
                    continue
                result['linkProposals'].append(generic_link(link,rid))
        result['linkProposals'] = scope_links(result['linkProposals'], request['rows'], work['rowIds'])
        return finish(result,states)

    for row in request['rows']:
        rid=row['rowId']
        if rid not in work['rowIds']: continue
        state=states.get(rid)
        selected_here=bool(state and state.get('selected') and state['selected']['addressRef']==work.get('addressRef'))
        # Explicit acquisition and generic provenance are independent of a
        # product failure. Material dependencies must not disappear behind it.
        if work['stage']=='HTML' and (explicit or generic or verified.get('unofficialCapture') or selected_here):
            result['linkProposals'].extend(generic_link(link,rid) for link in verified['linkProposals']
                                          if applies_to_row(link, row['partText'], rid))
        catalog_replay = bool(state and rid in verified.get('catalogReplays', {}) and any(
            item['stage'] == 'CATALOG' and item['status'] == 'RUNNING' for item in state['stages']))
        if (generic and not catalog_replay) or state is None or state['outcome'] in {'FOUND','INCOMPLETE','NOT_FOUND_WITHOUT_FALLBACK'}:
            continue
        active=next(stage for stage in state['stages'] if stage['status'] in {'PENDING','RUNNING'})
        stage=active['stage'];current_stage=work.get('productDiscoveryStage')
        if current_stage is None and work['stage']!='ROBOTS' and not catalog_replay: continue
        if current_stage is not None and current_stage!=stage and not (stage == 'CATALOG' and rid in verified.get('catalogReplays', {})): continue
        if stage == 'SITEMAP' and current_stage == 'SITEMAP' and work['stage'] == 'SITEMAP':
            remainder = verified.get('remainder', {})
            for coverage in (remainder.get('sitemapCoverage'), remainder.get('sitemapCoverageByRow', {}).get(rid)):
                if coverage is not None:
                    state = transition_product_discovery(state, stage, status=active['status'],
                        reason=active.get('reason'), coverage=coverage)
        failure=verified.get('productFailure')
        if stage == 'CATALOG' and verified.get('catalogDeferred') and failure in (None,'FETCH_FAILED'):
            states[rid] = state
            continue
        retrying=current_status in {'WAITING_RETRY','QUEUED','RUNNING','WAITING_DEPENDENCY'}
        if search_result and retrying:
            # A transient/no-body observation cannot settle the search stage or
            # consume its route before the persisted attempt can retry.
            states[rid] = state
            continue
        if retrying and failure=='FETCH_FAILED': failure=None
        if current_status in {'FAILED','STOPPED_LIMIT','STOPPED_OPERATOR','RECONCILIATION_REQUIRED'}:
            failure=failure or current_status
        if failure:
            if passport_route:
                from .search.examination import reason as search_reason
                failure = search_reason(failure)
            states[rid]=transition_product_discovery(state,stage,status='FAILED',reason=failure)
            continue
        if search_result:
            proof = verified.get('searchGetResults', {}).get(rid, {})
            source = response.get('decodedBlob') or response.get('rawBlob') or {}
            if (proof.get('decision') != 'CANDIDATE' or proof.get('queryPart') != row['partText']
                    or work.get('searchQueryPart') != row['partText'] or proof.get('sourceSha256') != source.get('sha256')):
                from .search.examination import reason as search_reason
                states[rid] = transition_product_discovery(state, stage, status='FAILED',
                    reason=search_reason(proof.get('reason', 'REVIEW_SEARCH_RESULT_CONTEXT')))
                continue
        if stage == 'CATALOG' and retrying:
            states[rid] = state
            continue
        decision=verified.get('productDecisions',{}).get(rid) if not retrying and current_stage == stage else None
        if decision:
            if decision.get('reason') == 'EXTRACTION_INCOMPLETE':
                states[rid]=transition_product_discovery(state,stage,status='FAILED',reason='EXTRACTION_INCOMPLETE')
                continue
            if decision['decision']=='ACCEPTED' and (response.get('status')!=200 or response.get('bodyComplete') is not True
                    or not (response.get('rawBlob') or response.get('decodedBlob')) or not response.get('extractionRef')):
                c.fail('PRODUCT_BODY_EVIDENCE_REQUIRED','Acceptance requires retained complete current body and extraction evidence.',503)
            if decision['addressRef']!=work['addressRef']:
                c.fail('PRODUCT_ADDRESS_EVIDENCE_MISMATCH','Candidate decision requires the original exact address.',503)
            state=transition_product_discovery(state,stage,status='RUNNING',candidates=[decision])
            if decision['decision']=='ACCEPTED' and not (explicit or selected_here):
                result['linkProposals'].extend(generic_link(link,rid) for link in verified['linkProposals']
                                              if applies_to_row(link, row['partText'], rid))
        links=[]
        catalog_absent = False
        if stage == 'CATALOG' and (not work.get('productCandidate') or catalog_replay):
            all_complete, links, _, catalog_error = catalog_result(rid)
            if catalog_error:
                states[rid] = transition_product_discovery(state, stage, status='FAILED', reason=catalog_error)
                continue
            catalog_absent = all_complete and not links
            if not all_complete:
                states[rid] = state
                result['linkProposals'].extend(links)
                continue
            state, replayed = apply_replay(state, rid, links)
            if replayed:
                result['linkProposals'].extend(links)
                links = []
                if state['outcome'] == 'INCOMPLETE' or verified['catalogReplays'][rid]['decision']['decision'] == 'ACCEPTED':
                    states[rid] = state
                    continue
        index_page=work['stage']=='SITEMAP' or (current_stage=='SITE_SEARCH' and not work.get('productCandidate'))
        if not state.get('selected') and (index_page or (work['stage']=='ROBOTS' and stage=='SITEMAP')):
            for link in verified['linkProposals']:
                material=kind(link);url=link.get('resolvedUrl')
                if material not in {'HTML','SITEMAP'}: continue
                if rid not in link.get('rowIds', work['rowIds']): continue
                if search_result:
                    proof = verified['searchGetResults'][rid]
                    if (c.digest(link['locator']) != proof.get('resultLocatorSha256')
                            or c.digest(url.partition('#')[0]) != proof.get('resultUrlSha256')):
                        continue
                if stage == 'SITEMAP' and material == 'SITEMAP':
                    from .domain_boundary import permitted_sitemap_child
                    if not permitted_sitemap_child(work.get('origin'), url):
                        state = transition_product_discovery(state, stage, status=active['status'],
                            reason=active.get('reason'), coverage={'incomplete': True,
                                'reasonCodes': ['SITEMAP_CHILD_DOMAIN_REVIEW']})
                        continue
                if not official_candidate(url,domains): continue
                if material == 'HTML' and work['stage'] == 'SITEMAP':
                    from .sitemap import POLICY, SLUG_POLICY, part_path_candidate
                    slug_policy_key = 'sitemapSelectionPolicyVersion'
                    slug_proposal = (work.get('locator', {}).get(slug_policy_key) == SLUG_POLICY
                                     and link.get('locator', {}).get(slug_policy_key) == SLUG_POLICY)
                    selector = SLUG_POLICY if slug_proposal else POLICY
                    if not part_path_candidate(url, row['partText'], policy_version=selector): continue
                if material=='HTML' and work['stage']!='SITEMAP':
                    context=' '.join(str(link.get(key,'')) for key in ('label','rawLabel','resolvedUrl'))
                    if not re.search(r'(?<![\w-])'+re.escape(row['partText'])+r'(?![\w-])',context): continue
                links.append(inputs.overlay_link(link, {'rowIds':[rid],'productDiscoveryStage':stage,
                    'productCandidate':material=='HTML',
                    **({'passportRoute': {**work['locator'], 'route': 'site_search_get_product',
                        'queryParentRef': verified['parentRef'], 'resultLocatorSha256': c.digest(link['locator'])}}
                        if search_result else {}),
                    'route':'DECLARED_GET_SEARCH' if stage=='SITE_SEARCH' else 'SITEMAP'}))
        stage_work=[item for item in plan['work'] if rid in item['rowIds'] and item.get('productDiscoveryStage')==stage]
        completed_addresses={(item.get('addressRef',{}).get('exactSha256'),item['materialClass'])
            for item in stage_work if item['workId'] in completed_work_ids}
        links=[link for link in links if (c.digest(split_address(link['resolvedUrl'])[0]),kind(link)) not in completed_addresses]
        pending=any(item['workId'] not in completed_work_ids for item in stage_work)
        if links or pending:
            states[rid]=state;result['linkProposals'].extend(links)
            continue
        if passport_route and not state.get('selected'):
            from .search.examination import reason as search_reason
            code = decision.get('reason') if decision else 'UNRESOLVED_CANDIDATE'
            states[rid] = transition_product_discovery(state,stage,status='FAILED',reason=search_reason(code))
            continue
        state=transition_product_discovery(state,stage,status='COMPLETED')
        if state['outcome']!='RUNNING':
            states[rid]=state
            continue
        for later in PRODUCT_STAGES[PRODUCT_STAGES.index(stage)+1:]:
            if later == 'CATALOG':
                if not feeds:
                    state = transition_product_discovery(state, later, status='SKIPPED', reason='NO_VERIFIED_CATALOG')
                    continue
                state = transition_product_discovery(state, later, status='RUNNING')
                complete, links, historical, catalog_error = catalog_result(rid, attach_history=True)
                result['linkProposals'].extend(historical)
                if catalog_error:
                    state = transition_product_discovery(state, later, status='FAILED', reason=catalog_error)
                    links = []
                    break
                state, replayed = apply_replay(state, rid, links)
                if replayed:
                    result['linkProposals'].extend(links)
                    links = []
                    if state['outcome'] == 'INCOMPLETE' or verified['catalogReplays'][rid]['decision']['decision'] == 'ACCEPTED':
                        break
                    state = transition_product_discovery(state, 'CATALOG', status='COMPLETED')
                    continue
                if complete and not links:
                    state = transition_product_discovery(state, later, status='COMPLETED')
                    catalog_absent = True
                    continue
                break
            if later=='SITEMAP':
                if catalog_absent:
                    state = transition_product_discovery(state, later, status='SKIPPED', reason='CATALOG_COMPLETE')
                    continue
                state=transition_product_discovery(state,later,status='RUNNING')
                links=[{'resolvedUrl':'https://'+host+'/sitemap.xml','materialClass':'SITEMAP','route':'SITEMAP',
                    'locator':{'kind':'STANDARD_SITEMAP','host':host},'rowIds':[rid],
                    'productDiscoveryStage':'SITEMAP','productCandidate':False} for host in domains]
                break
            search_urls=[site_search_url(host,row['partText']) for host in domains]
            search_urls=[url for url in search_urls if url]
            if not search_urls:
                state=transition_product_discovery(state,later,status='SKIPPED',reason='NO_VERIFIED_TEMPLATE')
            else:
                state=transition_product_discovery(state,later,status='RUNNING')
                links=[{'resolvedUrl':url,'materialClass':'HTML','route':'DECLARED_GET_SEARCH',
                    'locator':{'kind':'VERIFIED_SITE_SEARCH','ordinal':index},'rowIds':[rid],
                    'productDiscoveryStage':'SITE_SEARCH','productCandidate':False} for index,url in enumerate(search_urls)]
                break
        states[rid]=state;result['linkProposals'].extend(links)
    result['linkProposals'] = scope_links(result['linkProposals'], request['rows'], work['rowIds'])
    return finish(result,states)
