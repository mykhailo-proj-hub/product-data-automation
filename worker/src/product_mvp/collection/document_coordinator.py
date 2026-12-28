"""Installed PDF verification/orchestration, outside database lock intervals."""
from contextlib import contextmanager
import json
import time
from . import contracts as c
from .document_execution_model import VerifiedDocumentInput,VerifiedDocumentCompletion,accounting,native_structure_evidence
from .document_runtime_contract import (build_document_child_context,decode_document_json,
    validate_document_completion)
from .revalidation import prior_material_plan,effective_headers
from .composition import recheck_composition
from .retained_document_source import MODE as RETAINED_MODE, document_transaction, retained_read_transaction
from .blobs import BlobError


class RetainedPhaseDeferred(Exception):
    """The next transaction has insufficient supervisor time to start."""


def _run_document_phase(_name, operation, *args, **kwargs):
    return operation(*args, **kwargs)


class DocumentCoordinator:
    def consume_document_inputs(self,project_id,*,maximum=8,retained=False,phase=None):
        run = phase or _run_document_phase
        page=run('inspect',self.store.inspect_document_inputs,project_id,
                 after=getattr(self,'_document_input_cursors',{}).get(project_id),limit=maximum,
                 **({'retained': True} if retained else {}))
        if not hasattr(self,'_document_input_cursors'):self._document_input_cursors={}
        self._document_input_cursors[project_id]=None if page['exhausted'] else page['cursor']
        consumed=[]
        if retained:
            if page.get('reasonCode'):
                consumed.append({'reasonCode': page['reasonCode']})
            for failure in page.get('incomplete', []):
                consumed.append(run('record_hold', self._retained_input_hold, project_id, page['request'],
                                    failure['captureId'], failure['reasonCode']))
        for candidate in page['candidates']:
            if retained:
                request = candidate.get('request') or page.get('request')
                capture_id = candidate.get('captureId')
                try:
                    source = candidate['source']
                    manifest = source['authority']['bodies']['EXECUTOR']['documentCompositions']['NATIVE_TEXT_V1']
                    verified = run('verify', self._verify_retained_document_candidate, project_id, candidate)
                    consumed.append(run('append', self.store.append_document_work,
                        project_id, candidate, verified, clock=self.clock_sample(), composition_manifest=manifest))
                except (BlobError, c.CollectionError, KeyError) as error:
                    reason = getattr(error, 'code', 'RETAINED_DOCUMENT_CANDIDATE_INVALID')
                    if request and capture_id:
                        consumed.append(run('record_hold', self._retained_input_hold, project_id,
                                            request, capture_id, reason))
                    else:
                        consumed.append({'reasonCode': reason})
                continue
            source=candidate['source'];capture=source['capture'];request=candidate['request']
            material=self._verify_prior(project_id,capture)
            headers=effective_headers(source['authority']['bodies']['COLLECTION']['robots']['userAgent'],request.get('language'))
            reuse=prior_material_plan(capture,material,headers,request,
                private_cache_reuse=source['authority']['bodies']['FRESHNESS']['privateCacheReuse'])
            if reuse is None:continue
            blob=capture['body'].get('decodedBlob') or capture['body']['rawBlob']
            receipt={'format':'M02_DOCUMENT_INPUT_VERIFICATION_V1','projectId':project_id,
                'captureRef':{'captureId':capture['captureId'],'sha256':capture['sha256']},'inputBlob':blob,
                'originalCapturedAt':capture['body']['acquiredAt'],'accessDomainHash':blob['accessDomainHash'],
                'verifierVersion':'M02_CAPTURE_CLOSURE_VERIFIER_V1','installedComposition':self.composition.to_payload(),
                'closureRefs':material['blobRefs'],'responseHeadersSha256':c.digest(material['responseHeaders']),
                'requestHeadersSha256':c.digest(material['requestHeaders'])}
            verified=VerifiedDocumentInput(candidate['snapshotSha256'],receipt,{'representationKey':reuse['representationKey']})
            manifest=source['authority']['bodies']['EXECUTOR']['documentCompositions']['NATIVE_TEXT_V1']
            consumed.append(self.store.append_document_work(project_id,candidate,verified,clock=self.clock_sample(),composition_manifest=manifest))
        for ref in run('inspect_page_plans',self.store.pending_document_page_plans,project_id,limit=maximum):
            if not retained:
                self.store.append_page_plan(project_id,ref,clock=self.clock_sample())
                continue
            try:
                run('append_page_plan',self.store.append_page_plan,project_id,ref,clock=self.clock_sample(),retained=True)
            except c.CollectionError as error:
                consumed.append({'checkpointRef': ref, 'reasonCode': error.code})
        return consumed

    def _retained_input_hold(self, project, request, capture_id, reason):
        try:
            return self.store.record_retained_document_hold(project, request, capture_id, reason)
        except c.CollectionError as error:
            # Supersession/restore quarantine can forbid even a diagnostic
            # write. Surface that failure without asserting a durable HOLD.
            return {'captureId': capture_id, 'reasonCode': reason, 'holdDiagnostic': error.code}

    def _verify_retained_document_candidate(self, project, candidate):
        from .retained_processing import open_capture

        source = candidate['source']
        capture = source['capture']
        blob = capture['body']['rawBlob']
        with retained_read_transaction(self.store) as connection:
            with open_capture(connection, self.blobs, project, source['authorizationRef'],
                              source['captureMember'], action='PROCESS'):
                pass
        receipt = {
            'format': 'M02_DOCUMENT_INPUT_VERIFICATION_V1', 'projectId': project,
            'captureRef': {'captureId': capture['captureId'], 'sha256': capture['sha256']},
            'inputBlob': blob, 'originalCapturedAt': capture['body']['acquiredAt'],
            'accessDomainHash': blob['accessDomainHash'], 'verifierVersion': 'M02_RETAINED_PROCESS_VERIFIER_V1',
            'installedComposition': self.composition.to_payload(), 'authorizationRef': source['authorizationRef'],
        }
        return VerifiedDocumentInput(candidate['snapshotSha256'], receipt, {})

    @contextmanager
    def document_process_input(self, prepared):
        from .retained_processing import open_capture

        intent = prepared['intent']
        project = intent['projectId']
        with document_transaction(self.store, project, retained=True) as connection:
            locked = self.store._lock(connection, project)
            snapshot = self.store.document_snapshot(connection, intent, locked)
            source = snapshot['source']
            if not source.get('retainedBasis'):
                c.fail('RETAINED_DOCUMENT_BASIS_REQUIRED', 'PROCESS only opens an exact retained PDF.', 409)
        with retained_read_transaction(self.store) as connection:
            with open_capture(connection, self.blobs, project, source['authorizationRef'],
                              source['captureMember'], action='PROCESS') as stream:
                # The descriptor is independently verified again by the broker.
                # Release the read snapshot before handing it to the chunk pump.
                connection.commit()
                yield stream

    def prepare_document(self,project_id,*,worker_identity,dispatch_id,after_work_id=None,scan_limit=32,
                         retained=False,phase=None,start=None):
        previous = getattr(self, '_document_input_cursors', {}).get(project_id)
        try:
            return self._prepare_document(project_id, worker_identity, dispatch_id, after_work_id,
                                          scan_limit, retained, phase, start)
        except RetainedPhaseDeferred:
            if hasattr(self, '_document_input_cursors'):
                if previous is None:
                    self._document_input_cursors.pop(project_id, None)
                else:
                    self._document_input_cursors[project_id] = previous
            raise

    def _prepare_document(self, project_id, worker_identity, dispatch_id, after_work_id, scan_limit, retained,
                          phase, start):
        mode = {'retained': True} if retained else {}
        run = phase or _run_document_phase
        consumed = self.consume_document_inputs(project_id, **mode,
                                                **({'maximum': 1, 'phase': phase} if phase is not None else {}))
        diagnostic = next((item['reasonCode'] for item in consumed if 'reasonCode' in item), None) if retained else None
        page=run('inspect_next',self.store.inspect_next_document,project_id,
                 after_work_id=after_work_id,scan_limit=scan_limit,**mode)
        if page['candidate'] is None:
            if retained:
                diagnostic = diagnostic or page.get('reasonCode')
            return {'state':'WAITING_OR_FINISHED' if page['exhausted'] else 'SCAN_YIELDED','scanCursor':page['cursor'],
                    'dispatchId':None, **({'reasonCode': diagnostic} if diagnostic else {})}
        def dispatch():
            candidate=page['candidate'];recheck_composition(self.composition)
            if getattr(self,'execution_admission',None):self.execution_admission(candidate,'DOCUMENT')
            prepared=self.store.dispatch_document(project_id,candidate,worker_identity=worker_identity,dispatch_id=dispatch_id,
                clock=self.clock_sample,composition_receipt=self.composition,document_composition=candidate['snapshot']['composition'])
            result = {'state':'REPLAYED' if prepared['replayed'] else 'DISPATCHED','dispatchId':dispatch_id,
                      'prepared':prepared,'scanCursor':page['cursor']}
            if start is not None and result['state']=='DISPATCHED':
                start(result)
            return result

        return run('dispatch',dispatch)

    def document_context(self,prepared,permit):
        # A lost unreleased permit may build the identical template for STOP
        # reconciliation; it can never be used to issue a fresh RELEASE.
        context=c.bounded_json(build_document_child_context(prepared['intent'],authority=prepared['authority'],
            composition=prepared['composition'],permit=permit if permit is not None else '0'*64,
            memory_bytes=prepared['intent']['job']['limits']['max_memory_bytes'],process_limit=32,
            temporary_bytes=prepared['intent']['job']['limits']['max_temporary_bytes']))
        if permit is None:context['permit']=None
        return context

    def document_release_allowed(self,prepared,clock):
        intent=prepared['intent']
        try:
            with document_transaction(self.store, intent['projectId'], retained='retainedBasisRef' in intent['job']) as connection:
                locked=self.store._lock(connection,intent['projectId'])
                snap=self.store.document_snapshot(connection,intent,locked)
                row=snap['workRow']
                return (row[1]=='RUNNING' and row[3]==intent['assignmentGeneration'] and row[6] is True
                    and str(row[7])==intent['attemptId'] and row[8]==intent['workerIdentity']
                    and clock['bootId']==intent['hostBootId'] and clock['monotonicMilliseconds']<intent['attemptDeadlineMonotonicMilliseconds'])
        except c.CollectionError as error:
            if error.status>=500 or error.code=='RETAINED_DOCUMENT_AUTHORITY_BUSY':raise
            return False

    def finish_prepared_document(self,prepared,terminal,*,run):
        intent=prepared['intent'];project=intent['projectId']
        retained = 'retainedBasisRef' in intent['job']
        mode = {'retained': True} if retained else {}
        if terminal.get('completion') is None:
            return self.store.record_document_unknown(project,intent['dispatchId'],'DOCUMENT_TERMINAL_OUTPUT_UNKNOWN')
        raw=self._read(terminal['completionRef'],prepared['accessDomain'],8*1024*1024)
        completion=c.bounded_json(decode_document_json(raw));validate_document_completion(completion,dispatch=intent,
            authority=prepared['authority'],composition=prepared['composition'])
        canonical=json.dumps(completion,sort_keys=True,ensure_ascii=False,separators=(',',':'),allow_nan=False)
        if raw!=canonical.encode('utf8') or c.digest(completion)!=c.digest(terminal['completion']):
            c.fail('DOCUMENT_COMPLETION_BYTES_CHANGED','Original canonical completion bytes changed.',503)
        with document_transaction(self.store, project, retained=retained) as connection:
            locked=self.store._lock(connection,project)
            try:snapshot_hash=c.digest(self.store.document_snapshot(connection,intent,locked,
                **({'purpose': 'PUBLICATION'} if retained else {})))
            except c.CollectionError as error:
                if error.status>=500:raise
                snapshot_hash=None
            retained=connection.execute('SELECT body,body_sha256 FROM m02_document_physical_stops WHERE project_id=%s AND dispatch_id=%s',
                (project,intent['dispatchId'])).fetchone()
            if not retained or c.digest(retained[0])!=retained[1]:c.fail('DOCUMENT_PHYSICAL_STOP_REQUIRED','Retained exact stop required.',409)
        stop=retained[0];closure={'stopRef':{'id':intent['reservationId'],'sha256':retained[1]}}
        parent_accounting=accounting(intent,run,completion,stop['observedClock'],terminal_receipt_sha256=stop['brokerReceiptSha256'])
        verified=VerifiedDocumentCompletion(completion,terminal['completionRef'],canonical,snapshot_hash)
        result=self.store.finish_document(project,intent['dispatchId'],verified_completion_ref=verified,verified_stop_ref=closure,
            accounting_ref=parent_accounting,clock=self.clock_sample(),**mode)
        if result['admitted'] and intent['operation']=='DOCUMENT_INVENTORY':
            self.store.append_page_plan(project,result['checkpointRef'],clock=self.clock_sample(),**mode)
        if result['admitted'] and intent['operation']=='DOCUMENT_PAGE' and intent['job']['route']=='NATIVE':
            from .document_plan import route_for_page
            for page in completion['result']['pages']:
                route=route_for_page(page['representation'],page['textLayer'],structural_gaps=[gap['code'] for gap in page['gaps']])
                with self.store.connect() as connection:
                    context=self.store._document_context(connection,project,prepared['request'],intent['workId'])
                    row=connection.execute('SELECT body_sha256 FROM m02_document_checkpoints WHERE project_id=%s AND checkpoint_id=%s',
                        (project,context['inventoryCheckpointId'])).fetchone()
                    plan=connection.execute('SELECT body FROM m02_document_page_plans WHERE project_id=%s AND page_plan_id=%s',
                        (project,context['pagePlanId'])).fetchone()[0]
                purpose=next(item for item in plan['pagePurposes'] if item['physicalPage']==page['physicalPage'])
                evidence=native_structure_evidence(result['checkpointRef'],page,purpose,plan['purposePolicy'])
                if route['route'] in ('OCR','RASTER_ONLY_OCR'):
                    self.store.append_document_unavailable(project,result['checkpointRef'],route=route['route'],reason='DOCUMENT_OCR_EXECUTOR_UNAVAILABLE',**mode)
                elif evidence is not None:
                    next_plan=self.store.append_page_plan(project,{'id':context['inventoryCheckpointId'],'sha256':row[0]},
                        selection_inputs={'physicalHints':[page['physicalPage']],'route':'LAYOUT','routeEvidenceRefs':[evidence]},clock=self.clock_sample(),**mode)
                    if not next_plan['selected']:
                        self.store.append_document_unavailable(project,result['checkpointRef'],route='LAYOUT',reason='DOCUMENT_STRUCTURE_RESOURCE_LIMIT',**mode)
                else:
                    self.store.append_document_unavailable(project,result['checkpointRef'],route='LAYOUT',reason='DOCUMENT_STRUCTURE_UNASSESSED',**mode)
        if result['admitted'] and intent['operation']=='DOCUMENT_PAGE' and intent['job']['route']=='LAYOUT':
            if any(page['gaps'] for page in completion['result']['pages']):
                self.store.append_document_unavailable(project,result['checkpointRef'],route='LAYOUT',reason='DOCUMENT_COMPLEX_LAYOUT_UNAVAILABLE',**mode)
        if result['admitted'] and intent['operation']=='DOCUMENT_PAGE':
            dependencies=[]
            for page in completion['result']['pages']:
                for oi,observation in enumerate(page['observations']):
                    for di,dependency in enumerate(observation['dependencies']):
                        if dependency['state'] in ('UNREAD','UNRESOLVED') and dependency['physicalPage']!=page['physicalPage']:
                            dependencies.append({'physicalPage':dependency['physicalPage'],'requiredByPage':page['physicalPage'],
                                'kind':dependency['kind'],'evidenceRef':'checkpoint:'+result['checkpointRef']['id']+':'+str(page['physicalPage'])+':'+str(oi)+':'+str(di)})
            if dependencies:
                with self.store.connect() as connection:
                    context=self.store._document_context(connection,project,prepared['request'],intent['workId'])
                    row=connection.execute('SELECT body_sha256 FROM m02_document_checkpoints WHERE project_id=%s AND checkpoint_id=%s',
                        (project,context['inventoryCheckpointId'])).fetchone()
                self.store.append_page_plan(project,{'id':context['inventoryCheckpointId'],'sha256':row[0]},
                    selection_inputs={'physicalHints':[],'dependencies':dependencies,'route':'NATIVE'},clock=self.clock_sample(),**mode)
        # Retained evidence has its typed checkpoint and row attachments.
        # The original sealed acquisition package is immutable.
        if prepared['request'].get('executionMode') != RETAINED_MODE:
            self._publish(project,prepared['request'],'DOCUMENT_RESULT:'+intent['dispatchId'])
        return result
