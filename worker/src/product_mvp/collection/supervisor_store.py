"""Parent-only durable execution receipts, fencing and bounded discovery.

The existing collection and resource ledger own all work and resource authority.
Receipt writes never assert that an UNKNOWN reservation cost zero bytes.
"""
from uuid import UUID, uuid4, uuid5, NAMESPACE_URL

from psycopg.types.json import Jsonb
from . import contracts as c, origin_circuit
from .document_ledger import sample_document_clock


class SupervisorStore:
    def __init__(self, collection, *, process_backend=None, installation_id=None):
        self.collection = collection
        # These are installation dependencies, never per-command proof inputs.
        self.process_backend = process_backend
        self.installation_id = installation_id
        self.document_backend=None

    def bind_document_executor(self,backend,clock_sample):
        from .document_execution_model import validate_resource_partition
        self.collection.document_ledger.partition=validate_resource_partition(backend.broker.installation['resourcePartition'])
        self.document_backend=backend
        self.document_clock=clock_sample

    def bind_executor(self, backend, installation_id):
        if self.installation_id is not None and self.installation_id != installation_id:
            c.fail('EXECUTOR_INSTALLATION_MISMATCH','Executor installation binding changed.',409)
        self.process_backend = backend
        self.installation_id = installation_id

    def _backend(self):
        if self.process_backend is None:
            from .supervisor import LinuxProcessBackend
            self.process_backend = LinuxProcessBackend()
        return self.process_backend

    def _recovery_lock(self, connection, project_id):
        locked = self.collection._lock(connection, project_id)
        if locked[0]['status'] != 'READY':
            c.fail('RESTORE_NOT_READY','Restore quarantine fences physical reconciliation.',409)
        return locked

    def record_never_released(self, intent, closure, *, clock=None):
        """Reopen the committed binding before recording local launch cleanup."""
        run_id = intent.get('supervisorRunId')
        if run_id is None:
            return None
        project, dispatch = intent['projectId'], intent['dispatchId']
        with self.collection.connect() as connection:
            self._recovery_lock(connection, project)
            if self.collection._dispatch(connection, project, dispatch) != intent:
                c.fail('DISPATCH_IDENTITY_MISMATCH', 'Never-released proof requires the committed dispatch.', 409)
            source = connection.execute('''SELECT s.body_sha256,w.assignment_generation
                FROM m02_http_dispatches d JOIN m02_work_items w USING(project_id,request_id,request_version,work_id)
                JOIN m02_supervisor_runs s USING(project_id,dispatch_id)
                WHERE d.project_id=%s AND d.dispatch_id=%s AND s.run_id=%s
                  AND NOT EXISTS (SELECT 1 FROM m02_supervisor_receipts b
                    WHERE b.project_id=d.project_id AND b.dispatch_id=d.dispatch_id AND b.kind='CHILD_BOUND')''',
                (project, dispatch, run_id)).fetchone()
            if source is None:
                return None
            retained = connection.execute("""SELECT p.body,m02_http_never_released_valid(p)
                FROM m02_http_never_released p WHERE project_id=%s AND reservation_id=%s""",
                (project, intent['reservationId'])).fetchone()
            if retained:
                if not retained[1] or retained[0]['kind'] != 'SUPERVISED_NEVER_BOUND':
                    c.fail('NEVER_RELEASED_CONFLICT', 'Existing supervised closure failed integrity.', 409)
                return retained[0]
            proof = {'kind':'SUPERVISED_NEVER_BOUND','runId':run_id,'runSha256':source[0],
                     'fenceGeneration':source[1],'closure':closure}
            if closure in {'FENCED_UNBOUND_AFTER_DEADLINE', 'FENCED_UNBOUND_PRIOR_BOOT'}:
                if clock is None:
                    return None
                same_boot = clock['bootId'] == intent['hostBootId']
                if closure == 'FENCED_UNBOUND_AFTER_DEADLINE':
                    if not same_boot or clock['monotonicMilliseconds'] < intent['attemptDeadlineMonotonicMilliseconds']:
                        return None
                elif same_boot:
                    return None
                enabled = connection.execute('SELECT 1 FROM schema_versions WHERE version=53').fetchone()
                if not enabled:
                    return None
                checkpoint = self.collection.ledger.sample_clock(connection, clock)
                proof.update(observedBootId=clock['bootId'],
                    observedMonotonicMilliseconds=clock['monotonicMilliseconds'], clockRevision=checkpoint['revision'])
            return self._insert_never_released(connection, intent, proof)

    @staticmethod
    def _insert_never_released(connection, intent, proof):
        project, reservation, dispatch = intent['projectId'], intent['reservationId'], intent['dispatchId']
        body = {'format':'M02_HTTP_NEVER_RELEASED_V1','projectId':project,
                'reservationId':reservation,'dispatchId':dispatch,'dispatchSha256':c.digest(intent),**proof}
        retained = connection.execute('''SELECT p.body,m02_http_never_released_valid(p)
            FROM m02_http_never_released p WHERE project_id=%s AND reservation_id=%s''',
            (project, reservation)).fetchone()
        if retained:
            if not retained[1] or retained[0] != body:
                c.fail('NEVER_RELEASED_CONFLICT', 'Retained never-released proof differs from this command.', 409)
        else:
            connection.execute('''INSERT INTO m02_http_never_released
                (project_id,reservation_id,dispatch_id,run_id,body,body_sha256) VALUES(%s,%s,%s,%s,%s,%s)''',
                (project,reservation,dispatch,body['runId'],Jsonb(body),c.digest(body)))
        return body

    def projects(self, after=None, limit=32):
        if not c.strict_integer(limit, 1, 128):
            c.fail('INVALID_SCAN_LIMIT', 'Bounded project page required.')
        with self.collection.connect() as connection:
            connection.execute("SET LOCAL statement_timeout='5s'")
            return [r[0] for r in connection.execute('''SELECT h.project_id FROM m02_collection_heads h
                JOIN m02_collection_requests r ON r.project_id=h.project_id
                  AND r.request_id=h.active_request_id AND r.request_version=h.active_request_version
                WHERE r.body->>'executionMode' IN ('HTTP_HTML_V1','HTTP_DOCUMENT_V2')
                  AND (%s::text IS NULL OR h.project_id>%s) ORDER BY h.project_id LIMIT %s''',
                (after, after, limit))]

    def project_modes(self, after=None, limit=32):
        if not c.strict_integer(limit, 1, 128):
            c.fail('INVALID_SCAN_LIMIT', 'Bounded project page required.')
        with self.collection.connect() as connection:
            connection.execute("SET LOCAL statement_timeout='5s'")
            return list(connection.execute('''SELECT h.project_id,r.body->>'executionMode' FROM m02_collection_heads h
                JOIN m02_collection_requests r ON r.project_id=h.project_id
                  AND r.request_id=h.active_request_id AND r.request_version=h.active_request_version
                WHERE r.body->>'executionMode' IN ('HTTP_HTML_V1','HTTP_DOCUMENT_V2','RETAINED_PROCESSING_V1')
                  AND (%s::text IS NULL OR h.project_id>%s) ORDER BY h.project_id LIMIT %s''',
                (after, after, limit)))

    def _receipt(self, connection, intent, kind, evidence):
        evidence = c.bounded_json(evidence, maximum=32768)
        body = {'format':'M02_SUPERVISOR_RECEIPT_V1','projectId':intent['projectId'],
                'dispatchId':intent['dispatchId'],'attemptId':intent['attemptId'],
                'assignmentGeneration':intent['assignmentGeneration'],'kind':kind,'evidence':evidence}
        identity = str(uuid5(NAMESPACE_URL, 'M02_SUPERVISOR:'+c.digest(body)))
        connection.execute('''INSERT INTO m02_supervisor_receipts
            (project_id,dispatch_id,receipt_id,kind,body,body_sha256) VALUES(%s,%s,%s,%s,%s,%s)
            ON CONFLICT(project_id,dispatch_id,receipt_id) DO NOTHING''',
            (intent['projectId'],intent['dispatchId'],identity,kind,Jsonb(body),c.digest(body)))
        return body

    def receipt(self, intent, kind, evidence):
        if intent.get('kind')=='DOCUMENT' and kind in ('CHILD_BOUND','ISOLATED'):
            return self._document_receipt(intent,kind,evidence)
        if kind=='ISOLATED':
            return self._isolation_receipt(intent,evidence)
        with self.collection.connect() as connection:
            locked=self.collection._lock(connection,intent['projectId'])
            return self._receipt(connection,intent,kind,evidence)

    def _isolation_context(self, connection, intent, evidence):
        from .physical_stop import receipt_id, require_snapshot
        project,dispatch=intent['projectId'],intent['dispatchId']
        if self.collection._dispatch(connection,project,dispatch)!=intent:
            c.fail('DISPATCH_IDENTITY_MISMATCH','Isolation requires exact committed dispatch.',409)
        reservation=connection.execute('''SELECT body,body_sha256 FROM m02_http_resource_reservations
            WHERE project_id=%s AND reservation_id=%s''',(project,intent['reservationId'])).fetchone()
        run=connection.execute('''SELECT body,body_sha256 FROM m02_supervisor_runs
            WHERE project_id=%s AND dispatch_id=%s''',(project,dispatch)).fetchone()
        bound=connection.execute('''SELECT receipt_id,body,body_sha256 FROM m02_supervisor_receipts
            WHERE project_id=%s AND dispatch_id=%s AND kind='CHILD_BOUND' ''',(project,dispatch)).fetchone()
        if not reservation or not run or not bound:
            c.fail('PHYSICAL_STOP_IDENTITY_REQUIRED','Exact retained execution context required.',409)
        if (c.digest(reservation[0])!=reservation[1] or c.digest(run[0])!=run[1]
                or c.digest(bound[1])!=bound[2] or receipt_id(bound[1])!=str(bound[0])):
            c.fail('CORRUPT_SUPERVISOR_HISTORY','Isolation source integrity failed.',503)
        temporary={'format':'M02_SUPERVISOR_RECEIPT_V1',**{key:intent[key] for key in
            ('projectId','dispatchId','attemptId','assignmentGeneration')},'kind':'ISOLATED','evidence':evidence}
        require_snapshot(intent,reservation[0],run[0],bound[1],temporary)
        return {'reservation':reservation[0],'run':run[0],'bound':bound[1]}

    def _isolation_receipt(self, intent, evidence):
        """Capture a trusted stop observation before the receipt commit.

        A supplied observation is discarded. Legacy/unproven receipt evidence
        remains historical and held; it acquires no physical-stop authority.
        """
        from .physical_stop import require_observation
        evidence=dict(c.bounded_json(evidence,maximum=32768))
        evidence.pop('physicalStopObservation',None)
        snapshot=None
        try:
            with self.collection.connect() as connection:
                self._recovery_lock(connection,intent['projectId'])
                snapshot=self._isolation_context(connection,intent,evidence)
            observation=self._backend().physical_stop_observation(snapshot['run'],snapshot['bound']['evidence'],
                                                                  installation_id=self.installation_id)
            require_observation(snapshot['run'],snapshot['bound']['evidence'],observation,self.installation_id)
        except c.CollectionError as error:
            if error.status>=500 or error.code=='RESTORE_NOT_READY':raise
            snapshot=None
        with self.collection.connect() as connection:
            self._recovery_lock(connection,intent['projectId'])
            if snapshot is not None:
                if snapshot!=self._isolation_context(connection,intent,evidence):
                    c.fail('PHYSICAL_STOP_IDENTITY_MISMATCH','Isolation context changed during process observation.',409)
                evidence['physicalStopObservation']=observation
            return self._receipt(connection,intent,'ISOLATED',evidence)

    @staticmethod
    def _run_body(intent, run_id, host_identity, permit_sha256, composition):
        return {'format':'M02_SUPERVISOR_RUN_V1','projectId':intent['projectId'],
                'dispatchId':intent['dispatchId'],'runId':run_id,'attemptId':intent['attemptId'],
                'assignmentGeneration':intent['assignmentGeneration'],'workerIdentity':intent['workerIdentity'],
                'hostBootId':intent['hostBootId'],'deadlineAt':intent['attemptDeadlineAt'],
                'deadlineMonotonicMilliseconds':intent['attemptDeadlineMonotonicMilliseconds'],
                'permitSha256':permit_sha256,'composition':composition,'hostIdentity':host_identity}

    @staticmethod
    def _insert_run(connection, body):
        result=connection.execute('''INSERT INTO m02_supervisor_runs
            (project_id,dispatch_id,run_id,body,body_sha256) VALUES(%s,%s,%s,%s,%s)
            ON CONFLICT(project_id,dispatch_id) DO NOTHING''',
            (body['projectId'],body['dispatchId'],body['runId'],Jsonb(body),c.digest(body)))
        return body if result.rowcount else None

    def prepare_http_registration(self, *, permit_sha256, composition):
        """Capture host identity before dispatch locks; insert using their transaction."""
        host_identity = self._backend().host_identity()
        run_id = str(uuid4())

        def insert(connection, intent):
            run = self._insert_run(connection, self._run_body(intent, run_id, host_identity, permit_sha256, composition))
            if run is None:
                c.fail('SUPERVISOR_RUN_CONFLICT', 'New HTTP dispatch requires its own supervisor run.', 409)
            return run

        return run_id, insert

    def register(self, intent, *, permit_sha256, composition):
        """Only the winner may release a child; commit before any network starts."""
        host_identity = self._backend().host_identity()
        body = self._run_body(intent, str(uuid4()), host_identity, permit_sha256, composition)
        from .retained_document_source import document_transaction
        document=intent.get('kind')=='DOCUMENT'
        retained = document and 'retainedBasisRef' in intent['job']
        connect = (lambda: document_transaction(self.collection, intent['projectId'], retained=True)) if retained else self.collection.connect
        if document:
            if self.document_backend is None:c.fail('DOCUMENT_BROKER_UNAVAILABLE','Installed document backend required.',503)
            installation=self.document_backend.broker.installation
            if installation['linuxBootId']!=intent['hostBootId']:
                c.fail('DOCUMENT_CLOCK_DOMAIN_MISMATCH','Parent/native worker must share the original Linux kernel.',503)
            with self.collection.connect() as connection:
                authority=connection.execute('SELECT body FROM m02_document_authorities WHERE project_id=%s AND authority_id=%s',
                    (intent['projectId'],intent['authorityRef']['id'])).fetchone()[0]
            body.update(format='M02_SUPERVISOR_DOCUMENT_RUN_V1',
                installationRef={'installationId':installation['installationId'],'sha256':c.digest(installation)},
                accessDomain='m02:'+intent['projectId']+':'+c.digest(authority['access']),
                dispatchClock={'bootId':intent['hostBootId'],'monotonicMilliseconds':intent['attemptDeadlineMonotonicMilliseconds']-intent['job']['limits']['max_elapsed_milliseconds']})
        with connect() as connection:
            locked=self.collection._lock(connection,intent['projectId'])
            committed=(self.collection.execution_dispatch(connection,intent['projectId'],intent['dispatchId']) if document else
                       self.collection._dispatch(connection,intent['projectId'],intent['dispatchId']))
            if committed != intent:
                c.fail('DISPATCH_IDENTITY_MISMATCH','Supervisor requires the committed dispatch.',409)
            if document:
                snapshot=self.collection.document_snapshot(connection,intent,locked)
                if retained:
                    body['accessDomain'] = snapshot['input']['accessDomain']
                expected=snapshot['source']['authority']['bodies']['EXECUTOR']['brokerInstallationRef']
                if expected!={'id':installation['installationId'],'sha256':c.digest(installation)}:
                    c.fail('DOCUMENT_INSTALLATION_CHANGED','Activated broker descriptor differs from actual installed adapter.',409)
            return self._insert_run(connection, body)

    def document_child_bound(self,intent):
        with self.collection.connect() as connection:
            row=connection.execute('''SELECT body,body_sha256 FROM m02_supervisor_receipts
                WHERE project_id=%s AND dispatch_id=%s AND kind='CHILD_BOUND' ''',(intent['projectId'],intent['dispatchId'])).fetchone()
            if row and c.digest(row[0])!=row[1]:c.fail('CORRUPT_SUPERVISOR_HISTORY','Document child binding integrity failed.',503)
            return row[0] if row else None

    def _document_history(self,intent):
        if self.document_backend is None:c.fail('DOCUMENT_BROKER_UNAVAILABLE','Installed authenticated broker store required.',503)
        broker=self.document_backend.broker
        with self.collection.connect() as connection:
            row=connection.execute('SELECT body,body_sha256 FROM m02_supervisor_runs WHERE project_id=%s AND dispatch_id=%s',
                (intent['projectId'],intent['dispatchId'])).fetchone()
        if not row or c.digest(row[0])!=row[1]:c.fail('CORRUPT_SUPERVISOR_HISTORY','Exact document run required.',503)
        run=row[0];history=broker.verified_history(intent,run)
        if history is None:c.fail('DOCUMENT_BROKER_HISTORY_PENDING','Authenticated retained history is being reopened incrementally.',409)
        if history['run']!=run:c.fail('CORRUPT_SUPERVISOR_HISTORY','Broker history changed original run.',503)
        return history

    def _document_receipt(self,intent,kind,evidence):
        from .document_stop import child_bound,verify_stop
        from .physical_stop import receipt_id
        history=self._document_history(intent);broker=self.document_backend.broker
        if kind=='CHILD_BOUND':
            if history['created']:
                expected=child_bound(broker.installation,history['prepare'],history['created'],history['run'],test_installation_id=broker.test_installation_id)
                if evidence!=expected:c.fail('DOCUMENT_CHILD_BINDING_INVALID','Child binding must derive from exact CREATED proof.',409)
            else:
                # Never-created terminal binding has its own schema. It cannot
                # replace an already committed actual container binding.
                terminal=next((value for value in history['terminals'] if value['sha256']==evidence.get('brokerReceiptSha256')),None)
                if terminal is None:c.fail('DOCUMENT_CHILD_BINDING_INVALID','Never-created binding requires authenticated terminal proof.',409)
                verify_stop(broker.installation,history['prepare'],terminal,history['run'],evidence,
                    commands=history['requests'],created_receipt=None,test_installation_id=broker.test_installation_id)
        else:
            bound=self.document_child_bound(intent);closure=evidence.get('closure') if isinstance(evidence,dict) else None
            if not bound or not closure:c.fail('DOCUMENT_STOP_PROOF_REQUIRED','Exact committed child/terminal closure required.',409)
            terminal=next((value for value in history['terminals'] if value['sha256']==closure.get('brokerReceiptSha256')),None)
            if terminal is None:c.fail('DOCUMENT_STOP_PROOF_REQUIRED','Authenticated terminal receipt required.',409)
            expected=verify_stop(broker.installation,history['prepare'],terminal,history['run'],bound,
                commands=history['requests'],created_receipt=history['created'],test_installation_id=broker.test_installation_id)
            if evidence!={'format':'M02_DOCUMENT_ISOLATED_V1','closure':{**expected,'childReceiptId':receipt_id(bound)}}:
                c.fail('DOCUMENT_STOP_PROOF_REQUIRED','Isolation evidence differs from reopened authenticated closure.',409)
        with self.collection.connect() as connection:
            self._recovery_lock(connection,intent['projectId'])
            if self.collection.execution_dispatch(connection,intent['projectId'],intent['dispatchId'])!=intent:
                c.fail('DOCUMENT_DISPATCH_CHANGED','Exact document dispatch required.',409)
            retained=connection.execute('SELECT body,body_sha256 FROM m02_document_broker_commands WHERE project_id=%s AND dispatch_id=%s ORDER BY (body->>\'commandSequence\')::bigint',
                (intent['projectId'],intent['dispatchId'])).fetchall()
            if [(value,c.digest(value)) for value in history['commands']]!=retained:
                c.fail('DOCUMENT_BROKER_HISTORY_CHANGED','Command history changed during stop verification.',409)
            return self._receipt(connection,intent,kind,evidence)

    def record_document_stop(self,intent,run,closure):
        from .document_stop import verify_stop
        from .physical_stop import receipt_id
        history=self._document_history(intent);broker=self.document_backend.broker
        bound=self.document_child_bound(intent)
        terminal=next((value for value in history['terminals'] if value['sha256']==closure.get('brokerReceiptSha256')),None)
        if history['run']!=run or bound is None or terminal is None:c.fail('DOCUMENT_STOP_PROOF_REQUIRED','Exact original run and terminal proof required.',409)
        expected=verify_stop(broker.installation,history['prepare'],terminal,run,bound,
            commands=history['requests'],created_receipt=history['created'],test_installation_id=broker.test_installation_id)
        if {k:v for k,v in closure.items() if k not in ('childReceiptId','isolationReceiptId')}!=expected or closure.get('childReceiptId')!=receipt_id(bound):
            c.fail('DOCUMENT_STOP_PROOF_REQUIRED','Stop closure differs from actual installed proof.',409)
        observed=self.document_clock()
        with self.collection.connect() as connection:
            self._recovery_lock(connection,intent['projectId'])
            project=intent['projectId'];rid=intent['reservationId']
            old=connection.execute('SELECT body,body_sha256 FROM m02_document_physical_stops WHERE project_id=%s AND reservation_id=%s',(project,rid)).fetchone()
            if old:
                if c.digest(old[0])!=old[1] or old[0]['proof']!=closure:c.fail('DOCUMENT_STOP_CONFLICT','Retained physical stop differs.',409)
                return {'body':old[0],'stopRef':{'id':rid,'sha256':old[1]},'replayed':True}
            isolated=connection.execute('SELECT body,body_sha256 FROM m02_supervisor_receipts WHERE project_id=%s AND dispatch_id=%s AND receipt_id=%s AND kind=\'ISOLATED\'',
                (project,intent['dispatchId'],closure['isolationReceiptId'])).fetchone()
            if (not isolated or c.digest(isolated[0])!=isolated[1] or isolated[0]['evidence']!={'format':'M02_DOCUMENT_ISOLATED_V1',
                    'closure':{**expected,'childReceiptId':receipt_id(bound)}}):
                c.fail('DOCUMENT_STOP_PROOF_REQUIRED','Committed isolation receipt required.',409)
            request=self.collection._request(connection,project,intent['requestId'],intent['requestVersion'])
            records=self.collection.document_ledger.verified_records(connection)
            resource=next(value for value in records if value['reservation']['projectId']==project and value['reservation']['reservationId']==rid)
            sequence=resource['head']['sequence']+1
            body={'format':'M02_DOCUMENT_PHYSICAL_STOP_V1','projectId':project,'reservationId':rid,'dispatchId':intent['dispatchId'],
                'runId':run['runId'],'eventSequence':sequence,'installationId':closure['installationId'],
                'brokerReceiptSha256':closure['brokerReceiptSha256'],'childReceiptId':closure['childReceiptId'],
                'isolationReceiptId':closure['isolationReceiptId'],'proof':closure,'observedClock':observed}
            hashed=c.digest(body)
            connection.execute('''INSERT INTO m02_document_physical_stops(project_id,reservation_id,dispatch_id,run_id,event_sequence,
                child_receipt_id,isolation_receipt_id,installation_id,broker_receipt_sha256,body,body_sha256)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',(project,rid,intent['dispatchId'],run['runId'],sequence,
                closure['childReceiptId'],closure['isolationReceiptId'],closure['installationId'],closure['brokerReceiptSha256'],Jsonb(body),hashed))
            self.collection.document_ledger.release_document_physical(connection,project,request,reservation_id=rid,closure={'stopRef':{'id':rid,'sha256':hashed}})
            return {'body':body,'stopRef':{'id':rid,'sha256':hashed},'replayed':False}

    def _stop_sources(self, connection, intent, isolation_receipt_id=None):
        from .physical_stop import receipt_id, require_snapshot
        project, dispatch = intent['projectId'], intent['dispatchId']
        if self.collection._dispatch(connection,project,dispatch) != intent:
            c.fail('DISPATCH_IDENTITY_MISMATCH','Physical stop requires the exact original dispatch.',409)
        reservation = connection.execute('''SELECT body,body_sha256 FROM m02_http_resource_reservations
            WHERE project_id=%s AND reservation_id=%s''',(project,intent['reservationId'])).fetchone()
        run = connection.execute('''SELECT body,body_sha256 FROM m02_supervisor_runs
            WHERE project_id=%s AND dispatch_id=%s''',(project,dispatch)).fetchone()
        bound = connection.execute('''SELECT receipt_id,body,body_sha256 FROM m02_supervisor_receipts
            WHERE project_id=%s AND dispatch_id=%s AND kind='CHILD_BOUND' ''',(project,dispatch)).fetchone()
        isolated = connection.execute('''SELECT receipt_id,body,body_sha256 FROM m02_supervisor_receipts
            WHERE project_id=%s AND dispatch_id=%s AND kind='ISOLATED'
              AND (%s::uuid IS NULL OR receipt_id=%s::uuid)
              AND (%s::uuid IS NOT NULL OR (body->'evidence'->>'proof' IN ('LINUX_PROCESS_GROUP_EMPTY','CHANGED_HOST_BOOT')
                AND body->'evidence'->'isolated'='true'::jsonb AND body->'evidence'->'identity'=%s
                AND body->>'attemptId'=%s AND body->'assignmentGeneration'=%s))
            ORDER BY (body->'evidence' ? 'physicalStopObservation') DESC,created_at,receipt_id LIMIT 1''',
            (project,dispatch,isolation_receipt_id,isolation_receipt_id,isolation_receipt_id,
             Jsonb(bound[1]['evidence']) if bound else Jsonb(None),intent['attemptId'],Jsonb(intent['assignmentGeneration']))).fetchone()
        if not reservation or not run or not bound or not isolated:
            c.fail('PHYSICAL_STOP_IDENTITY_REQUIRED','Retained reservation, run, child and isolation evidence required.',409)
        if (any(c.digest(value[0]) != value[1] for value in (reservation,run))
                or any(c.digest(value[1]) != value[2] or receipt_id(value[1]) != str(value[0])
                       for value in (bound,isolated))):
            c.fail('CORRUPT_SUPERVISOR_HISTORY','Physical-stop source integrity failed.',503)
        require_snapshot(intent,reservation[0],run[0],bound[1],isolated[1])
        return {'reservation':reservation[0], 'run':run[0], 'bound':bound[1], 'isolation':isolated[1]}

    def reconcile_physical_stop(self, intent, *, isolation_receipt_id=None):
        """Parent-only exact closure. External process IO never holds SQL locks.

        Historical attempts need current restore/project lock authority, but do
        not need a current request, lease, assignment or producer result basis.
        """
        from .physical_stop import require_observation, stop_body
        store=self.collection; project=intent['projectId']; reservation=intent['reservationId']
        with store.connect() as connection:
            self._recovery_lock(connection,project)
            store.ledger._lock(connection)
            # The old committed proof wins on retry, including after reboot.
            old=connection.execute('''SELECT body FROM m02_http_physical_stops
                WHERE project_id=%s AND reservation_id=%s''',(project,reservation)).fetchone()
            if old:
                if store._dispatch(connection,project,intent['dispatchId']) != intent:
                    c.fail('DISPATCH_IDENTITY_MISMATCH','Stop replay has a different dispatch identity.',409)
                store.ledger._target(connection,project,reservation)
                if isolation_receipt_id is not None:
                    self._stop_sources(connection,intent,isolation_receipt_id)
                return {'body':old[0],'replayed':True}
            snapshot=self._stop_sources(connection,intent,isolation_receipt_id)
            store.ledger._target(connection,project,reservation)
        observation=snapshot['isolation']['evidence'].get('physicalStopObservation')
        if observation is None:
            observation=self._backend().physical_stop_observation(snapshot['run'],snapshot['bound']['evidence'],
                                                                  installation_id=self.installation_id)
        require_observation(snapshot['run'],snapshot['bound']['evidence'],observation,self.installation_id)
        body=stop_body(intent,snapshot['run'],snapshot['bound'],snapshot['isolation'],observation)
        with store.connect() as connection:
            self._recovery_lock(connection,project)
            store.ledger._lock(connection)
            current=self._stop_sources(connection,intent,body['isolationReceiptId'])
            if current != snapshot:
                c.fail('PHYSICAL_STOP_IDENTITY_MISMATCH','Execution closure changed during external observation.',409)
            store.ledger._target(connection,project,reservation)
            old=connection.execute('''SELECT body FROM m02_http_physical_stops
                WHERE project_id=%s AND reservation_id=%s''',(project,reservation)).fetchone()
            if old:return {'body':old[0],'replayed':True}
            sequence=store.ledger._event(connection,project,reservation,body)
            connection.execute('''INSERT INTO m02_http_physical_stops
                (project_id,reservation_id,request_id,request_version,attempt_id,dispatch_id,event_sequence,
                 run_id,child_receipt_id,isolation_receipt_id,body,body_sha256)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
                (project,reservation,intent['requestId'],intent['requestVersion'],intent['attemptId'],intent['dispatchId'],
                 sequence,body['runId'],body['childReceiptId'],body['isolationReceiptId'],Jsonb(body),c.digest(body)))
            store.ledger._target(connection,project,reservation)
            return {'body':body,'replayed':False}

    def retained_physical_stop(self, intent):
        """Reopen sufficient durable closure without touching the old process.

        A committed verified stop or a strong retained observation establishes
        that this exact execution already ended. Namespace/PID reuse and a
        later boot cannot undo that historical closure. Insufficient legacy
        evidence returns None; contradictory/corrupt evidence fails closed.
        """
        store=self.collection;project=intent['projectId'];reservation=intent['reservationId']
        with store.connect() as connection:
            self._recovery_lock(connection,project)
            store.ledger._lock(connection)
            return self._retained_physical_stop_locked(connection,intent)

    def _retained_physical_stop_locked(self, connection, intent):
        """Caller holds current restore/project authority then resource lock."""
        from .physical_stop import receipt_id, require_observation
        store=self.collection;project=intent['projectId'];reservation=intent['reservationId']
        if store._dispatch(connection,project,intent['dispatchId'])!=intent:
            c.fail('DISPATCH_IDENTITY_MISMATCH','Retained closure requires the exact original dispatch.',409)
        # Validate both presence and absence of indexed stop/event closure.
        store.ledger._target(connection,project,reservation)
        old=connection.execute('''SELECT body FROM m02_http_physical_stops
            WHERE project_id=%s AND reservation_id=%s''',(project,reservation)).fetchone()
        try:
            snapshot=self._stop_sources(connection,intent,old[0]['isolationReceiptId'] if old else None)
        except c.CollectionError as error:
            if not old and error.code=='PHYSICAL_STOP_IDENTITY_REQUIRED':return None
            raise
        observation=old[0]['observation'] if old else snapshot['isolation']['evidence'].get('physicalStopObservation')
        if observation is None:return None
        require_observation(snapshot['run'],snapshot['bound']['evidence'],observation,self.installation_id)
        return {'isolation':snapshot['isolation']['evidence'],
            'isolationReceiptId':receipt_id(snapshot['isolation']),
            'physicalStop':{'body':old[0],'replayed':True} if old else None}

    def physical_stop_candidates(self, after=None, limit=32):
        """Indexed bounded unresolved closures, including historical CLOSED.

        Discovery keys are hints, never proof; a bad entry cannot prevent the
        cursor advancing to unrelated recoverable entries.
        """
        if not c.strict_integer(limit,1,128):c.fail('INVALID_SCAN_LIMIT','Bounded recovery page required.')
        with self.collection.connect() as connection:
            connection.execute("SET LOCAL statement_timeout='5s'")
            rows=connection.execute('''SELECT p.project_id,p.dispatch_id,d.body,d.body_sha256 FROM m02_http_physical_stop_pending p
                JOIN m02_http_dispatches d USING(project_id,dispatch_id)
                WHERE (%s::text IS NULL OR (p.project_id,p.dispatch_id)>(split_part(%s,':',1),split_part(%s,':',2)::uuid))
                ORDER BY p.project_id,p.dispatch_id LIMIT %s''',(after,after,after,limit)).fetchall()
            return [{'intent':body,'cursor':project+':'+str(dispatch),'projectId':project,
                     'integrityValid':c.digest(body)==hashed and body.get('projectId')==project
                         and body.get('dispatchId')==str(dispatch)} for project,dispatch,body,hashed in rows]

    def heartbeat(self, intent, clock):
        """CAS and authority checks cannot extend the original absolute deadline."""
        from .retained_document_source import document_transaction
        store=self.collection
        document = intent.get('kind') == 'DOCUMENT'
        retained = document and 'retainedBasisRef' in intent['job']
        connect = (lambda: document_transaction(store, intent['projectId'], retained=True)) if retained else store.connect
        with connect() as connection:
            locked=store._lock(connection,intent['projectId'])
            request=store._request(connection,intent['projectId'],intent['requestId'],intent['requestVersion'])
            row,_=store._work(connection,intent['projectId'],request,intent['workId'])
            if not retained:
                store._basis(connection,intent['projectId'],request,locked,row[0])
            if document:
                store.document_snapshot(connection,intent,locked)
            elif store._access(connection,intent['projectId'],request,row[0],locked[4]) != intent['access']:
                c.fail('SOURCE_AUTHORITY_CHANGED','Heartbeat authority changed.',409)
            if document:
                clock, _ = sample_document_clock(store.ledger, connection, clock)
            else:
                store.ledger.sample_clock(connection,clock)
            if clock['bootId']!=intent['hostBootId'] or clock['monotonicMilliseconds']>=intent['attemptDeadlineMonotonicMilliseconds']:
                return False
            changed=connection.execute('''UPDATE m02_work_items SET lease_expires_at=
                LEAST(clock_timestamp()+interval '30 seconds',%s::timestamptz),revision=revision+1
                WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s
                  AND state='RUNNING' AND worker_identity=%s AND attempt_id=%s AND assignment_generation=%s
                  AND lease_expires_at>clock_timestamp() AND %s::timestamptz>clock_timestamp()''',
                (intent['attemptDeadlineAt'],intent['projectId'],intent['requestId'],intent['requestVersion'],
                 intent['workId'],intent['workerIdentity'],intent['attemptId'],intent['assignmentGeneration'],intent['attemptDeadlineAt']))
            if changed.rowcount:
                self._receipt(connection,intent,'HEARTBEAT',{'clock':clock,'deadlineAt':intent['attemptDeadlineAt']})
            return bool(changed.rowcount)

    def fence(self, intent, reason, *, observed_http_status=None, completion_sha256=None):
        if observed_http_status not in (None,429):
            c.fail('INVALID_HTTP_OBSERVATION','Only conservative observed 429 blocking is supported.')
        store=self.collection
        with store.connect() as connection:
            store._lock(connection,intent['projectId'])
            connection.execute('''UPDATE m02_work_items SET state='RECONCILIATION_REQUIRED',reason=%s,
                assignment_generation=assignment_generation+1,revision=revision+1,lease_expires_at=NULL
                WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s
                  AND state='RUNNING' AND attempt_id=%s AND assignment_generation=%s AND worker_identity=%s''',
                (reason,intent['projectId'],intent['requestId'],intent['requestVersion'],intent['workId'],
                 intent['attemptId'],intent['assignmentGeneration'],intent['workerIdentity']))
            if observed_http_status==429:
                block={'delayMilliseconds':0,'requiresReconciliation':True,'reason':'UNVERIFIED_429_RETRY_AFTER',
                       'completionSha256':completion_sha256}
                connection.execute('''INSERT INTO m02_http_origin_blocks(origin_group,project_id,dispatch_id,body,body_sha256)
                    VALUES(%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING''',
                    (intent['access']['read']['originGroup'],intent['projectId'],intent['dispatchId'],Jsonb(block),c.digest(block)))
            self._receipt(connection,intent,'FENCED',{'reasonCode':reason,'observedHttpStatus':observed_http_status,
                'completionSha256':completion_sha256})

    def outstanding(self, after=None, limit=32):
        """Includes dispatch-before-run crashes and historical/inactive requests."""
        if not c.strict_integer(limit,1,128):c.fail('INVALID_SCAN_LIMIT','Bounded recovery page required.')
        with self.collection.connect() as connection:
            connection.execute("SET LOCAL statement_timeout='5s'")
            rows=connection.execute('''WITH d AS (
                SELECT project_id,dispatch_id,request_id,request_version,work_id,body,body_sha256 FROM m02_http_dispatches
                UNION ALL SELECT project_id,dispatch_id,request_id,request_version,work_id,body,body_sha256 FROM m02_document_dispatches)
                SELECT d.body,d.body_sha256,r.body,r.fingerprint,
                s.body,s.body_sha256,b.body,b.body_sha256,x.body,x.body_sha256,
                (w.state='RUNNING' AND w.lease_expires_at>clock_timestamp())
                FROM d JOIN m02_collection_requests r USING(project_id,request_id,request_version)
                JOIN m02_work_items w ON w.project_id=d.project_id AND w.request_id=d.request_id
                  AND w.request_version=d.request_version AND w.work_id=d.work_id
                LEFT JOIN m02_supervisor_runs s ON s.project_id=d.project_id AND s.dispatch_id=d.dispatch_id
                LEFT JOIN LATERAL(SELECT body,body_sha256 FROM m02_http_dispatch_results x WHERE x.project_id=d.project_id AND x.dispatch_id=d.dispatch_id
                  UNION ALL SELECT body,body_sha256 FROM m02_document_dispatch_results x WHERE x.project_id=d.project_id AND x.dispatch_id=d.dispatch_id) x ON true
                LEFT JOIN LATERAL(SELECT body,body_sha256 FROM m02_supervisor_receipts
                  WHERE project_id=d.project_id AND dispatch_id=d.dispatch_id AND kind='CHILD_BOUND' LIMIT 1) b ON true
                WHERE (%s::text IS NULL OR (d.project_id||':'||d.dispatch_id::text)>%s)
                  AND NOT EXISTS(SELECT 1 FROM m02_http_never_released p
                    WHERE p.project_id=d.project_id AND p.dispatch_id=d.dispatch_id AND m02_http_never_released_valid(p))
                  AND (NOT EXISTS(SELECT 1 FROM m02_supervisor_receipts e WHERE e.project_id=d.project_id
                    AND e.dispatch_id=d.dispatch_id AND e.kind='CLOSED') OR EXISTS(
                    SELECT 1 FROM m02_document_dispatches dd JOIN m02_document_resource_heads hh USING(project_id,reservation_id)
                    WHERE dd.project_id=d.project_id AND dd.dispatch_id=d.dispatch_id AND (hh.occupied OR hh.state<>'SETTLED')))
                ORDER BY d.project_id,d.dispatch_id LIMIT %s''',(after,after,limit)).fetchall()
            result=[]
            for intent,ih,request,rh,run,sh,bound,bh,completion,ch,lease_current in rows:
                if (c.digest(intent)!=ih or request.get('fingerprint')!=rh
                        or c.digest({k:v for k,v in request.items() if k!='fingerprint'})!=rh
                        or any(value is not None and c.digest(value)!=hashed for value,hashed in
                               ((run,sh),(bound,bh),(completion,ch)))):
                    c.fail('CORRUPT_SUPERVISOR_HISTORY','Recovery history failed integrity.',503)
                result.append({'intent':intent,'request':request,'run':run,
                    'child':bound['evidence'] if bound else None,'result':completion,'leaseCurrent':bool(lease_current),
                    'cursor':intent['projectId']+':'+intent['dispatchId']})
            return result

    def record_recovered_tls_denial(self, intent, *, envelope_sha256, clock):
        """Record proven policy evidence while preserving unknown physical telemetry."""
        from .http_transport import TlsCertificateVerificationFailed
        if not c.sha256(envelope_sha256):
            c.fail('INVALID_COMPLETION_IDENTITY', 'Verified completion requires its exact envelope hash.', 409)
        project_id, dispatch_id = intent['projectId'], intent['dispatchId']
        with self.collection.connect() as connection:
            self._recovery_lock(connection, project_id)
            self.collection.ledger._lock(connection)
            if self.collection._dispatch(connection, project_id, dispatch_id) != intent:
                c.fail('DISPATCH_IDENTITY_MISMATCH', 'Recovery requires the exact committed dispatch.', 409)
            result = self.collection._result(connection, project_id, dispatch_id)
            if (not result or result.get('result') is not None
                    or result.get('settlement', {}).get('outcomeKnown') is not False
                    or not self._retained_physical_stop_locked(connection, intent)):
                c.fail('INVALID_TLS_RECOVERY', 'Verified stopped TLS recovery requires a historical UNKNOWN.', 409)
            failure = TlsCertificateVerificationFailed.code
            if failure in result.get('reasonCodes', []):
                return None  # The first settlement already closed this observation.
            prior = connection.execute('''SELECT body,body_sha256 FROM m02_supervisor_receipts
                WHERE project_id=%s AND dispatch_id=%s AND kind='COMPLETION_VERIFIED'
                AND body->'evidence' ? 'failureCode' ORDER BY receipt_id LIMIT 2''',
                (project_id, dispatch_id)).fetchall()
            if prior:
                if (len(prior) != 1 or c.digest(prior[0][0]) != prior[0][1]
                        or prior[0][0].get('evidence') != {'envelopeSha256': envelope_sha256, 'failureCode': failure}):
                    c.fail('TLS_RECOVERY_COMPLETION_CONFLICT', 'Recovered TLS proof differs from the recorded failure.', 409)
                origin_circuit._recovery_proof(connection, project_id, dispatch_id, envelope_sha256, 'DENIAL')
                return origin_circuit._select(connection, 'project_id=%s AND dispatch_id=%s', (project_id, dispatch_id))
            self._receipt(connection, intent, 'COMPLETION_VERIFIED',
                          {'envelopeSha256': envelope_sha256, 'failureCode': failure})
            tick = self.collection.ledger.sample_clock(connection, clock())['usageTick']
            target = {**intent['work'], **intent.get('acquisitionTarget', {})}
            return origin_circuit.record(connection, origin_circuit.canonical_origin(target['origin']), tick,
                project_id, dispatch_id, 'DENIAL', proof_sha256=envelope_sha256)

    def settle_recovered(self, intent, result, *, isolation, envelope_sha256, retry_after=None, clock=None):
        """Append independently verified actuals after UNKNOWN; immutable result stays historical."""
        if not isinstance(isolation,dict) or isolation.get('isolated') is not True:
            c.fail('ISOLATION_REQUIRED','Known recovery settlement requires verified stopped execution.',409)
        if not c.sha256(envelope_sha256):
            c.fail('INVALID_COMPLETION_IDENTITY','Verified completion requires its exact envelope hash.',409)
        response=result['response']
        expected={key:intent[key] for key in ('projectId','requestId','requestVersion','requestFingerprint',
                                            'workId','attemptId','assignmentGeneration')}
        expected.update(reservationRef=intent['reservationId'],grantRef=intent['access'],sourceRoleRef=intent['sourceRole'])
        if any(response.get(key)!=value or type(response.get(key)) is not type(value) for key,value in expected.items()):
            c.fail('CAPTURE_LINEAGE_MISMATCH','Recovered actuals belong to another immutable dispatch lineage.',409)
        if response.get('status')==429 and (retry_after is None or clock is None):
            c.fail('RETRY_AFTER_EVIDENCE_REQUIRED','Recovered 429 retains its origin constraint.',409)
        with self.collection.connect() as connection:
            self._recovery_lock(connection,intent['projectId'])
            self.collection.ledger._lock(connection)
            retained=self._retained_physical_stop_locked(connection,intent)
            supplied_hash=c.digest(isolation)
            proof_hashes={supplied_hash}
            if retained:
                source=retained['isolation']
                raw={key:value for key,value in source.items() if key!='physicalStopObservation'}
                proof_hashes={c.digest(source),c.digest(raw)}
                if supplied_hash not in proof_hashes:
                    c.fail('PHYSICAL_STOP_IDENTITY_MISMATCH','Settlement proof differs from the exact retained isolation.',409)
            evidence_refs=['verified-completion:'+envelope_sha256,'verified-isolation:'+supplied_hash]
            head=connection.execute('''SELECT state FROM m02_http_resource_heads
                WHERE project_id=%s AND reservation_id=%s''',(intent['projectId'],intent['reservationId'])).fetchone()
            replayed=bool(head and head[0]=='SETTLED')
            if replayed:
                evidence_refs=self._recovered_settlement_refs(connection,intent,envelope_sha256,proof_hashes)
            settlement=self.collection.ledger.settle(connection,intent['projectId'],reservation_id=intent['reservationId'],
                transferred_bytes=response['transferredBytes'],expanded_bytes=response['expandedBytes'],
                active_milliseconds=response['elapsedMilliseconds'],outcome_known=True,
                evidence_refs=evidence_refs)
            # The original receipt, settlement and origin constraints committed
            # together. Reopening it must not restart an already imposed delay.
            observed_ticks = None
            if response.get('status')==429 and not replayed:
                observed_ticks = self.collection.ledger.impose_retry_after(connection,intent['access']['read']['originGroup'],
                    delay_milliseconds=retry_after['delayMilliseconds'],clock=clock)
                if retry_after['requiresReconciliation']:
                    connection.execute('''INSERT INTO m02_http_origin_blocks(origin_group,project_id,dispatch_id,body,body_sha256)
                        VALUES(%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING''',
                        (intent['access']['read']['originGroup'],intent['projectId'],intent['dispatchId'],Jsonb(retry_after),c.digest(retry_after)))
            self._receipt(connection,intent,'RECOVERED_SETTLEMENT',{'settlement':settlement,
                'envelopeSha256':envelope_sha256,'historical':True})
            if not replayed:
                observation = origin_circuit.classify(response, None)
                if observation == 'RATE_LIMIT' and retry_after['requiresReconciliation']:
                    observation = None
                if observation is not None:
                    target = {**intent['work'], **intent.get('acquisitionTarget', {})}
                    exact_origin = origin_circuit.canonical_origin(target['origin'])
                    if observation != 'RESET_STREAK' or origin_circuit.needs_reset(connection, exact_origin):
                        if clock is None:
                            c.fail('ORIGIN_CIRCUIT_CLOCK_REQUIRED', 'Verified outcome requires a ledger clock sample.', 503)
                        ticks = observed_ticks or self.collection.ledger.sample_clock(connection, clock)
                        origin_circuit.record(connection, exact_origin, ticks['usageTick'],
                            intent['projectId'], intent['dispatchId'], observation,
                            retry_after_ms=retry_after['delayMilliseconds'] if retry_after else 0,
                            proof_sha256=envelope_sha256)
            return settlement

    @staticmethod
    def _recovered_settlement_refs(connection, intent, envelope_sha256, proof_hashes):
        """Accept only the two derived encodings of one exact recorded proof.

        Return the original references, then let the unchanged resource ledger
        require an identical complete settlement body, including actuals.
        """
        from .physical_stop import receipt_id
        previous=connection.execute('''SELECT body,body_sha256 FROM m02_http_resource_events
            WHERE project_id=%s AND reservation_id=%s AND body->>'format'='M02_RESOURCE_SETTLEMENT_V1'
            ORDER BY sequence DESC LIMIT 1''',(intent['projectId'],intent['reservationId'])).fetchone()
        allowed=[['verified-completion:'+envelope_sha256,'verified-isolation:'+value] for value in proof_hashes]
        if (not previous or c.digest(previous[0])!=previous[1]
                or previous[0].get('outcomeKnown') is not True or previous[0].get('evidenceRefs') not in allowed):
            c.fail('SETTLEMENT_KEY_CONFLICT','Recorded settlement has another completion or isolation identity.',409)
        body={'format':'M02_SUPERVISOR_RECEIPT_V1',**{key:intent[key] for key in
            ('projectId','dispatchId','attemptId','assignmentGeneration')},'kind':'RECOVERED_SETTLEMENT',
            'evidence':{'settlement':previous[0],'envelopeSha256':envelope_sha256,'historical':True}}
        receipt=connection.execute('''SELECT body,body_sha256 FROM m02_supervisor_receipts
            WHERE project_id=%s AND dispatch_id=%s AND receipt_id=%s AND kind='RECOVERED_SETTLEMENT' ''',
            (intent['projectId'],intent['dispatchId'],receipt_id(body))).fetchone()
        if not receipt or receipt[0]!=body or c.digest(receipt[0])!=receipt[1]:
            c.fail('CORRUPT_SUPERVISOR_HISTORY','Exact recovered-settlement receipt is missing or corrupt.',503)
        return previous[0]['evidenceRefs']
