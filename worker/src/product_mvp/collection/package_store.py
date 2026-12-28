"""Publication boundary: staged bytes, readmission, one atomic producer commit.

The installed production collection store owns M01/restore/profile/access gates.
This adapter never opens sockets and does not install or simulate an M03 consumer.
"""
from __future__ import annotations

from urllib.parse import urlsplit
from datetime import timedelta
import time
from uuid import UUID, uuid4
from psycopg.types.json import Jsonb
from psycopg.errors import QueryCanceled, LockNotAvailable

from . import contracts as c
from .packages import (build_manifest, blob_references, verify_capture_materials,
                       retained_json_ref, check_finalization_deadline)
from .historical_grant import ReviewedCaptures
from .preflight_denial import verified_denial
from .sources import source_role, utc, _current, validate_source_decision
from .finalization_deadline import IDLE_HTTP_PUBLICATION_DEADLINE


from .integrity import (_verified_integrity_incidents, require_no_blob_integrity_fence,
                        require_no_integrity_fence)


class _DeadlineConnection:
    """Keep every SQL wait inside the same global finalization allowance."""
    def __init__(self, connection, deadline):
        self.context, self.connection, self.deadline = connection, connection, deadline

    def __enter__(self):
        self.connection = self.context.__enter__()
        return self

    def __exit__(self, kind, error, traceback):
        if kind is None:
            try:
                check_finalization_deadline(self.deadline)
            except c.CollectionError as timeout:
                self.context.__exit__(type(timeout), timeout, timeout.__traceback__)
                raise
        return self.context.__exit__(kind, error, traceback)

    def __getattr__(self, name):
        return getattr(self.connection, name)

    def _bound(self):
        check_finalization_deadline(self.deadline)
        remaining = max(1, int((self.deadline-time.monotonic())*1000))
        self.connection.execute("SELECT set_config('statement_timeout',%s,true),set_config('lock_timeout',%s,true)",
                                (str(remaining), str(remaining)))

    def execute(self, query, *args, _publication_insert=False, **kwargs):
        execute_bounded = getattr(type(self.connection), 'execute_with_deadline', None)
        try:
            if execute_bounded is not None:
                check_finalization_deadline(self.deadline)
                return execute_bounded(self.connection, self.deadline, query, *args,
                                       _publication_insert=_publication_insert, **kwargs)
            self._bound()
            if isinstance(query, str) and query.startswith(('SET LOCAL lock_timeout', 'SET LOCAL statement_timeout')):
                return self.connection.execute('SELECT 1')
            return self.connection.execute(query, *args, **kwargs)
        except (QueryCanceled, LockNotAvailable):
            c.fail('PACKAGE_FINALIZATION_TIMEOUT', 'SQL wait exhausted the package finalization allowance.', 503)

    def cursor(self, *args, **kwargs):
        self._bound()
        return _DeadlineCursor(self, self.connection.cursor(*args, **kwargs))


class _DeadlineCursor:
    def __init__(self, connection, cursor):
        self.connection, self.cursor = connection, cursor

    def __enter__(self):
        self.cursor.__enter__()
        return self

    def __exit__(self, *args):
        return self.cursor.__exit__(*args)

    def __getattr__(self, name):
        return getattr(self.cursor, name)

    def executemany(self, query, rows):
        # Recompute the allowance for each row. A sequence of short SQL waits
        # cannot accidentally multiply the single global finalization deadline.
        for row in rows:
            self.connection._bound()
            try:
                self.cursor.execute(query, row)
            except (QueryCanceled, LockNotAvailable):
                c.fail('PACKAGE_FINALIZATION_TIMEOUT', 'SQL wait exhausted the package finalization allowance.', 503)


class PostgresPackageStore:
    def __init__(self, collection_store, blob_store):
        # A fixture store lacks the production fence/access hooks and cannot be
        # promoted by constructor-injecting a publisher.
        from .production_store import ProductionCollectionStore
        if not isinstance(collection_store, ProductionCollectionStore):
            raise TypeError('An installed production collection store is required')
        self.collection = collection_store
        self.blobs = blob_store

    @staticmethod
    def _reference(request_id, request_version, command_id):
        try:
            request_id, command_id = str(UUID(request_id)), str(UUID(command_id))
        except (ValueError, TypeError, AttributeError):
            c.fail('INVALID_PACKAGE_COMMAND', 'UUID request and command identities are required.')
        if not c.strict_integer(request_version, 1):
            c.fail('INVALID_PACKAGE_COMMAND', 'A positive request version is required.')
        return request_id, request_version, command_id

    @staticmethod
    def _receipt(connection, project_id, command_id, command_hash):
        row = connection.execute('''SELECT command_sha256,body,body_sha256 FROM m02_command_receipts
            WHERE project_id=%s AND command_id=%s''', (project_id, command_id)).fetchone()
        if not row:
            return None
        if row[0] != command_hash:
            c.fail('COMMAND_KEY_CONFLICT', 'Publication command is already bound to different content.', 409)
        if c.digest(row[1]) != row[2]:
            c.fail('CORRUPT_RECEIPT', 'Publication receipt failed integrity verification.', 503)
        return {'replayed': True, 'receipt': row[1], 'historicalReceipt': True}

    def _discovery_snapshot(self, connection, project_id, request, locked, plans, work, authority, *,
                            purpose='PUBLICATION', project_replay=None):
        """Read schema25 durable inputs under the same publication authority.

        Absence of schema25 retains the historical V1 writer. Once installed,
        missing/corrupt graph inputs are errors, never a fallback to V1 content.
        """
        if connection.execute("SELECT to_regclass('m02_discovery_pending')").fetchone()[0] is None:
            return None
        params = (project_id, request['requestId'], request['requestVersion'])
        result = {'plans': plans, 'priorCaptures': [],
            'privateCacheReuse': authority['bodies']['FRESHNESS']['privateCacheReuse']}
        result['sourceProofRefs'] = []
        for body, body_hash in _current(connection, project_id, 'source'):
            validate_source_decision(body)
            if not body['revoked']:
                result['sourceProofRefs'].append({'sourceId': body['sourceId'], 'version': body['version'], 'sha256': body_hash})
        tables = (
            ('pendingExpansions', 'm02_discovery_pending', 'capture_id', True),
            ('consumptions', 'm02_discovery_consumptions', 'capture_id', True),
            ('acquisitionEvents', 'm02_acquisition_events', 'sequence', False),
            ('validations', 'm02_representation_validations', 'validation_id', False),
            ('materialUses', 'm02_material_uses', 'use_id', False))
        for name, table, identity_column, is_capture in tables:
            # Identifiers above are fixed module constants, never user input.
            records = []
            query = ('SELECT '+identity_column+',work_id,body,body_sha256 FROM '+table+
                ' WHERE project_id=%s AND request_id=%s AND request_version=%s ORDER BY '+
                ('work_id,sequence' if name == 'acquisitionEvents' else identity_column))
            if name == 'consumptions':
                query = '''SELECT c.capture_id,p.work_id,c.body,c.body_sha256
                    FROM m02_discovery_consumptions c JOIN m02_discovery_pending p
                    USING(project_id,request_id,request_version,capture_id)
                    WHERE c.project_id=%s AND c.request_id=%s AND c.request_version=%s ORDER BY c.capture_id'''
            for identity, work_id, body, body_hash in connection.execute(query, params).fetchall():
                if c.digest(body) != body_hash:
                    c.fail('CORRUPT_PACKAGE_DISCOVERY', 'Retained discovery/acquisition record failed integrity.', 503)
                record = {'identity': (work_id+':'+str(identity) if name == 'acquisitionEvents' else str(identity)),
                    'workId': work_id, 'body': body, 'sha256': body_hash}
                if is_capture:
                    record['captureId'] = str(identity)
                records.append(record)
            result[name] = records
        work_map = {item['workId']: item['body'] for item in work}
        prior_map = {}
        result['failedRevalidations']=[]
        result['cacheReuseChecks']=[]
        restrictions={}
        if project_replay is not None:
            if type(project_replay) is not ReviewedCaptures or purpose != 'PRODUCER_READ':
                c.fail('RETAINED_PROCESSING_NETWORK_FORBIDDEN', 'Only a sealed producer read may replay a prior.', 403)
            project_replay.require_request(connection, request, authority)
        from .retained_capture_reuse import FORMAT as RETAINED_USE
        retained = [record for record in result['materialUses'] if record['body'].get('format') == RETAINED_USE]
        if retained:
            result['retainedUses'] = retained
            result['materialUses'] = [record for record in result['materialUses'] if record not in retained]
        for record in result['materialUses']:
            decision = record['body'].get('decision', record['body'])
            if decision.get('disposition') not in ('USE_VALIDATED_PRIOR','STALE_PRIOR_ONLY'):
                continue
            if not hasattr(self.collection, 'resolve_prior_capture') or record['workId'] not in work_map:
                c.fail('PACKAGE_PRIOR_CAPTURE_UNAVAILABLE', 'Installed store cannot resolve current authorized prior evidence.', 503)
            if 'reuseObservationSequence' not in record['body']:
                if decision['disposition']!='USE_VALIDATED_PRIOR' or record['body'].get('format')!='M02_MATERIAL_USE_V1':
                    c.fail('PACKAGE_MATERIAL_USE_INVALID','Unsupported legacy cache use cannot claim current eligibility.',503)
                legacy_validation=next((v['body'] for v in result['validations']
                    if v['identity']==decision.get('validationRef',{}).get('validationId')),None)
                if not legacy_validation or not isinstance(legacy_validation.get('representationKey'),dict):
                    c.fail('PACKAGE_MATERIAL_USE_INVALID','Legacy use lacks retained validation identity.',503)
                retained=connection.execute('''SELECT body,body_sha256 FROM m02_http_captures
                    WHERE project_id=%s AND capture_id=%s''',(project_id,legacy_validation['captureId'])).fetchone()
                if not retained or c.digest(retained[0])!=retained[1] or retained[0].get('status')!=304:
                    c.fail('PACKAGE_MATERIAL_USE_INVALID','Legacy use lacks retained304 archive evidence.',503)
                target=self.collection.captured_work(connection,project_id,request,work_map[record['workId']],retained[0])
                prior_locked = project_replay.prior_snapshot(locked, retained[0]) if project_replay else locked
                prior=self.collection.resolve_prior_capture(connection,project_id,request,target,decision['priorCaptureRef'],prior_locked,purpose=purpose)
                prior['representationKey']=legacy_validation['representationKey']
                policy=self.collection.cache_reuse_policy(connection,project_id,decision['priorCaptureRef'],
                    prior['representationKey'],enforce=False)
                prior['cacheObservationSequence']=policy['proof']['priorObservationSequence']
                result['cacheReuseChecks'].append({'useId':record['identity'],'legacy':True,'current':policy['proof']})
                if policy['restriction']:restrictions[policy['restriction']['restrictionId']]=policy['restriction']
                prior_map[prior['captureId']]=prior
                continue
            if decision['disposition']=='USE_VALIDATED_PRIOR':
                validation=next((v['body'] for v in result['validations'] if v['identity']==decision['validationRef']['validationId']),None)
                if not validation:c.fail('PACKAGE_MATERIAL_USE_INVALID','Missing validation closure.',503)
                conditional=validation.get('conditionalIntent')
                current_id=validation['captureId']
                dispatch_id=validation.get('dispatchId')
            else:
                conditional=record['body'].get('priorIntent') or record['body'].get('conditionalIntent')
                current_id=(record['body'].get('failedCaptureRef') or {}).get('captureId')
                dispatch_id=record['body'].get('dispatchId')
            unknown=bool(record['body'].get('failedDispatchRef'))
            if unknown:
                dispatch=self.collection._dispatch(connection,project_id,dispatch_id)
                completion=self.collection._result(connection,project_id,dispatch_id)
                if (not dispatch or not completion or completion['settlement'].get('outcomeKnown')
                        or completion.get('result') is not None
                        or record['body']['failedDispatchRef']!={'dispatchId':dispatch_id,'resultSha256':c.digest(completion)}
                        or ((dispatch.get('stalePriorIntent') or dispatch.get('conditionalRevalidation')) if decision['disposition']=='STALE_PRIOR_ONLY' else dispatch.get('conditionalRevalidation'))!=conditional or not conditional
                        or conditional.get('priorCaptureRef')!=decision.get('priorCaptureRef')):
                    c.fail('PACKAGE_MATERIAL_USE_INVALID','Stale material lacks its immutable unknown outcome.',503)
                fence=record['body'].get('assignmentFence')
                if fence:
                    from .revalidation import require_unknown_fence
                    require_unknown_fence(fence,dispatch)
                    receipt=connection.execute('''SELECT body,body_sha256 FROM m02_supervisor_receipts
                        WHERE project_id=%s AND dispatch_id=%s AND receipt_id=%s AND kind='FENCED' ''',
                        (project_id,dispatch_id,fence['receiptId'])).fetchone()
                    if not receipt or receipt[0]!=fence['body'] or receipt[1]!=fence['sha256'] or c.digest(receipt[0])!=receipt[1]:
                        c.fail('PACKAGE_MATERIAL_USE_INVALID','Unknown stale assignment lacks its immutable supervisor fence.',503)
                result['failedRevalidations'].append({'dispatchId':dispatch_id,'intent':dispatch,'result':completion,'sha256':c.digest(completion)})
                target={**work_map[record['workId']],**dispatch.get('acquisitionTarget',{})}
            else:
                current=connection.execute('''SELECT body,body_sha256,dispatch_id FROM m02_http_captures
                    WHERE project_id=%s AND capture_id=%s''',(project_id,current_id)).fetchone()
                dispatch=self.collection._dispatch(connection,project_id,str(current[2])) if current else None
                completion=self.collection._result(connection,project_id,str(current[2])) if current else None
                if (not current or c.digest(current[0])!=current[1] or not dispatch or not completion or not completion.get('admitted')
                        or str(current[2])!=dispatch_id or ((dispatch.get('stalePriorIntent') or dispatch.get('conditionalRevalidation')) if decision['disposition']=='STALE_PRIOR_ONLY' else dispatch.get('conditionalRevalidation'))!=conditional
                        or not conditional or conditional.get('priorCaptureRef')!=decision.get('priorCaptureRef')):
                    c.fail('PACKAGE_MATERIAL_USE_INVALID','Material use lacks immutable conditional dispatch.',503)
                target=self.collection.captured_work(connection,project_id,request,work_map[record['workId']],current[0])
            prior_locked = locked
            if project_replay and decision['disposition'] == 'USE_VALIDATED_PRIOR':
                if unknown:
                    c.fail('PACKAGE_MATERIAL_USE_INVALID','Unverified revalidation cannot bind a prior.',503)
                prior_locked = project_replay.prior_snapshot(locked, current[0])
            prior = self.collection.resolve_prior_capture(connection, project_id, request,
                target, decision.get('priorCaptureRef'), prior_locked,purpose=purpose)
            prior['representationKey']=conditional['representationKey']
            order=record['body'].get('reuseObservationSequence')
            if type(order) is not int or order<=0:c.fail('PACKAGE_MATERIAL_USE_INVALID','Material use lacks durable admission order.',503)
            admission=self.collection.cache_reuse_policy(connection,project_id,decision['priorCaptureRef'],
                conditional['representationKey'],as_of=order)
            prior['cacheObservationSequence']=admission['proof']['priorObservationSequence']
            if admission['proof']!=record['body'].get('cachePolicyProof'):
                c.fail('PACKAGE_MATERIAL_USE_INVALID','Admission cache policy differs from retained source history.',503)
            current_policy=self.collection.cache_reuse_policy(connection,project_id,decision['priorCaptureRef'],
                conditional['representationKey'],enforce=False)
            result['cacheReuseChecks'].append({'useId':record['identity'],'acceptedSequence':order,
                'admission':admission['proof'],'current':current_policy['proof']})
            for policy in (admission,current_policy):
                if policy['restriction']:
                    restrictions[policy['restriction']['restrictionId']]=policy['restriction']
            capture_id = prior['captureId']
            if capture_id in prior_map and prior_map[capture_id] != prior:
                c.fail('PACKAGE_MATERIAL_USE_INVALID', 'One original capture has conflicting current use bindings.', 503)
            prior_map[capture_id] = prior
        result['priorCaptures'] = [prior_map[key] for key in sorted(prior_map)]
        result['cacheRestrictions']=[restrictions[key] for key in sorted(restrictions)]
        result['cacheRestrictionCaptures']=[value['capture'] for value in result['cacheRestrictions']]
        collection = authority['bodies']['COLLECTION']
        executor = authority['bodies']['EXECUTOR']
        installed = set(executor.get('capabilities', [])) & set(request.get('availableMethods', []))
        material_types = set(collection.get('materialTypes', []))
        http = bool(installed & {'HTTP_HTML_V1', 'HTTP_MULTIFORMAT_V1'})
        result['capabilities'] = {
            'HTTP_HTML': 'SUPPORTED' if http else 'UNAVAILABLE',
            'BOUNDED_DISCOVERY': 'SUPPORTED' if plans[-1].get('discoveryState') == 'DURABLE_BOUNDED' else 'UNAVAILABLE',
            'PDF_ACQUISITION': 'SUPPORTED' if http and 'PDF' in material_types else 'UNAVAILABLE',
            'MEDIA_ACQUISITION': 'SUPPORTED' if http and 'IMAGE' in material_types else 'UNAVAILABLE',
            'EXTERNAL_DISCOVERY': 'NOT_CONFIGURED', 'BROWSER': 'UNAVAILABLE',
            'PDF_READER': 'READER_PENDING', 'IMAGE_READER': 'READER_PENDING', 'OCR': 'UNAVAILABLE'}
        return result

    def _snapshot(self, connection, project_id, request_id, request_version, locked, *, purpose='PUBLICATION',
                  retained_read=None):
        if retained_read is not None:
            from product_mvp.runtime.retained_source import RetainedSource
            if type(retained_read) not in (RetainedSource, ReviewedCaptures) or purpose != 'PRODUCER_READ':
                c.fail('RETAINED_PROCESSING_NETWORK_FORBIDDEN', 'Retained input requires a proven producer read.', 403)
        store = self.collection
        request = store._request(connection, project_id, request_id, request_version)
        if type(retained_read) is ReviewedCaptures:
            retained_read.require_request(connection, request, locked[2])
        authority = store._basis(connection, project_id, request, locked,
                                 {'rowIds': [row['rowId'] for row in request['rows']]}, purpose=purpose)
        require_no_integrity_fence(connection, project_id, request_id, request_version)
        if authority.get('productionPublication') is not True:
            c.fail('PRODUCTION_PUBLICATION_DISABLED', 'Installed authority does not permit publication.', 503)
        params = (project_id, request_id, request_version)
        persisted_rows = connection.execute('''SELECT row_id,body,body_sha256 FROM m02_collection_rows
            WHERE project_id=%s AND request_id=%s AND request_version=%s ORDER BY ordinal''', params).fetchall()
        if (len(persisted_rows) != len(request['rows']) or any(
                body != expected or body.get('rowId') != row_id or c.digest(body) != body_hash
                for (row_id, body, body_hash), expected in zip(persisted_rows, request['rows']))):
            c.fail('CORRUPT_ROW_MEMBERSHIP', 'Retained exact row membership is inconsistent.', 503)
        plans = []
        for revision, body, body_hash in connection.execute('''SELECT plan_revision,body,body_sha256
                FROM m02_plan_versions WHERE project_id=%s AND request_id=%s AND request_version=%s
                ORDER BY plan_revision''', params):
            if (c.digest(body) != body_hash or body.get('planRevision') != revision
                    or body.get('requestFingerprint') != request['fingerprint']
                    or c.digest({k: v for k, v in body.items() if k != 'compatibilityDigest'}) != body.get('compatibilityDigest')):
                c.fail('CORRUPT_PLAN', 'Retained plan integrity failed.', 503)
            plans.append(body)
        if not plans:
            c.fail('CORRUPT_PLAN', 'A package requires its retained plan.', 503)
        # Reuse only records verified above in THIS snapshot. Stage 2 and every
        # other reader build their own complete index after full validation.
        definitions = {}
        first_definition = {}
        for plan in plans:
            by_id = {}
            for definition in plan['work']:
                by_id.setdefault(definition['workId'], []).append(definition)
                first_definition.setdefault(definition['workId'], definition)
            definitions[plan['planRevision']] = by_id
        plan_index = {'plans': {plan['planRevision']: plan for plan in plans},
                      'definitions': definitions, 'latest': plans[-1]}
        work = []
        for (work_id,) in connection.execute('''SELECT work_id FROM m02_work_items
                WHERE project_id=%s AND request_id=%s AND request_version=%s ORDER BY work_id''', params).fetchall():
            row, _ = store._work(connection, project_id, request, work_id, verified_plan_index=plan_index)
            work.append({'workId': work_id, 'rowId': row[0]['rowId'], 'body': row[0],
                'state': row[1], 'revision': row[2], 'assignmentGeneration': row[3],
                'attemptCount': row[4], 'planRevision': row[5]})
        reasons = dict(connection.execute('''SELECT work_id,reason FROM m02_work_items
            WHERE project_id=%s AND request_id=%s AND request_version=%s''', params))
        for item in work:
            item['reason'] = reasons[item['workId']]
        denials = {}
        for event_id, work_id, body, sha in connection.execute('''SELECT event_id,work_id,body,body_sha256
                FROM m02_work_events WHERE project_id=%s AND request_id=%s AND request_version=%s
                AND (kind='SOURCE_ACCESS_DENIED' OR body->>'format'='M02_SOURCE_ACCESS_DENIAL_V1')
                ORDER BY sequence''', params).fetchall():
            matches = [item for item in work if item['workId'] == work_id]
            if len(matches) != 1 or work_id in denials:
                c.fail('PACKAGE_PREFLIGHT_DENIAL_INVALID', 'Denial work event is ambiguous or foreign.', 503)
            item = matches[0]
            denials[work_id] = {'body': body, 'ref': {
                'kind': 'SOURCE_ACCESS_DENIAL', 'eventId': str(event_id), 'sha256': sha}}
            verified_denial(request, item | {'preflightDenial': denials[work_id]})
            row, _ = store._work(connection, project_id, request, work_id, verified_plan_index=plan_index)
            if (row[7] is not None or row[8] is not None
                    or store._preflight_history(connection, project_id, request, work_id)):
                c.fail('PACKAGE_PREFLIGHT_DENIAL_INVALID', 'Denial work contains execution history.', 503)
        work_map = {item['workId']: item['body'] for item in work}
        bindings = [{'workId': row[0], 'rowId': row[1]} for row in connection.execute('''SELECT work_id,row_id
            FROM m02_http_work_bindings WHERE project_id=%s AND request_id=%s AND request_version=%s
            ORDER BY work_id,row_id''', params)]
        captures = []
        for capture_id, work_id, dispatch_id, body, body_hash, response_ref in connection.execute('''
                SELECT capture_id,work_id,dispatch_id,body,body_sha256,response_ref FROM m02_http_captures
                WHERE project_id=%s AND request_id=%s AND request_version=%s ORDER BY capture_id''', params).fetchall():
            if c.digest(body) != body_hash or work_id not in work_map:
                c.fail('CORRUPT_CAPTURE', 'Package capture failed integrity verification.', 503)
            dispatch = store._dispatch(connection, project_id, str(dispatch_id))
            result = store._result(connection, project_id, str(dispatch_id))
            if (not dispatch or not result or result.get('admitted') is not True
                    or result.get('captureId') != str(capture_id)
                    or result.get('result', {}).get('response') != body
                    or result.get('result', {}).get('responseRef') != response_ref
                    or body.get('responseId') != str(capture_id)
                    or dispatch.get('workId') != work_id
                    or dispatch.get('requestFingerprint') != request['fingerprint']
                    or body.get('attemptId') != dispatch.get('attemptId')
                    or body.get('assignmentGeneration') != dispatch.get('assignmentGeneration')
                    or body.get('grantRef') != dispatch.get('access')
                    or not self._dispatch_work_matches(dispatch.get('work'), work_map[work_id])):
                c.fail('PACKAGE_RESULT_BINDING_INVALID', 'Capture is not the admitted immutable dispatch result.', 503)
            scope = dict(work_map[work_id])
            if dispatch.get('acquisitionTarget'):
                target = dispatch['acquisitionTarget']
                if not isinstance(target, dict) or set(target) - {
                        'addressRef', 'origin', 'resourceId', 'parents', 'dependencyRefs'}:
                    c.fail('PACKAGE_ACQUISITION_INVALID', 'Redirect target contains unsupported work mutations.', 503)
                scope.update(target)
            if retained_read is None:
                current_access = store._access(connection, project_id, request, scope, locked[4])
                if current_access != dispatch['access']:
                    c.fail('SOURCE_AUTHORITY_CHANGED', 'Current rights differ from the retained capture binding.', 409)
            else:
                retained_read.verify_capture(connection, project_id, request, body, body_hash, response_ref, dispatch)
            role = source_role(connection, project_id, manufacturer=request['manufacturer'], origin=scope['origin'],
                               path=urlsplit(store._exact_url(connection, project_id, request, scope)).path or '/',
                               resource_id=scope['resourceId'])
            if role != dispatch['sourceRole'] or body.get('sourceRoleRef') != role:
                c.fail('SOURCE_ROLE_CHANGED', 'Current source role differs from the capture binding.', 409)
            # The production coordinator pins the concrete access domain in
            # immutable dispatch; the hash alone can never authorize a read.
            domain = dispatch.get('accessDomain')
            if not isinstance(domain, str) or not domain:
                c.fail('PACKAGE_ACCESS_DOMAIN_UNAVAILABLE', 'Capture lacks its installed access-domain binding.', 503)
            captures.append({'captureId': str(capture_id), 'workId': work_id, 'body': body,
                'responseRef': response_ref, 'accessDomain': domain, 'dispatch': dispatch,
                'admissionResultHash': c.digest(result)})
        replay = type(retained_read) is ReviewedCaptures and retained_read.project_successor
        discovery = self._discovery_snapshot(connection, project_id, request, locked, plans, work, authority,
            purpose=purpose, **({'project_replay': retained_read} if replay else {}))
        if discovery is not None:
            events = {(r['workId'], r['identity']): r for r in discovery['acquisitionEvents']}
            for capture in captures:
                dispatch = capture['dispatch']
                if not dispatch.get('logicalAttempt'):
                    continue  # Historical V1 dispatches remain readable.
                ref = dispatch.get('acquisitionRef') or {}
                event = events.get((capture['workId'], capture['workId']+':'+str(ref.get('sequence'))))
                definition = first_definition.get(capture['workId'])
                if (not event or ref.get('kind') != 'ACQUISITION_EVENT'
                        or ref.get('sha256') != event['sha256'] or ref.get('workId') != capture['workId']
                        or event['body'].get('attempt') != dispatch['logicalAttempt']
                        or event['body'].get('logicalAcquisitionId') != dispatch.get('logicalAcquisitionId')
                        or event['body'].get('target') != dispatch.get('acquisitionTarget')
                        or dispatch.get('hopOrdinal') != dispatch['logicalAttempt'].get('hopOrdinal')
                        or not definition or dispatch.get('workDefinitionSha256') != c.digest(definition)):
                    c.fail('PACKAGE_ACQUISITION_CLOSURE_INVALID', 'Dispatch lacks exact retained logical attempt/hop/definition closure.', 503)
        if discovery and discovery.get('retainedUses'):
            for record in discovery['retainedUses']:
                item = next((value for value in work if value['workId'] == record['workId']), None)
                if not item or item['state'] != 'SUCCEEDED' or item['reason'] != 'RETAINED_CAPTURE_REUSED':
                    c.fail('RETAINED_CAPTURE_USE_INVALID', 'Retained acquisition lacks its terminal work.', 503)
                use = store.read_retained_association(connection, project_id, request, item['body'], locked,
                    purpose=purpose, sealed_review=type(retained_read) is ReviewedCaptures)
                if not use or use['retainedUse']['sha256'] != record['sha256']:
                    c.fail('RETAINED_CAPTURE_USE_INVALID', 'Retained acquisition lacks its original capture.', 503)
                captures.append(use)
        require_no_blob_integrity_fence(connection, project_id, blob_references([captures, discovery]))
        snapshot = {'request': request, 'plans': plans, 'work': work, 'bindings': bindings, 'captures': captures,
                    'discovery': discovery}
        if denials:
            snapshot['preflightDenials'] = denials
        documents=store.document_package_snapshot(connection,project_id,request,locked,purpose=purpose)
        if documents is not None:
            snapshot['documents']=documents
            require_no_blob_integrity_fence(connection,project_id,blob_references(documents))
        snapshot['semanticHash'] = c.digest({'request': request['fingerprint'],
            'plans': [c.digest(plan) for plan in plans], 'bindings': bindings,
            'work': [{k: v for k, v in item.items() if k != 'revision'} for item in work],
            'captures': [{'captureId': item['captureId'], 'sha256': c.digest(item['body']),
                          'responseRef': item['responseRef'],
                          **({'retainedUseSha256': item['retainedUse']['sha256']} if 'retainedUse' in item else
                             {'admissionResultHash': item['admissionResultHash']})}
                         for item in captures], 'discovery': discovery,
            **({'documents':documents} if documents is not None else {}),
            **({'preflightDenials':denials} if denials else {})})
        snapshot['sourceHash'] = c.digest(snapshot)
        return snapshot

    @staticmethod
    def _dispatch_work_matches(dispatched, current):
        if not isinstance(dispatched, dict):
            return False
        before, after = dict(dispatched), dict(current)
        previous_hash, current_hash = before.pop('workDefinitionSha256', None), after.pop('workDefinitionSha256', None)
        previous_rows, current_rows = before.pop('rowIds', []), after.pop('rowIds', [])
        return (before == after and bool(previous_rows) and set(previous_rows) <= set(current_rows)
                and (previous_hash is None or previous_hash == current_hash))

    @staticmethod
    def _head(connection, project_id, request_id, request_version):
        row = connection.execute('''SELECT h.package_id,h.revision,p.body,p.fingerprint,p.content_sha256
            FROM m02_package_heads h JOIN m02_package_revisions p USING(project_id,package_id,revision)
            WHERE h.project_id=%s AND h.request_id=%s AND h.request_version=%s FOR UPDATE OF h''',
            (project_id, request_id, request_version)).fetchone()
        latest = connection.execute('''SELECT package_id,revision FROM m02_package_revisions
            WHERE project_id=%s AND request_id=%s AND request_version=%s ORDER BY revision DESC LIMIT 1''',
            (project_id, request_id, request_version)).fetchone()
        if bool(row) != bool(latest) or row and (row[0], row[1]) != latest:
            c.fail('CORRUPT_PACKAGE_HEAD', 'Package head is missing or does not point at retained history.', 503)
        if row and (c.digest({k: v for k, v in row[2].items() if k != 'fingerprint'}) != row[3]
                    or c.digest(row[2]['content']) != row[4]):
            c.fail('CORRUPT_PACKAGE', 'Published manifest failed integrity verification.', 503)
        return row

    def _record_integrity_failure(self, project_id, error, deadline):
        ref = error.details.get('blobRef')
        if not ref or error.code == 'PACKAGE_FINALIZATION_TIMEOUT':
            return
        with _DeadlineConnection(self.collection.connect(), deadline) as connection:
            locked = self.collection._lock(connection, project_id)
            affected = connection.execute('''SELECT p.package_id,p.revision,p.request_id,p.request_version,p.body,p.fingerprint
                FROM m02_package_blob_pins b JOIN m02_package_revisions p USING(project_id,package_id,revision)
                WHERE b.project_id=%s AND b.access_domain_hash=%s AND b.blob_sha256=%s
                ORDER BY p.request_id,p.request_version,p.revision''',
                (project_id, ref['accessDomainHash'], ref['sha256'])).fetchall()
            if not affected:
                return
            if _verified_integrity_incidents(connection, project_id, [ref]):
                return
            incident_id = str(uuid4())
            affected_scopes = []
            for package_id, revision, request_id, request_version, manifest, _ in affected:
                content = manifest['content']
                impacted_captures = {material['captureId'] for material in content['materials']
                    if any(r['sha256'] == ref['sha256'] and r['accessDomainHash'] == ref['accessDomainHash']
                           for r in material['blobRefs'])}
                row_ids = [row['rowId'] for row in content['rows'] if impacted_captures & set(row['captureIds'])]
                if not row_ids:
                    row_ids = [row['rowId'] for row in content['rows']]
                affected_scopes.append({'requestId': str(request_id), 'requestVersion': request_version,
                    'packageId': str(package_id), 'revision': revision, 'rowIds': row_ids})
            incident = {'format': 'M02_INTEGRITY_INCIDENT_V1', 'incidentId': incident_id,
                'projectId': project_id, 'reasonCode': error.code, 'blobRef': ref,
                'state': 'RECONCILIATION_REQUIRED', 'createdAt': locked[4],
                'affectedRevisions': [{'packageId': str(p[0]), 'revision': p[1], 'fingerprint': p[5]} for p in affected],
                'affectedScopes': affected_scopes}
            connection.execute('''INSERT INTO m02_integrity_incidents(project_id,incident_id,access_domain_hash,
                blob_sha256,body,body_sha256) VALUES(%s,%s,%s,%s,%s,%s)''',
                (project_id, incident_id, ref['accessDomainHash'], ref['sha256'], Jsonb(incident), c.digest(incident)))
            generation = locked[3]['producerGeneration']
            for affected_revision, scope in zip(affected, affected_scopes):
                package_id, revision, request_id, request_version, manifest, fingerprint = affected_revision
                row_ids = scope['rowIds']
                connection.execute('''INSERT INTO m02_integrity_scopes(project_id,incident_id,request_id,request_version,
                    package_id,revision,row_ids) VALUES(%s,%s,%s,%s,%s,%s,%s)''',
                    (project_id, incident_id, request_id, request_version, package_id, revision, Jsonb(row_ids)))
                generation += 1
                event_id = str(uuid4())
                event = {'eventId': event_id, 'type': 'M02_PACKAGE_INTEGRITY_BLOCKED', 'projectId': project_id,
                    'requestId': str(request_id), 'requestVersion': request_version, 'packageId': str(package_id),
                    'revision': revision, 'fingerprint': fingerprint, 'producerGeneration': generation,
                    'incidentId': incident_id, 'reasonCode': error.code,
                    'affectedScopes': [{'requestId': str(request_id), 'requestVersion': request_version,
                        'rowIds': row_ids, 'operations': ['collection', 'analysis'], 'impact': 'INTEGRITY_BLOCKED'}]}
                event_hash = c.digest(event)
                connection.execute('''INSERT INTO m02_dependency_events(project_id,event_id,producer_generation,
                    request_id,request_version,body,body_sha256) VALUES(%s,%s,%s,%s,%s,%s,%s)''',
                    (project_id, event_id, generation, request_id, request_version, Jsonb(event), event_hash))
                connection.execute('''INSERT INTO m02_outbox(project_id,event_id,request_id,request_version,
                    package_id,revision,body,body_sha256) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)''',
                    (project_id, event_id, request_id, request_version, package_id, revision, Jsonb(event), event_hash))
            connection.execute('''UPDATE m02_collection_heads SET producer_generation=%s,revision=revision+1
                WHERE project_id=%s''', (generation, project_id))

    def read_current_locked(self, connection, project_id, locked):
        """Producer adapter for a consumer already holding the global lock order.

        Delayed outbox delivery cannot preserve currentness after an incident or
        newly admitted material/work. This does not perform consumer analysis.
        """
        head = locked[3]
        if not head['requestId']:
            return {'producerGeneration': head['producerGeneration'], 'current': False, 'packageRef': None}
        snapshot = self._snapshot(connection, project_id, head['requestId'], head['requestVersion'], locked,
                                  purpose='PRODUCER_READ')
        package = self._head(connection, project_id, head['requestId'], head['requestVersion'])
        if package:
            require_no_blob_integrity_fence(connection, project_id, blob_references(package[2]['content']))
        return {'producerGeneration': head['producerGeneration'],
            'current': bool(package and package[2]['content'].get('sourceBindingSha256') == snapshot['semanticHash']),
            'packageRef': ({'packageId': str(package[0]), 'revision': package[1], 'fingerprint': package[3]}
                           if package else None)}

    def publish(self, project_id, request_id, request_version, command_id, *, scheduling_guard=None):
        started = time.monotonic()
        idle_deadline = IDLE_HTTP_PUBLICATION_DEADLINE.get()
        deadline = idle_deadline if idle_deadline is not None else started+60
        c.project(project_id)
        request_id, request_version, command_id = self._reference(request_id, request_version, command_id)
        command = {'format': 'M02_PUBLISH_COMMAND_V1', 'projectId': project_id,
                   'requestId': request_id, 'requestVersion': request_version, 'commandId': command_id}
        command_hash = c.digest(command)
        # Stage 1 retains only database values; leaving this context releases all
        # SQL locks before bytes are opened. Replays remain historical receipts.
        with _DeadlineConnection(self.collection.connect(), deadline) as connection:
            locked = self.collection._lock(connection, project_id)
            prior = self._receipt(connection, project_id, command_id, command_hash)
            if prior and scheduling_guard is None:
                return prior
            staged = self._snapshot(connection, project_id, request_id, request_version, locked)
            if scheduling_guard is not None:
                scheduling_guard(connection, staged)
            if prior:
                return prior
            limits = staged['request']['effectiveLimits']
            wall_remaining = (utc(staged['request']['createdAt']) + timedelta(
                seconds=limits['requestWallSeconds']+limits['finalizationSeconds']) - utc(locked[4])).total_seconds()
            deadline = min(deadline, time.monotonic()+wall_remaining)
            # Honor a lower installation limit and retain the standalone budget.
            if idle_deadline is None or limits['finalizationSeconds'] < 60:
                deadline = min(deadline, started+limits['finalizationSeconds'])
            connection.deadline = deadline
        try:
            closure = {}
            for capture in staged['captures'] + ((staged['discovery'] or {}).get('priorCaptures', [])) + ((staged['discovery'] or {}).get('cacheRestrictionCaptures', [])):
                previous_capture = closure.get(capture['captureId'])
                if previous_capture and any(previous_capture[key] != capture[key]
                        for key in ('body', 'responseRef', 'accessDomain')):
                    c.fail('PACKAGE_MATERIAL_USE_INVALID', 'Original capture has conflicting retained provenance.', 503)
                closure[capture['captureId']] = capture
            # The idle supervisor may have more time than the archive verifier.
            archive_deadline = min(deadline, time.monotonic()+60)
            verified = verify_capture_materials(self.blobs, list(closure.values()), deadline_monotonic=archive_deadline)
            from .document_package import verify_document_materials
            verified_documents=(verify_document_materials(self.blobs,staged['documents'],deadline_monotonic=archive_deadline)
                                if staged.get('documents') is not None else None)
            manifest_work = [item | {'preflightDenial': staged['preflightDenials'][item['workId']]}
                if item['workId'] in staged.get('preflightDenials', {}) else item for item in staged['work']]
            content = build_manifest(staged['request'], manifest_work, staged['captures'],
                bindings=staged['bindings'], verified_materials=verified,
                discovery_snapshot=staged['discovery'],document_snapshot=staged.get('documents'),verified_documents=verified_documents,
                deadline_monotonic=deadline)
        except c.CollectionError as error:
            self._record_integrity_failure(project_id, error, deadline)
            raise
        content['planRefs'] = [retained_json_ref(staged['request'], 'PLAN_VERSION',
            '/planVersions/'+str(plan['planRevision']), plan) for plan in staged['plans']]
        content['sourceBindingSha256'] = staged['semanticHash']
        content_hash = c.digest(content)
        check_finalization_deadline(deadline)
        # Stage 2 re-resolves every required current authority and exact source;
        # no filesystem/network IO occurs while this transaction owns SQL locks.
        with _DeadlineConnection(self.collection.connect(), deadline) as connection:
            locked = self.collection._lock(connection, project_id)
            prior = self._receipt(connection, project_id, command_id, command_hash)
            if prior and scheduling_guard is None:
                return prior
            current = self._snapshot(connection, project_id, request_id, request_version, locked)
            if current['sourceHash'] != staged['sourceHash']:
                c.fail('PACKAGE_SOURCE_CHANGED', 'Package source changed during byte verification; retry.', 409)
            if scheduling_guard is not None:
                scheduling_guard(connection, current)
            if prior:
                return prior
            previous = self._head(connection, project_id, request_id, request_version)
            changed = previous is None or previous[4] != content_hash
            package_id = str(previous[0]) if previous else str(uuid4())
            revision = previous[1] + int(changed) if previous else 1
            event_id = None
            if changed:
                manifest = {'format': ('M02_PACKAGE_MANIFEST_V3' if content['format']=='M02_PACKAGE_CONTENT_V3' else
                                       'M02_PACKAGE_MANIFEST_V2' if content['format'] == 'M02_PACKAGE_CONTENT_V2'
                                       else 'M02_PACKAGE_MANIFEST_V1'), 'serialization': c.SERIALIZATION,
                    'projectId': project_id, 'packageId': package_id, 'revision': revision,
                    'requestId': request_id, 'requestVersion': request_version, 'content': content,
                    'contentSha256': content_hash, 'publishedAt': locked[4],
                    'previousRef': ({'packageId': package_id, 'revision': previous[1], 'fingerprint': previous[3]}
                                    if previous else None)}
                manifest['fingerprint'] = c.digest(manifest)
                connection.execute('''INSERT INTO m02_package_revisions(project_id,package_id,revision,request_id,
                    request_version,content_sha256,fingerprint,body,previous_revision) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
                    (project_id, package_id, revision, request_id, request_version, content_hash,
                     manifest['fingerprint'], Jsonb(manifest), previous[1] if previous else None),
                    _publication_insert=True)
                connection.execute('''INSERT INTO m02_package_heads(project_id,request_id,request_version,package_id,revision)
                    VALUES(%s,%s,%s,%s,%s) ON CONFLICT(project_id,request_id,request_version)
                    DO UPDATE SET package_id=EXCLUDED.package_id,revision=EXCLUDED.revision''',
                    (project_id, request_id, request_version, package_id, revision))
                connection.execute('''UPDATE m02_collection_heads SET producer_generation=producer_generation+1,
                    revision=revision+1 WHERE project_id=%s''', (project_id,))
                generation = locked[3]['producerGeneration'] + 1
                before = {row['rowId']: row for row in previous[2]['content']['rows']} if previous else {}
                affected = [row['rowId'] for row in content['rows'] if before.get(row['rowId']) != row]
                # Work/material-only changes still have a bounded consumer scope.
                if not affected:
                    affected = [row['rowId'] for row in content['rows']]
                scopes = [{'requestId': request_id, 'requestVersion': request_version,
                           'rowIds': affected, 'operations': ['collection', 'analysis'], 'impact': 'REEVALUATION_REQUIRED'}]
                event_id = str(uuid4())
                event = {'eventId': event_id, 'type': 'M02_PACKAGE_PUBLISHED', 'projectId': project_id,
                    'requestId': request_id, 'requestVersion': request_version, 'packageId': package_id,
                    'revision': revision, 'fingerprint': manifest['fingerprint'],
                    'producerGeneration': generation, 'affectedScopes': scopes}
                event_hash = c.digest(event)
                connection.execute('''INSERT INTO m02_dependency_events(project_id,event_id,producer_generation,
                    request_id,request_version,body,body_sha256) VALUES(%s,%s,%s,%s,%s,%s,%s)''',
                    (project_id, event_id, generation, request_id, request_version, Jsonb(event), event_hash))
                connection.execute('''INSERT INTO m02_outbox(project_id,event_id,request_id,request_version,
                    package_id,revision,body,body_sha256) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)''',
                    (project_id, event_id, request_id, request_version, package_id, revision, Jsonb(event), event_hash))
                with connection.cursor() as cursor:
                    pins={c.digest(ref):ref for ref in blob_references(content)}
                    if verified_documents is not None:
                        pins.update({c.digest(ref):ref for ref in verified_documents['blobRefs']})
                    cursor.executemany('''INSERT INTO m02_package_blob_pins(project_id,package_id,revision,
                        access_domain_hash,blob_sha256,size_bytes,storage_key) VALUES(%s,%s,%s,%s,%s,%s,%s)''',
                        [(project_id, package_id, revision, ref['accessDomainHash'], ref['sha256'], ref['sizeBytes'], ref['storageKey'])
                         for ref in pins.values()])
            else:
                manifest = previous[2]
                generation = locked[3]['producerGeneration']
            receipt = {'format': 'M02_PUBLICATION_RECEIPT_V1', 'commandId': command_id,
                'projectId': project_id, 'requestId': request_id, 'requestVersion': request_version,
                'packageId': package_id, 'revision': revision, 'fingerprint': manifest['fingerprint'],
                'producerGeneration': generation, 'changed': changed, 'eventId': event_id,
                'deliveryState': 'PENDING_NO_CONSUMER', 'createdAt': locked[4]}
            connection.execute('''INSERT INTO m02_command_receipts(project_id,command_id,command_sha256,
                request_id,request_version,body,body_sha256) VALUES(%s,%s,%s,%s,%s,%s,%s)''',
                (project_id, command_id, command_hash, request_id, request_version, Jsonb(receipt), c.digest(receipt)))
            return {'replayed': False, 'receipt': receipt, 'historicalReceipt': False}

    publish_revision = publish
