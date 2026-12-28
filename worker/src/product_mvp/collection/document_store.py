"""Native PDF work in the existing collection queue and authority transaction.

Filesystem verification and authenticated broker IO live outside SQL locks.
Every unlocked verification is compared with an exact reopened source snapshot.
"""
from copy import deepcopy
from datetime import datetime,timedelta
from uuid import UUID,uuid4
from urllib.parse import urlsplit
import json
import re
from psycopg.types.json import Jsonb
from . import contracts as c
from .discovery_store import checked,scope,datetime_deadline
from .document_execution_model import (VerifiedDocumentInput,VerifiedDocumentCompletion,document_work,record,
    selection_purpose,native_structure_evidence)
from .document_model import DocumentLimits,validate_document_job
from .document_ledger import sample_document_clock
from .document_runtime_contract import (validate_composition_manifest,composition_from_manifest,
    validate_inventory_job,bind_document_authority,validate_document_authority,authority_ref,
    read_grant_ref,build_document_dispatch,validate_document_completion,validate_document_checkpoint,
    checkpoint_identity,inventory_allows_page_work)
from .document_inventory_input import build_document_inventory_input,inventory_input_ref
from .document_plan import plan_pages,PageBudget,route_for_page
from .execution_dispatch import execution_dispatch,execution_result
from .sources import source_role
from .composition import require_composition
from .retained_document_source import MODE as RETAINED_MODE, document_transaction, effective_limits
from .retained_document_store import RetainedDocumentStore


class DocumentStore(RetainedDocumentStore):
    execution_dispatch=staticmethod(execution_dispatch)
    execution_result=staticmethod(execution_result)

    @staticmethod
    def insert_execution_dispatch(connection,intent,kind):
        connection.execute('''INSERT INTO m02_execution_dispatches(project_id,dispatch_id,kind,
            request_id,request_version,work_id,attempt_id,reservation_id,assignment_generation,dispatch_sha256)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
            (intent['projectId'],intent['dispatchId'],kind,intent['requestId'],intent['requestVersion'],intent['workId'],
             intent['attemptId'],intent['reservationId'],intent['assignmentGeneration'],c.digest(intent)))

    def _document_source(self,connection,project_id,request,source_work_id,capture_id,material_use_id,locked,*,purpose='DISPATCH'):
        row,plan=self._work(connection,project_id,request,source_work_id);work=row[0]
        authority=self._basis(connection,project_id,request,locked,work,purpose=purpose)
        if request.get('executionMode')!='HTTP_DOCUMENT_V2':
            c.fail('DOCUMENT_CAPABILITY_UNAVAILABLE','Request does not capture the installed document capability.',409)
        capture=connection.execute('''SELECT body,body_sha256,response_ref,dispatch_id,cache_observation_sequence
            FROM m02_http_captures WHERE project_id=%s AND capture_id=%s''',(project_id,capture_id)).fetchone()
        if not capture: c.fail('DOCUMENT_CAPTURE_MISSING','Exact document capture is missing.',409)
        body=checked(capture[0],capture[1],'CORRUPT_CAPTURE');capture_ref={'captureId':str(capture_id),'sha256':capture[1]}
        use=None;validation=None;restriction=None
        if material_use_id:
            use_row=connection.execute('''SELECT body,body_sha256 FROM m02_material_uses
                WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s AND use_id=%s''',
                (*scope(project_id,request),source_work_id,material_use_id)).fetchone()
            if not use_row: c.fail('DOCUMENT_MATERIAL_USE_MISSING','Exact validated prior use is missing.',409)
            use=checked(*use_row,'CORRUPT_MATERIAL_USE');decision=use.get('decision') or {}
            if (decision.get('disposition')!='USE_VALIDATED_PRIOR' or decision.get('code')!='HTTP_304_VALIDATION'
                    or decision.get('priorCaptureRef')!=capture_ref or c.digest(use)!=material_use_id):
                c.fail('DOCUMENT_PRIOR_NOT_VALIDATED','Only genuinely admitted conditional validation enters document work.',409)
            dispatch=self._dispatch(connection,project_id,use['dispatchId']);result=self._result(connection,project_id,use['dispatchId'])
            if not dispatch or not result or not result.get('admitted') or not dispatch.get('conditionalRevalidation'):
                c.fail('DOCUMENT_PRIOR_NOT_VALIDATED','Validated prior lacks its admitted conditional dispatch.',409)
            current_capture=result.get('result',{}).get('response')
            if not current_capture or current_capture.get('status')!=304:
                c.fail('DOCUMENT_PRIOR_NOT_VALIDATED','Validated prior must reopen an actual conditional 304.',409)
            target=self.captured_work(connection,project_id,request,work,current_capture)
            prior=self.resolve_prior_capture(connection,project_id,request,target,capture_ref,locked,purpose=purpose)
            vr=decision.get('validationRef') or {}
            val=connection.execute('''SELECT body,body_sha256 FROM m02_representation_validations
                WHERE project_id=%s AND request_id=%s AND request_version=%s AND validation_id=%s''',
                (*scope(project_id,request),vr.get('validationId'))).fetchone()
            if not val or checked(*val,'CORRUPT_VALIDATION') is None or val[1]!=vr.get('sha256'):
                c.fail('DOCUMENT_PRIOR_NOT_VALIDATED','Exact validation closure is missing.',409)
            validation=val[0];representation=validation['representationKey']
            if (validation.get('dispatchId')!=use['dispatchId'] or validation.get('priorCaptureRef')!=capture_ref
                    or validation.get('conditionalIntent')!=dispatch['conditionalRevalidation']):
                c.fail('DOCUMENT_PRIOR_NOT_VALIDATED','Conditional validation lineage differs.',409)
            accepted=self.cache_reuse_policy(connection,project_id,capture_ref,representation,as_of=use['reuseObservationSequence'])
            current=self.cache_reuse_policy(connection,project_id,capture_ref,representation)
            if accepted['proof']!=use['cachePolicyProof']:
                c.fail('DOCUMENT_CACHE_POLICY_CHANGED','Accepted cache policy closure differs.',409)
            restriction=accepted['restriction']
            reuse={'kind':'VALIDATED_PRIOR','representationKey':representation,'cachePolicyProof':accepted['proof'],
                   'restrictionRef':accepted['proof']['restrictionRef'],'reuseObservationSequence':use['reuseObservationSequence']}
            capture_record=prior
        else:
            if (body.get('requestId')!=request['requestId'] or body.get('requestVersion')!=request['requestVersion']
                    or body.get('workId')!=source_work_id):
                c.fail('DOCUMENT_CURRENT_CAPTURE_MISMATCH','Current acquisition must belong to the exact source work.',409)
            target=self.captured_work(connection,project_id,request,work,body)
            capture_record=self.resolve_prior_capture(connection,project_id,request,target,capture_ref,locked,purpose=purpose)
            dispatch=self._dispatch(connection,project_id,str(capture[3]));result=self._result(connection,project_id,str(capture[3]))
            reuse={'kind':'CURRENT_ACQUISITION'};current=None
        if (body.get('status')!=200 or body.get('method')!='GET' or body.get('bodyComplete') is not True
                or body.get('detectedType')!='application/pdf' or not (body.get('decodedBlob') or body.get('rawBlob'))):
            c.fail('DOCUMENT_COMPLETE_PDF_REQUIRED','Only complete acquired PDF bytes are admitted.',409)
        access=self._access(connection,project_id,request,target,locked[4])
        role=source_role(connection,project_id,manufacturer=request['manufacturer'],origin=target['origin'],
            path=urlsplit(self._exact_url(connection,project_id,request,target)).path or '/',resource_id=target['resourceId'])
        grants={}
        for action in ('read','archive'):
            ref=access[action]
            grant=connection.execute('''SELECT body,body_sha256 FROM m02_http_access_versions
                WHERE project_id=%s AND grant_id=%s AND version=%s''',(project_id,ref['grantId'],ref['version'])).fetchone()
            if not grant or checked(*grant,'CORRUPT_GRANT') is None or grant[1]!=ref['sha256']:
                c.fail('DOCUMENT_GRANT_CLOSURE_INVALID','Actual retained grant bodies are required.',503)
            grants[action]=grant[0]
            if 'PDF' not in grant[0]['materialTypes'] or action.upper() not in grant[0]['actions']:
                c.fail('SOURCE_ACCESS_DENIED','Actual current grant must cover PDF read and retention.',403)
        barriers=[{'body':r[0],'sha256':r[1]} for r in connection.execute('''SELECT body,body_sha256 FROM m02_cache_reuse_restrictions
            WHERE project_id=%s AND body->'representationKey'->>'exactAddressSha256'=%s ORDER BY observation_sequence''',
            (project_id,body['requestedAddress']['exactSha256']))]
        cutoff=connection.execute('SELECT body,body_sha256 FROM m02_cache_policy_installation WHERE singleton=true').fetchone()
        hints=[]
        address=work.get('addressRef',{})
        if address.get('kind')=='SOURCE_URL':
            private=connection.execute('SELECT body,body_sha256 FROM m02_http_private_inputs WHERE project_id=%s AND request_id=%s AND request_version=%s',
                scope(project_id,request)).fetchone()
            if private:
                original=checked(*private,'CORRUPT_PRIVATE_INPUTS')['sourcePolicy']['sourceUrls']['value'][address['ordinal']]
                physical=re.fullmatch(r'page=([1-9][0-9]{0,5})',urlsplit(original).fragment)
                if physical:hints.append({'physicalPage':int(physical[1]),'kind':'M01_SOURCE_PHYSICAL_PAGE',
                    'evidenceRef':{'kind':'M01_SOURCE_URL','ordinal':address['ordinal'],'sha256':c.digest(original)}})
        snapshot={'request':request,'work':work,'workState':list(row[1:6]),'plan':plan,'authority':authority,'access':access,
            'sourceRole':role,'capture':capture_record,'captureObservationSequence':capture[4],
            'materialUse':use,'validation':validation,'restriction':restriction,'reuseBasis':reuse,'grants':grants,
            'barriers':barriers,'cacheInstallation':list(cutoff) if cutoff else None,
            'restoreGeneration':locked[0]['restoreGeneration'],'documentLocatorHints':hints}
        # Work state/lease changes on the acquisition do not alter source facts.
        snapshot.pop('workState')
        return snapshot

    def inspect_document_inputs(self,project_id,*,after=None,limit=32,retained=False):
        if not c.strict_integer(limit,1,128):c.fail('INVALID_SCAN_LIMIT','Bounded document source page required.')
        with document_transaction(self, project_id, retained=retained) as connection:
            locked=self._lock(connection,project_id)
            if not locked[3]['requestId']:return {'candidates':[],'cursor':None,'exhausted':True}
            request=self._request(connection,project_id,locked[3]['requestId'],locked[3]['requestVersion'])
            if retained:
                if request.get('executionMode') != RETAINED_MODE:
                    return {'candidates': [], 'cursor': None, 'exhausted': True}
                return self._retained_document_candidates(connection, project_id, request, locked, after=after, limit=limit)
            if request.get('executionMode') == RETAINED_MODE:
                return {'candidates': [], 'cursor': None, 'exhausted': True}
            self._basis(connection,project_id,request,locked)
            if request.get('executionMode')!='HTTP_DOCUMENT_V2':return {'candidates':[],'cursor':None,'exhausted':True}
            rows=connection.execute('''SELECT work_id,capture_id,use_id,key FROM (
                SELECT c.work_id,c.capture_id,NULL::text use_id,'C:'||c.capture_id::text key FROM m02_http_captures c
                JOIN m02_http_dispatch_results r USING(project_id,dispatch_id)
                WHERE c.project_id=%s AND c.request_id=%s AND c.request_version=%s AND r.admitted
                 AND c.body->>'status'='200' AND c.body->>'detectedType'='application/pdf' AND c.body->'bodyComplete'='true'::jsonb
                UNION ALL SELECT u.work_id,(u.body->'decision'->'priorCaptureRef'->>'captureId')::uuid,u.use_id,'U:'||u.use_id
                FROM m02_material_uses u WHERE u.project_id=%s AND u.request_id=%s AND u.request_version=%s
                 AND u.body->'decision'->>'disposition'='USE_VALIDATED_PRIOR') s
                WHERE (%s::text IS NULL OR key>%s) AND NOT EXISTS(SELECT 1 FROM m02_document_inputs i
                 WHERE i.project_id=%s AND i.request_id=%s AND i.request_version=%s AND i.source_work_id=s.work_id
                 AND i.capture_id=s.capture_id AND i.material_use_id IS NOT DISTINCT FROM s.use_id)
                ORDER BY key LIMIT %s''',(*scope(project_id,request),*scope(project_id,request),after,after,*scope(project_id,request),limit)).fetchall()
            candidates=[]
            for work_id,capture_id,use_id,key in rows:
                try:source=self._document_source(connection,project_id,request,work_id,str(capture_id),use_id,locked)
                except c.CollectionError as error:
                    if error.status>=500:raise
                    continue
                candidates.append({'request':request,'sourceWorkId':work_id,'captureId':str(capture_id),'materialUseId':use_id,
                    'source':source,'snapshotSha256':c.digest(source),'cursor':key})
            return {'candidates':candidates,'cursor':rows[-1][3] if rows else None,'exhausted':len(rows)<limit}

    def _append_document_plan(self,connection,project_id,request,works,contexts):
        plan=deepcopy(self.latest_plan(connection,project_id,request));revision=plan['planRevision']+1
        plan.update(planRevision=revision,previousRef={'planRevision':plan['planRevision'],'sha256':c.digest(plan)})
        plan['work']+=works;plan.pop('compatibilityDigest',None);plan['compatibilityDigest']=c.digest(plan)
        connection.execute('''INSERT INTO m02_plan_versions(project_id,request_id,request_version,plan_revision,body,body_sha256)
            VALUES(%s,%s,%s,%s,%s,%s)''',(*scope(project_id,request),revision,Jsonb(plan),c.digest(plan)))
        for work,context in zip(works,contexts):
            connection.execute('''INSERT INTO m02_work_items(project_id,request_id,request_version,work_id,row_id,plan_revision,body,state,reason,deadline_at)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
                (*scope(project_id,request),work['workId'],work['rowId'],revision,Jsonb(work),
                 'WAITING_DEPENDENCY' if work['stage']=='UNAVAILABLE' else 'QUEUED',work['reason'],datetime_deadline(request)))
            for row in work['rowIds']:
                connection.execute('INSERT INTO m02_http_work_bindings(project_id,request_id,request_version,work_id,row_id) VALUES(%s,%s,%s,%s,%s)',
                    (*scope(project_id,request),work['workId'],row))
            if context is None:continue
            self._insert_document_context(connection, project_id, request, work, context)
        return {'planRevision':revision,'sha256':c.digest(plan)}

    @staticmethod
    def _insert_document_context(connection, project_id, request, work, context):
        body={'format':'M02_DOCUMENT_WORK_CONTEXT_V1','projectId':project_id,'requestId':request['requestId'],
            'requestVersion':request['requestVersion'],'workId':work['workId'],**context}
        connection.execute('''INSERT INTO m02_document_work_contexts(project_id,request_id,request_version,work_id,input_id,
            inventory_checkpoint_id,page_plan_id,operation,physical_page,route,body,body_sha256)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',(*scope(project_id,request),work['workId'],
            context['inputId'],context['inventoryCheckpointId'],context['pagePlanId'],context['operation'],
            context['physicalPage'],context['route'],Jsonb(body),c.digest(body)))

    def append_document_work(self,project_id,candidate,verified_input,*,clock,composition_manifest):
        if not isinstance(verified_input,VerifiedDocumentInput):c.fail('DOCUMENT_INPUT_VERIFICATION_REQUIRED','Installed capture verifier receipt required.',409)
        manifest=c.bounded_json(validate_composition_manifest(composition_manifest));comp=c.bounded_json(composition_from_manifest(manifest))
        with document_transaction(self, project_id, retained=candidate['request'].get('executionMode') == RETAINED_MODE) as connection:
            locked=self._lock(connection,project_id);request=self._request(connection,project_id,candidate['request']['requestId'],candidate['request']['requestVersion'])
            if request.get('executionMode') == RETAINED_MODE:
                return self._append_retained_document_work(connection, project_id, request, candidate,
                                                           verified_input, manifest, locked, comp)
            source=self._document_source(connection,project_id,request,candidate['sourceWorkId'],candidate['captureId'],candidate['materialUseId'],locked)
            if c.digest(source)!=candidate['snapshotSha256'] or verified_input.snapshot_sha256!=candidate['snapshotSha256']:
                c.fail('DOCUMENT_SOURCE_CHANGED','Source facts changed during unlocked capture verification.',409)
            receipt=verified_input.receipt;material=verified_input.material
            if receipt.get('captureRef')!={'captureId':candidate['captureId'],'sha256':source['capture']['sha256']}:
                c.fail('DOCUMENT_INPUT_VERIFICATION_REQUIRED','Verification must bind the original capture closure.',409)
            policy=self.cache_reuse_policy(connection,project_id,receipt['captureRef'],material['representationKey'])
            body_source=source['capture']['body'];input_blob=body_source.get('decodedBlob') or body_source['rawBlob']
            identity={'requestFingerprint':request['fingerprint'],'sourceWorkId':candidate['sourceWorkId'],
                'captureRef':receipt['captureRef'],'materialUseRef':({'useId':candidate['materialUseId'],'sha256':candidate['materialUseId']} if candidate['materialUseId'] else None),
                'inputBlob':input_blob}
            input_id=c.digest(identity);verification_id=c.digest(receipt)
            prior=connection.execute('SELECT body,body_sha256 FROM m02_document_inputs WHERE project_id=%s AND input_id=%s',(project_id,input_id)).fetchone()
            if prior:return {'input':checked(*prior),'replayed':True}
            if source['authority']['bodies']['EXECUTOR']['documentCompositions'].get(manifest['capability'])!=manifest:
                c.fail('DOCUMENT_COMPOSITION_CHANGED','Document manifest is outside activated profile.',409)
            connection.execute('''INSERT INTO m02_document_compositions(project_id,composition_sha256,body,body_sha256)
                VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING''',(project_id,c.digest(manifest),Jsonb(manifest),c.digest(manifest)))
            connection.execute('''INSERT INTO m02_document_input_verifications(project_id,verification_id,capture_id,body,body_sha256)
                VALUES(%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING''',(project_id,verification_id,candidate['captureId'],Jsonb(receipt),verification_id))
            input_body={'format':'M02_DOCUMENT_INPUT_V1','projectId':project_id,'inputId':input_id,'requestId':request['requestId'],
                'requestVersion':request['requestVersion'],**identity,'verificationId':verification_id,
                'originalCapturedAt':body_source['acquiredAt'],'accessDomain':source['capture']['accessDomain'],
                'reuseBasis':source['reuseBasis'],'sourceSnapshotSha256':candidate['snapshotSha256'],'representationKey':material['representationKey'],
                'currentCachePolicy':policy['proof']}
            connection.execute('''INSERT INTO m02_document_inputs(project_id,input_id,request_id,request_version,source_work_id,capture_id,
                material_use_id,verification_id,body,body_sha256) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
                (project_id,input_id,request['requestId'],request['requestVersion'],candidate['sourceWorkId'],candidate['captureId'],candidate['materialUseId'],verification_id,Jsonb(input_body),c.digest(input_body)))
            work=document_work(source['work'],input_id,'DOCUMENT_INVENTORY',{'id':comp['id'],'sha256':comp['sha256']})
            context={'inputId':input_id,'inventoryCheckpointId':None,'pagePlanId':None,'operation':'DOCUMENT_INVENTORY','physicalPage':None,'route':None}
            plan_ref=self._append_document_plan(connection,project_id,request,[work],[context])
            self._event(connection,project_id,request,'DOCUMENT_INPUT_ADMITTED',{'inputId':input_id},work_id=work['workId'])
            return {'input':input_body,'work':work,'planRef':plan_ref,'replayed':False}

    def _document_context(self,connection,project_id,request,work_id):
        row=connection.execute('''SELECT body,body_sha256 FROM m02_document_work_contexts
            WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s''',(*scope(project_id,request),work_id)).fetchone()
        if not row:c.fail('DOCUMENT_CONTEXT_MISSING','Typed document work context required.',503)
        return checked(*row,'CORRUPT_DOCUMENT_CONTEXT')

    def _document_input(self,connection,project_id,input_id):
        row=connection.execute('SELECT body,body_sha256 FROM m02_document_inputs WHERE project_id=%s AND input_id=%s',(project_id,input_id)).fetchone()
        if not row:c.fail('DOCUMENT_INPUT_MISSING','Retained document input required.',503)
        return checked(*row,'CORRUPT_DOCUMENT_INPUT')

    def _document_current(self,connection,project_id,request,work,locked,*,purpose='DISPATCH',scan_memo=None):
        retained = request.get('executionMode') == RETAINED_MODE
        if not retained:
            self._basis(connection,project_id,request,locked,work,purpose=purpose)
        context=self._document_context(connection,project_id,request,work['workId'])
        inp=self._document_input(connection,project_id,context['inputId'])
        if retained:
            source = self._current_retained_document_source(connection,project_id,request,work,inp,locked,
                                                           purpose=purpose,scan_memo=scan_memo)
            policy = None
        else:
            source=self._document_source(connection,project_id,request,inp['sourceWorkId'],inp['captureRef']['captureId'],
                inp['materialUseRef']['useId'] if inp['materialUseRef'] else None,locked,purpose=purpose)
            if (source['capture']['body'].get('decodedBlob') or source['capture']['body']['rawBlob'])!=inp['inputBlob']:
                c.fail('DOCUMENT_INPUT_CHANGED','Original document input was substituted.',409)
            policy=self.cache_reuse_policy(connection,project_id,inp['captureRef'],inp['representationKey'])
        verification=connection.execute('SELECT body,body_sha256 FROM m02_document_input_verifications WHERE project_id=%s AND verification_id=%s',
            (project_id,inp['verificationId'])).fetchone()
        if not verification or checked(*verification,'CORRUPT_DOCUMENT_VERIFICATION') is None or verification[1]!=inp['verificationId']:
            c.fail('DOCUMENT_INPUT_VERIFICATION_REQUIRED','Retained immutable original closure required.',503)
        manifest=source['authority']['bodies']['EXECUTOR']['documentCompositions'][
            'NATIVE_SIMPLE_TABLE_V1' if context['route']=='LAYOUT' else 'NATIVE_TEXT_V1']
        if work['compositionRef']!={'id':manifest['id'],'sha256':c.digest(manifest)}:
            c.fail('DOCUMENT_COMPOSITION_CHANGED','Work composition is no longer installed and activated.',409)
        inventory=None;page_plan=None
        if context['operation']=='DOCUMENT_PAGE':
            inventory=self._document_checkpoint_context(connection,project_id,context['inventoryCheckpointId'])
            if inventory['inputId']!=context['inputId'] or inventory['dispatch']['operation']!='DOCUMENT_INVENTORY':
                c.fail('DOCUMENT_INVENTORY_MISMATCH','Page requires the exact original inventory.',409)
            pp=connection.execute('SELECT body,body_sha256 FROM m02_document_page_plans WHERE project_id=%s AND page_plan_id=%s',
                (project_id,context['pagePlanId'])).fetchone()
            if not pp:c.fail('DOCUMENT_PAGE_PLAN_MISSING','Selected physical page plan required.',409)
            page_plan=checked(*pp,'CORRUPT_DOCUMENT_PAGE_PLAN')
            if not any(item['physicalPage']==context['physicalPage'] and item['route']==context['route'] for item in page_plan['selection']['selected']):
                c.fail('DOCUMENT_PAGE_NOT_SELECTED','Work is not selected by its retained page plan.',409)
            if page_plan['format']=='M02_DOCUMENT_PAGE_SELECTION_V2':
                selected_purpose=next((item for item in page_plan['pagePurposes'] if item['physicalPage']==context['physicalPage']),None)
                if (selected_purpose is None or context.get('selectionPurpose')!=selected_purpose['purpose']
                        or work.get('selectionPurpose')!=selected_purpose['purpose']
                        or c.digest(context.get('goalRefs'))!=c.digest(selected_purpose['goalRefs'])
                        or c.digest(work.get('goalRefs'))!=c.digest(selected_purpose['goalRefs'])):
                    c.fail('DOCUMENT_SELECTION_PURPOSE_CHANGED','Page purpose/goal scope differs from retained selection.',409)
        return {'context':context,'input':inp,'source':source,'verification':verification[0],
                'composition':manifest,'inventory':inventory,'pagePlan':page_plan,'currentCachePolicy':policy}

    def inspect_next_document(self,project_id,*,after_work_id=None,scan_limit=32,retained=False):
        if not c.strict_integer(scan_limit,1,128):c.fail('INVALID_SCAN_LIMIT','Bounded document work page required.')
        with document_transaction(self, project_id, retained=retained) as connection:
            locked=self._lock(connection,project_id)
            if not locked[3]['requestId']:return {'candidate':None,'cursor':None,'exhausted':True}
            request=self._request(connection,project_id,locked[3]['requestId'],locked[3]['requestVersion'])
            if request.get('executionMode') != (RETAINED_MODE if retained else 'HTTP_DOCUMENT_V2'):return {'candidate':None,'cursor':None,'exhausted':True}
            ids=connection.execute('''SELECT work_id FROM m02_work_items WHERE project_id=%s AND request_id=%s AND request_version=%s
                AND state IN ('QUEUED','WAITING_DEPENDENCY','WAITING_RETRY') AND not_before<=clock_timestamp()
                AND body->>'stage' IN ('DOCUMENT_INVENTORY','DOCUMENT_PAGE') AND (%s::text IS NULL OR work_id>%s)
                ORDER BY work_id LIMIT %s''',(*scope(project_id,request),after_work_id,after_work_id,scan_limit)).fetchall()
            diagnostic = None
            scan = {'scan_memo': {}} if retained else {}
            for (work_id,) in ids:
                row,plan=self._work(connection,project_id,request,work_id)
                try:snapshot=self._document_current(connection,project_id,request,row[0],locked,**scan)
                except c.CollectionError as error:
                    if retained:
                        diagnostic = diagnostic or error.code
                        continue
                    if error.status>=500:raise
                    self._wait(connection,project_id,request,row[0],error.code);continue
                return {'candidate':{'request':request,'work':row[0],'snapshot':snapshot,'snapshotSha256':c.digest(snapshot)},
                        'cursor':work_id,'exhausted':False}
            return {'candidate':None,'cursor':ids[-1][0] if ids else None,'exhausted':len(ids)<scan_limit,
                    **({'reasonCode': diagnostic} if diagnostic else {})}

    def dispatch_document(self,project_id,candidate,*,worker_identity,dispatch_id,clock,composition_receipt,document_composition):
        dispatch_id=str(UUID(dispatch_id));manifest=c.bounded_json(validate_composition_manifest(document_composition))
        with document_transaction(self, project_id, retained=candidate['request'].get('executionMode') == RETAINED_MODE) as connection:
            locked=self._lock(connection,project_id)
            old=self.execution_dispatch(connection,project_id,dispatch_id)
            if old:
                if old.get('kind')!='DOCUMENT' or old['workerIdentity']!=worker_identity:
                    c.fail('DISPATCH_KEY_CONFLICT','Dispatch ID belongs to a different assignment.',409)
                return {'intent':old,'replayed':True,'result':self.execution_result(connection,project_id,dispatch_id)}
            request=self._request(connection,project_id,candidate['request']['requestId'],candidate['request']['requestVersion'])
            row,plan=self._work(connection,project_id,request,candidate['work']['workId']);work=row[0]
            snapshot=self._document_current(connection,project_id,request,work,locked)
            if c.digest(snapshot)!=candidate['snapshotSha256'] or manifest!=snapshot['composition']:
                c.fail('DOCUMENT_SOURCE_CHANGED','Document authority changed before dispatch.',409)
            require_composition(snapshot['source']['authority']['bodies']['EXECUTOR'],composition_receipt)
            if row[1] not in {'QUEUED','WAITING_DEPENDENCY','WAITING_RETRY'} or row[4]>=request['effectiveLimits']['logicalAttempts']:
                c.fail('WORK_ALREADY_ASSIGNED','Document work is assigned, complete or exhausted.',409)
            source = snapshot['source']
            retained = source.get('retainedBasis')
            dispatch_clock, ticks = sample_document_clock(self.ledger, connection, clock)
            params=scope(project_id,request);limits=effective_limits(request,source)
            duration=min(300000,limits['heavyJobSeconds']*1000,
                int((self.ledger._request(connection,project_id,request)-ticks['wall']).total_seconds()*1000))
            for row_id in work['rowIds']:
                usage=self.document_ledger.row_usage(connection,params,row_id)
                http=self.ledger._usage(connection,'''r.project_id=%s AND r.request_id=%s AND r.request_version=%s
                    AND EXISTS(SELECT 1 FROM m02_http_resource_rows b WHERE b.project_id=r.project_id AND b.reservation_id=r.reservation_id AND b.row_id=%s)''',(*params,row_id))
                duration=min(duration,limits['rowActiveSeconds']*1000-http[2]-usage['activeMilliseconds'])
                rc=self.ledger._row_clock(connection,params,row_id)
                if rc:
                    if rc['pausedAtTick'] is not None:c.fail('ROW_DEADLINE_OR_HUMAN_WAIT','Document work cannot resume a human pause.',409)
                    duration=min(duration,limits['rowWallSeconds']*1000-(ticks['elapsedTick']-rc['firstStartTick']-rc['humanPauseMilliseconds']))
            if duration<=0:c.fail('RESOURCE_LIMIT_EXCEEDED','No original row/request document duration remains.',409)
            attempt,reservation=str(uuid4()),str(uuid4());context=snapshot['context'];inp=snapshot['input'];source=snapshot['source']
            comp=c.bounded_json(composition_from_manifest(manifest))
            authority={'format':'M02_DOCUMENT_AUTHORITY_V1','projectId':project_id,'requestId':request['requestId'],
                'requestVersion':request['requestVersion'],'requestFingerprint':request['fingerprint'],'sourceWorkId':inp['sourceWorkId'],
                'captureRef':inp['captureRef'],'inputBlob':inp['inputBlob'],'access':source['access'],
                'materialUseRef':inp['materialUseRef'],'originalCapturedAt':inp['originalCapturedAt'],'reuseBasis':source['reuseBasis'],
                'restoreGeneration':locked[0]['restoreGeneration'],'executorProfileRef':(
                    retained['documentExecutorRef'] if retained else request['executorProfileRef']),
                'documentCompositionRef':{'id':comp['id'],'sha256':comp['sha256']},
                'inputVerificationRef':{'id':inp['verificationId'],'sha256':inp['verificationId']}}
            route_ceiling = limits['heavyMemoryBytes'] if context['route']=='LAYOUT' else limits['documentMemoryBytes']
            if retained and context['route'] != 'LAYOUT':
                route_ceiling = min(route_ceiling, limits['processMemoryBytes'])
            job_limits=DocumentLimits(max_elapsed_milliseconds=duration,max_memory_bytes=min(DocumentLimits().max_memory_bytes,
                limits['documentJobMemoryBytes'],limits['documentMemoryBytes'],route_ceiling),
                max_temporary_bytes=min(256*1024**2,limits['temporaryBytes'])).to_payload()
            job={'format':'M02_DOCUMENT_INVENTORY_JOB_V1' if context['operation']=='DOCUMENT_INVENTORY' else 'M02_DOCUMENT_JOB_V1',
                'projectId':project_id,'requestId':request['requestId'],'requestVersion':request['requestVersion'],
                'requestFingerprint':request['fingerprint'],'planCompatibilitySha256':plan['compatibilityDigest'],
                'workId':work['workId'],'attemptId':attempt,'assignmentGeneration':row[3]+1,'restoreGeneration':locked[0]['restoreGeneration'],
                'grantRef':None if retained else dict(read_grant_ref(source['access'])),'captureRef':inp['captureRef'],'reservationId':reservation,
                'inputBlob':inp['inputBlob'],'dependencyRefs':[],'composition':comp,'limits':job_limits}
            if retained:
                job['retainedBasisRef'] = source['reuseBasis']
            inventory_bundle=None
            if context['operation']=='DOCUMENT_PAGE':
                inventory=snapshot['inventory'];inventory_bundle=c.bounded_json(build_document_inventory_input(inventory['dispatch']['job'],inventory['completion']['result']))
                ir=dict(inventory_input_ref(inventory_bundle))
                job.update(physicalPages=[context['physicalPage']],route=context['route'],reasonCode=work.get('selectionReason','SELECTED_PHYSICAL_PAGE'))
                job['dependencyRefs'].append({'kind':'DOCUMENT_INVENTORY',**ir})
            job=c.bounded_json(bind_document_authority(job,authority))
            validate_document_authority(authority,job=job,capture=source['capture']['body'],material_use=source['materialUse'],
                grant_bodies=None if source.get('retainedBasis') else source['grants'],restriction=source['restriction'],
                **({'retained_basis': source['retainedBasis']} if source.get('retainedBasis') else {}))
            ah=c.digest(authority);mh=c.digest(manifest)
            connection.execute('INSERT INTO m02_document_compositions(project_id,composition_sha256,body,body_sha256) VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING',
                (project_id,mh,Jsonb(manifest),mh))
            connection.execute('''INSERT INTO m02_document_authorities(project_id,authority_id,input_id,composition_sha256,body,body_sha256)
                VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING''',(project_id,ah,inp['inputId'],mh,Jsonb(authority),ah))
            reserved=self.document_ledger.reserve_document(connection,project_id,request,reservation_id=reservation,attempt_id=attempt,
                job_sha256=c.digest(job),row_ids=work['rowIds'],operation=context['operation'],physical_pages=job.get('physicalPages',[]),route=job.get('route'),
                active_milliseconds=duration,memory_bytes=job_limits['max_memory_bytes'],temporary_bytes=job_limits['max_temporary_bytes'],clock=clock,
                **({'retained_limits': limits} if retained else {}))
            rb={key:value for key,value in reserved.items() if key!='replayed'}
            deadline={'attemptDeadlineAt':(ticks['wall']+timedelta(milliseconds=duration)).isoformat(),
                'attemptDeadlineMonotonicMilliseconds':dispatch_clock['monotonicMilliseconds']+duration,'hostBootId':dispatch_clock['bootId']}
            intent=c.bounded_json(build_document_dispatch(job,authority=authority,composition=manifest,dispatch_id=dispatch_id,worker_identity=worker_identity,
                work_definition_sha256=work['workDefinitionSha256'],plan_revision=row[5],reservation_ref={'id':reservation,'sha256':c.digest(rb)},deadline=deadline))
            self.insert_execution_dispatch(connection,intent,'DOCUMENT')
            connection.execute('''INSERT INTO m02_document_dispatches(project_id,dispatch_id,request_id,request_version,work_id,attempt_id,
                reservation_id,assignment_generation,authority_id,job_sha256,body,body_sha256) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
                (project_id,dispatch_id,request['requestId'],request['requestVersion'],work['workId'],attempt,reservation,row[3]+1,ah,c.digest(job),Jsonb(intent),c.digest(intent)))
            connection.execute('''UPDATE m02_work_items SET state='RUNNING',reason='DOCUMENT_DISPATCH_INTENT',revision=revision+1,
                assignment_generation=assignment_generation+1,attempt_count=attempt_count+1,worker_identity=%s,attempt_id=%s,
                first_started_at=COALESCE(first_started_at,clock_timestamp()),lease_expires_at=LEAST(clock_timestamp()+interval '30 seconds',%s::timestamptz)
                WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s''',
                (worker_identity,attempt,deadline['attemptDeadlineAt'],*params,work['workId']))
            self._event(connection,project_id,request,'DOCUMENT_DISPATCH_INTENT',{'dispatchId':dispatch_id,'reservationId':reservation},work_id=work['workId'])
            return {'intent':intent,'request':request,'authority':authority,'composition':manifest,'input':inp,'inputRef':inp['inputBlob'],
                'accessDomain':inp['accessDomain'],'inventoryBundle':inventory_bundle,'dispatchClock':dispatch_clock,'snapshot':snapshot,'replayed':False}

    def document_snapshot(self,connection,intent,locked,*,purpose='DISPATCH'):
        project=intent['projectId'];request=self._request(connection,project,intent['requestId'],intent['requestVersion'])
        if self.execution_dispatch(connection,project,intent['dispatchId'])!=intent:c.fail('DOCUMENT_DISPATCH_CHANGED','Exact typed dispatch required.',409)
        row,_=self._work(connection,project,request,intent['workId']);snapshot=self._document_current(connection,project,request,row[0],locked,purpose=purpose)
        authority=connection.execute('SELECT body,body_sha256 FROM m02_document_authorities WHERE project_id=%s AND authority_id=%s',
            (project,intent['authorityRef']['id'])).fetchone()
        if not authority or checked(*authority,'CORRUPT_DOCUMENT_AUTHORITY') is None or authority[1]!=intent['authorityRef']['sha256']:
            c.fail('DOCUMENT_AUTHORITY_MISSING','Retained exact document authority required.',503)
        source=snapshot['source']
        validate_document_authority(authority[0],job=intent['job'],capture=source['capture']['body'],material_use=source['materialUse'],
            grant_bodies=None if source.get('retainedBasis') else source['grants'],restriction=source['restriction'],
                **({'retained_basis': source['retainedBasis']} if source.get('retainedBasis') else {}))
        serial_row=list(row)
        serial_row[7]=str(row[7]) if row[7] is not None else None
        return snapshot|{'authority':authority[0],'request':request,'workRow':serial_row}

    def _document_checkpoint_context(self,connection,project_id,checkpoint_id):
        row=connection.execute('''SELECT input_id,dispatch_id,completion_sha256,inventory_checkpoint_id,page_plan_id,body,body_sha256
            FROM m02_document_checkpoints WHERE project_id=%s AND checkpoint_id=%s''',(project_id,checkpoint_id)).fetchone()
        if not row:c.fail('DOCUMENT_CHECKPOINT_MISSING','Exact retained checkpoint required.',409)
        checkpoint=checked(row[5],row[6],'CORRUPT_DOCUMENT_CHECKPOINT');intent=self.execution_dispatch(connection,project_id,str(row[1]))
        outcome=self.execution_result(connection,project_id,str(row[1]))
        comp=connection.execute('SELECT body,body_sha256 FROM m02_document_compositions WHERE project_id=%s AND composition_sha256=%s',
            (project_id,intent['documentCompositionRef']['sha256'])).fetchone()
        auth=connection.execute('SELECT body,body_sha256 FROM m02_document_authorities WHERE project_id=%s AND authority_id=%s',
            (project_id,intent['authorityRef']['id'])).fetchone()
        completion=connection.execute('''SELECT body,body_sha256,completion_blob_ref,canonical_body FROM m02_document_completions
            WHERE project_id=%s AND dispatch_id=%s AND completion_sha256=%s''',(project_id,str(row[1]),row[2])).fetchone()
        if not outcome or not outcome['admitted'] or not comp or not auth or not completion:
            c.fail('DOCUMENT_CHECKPOINT_NOT_ADMITTED','Checkpoint lacks exact admitted execution closure.',409)
        original=json.loads(completion[3])
        # JSONB may render 1e+20 as an integer. Original canonical bytes retain
        # float/int wire types and hashes; never rehash a normalized SQL number.
        if c.digest(original)!=completion[1] or original!=completion[0]:
            c.fail('CORRUPT_DOCUMENT_COMPLETION','Original canonical completion representation changed.',503)
        return {'checkpoint':checkpoint,'inputId':row[0],'dispatch':intent,'authority':checked(*auth),
                'composition':checked(*comp),'completion':original,'completionBlobRef':completion[2],
                'inventoryCheckpointId':row[3],'pagePlanId':row[4]}

    def append_page_plan(self,project_id,inventory_checkpoint_ref,*,selection_inputs=None,clock=None,retained=False):
        with document_transaction(self, project_id, retained=retained) as connection:
            locked=self._lock(connection,project_id)
            inventory=self._document_checkpoint_context(connection,project_id,inventory_checkpoint_ref['id'])
            if c.digest(inventory['checkpoint'])!=inventory_checkpoint_ref['sha256']:
                c.fail('DOCUMENT_INVENTORY_MISMATCH','Inventory checkpoint digest changed.',409)
            intent=inventory['dispatch'];request=self._request(connection,project_id,intent['requestId'],intent['requestVersion'])
            snapshot=self.document_snapshot(connection,intent,locked);source=snapshot['source'];inp=snapshot['input']
            result=inventory['completion']['result']
            if not inventory_allows_page_work(result['inventory']):return {'selected':[],'reasonCode':'DOCUMENT_INVENTORY_UNREADABLE'}
            existing=connection.execute('SELECT page_plan_id FROM m02_document_page_plans WHERE project_id=%s AND inventory_checkpoint_id=%s ORDER BY page_plan_id',
                (project_id,inventory_checkpoint_ref['id'])).fetchall()
            # Initial structural expansion is idempotent. Escalations use an
            # explicit newly observed context dependency, never rerun inventory.
            if existing and selection_inputs is None:return {'pagePlanId':existing[0][0],'replayed':True}
            limits=effective_limits(request,source);params=scope(project_id,request)
            usages=[self.document_ledger.row_usage(connection,params,r) for r in snapshot['workRow'][0]['rowIds']]
            historical=self.document_ledger.verified_records(connection)
            request_costs={key:sum(item['charges'][key] for item in historical if self.document_ledger._belongs(item,params))
                           for key in ('heavyPageAttempts','ocrPageAttempts')}
            heavy=max(0,min([limits['rowHeavyPages']-u['heavyPageAttempts'] for u in usages]+[limits['requestHeavyPages']-request_costs['heavyPageAttempts']]))
            ocr=max(0,min([limits['rowOcrPages']-u['ocrPageAttempts'] for u in usages]+[limits['requestOcrPages']-request_costs['ocrPageAttempts'],heavy]))
            budget=PageBudget(max(0,min([limits['rowDigitalPages']-u['digitalPageAttempts'] for u in usages])),heavy,ocr)
            hints=[item['physicalPage'] for item in source['documentLocatorHints']]
            def locate(value,depth=0):
                if depth>8:return
                if isinstance(value,dict):
                    if c.strict_integer(value.get('physicalPage'),1,1000000):hints.append(value['physicalPage'])
                    for key,item in value.items():
                        if key in ('locator','sourceRef','locators','physicalHints'):locate(item,depth+1)
                elif isinstance(value,list):
                    for item in value[:1000]:locate(item,depth+1)
            locate(source['work'])
            bookmarks=[item['physicalPage'] for item in result['bookmarks'] if item.get('physicalPage') is not None]
            completed=[r[0] for r in connection.execute('''SELECT DISTINCT c.physical_page FROM m02_document_work_contexts c
                JOIN m02_document_dispatches d USING(project_id,request_id,request_version,work_id)
                JOIN m02_document_dispatch_results x USING(project_id,dispatch_id)
                JOIN m02_document_completions cm ON cm.project_id=x.project_id AND cm.dispatch_id=x.dispatch_id AND cm.completion_sha256=x.completion_sha256
                WHERE c.project_id=%s AND c.input_id=%s AND c.operation='DOCUMENT_PAGE' AND c.route='NATIVE' AND x.admitted
                AND cm.body->'result'->'coverage'->'readPages' @> jsonb_build_array(c.physical_page)''',(project_id,inp['inputId']))]
            route='NATIVE'
            supplied=selection_inputs or {}
            if supplied:
                # Supplied selection is only a hint. Current quotas and original
                # inventory extent are recomputed under admission locks.
                hints=supplied.get('physicalHints',hints);route=supplied.get('route','NATIVE')
            for dependency in supplied.get('dependencies',[]):
                # Reopen the original observation, not a caller's READ flag.
                pieces=dependency['evidenceRef'].split(':')
                if len(pieces)!=5 or pieces[0]!='checkpoint':
                    c.fail('DOCUMENT_CONTEXT_EVIDENCE_REQUIRED','Exact retained observation dependency required.',409)
                observed=self._document_checkpoint_context(connection,project_id,pieces[1])
                try:
                    page=next(item for item in observed['completion']['result']['pages'] if item['physicalPage']==int(pieces[2]))
                    observation=page['observations'][int(pieces[3])];original_dependency=observation['dependencies'][int(pieces[4])]
                except (KeyError,IndexError,ValueError,StopIteration):
                    c.fail('DOCUMENT_CONTEXT_EVIDENCE_REQUIRED','Retained observation dependency does not resolve.',409)
                if (observed['inputId']!=inp['inputId'] or original_dependency['state'] not in ('UNREAD','UNRESOLVED')
                        or dependency['physicalPage']!=original_dependency['physicalPage'] or dependency['requiredByPage']!=page['physicalPage']
                        or dependency['kind']!=original_dependency['kind']):
                    c.fail('DOCUMENT_CONTEXT_EVIDENCE_REQUIRED','Context plan changed original observed dependency.',409)
            if route not in ('NATIVE','LAYOUT'):return {'selected':[],'reasonCode':'DOCUMENT_ROUTE_UNAVAILABLE'}
            policy=source['authority']['bodies']['EXECUTOR']['documentPagePurposePolicy'];route_evidence=[]
            if route=='LAYOUT':
                for evidence in supplied.get('routeEvidenceRefs',[]):
                    observed=self._document_checkpoint_context(connection,project_id,evidence['checkpointRef']['id'])
                    if (observed['inputId']!=inp['inputId'] or observed['dispatch']['job'].get('route')!='NATIVE'
                            or c.digest(observed['checkpoint'])!=evidence['checkpointRef']['sha256']):
                        c.fail('DOCUMENT_ROUTE_EVIDENCE_INVALID','Structure assessment requires exact admitted native checkpoint.',409)
                    original_plan=connection.execute('SELECT body FROM m02_document_page_plans WHERE project_id=%s AND page_plan_id=%s',
                        (project_id,observed['pagePlanId'])).fetchone()[0]
                    original_purpose=next(item for item in original_plan['pagePurposes'] if item['physicalPage']==evidence['physicalPage'])
                    page=next(item for item in observed['completion']['result']['pages'] if item['physicalPage']==evidence['physicalPage'])
                    expected=native_structure_evidence(evidence['checkpointRef'],page,original_purpose,policy)
                    if expected is None or c.digest(expected)!=c.digest(evidence):
                        c.fail('DOCUMENT_ROUTE_EVIDENCE_INVALID','Native scope/promotion signals changed.',409)
                    chosen_route=route_for_page(page['representation'],page['textLayer'],structural_gaps=[evidence['kind']])
                    if chosen_route['route']!='LAYOUT':c.fail('DOCUMENT_ROUTE_EVIDENCE_INVALID','Observed page requires another explicit route.',409)
                    route_evidence.append(evidence)
                if not route_evidence:c.fail('DOCUMENT_ROUTE_EVIDENCE_REQUIRED','LAYOUT requires retained native scope assessment.',409)
                hints=[item['physicalPage'] for item in route_evidence]
            selection={'pageCount':result['inventory']['pageCount'],'physicalHints':list(dict.fromkeys(hints)),
                'bookmarkPages':bookmarks if route=='NATIVE' and not supplied.get('dependencies') else [],'indexPages':supplied.get('indexPages',[]) if route=='NATIVE' else [],
                'dependencies':supplied.get('dependencies',[]) if route=='NATIVE' else [],
                'completedPages':completed if route=='NATIVE' else [],'budget':{'digital':budget.digital,'heavy':budget.heavy,'ocr':budget.ocr},
                'route':route,'limits':DocumentLimits().to_payload()}
            chosen=c.bounded_json(plan_pages(selection['pageCount'],physical_hints=selection['physicalHints'],bookmark_pages=selection['bookmarkPages'],
                index_pages=selection['indexPages'],dependencies=selection['dependencies'],completed_pages=selection['completedPages'],
                budget=budget,route=route,limits=selection['limits']))
            purposes=[selection_purpose(request,source['work'],entry,policy,explicit_hints=source['documentLocatorHints']) for entry in chosen['selected']]
            for purpose in purposes:
                evidence=next((item for item in route_evidence if item['physicalPage']==purpose['physicalPage']),None)
                if evidence:
                    purpose.update(purpose='TECHNICAL_CONTENT',goalRefs=evidence['goalRefs'],evidenceRefs=[evidence['checkpointRef']])
            wrapper={'format':'M02_DOCUMENT_PAGE_SELECTION_V2','inputId':inp['inputId'],'inventoryCheckpointId':inventory_checkpoint_ref['id'],
                'selectionInputs':selection,'selection':chosen,'version':2,'purposePolicy':policy,
                'pagePurposes':purposes,'routeEvidenceRefs':route_evidence};page_plan_id=c.digest(wrapper)
            old=connection.execute('SELECT body FROM m02_document_page_plans WHERE project_id=%s AND page_plan_id=%s',(project_id,page_plan_id)).fetchone()
            if old:return {'pagePlanId':page_plan_id,'replayed':True,'selected':old[0]['selection']['selected']}
            connection.execute('''INSERT INTO m02_document_page_plans(project_id,page_plan_id,input_id,inventory_checkpoint_id,body,body_sha256)
                VALUES(%s,%s,%s,%s,%s,%s)''',(project_id,page_plan_id,inp['inputId'],inventory_checkpoint_ref['id'],Jsonb(wrapper),page_plan_id))
            manifest=source['authority']['bodies']['EXECUTOR']['documentCompositions'][
                'NATIVE_SIMPLE_TABLE_V1' if route=='LAYOUT' else 'NATIVE_TEXT_V1']
            comp=c.bounded_json(composition_from_manifest(manifest));bundle=c.bounded_json(build_document_inventory_input(intent['job'],result))
            dep={'kind':'DOCUMENT_INVENTORY',**dict(inventory_input_ref(bundle))};works=[];contexts=[]
            for entry in chosen['selected']:
                work=document_work(source['work'],inp['inputId'],'DOCUMENT_PAGE',{'id':comp['id'],'sha256':comp['sha256']},
                    physical_page=entry['physicalPage'],route=route,inventory_checkpoint_id=inventory_checkpoint_ref['id'],page_plan_id=page_plan_id,dependencies=[dep])
                work['selectionReason']=entry['reasonCode']
                purpose=next(item for item in purposes if item['physicalPage']==entry['physicalPage'])
                work['selectionPurpose']=purpose['purpose'];work['goalRefs']=purpose['goalRefs']
                exists=connection.execute('SELECT 1 FROM m02_work_items WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s',
                    (*params,work['workId'])).fetchone()
                if exists:continue
                works.append(work);contexts.append({'inputId':inp['inputId'],'inventoryCheckpointId':inventory_checkpoint_ref['id'],
                    'pagePlanId':page_plan_id,'operation':'DOCUMENT_PAGE','physicalPage':entry['physicalPage'],'route':route,
                    'selectionPurpose':purpose['purpose'],'goalRefs':purpose['goalRefs']})
            plan_ref=self._append_document_plan(connection,project_id,request,works,contexts) if works else None
            return {'pagePlanId':page_plan_id,'selected':chosen['selected'],'planRef':plan_ref,'replayed':False}

    def pending_document_page_plans(self,project_id,*,limit=8):
        with self.connect() as connection:
            locked=self._lock(connection,project_id)
            return [{'id':row[0],'sha256':row[1]} for row in connection.execute('''SELECT c.checkpoint_id,c.body_sha256
                FROM m02_document_checkpoints c JOIN m02_document_dispatches d USING(project_id,dispatch_id)
                JOIN m02_collection_heads h ON h.project_id=d.project_id AND h.active_request_id=d.request_id AND h.active_request_version=d.request_version
                WHERE c.project_id=%s AND d.body->>'operation'='DOCUMENT_INVENTORY'
                AND NOT EXISTS(SELECT 1 FROM m02_document_page_plans p WHERE p.project_id=c.project_id AND p.inventory_checkpoint_id=c.checkpoint_id)
                ORDER BY c.checkpoint_id LIMIT %s''',(project_id,limit))]

    def append_document_unavailable(self,project_id,checkpoint_ref,*,route,reason,retained=False):
        with document_transaction(self, project_id, retained=retained) as connection:
            locked=self._lock(connection,project_id)
            retained=self._document_checkpoint_context(connection,project_id,checkpoint_ref['id']);intent=retained['dispatch']
            snapshot=self.document_snapshot(connection,intent,locked)
            if c.digest(retained['checkpoint'])!=checkpoint_ref['sha256']:c.fail('DOCUMENT_ROUTE_EVIDENCE_INVALID','Original scope checkpoint required.',409)
            source=snapshot['source']['work'];identity={'inputId':snapshot['input']['inputId'],'checkpointRef':checkpoint_ref,'route':route,'reason':reason}
            work={key:deepcopy(value) for key,value in source.items() if key not in {'workId','workDefinitionSha256','stage','parents','dependencyRefs','reason'}}
            work.update(workId=c.digest(identity),stage='UNAVAILABLE',materialClass='PDF',operation='collection',sourceWorkId=source['workId'],
                inputId=snapshot['input']['inputId'],physicalPage=retained['checkpoint']['physicalPage'],route=route,
                parents=[intent['workId']],dependencyRefs=[{'kind':'DOCUMENT_CHECKPOINT',**checkpoint_ref}],
                reason=reason,scope='PAGE',selectionIsEvidence=False)
            request=snapshot['request']
            if connection.execute('SELECT 1 FROM m02_work_items WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s',
                    (*scope(project_id,request),work['workId'])).fetchone():return {'workId':work['workId'],'replayed':True}
            self._append_document_plan(connection,project_id,request,[work],[None])
            return {'workId':work['workId'],'replayed':False}

    def finish_document(self,project_id,dispatch_id,*,verified_completion_ref,verified_stop_ref,accounting_ref,clock,retained=False):
        if not isinstance(verified_completion_ref,VerifiedDocumentCompletion):
            c.fail('DOCUMENT_COMPLETION_VERIFICATION_REQUIRED','Reopened immutable completion bytes required.',409)
        verified=verified_completion_ref;completion=verified.completion
        with document_transaction(self, project_id, retained=retained) as connection:
            locked=self._lock(connection,project_id)
            if locked[0]['status']!='READY':c.fail('RESTORE_NOT_READY','Restore quarantine fences historical settlement.',409)
            intent=self.execution_dispatch(connection,project_id,dispatch_id)
            if not intent or intent.get('kind')!='DOCUMENT':c.fail('DOCUMENT_DISPATCH_REQUIRED','Exact document dispatch required.',409)
            request=self._request(connection,project_id,intent['requestId'],intent['requestVersion'])
            prior=self.execution_result(connection,project_id,dispatch_id)
            row,plan=self._work(connection,project_id,request,intent['workId'])
            auth=connection.execute('SELECT body,body_sha256 FROM m02_document_authorities WHERE project_id=%s AND authority_id=%s',
                (project_id,intent['authorityRef']['id'])).fetchone()
            manifest=connection.execute('SELECT body,body_sha256 FROM m02_document_compositions WHERE project_id=%s AND composition_sha256=%s',
                (project_id,intent['documentCompositionRef']['sha256'])).fetchone()
            authority=checked(*auth);composition=checked(*manifest)
            validate_document_completion(completion,dispatch=intent,authority=authority,composition=composition)
            stop,stop_ref=self.document_ledger._retained_stop(connection,project_id,intent['reservationId'],verified_stop_ref)
            completion_hash=c.digest(completion);result_hash=c.digest(completion['result']) if completion['result'] is not None else None
            if c.digest(json.loads(verified.canonical_body))!=completion_hash:
                c.fail('DOCUMENT_COMPLETION_BYTES_CHANGED','Canonical retained completion changed.',503)
            connection.execute('''INSERT INTO m02_document_completions(project_id,dispatch_id,completion_sha256,run_id,installation_id,
                broker_receipt_sha256,result_sha256,completion_blob_ref,body,body_sha256,canonical_body,canonical_result)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING''',
                (project_id,dispatch_id,completion_hash,stop['runId'],stop['installationId'],stop['brokerReceiptSha256'],result_hash,
                 Jsonb(verified.blob_ref),Jsonb(completion),completion_hash,verified.canonical_body,
                 json.dumps(completion['result'],sort_keys=True,ensure_ascii=False,separators=(',',':'),allow_nan=False) if completion['result'] is not None else None))
            settlement=None
            if accounting_ref is not None:
                accounting_body=accounting_ref
                ah=c.digest(accounting_body)
                if (accounting_body.get('projectId')!=project_id or accounting_body.get('dispatchId')!=dispatch_id
                        or accounting_body.get('runId')!=stop['runId'] or accounting_body.get('terminalReceiptSha256')!=stop['brokerReceiptSha256']):
                    c.fail('DOCUMENT_ACCOUNTING_MISMATCH','Parent accounting must bind exact original run/stop.',409)
                connection.execute('''INSERT INTO m02_document_accounting(project_id,dispatch_id,accounting_sha256,body,body_sha256)
                    VALUES(%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING''',(project_id,dispatch_id,ah,Jsonb(accounting_body),ah))
                settlement=self.document_ledger.settle_document(connection,project_id,request,reservation_id=intent['reservationId'],closure=verified_stop_ref,
                    actual=accounting_body['actual'],completion_ref={'id':dispatch_id,'sha256':completion_hash},accounting_ref={'id':dispatch_id,'sha256':ah})
            if prior:return prior
            reasons=[];snapshot=None
            try:
                snapshot=self.document_snapshot(connection,intent,locked,
                    **({'purpose': 'PUBLICATION'} if retained else {}))
                if verified.snapshot_sha256!=c.digest(snapshot):c.fail('DOCUMENT_SOURCE_CHANGED','Authority changed during unlocked output verification.',409)
                if (row[1]!='RUNNING' or row[3]!=intent['assignmentGeneration'] or row[6] is not True
                        or str(row[7])!=intent['attemptId'] or row[8]!=intent['workerIdentity']):
                    c.fail('ASSIGNMENT_CHANGED','Document result belongs to a fenced assignment.',409)
                if clock['bootId']!=intent['hostBootId'] or clock['monotonicMilliseconds']>=intent['attemptDeadlineMonotonicMilliseconds']:
                    c.fail('ATTEMPT_DEADLINE_EXCEEDED','Original document deadline passed.',409)
            except c.CollectionError as error:
                if error.status>=500:raise
                reasons.append(error.code)
            if settlement is None:reasons.append('DOCUMENT_ACCOUNTING_UNKNOWN')
            elif settlement.get('limitExceeded'):reasons.append('RESOURCE_OVERRUN_RECONCILIATION_REQUIRED')
            if completion['result'] is None:reasons.append('DOCUMENT_RESULT_UNAVAILABLE')
            elif completion['result']['executionOutcome'] not in ('SUCCESS','PARTIAL'):reasons.append('DOCUMENT_RESULT_UNREADABLE')
            admitted=not reasons;checkpoint=None
            context=self._document_context(connection,project_id,request,intent['workId'])
            if admitted:
                result=completion['result'];rr={'id':result_hash,'sha256':result_hash}
                inventory=snapshot['inventory']
                checkpoint={'format':'M02_DOCUMENT_CHECKPOINT_V1','checkpointId':'0'*64,
                    'dispatchRef':{'dispatchId':dispatch_id,'sha256':c.digest(intent)},'jobSha256':intent['jobSha256'],
                    'captureRef':intent['job']['captureRef'],'inputBlob':intent['job']['inputBlob'],'authorityRef':intent['authorityRef'],
                    'inventoryRef':({'id':c.digest(inventory['completion']['result']),'sha256':c.digest(inventory['completion']['result'])} if inventory else rr),
                    'pagePlanRef':({'id':context['pagePlanId'],'sha256':context['pagePlanId']} if context['pagePlanId'] else None),
                    'physicalPage':context['physicalPage'],'route':context['route'],'compositionRef':intent['documentCompositionRef'],
                    'resultRef':rr,'dependencies':intent['job']['dependencyRefs'],'coverage':result.get('coverage'),
                    'resourceSettlementRef':{'id':intent['reservationId']+':'+str(settlement['sequence']),'sha256':settlement['sha256']}}
                checkpoint['checkpointId']=checkpoint_identity(checkpoint,authority=authority)
                validate_document_checkpoint(checkpoint,dispatch=intent,authority=authority,composition=composition,completion=completion,
                    inventory_result=inventory['completion']['result'] if inventory else None,inventory_job=inventory['dispatch']['job'] if inventory else None,
                    inventory_authority=inventory['authority'] if inventory else None,inventory_composition=inventory['composition'] if inventory else None)
                cid=checkpoint['checkpointId']
                old=connection.execute('SELECT body,body_sha256 FROM m02_document_checkpoints WHERE project_id=%s AND checkpoint_id=%s',(project_id,cid)).fetchone()
                if old and checked(*old)!=checkpoint:
                    admitted=False;reasons.append('DOCUMENT_CHECKPOINT_IDENTITY_CONFLICT');checkpoint=None
                else:
                    connection.execute('''INSERT INTO m02_document_checkpoints(project_id,checkpoint_id,dispatch_id,reservation_id,input_id,completion_sha256,
                        result_sha256,settlement_sequence,inventory_checkpoint_id,page_plan_id,body,body_sha256) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        ON CONFLICT DO NOTHING''',(project_id,cid,dispatch_id,intent['reservationId'],context['inputId'],completion_hash,result_hash,settlement['sequence'],
                        context['inventoryCheckpointId'],context['pagePlanId'],Jsonb(checkpoint),c.digest(checkpoint)))
                    for row_id in row[0]['rowIds']:
                        link={'format':'M02_DOCUMENT_CHECKPOINT_ROW_V1','projectId':project_id,'requestId':request['requestId'],
                            'requestVersion':request['requestVersion'],'workId':intent['workId'],'rowId':row_id,'checkpointId':cid,'authorityId':intent['authorityRef']['id']}
                        connection.execute('''INSERT INTO m02_document_checkpoint_rows(project_id,attachment_id,request_id,request_version,work_id,row_id,
                            checkpoint_id,authority_id,body,body_sha256) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING''',
                            (project_id,c.digest(link),request['requestId'],request['requestVersion'],intent['workId'],row_id,cid,intent['authorityRef']['id'],Jsonb(link),c.digest(link)))
            body={'format':'M02_DOCUMENT_DISPATCH_RESULT_V1','projectId':project_id,'dispatchId':dispatch_id,'completionSha256':completion_hash,
                'admitted':admitted,'reasonCode':reasons[0] if reasons else 'DOCUMENT_CHECKPOINT_RETAINED','reasonCodes':reasons,
                'checkpointRef':({'id':checkpoint['checkpointId'],'sha256':c.digest(checkpoint)} if checkpoint else None),'historical':not admitted}
            connection.execute('''INSERT INTO m02_document_dispatch_results(project_id,dispatch_id,completion_sha256,admitted,reason_code,body,body_sha256)
                VALUES(%s,%s,%s,%s,%s,%s,%s)''',(project_id,dispatch_id,completion_hash,admitted,body['reasonCode'],Jsonb(body),c.digest(body)))
            connection.execute('''UPDATE m02_work_items SET state=%s,reason=%s,lease_expires_at=NULL,revision=revision+1
                WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s AND state='RUNNING' AND assignment_generation=%s''',
                ('SUCCEEDED' if admitted else 'RECONCILIATION_REQUIRED',body['reasonCode'],*scope(project_id,request),intent['workId'],intent['assignmentGeneration']))
            self._event(connection,project_id,request,'DOCUMENT_RESULT',{'dispatchId':dispatch_id,'admitted':admitted,'reasonCodes':reasons},work_id=intent['workId'])
            return body

    def finalize_expired_retained(self, intent, pending):
        return self.record_document_unknown(intent['projectId'], intent['dispatchId'],
            'RETAINED_COMMAND_OUTCOME_UNKNOWN', retained_deadline=(intent, pending))

    def record_document_unknown(self,project_id,dispatch_id,reason='DOCUMENT_OUTCOME_UNKNOWN', *,
                                retained_deadline=None):
        with self.connect() as connection:
            locked=self._lock(connection,project_id)
            if locked[0]['status']!='READY':c.fail('RESTORE_NOT_READY','Restore quarantine fences reconciliation.',409)
            old=self.execution_result(connection,project_id,dispatch_id)
            if old:return old
            intent=self.execution_dispatch(connection,project_id,dispatch_id)
            if not intent or intent.get('kind')!='DOCUMENT':c.fail('DOCUMENT_DISPATCH_REQUIRED','Exact typed dispatch required.',409)
            reason_codes = [reason]
            work_reason = reason
            if retained_deadline is not None:
                expected, pending = retained_deadline
                request = self._request(connection, project_id, intent['requestId'], intent['requestVersion'])
                if (intent != expected or request.get('executionMode') != RETAINED_MODE
                        or not intent['job'].get('retainedBasisRef')):
                    c.fail('DOCUMENT_DISPATCH_CHANGED', 'Exact retained dispatch required for deadline finalization.', 409)
                if datetime.fromisoformat(locked[4]) < datetime_deadline(request):
                    return None
                if not pending or pending.get('verb') not in {'PREPARE', 'UPLOAD_CHUNK', 'SEAL_INPUT', 'RELEASE'}:
                    return None
                installation = pending['installationId']
                # Receipt import uses the same lock. Verify the command and receipt
                # absence in the same transaction as the immutable UNKNOWN write.
                connection.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',
                                   ('M02_DOCUMENT_BROKER:' + installation,))
                row = connection.execute('''SELECT c.body,c.body_sha256 FROM m02_document_broker_commands c
                    LEFT JOIN m02_document_broker_receipts r USING(installation_id,command_id)
                    WHERE c.installation_id=%s AND c.command_id=%s AND c.project_id=%s AND c.dispatch_id=%s
                        AND c.run_id=%s AND r.command_id IS NULL''',
                    (installation, pending['commandId'], project_id, dispatch_id, pending['runId'])).fetchone()
                if row != (pending, c.digest(pending)):
                    return None
                reason_codes.insert(0, 'REQUEST_DEADLINE_EXCEEDED')
                work_reason = 'RETAINED_COMMAND_OUTCOME_UNKNOWN_STOP_BLOCKED'
            body={'format':'M02_DOCUMENT_DISPATCH_RESULT_V1','projectId':project_id,'dispatchId':dispatch_id,'completionSha256':None,
                'admitted':False,'reasonCode':reason,'reasonCodes':reason_codes,'checkpointRef':None,'historical':True}
            connection.execute('''INSERT INTO m02_document_dispatch_results(project_id,dispatch_id,completion_sha256,admitted,reason_code,body,body_sha256)
                VALUES(%s,%s,NULL,false,%s,%s,%s)''',(project_id,dispatch_id,reason,Jsonb(body),c.digest(body)))
            connection.execute('''UPDATE m02_work_items SET state='RECONCILIATION_REQUIRED',reason=%s,
                assignment_generation=assignment_generation+1,lease_expires_at=NULL,revision=revision+1
                WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s
                AND state='RUNNING' AND assignment_generation=%s AND attempt_id=%s AND worker_identity=%s''',
                (work_reason,project_id,intent['requestId'],intent['requestVersion'],intent['workId'],intent['assignmentGeneration'],intent['attemptId'],intent['workerIdentity']))
            return body

    def settle_recovered_document(self,project_id,dispatch_id,*,completion_ref,stop_ref,accounting_ref,clock):
        """Historical accounting cannot promote an immutable UNKNOWN outcome."""
        self.record_document_unknown(project_id,dispatch_id,'DOCUMENT_RECOVERED_HISTORICAL_ONLY')
        return self.finish_document(project_id,dispatch_id,verified_completion_ref=completion_ref,
            verified_stop_ref=stop_ref,accounting_ref=accounting_ref,clock=clock)

    def recover_document_context(self,intent):
        """Historical immutable context only; no authority to release a child."""
        project=intent['projectId']
        with document_transaction(self, intent['projectId'], retained='retainedBasisRef' in intent['job']) as connection:
            locked=self._lock(connection,project)
            if locked[0]['status']!='READY':c.fail('RESTORE_NOT_READY','Restore fences document recovery.',409)
            if self.execution_dispatch(connection,project,intent['dispatchId'])!=intent:c.fail('DOCUMENT_DISPATCH_CHANGED','Exact dispatch required.',409)
            request=self._request(connection,project,intent['requestId'],intent['requestVersion'])
            ctx=self._document_context(connection,project,request,intent['workId']);inp=self._document_input(connection,project,ctx['inputId'])
            auth=connection.execute('SELECT body,body_sha256 FROM m02_document_authorities WHERE project_id=%s AND authority_id=%s',(project,intent['authorityRef']['id'])).fetchone()
            comp=connection.execute('SELECT body,body_sha256 FROM m02_document_compositions WHERE project_id=%s AND composition_sha256=%s',(project,intent['documentCompositionRef']['sha256'])).fetchone()
            inventory=self._document_checkpoint_context(connection,project,ctx['inventoryCheckpointId']) if ctx['inventoryCheckpointId'] else None
            return {'intent':intent,'request':request,'authority':checked(*auth),'composition':checked(*comp),'input':inp,'inputRef':inp['inputBlob'],
                'accessDomain':inp['accessDomain'],'inventoryBundle':c.bounded_json(build_document_inventory_input(inventory['dispatch']['job'],inventory['completion']['result'])) if inventory else None}

    def document_package_snapshot(self,connection,project_id,request,locked,*,purpose='PUBLICATION'):
        if request.get('executionMode')!='HTTP_DOCUMENT_V2':return None
        names=('inputs','authorities','compositions','pagePlans','dispatches','completions','checkpoints','checkpointRows','settlements','stops')
        groups={name:{} for name in names}
        links=connection.execute('''SELECT attachment_id,body,body_sha256 FROM m02_document_checkpoint_rows
            WHERE project_id=%s AND request_id=%s AND request_version=%s ORDER BY attachment_id''',scope(project_id,request)).fetchall()
        if not links:return None
        def simple(name,table,column,identity):
            row=connection.execute(f'SELECT body,body_sha256 FROM {table} WHERE project_id=%s AND {column}=%s',(project_id,identity)).fetchone()
            if not row:c.fail('DOCUMENT_PACKAGE_CLOSURE_MISSING','Retained document publication closure required.',503)
            body=checked(*row,'CORRUPT_DOCUMENT_PACKAGE')
            groups[name][str(identity)]=record(identity,body)
            return body
        def checkpoint(identity):
            if identity in groups['checkpoints']:return
            retained=self._document_checkpoint_context(connection,project_id,identity);intent=retained['dispatch']
            snap=self.document_snapshot(connection,intent,locked,purpose=purpose)
            inp=snap['input'];ctx=snap['context'];body=retained['checkpoint']
            # Current gate above reopens full source/cache/grants/restore and
            # producer closure. Completed work remains scoped to its consumers.
            groups['checkpoints'][identity]=record(identity,body,inputId=retained['inputId'],dispatchId=intent['dispatchId'],
                inventoryCheckpointId=retained['inventoryCheckpointId'],pagePlanId=retained['pagePlanId'])
            groups['inputs'][inp['inputId']]=record(inp['inputId'],inp)
            groups['dispatches'][intent['dispatchId']]=record(intent['dispatchId'],intent)
            groups['authorities'][intent['authorityRef']['id']]=record(intent['authorityRef']['id'],retained['authority'])
            groups['compositions'][intent['documentCompositionRef']['sha256']]=record(intent['documentCompositionRef']['sha256'],retained['composition'])
            groups['completions'][intent['dispatchId']]=record(intent['dispatchId'],retained['completion'],
                completionBlobRef=retained['completionBlobRef'],accessDomain=inp['accessDomain'])
            if ctx['pagePlanId']:simple('pagePlans','m02_document_page_plans','page_plan_id',ctx['pagePlanId'])
            if ctx['inventoryCheckpointId']:checkpoint(ctx['inventoryCheckpointId'])
            event=connection.execute('''SELECT body,body_sha256 FROM m02_document_resource_events
                WHERE project_id=%s AND reservation_id=%s AND sequence=%s''',
                (project_id,intent['reservationId'],int(body['resourceSettlementRef']['id'].rsplit(':',1)[1]))).fetchone()
            if not event:c.fail('DOCUMENT_PACKAGE_SETTLEMENT_MISSING','Retained exact settlement required.',503)
            ev=checked(*event,'CORRUPT_DOCUMENT_SETTLEMENT');groups['settlements'][body['resourceSettlementRef']['id']]=record(body['resourceSettlementRef']['id'],ev)
            accounting_ref=ev['data']['accountingRef']
            account=connection.execute('SELECT body,body_sha256 FROM m02_document_accounting WHERE project_id=%s AND dispatch_id=%s AND accounting_sha256=%s',
                (project_id,intent['dispatchId'],accounting_ref['sha256'])).fetchone()
            if (not account or checked(*account,'CORRUPT_DOCUMENT_ACCOUNTING') is None
                    or account[0].get('actual')!=ev['data']['actual'] or account[0].get('clockContinuity')!='SAME_BOOT_MONOTONIC'):
                c.fail('DOCUMENT_PACKAGE_ACCOUNTING_MISSING','Known original-clock parent accounting required.',503)
            stop=simple('stops','m02_document_physical_stops','reservation_id',intent['reservationId'])
            if account[0].get('terminalReceiptSha256')!=stop['brokerReceiptSha256']:
                c.fail('DOCUMENT_PACKAGE_ACCOUNTING_MISMATCH','Accounting/physical stop closure differs.',503)
        for identity,body,sha in links:
            checked(body,sha,'CORRUPT_DOCUMENT_CHECKPOINT_ROW');checkpoint(body['checkpointId'])
            row,_=self._work(connection,project_id,request,body['workId'])
            if body['rowId'] not in row[0]['rowIds']:c.fail('DOCUMENT_PACKAGE_ROW_CHANGED','Checkpoint consumer is no longer retained.',409)
            groups['checkpointRows'][identity]=record(identity,body)
        for identity,body,sha in connection.execute('''SELECT page_plan_id,body,body_sha256 FROM m02_document_page_plans
            WHERE project_id=%s ORDER BY page_plan_id''',(project_id,)).fetchall():
            if body.get('inputId') in groups['inputs'] and body.get('inventoryCheckpointId') in groups['checkpoints']:
                checked(body,sha,'CORRUPT_DOCUMENT_PAGE_PLAN')
                groups['pagePlans'][identity]=record(identity,body)
        return {'format':'M02_DOCUMENT_PACKAGE_SNAPSHOT_V1','requestFingerprint':request['fingerprint'],
                **{name:[groups[name][identity] for identity in sorted(groups[name])] for name in names}}

    def attach_document_descendants(self,connection,project_id,request,plan,source,row_id,*,clock):
        descendants=connection.execute('''SELECT w.work_id,w.body FROM m02_document_work_contexts c
            JOIN m02_document_inputs i USING(project_id,input_id)
            JOIN m02_work_items w ON w.project_id=c.project_id AND w.request_id=c.request_id
                AND w.request_version=c.request_version AND w.work_id=c.work_id
            WHERE c.project_id=%s AND c.request_id=%s AND c.request_version=%s AND i.source_work_id=%s ORDER BY w.work_id''',
            (*scope(project_id,request),source['workId'])).fetchall()
        if not descendants:return
        if clock is None:c.fail('DISCOVERY_CLOCK_REQUIRED','Document descendant attribution requires original trusted clock.',409)
        locked=self._lock(connection,project_id)
        self._basis(connection,project_id,request,locked,{**source,'rowIds':[row_id]})
        for work_id,body in descendants:
            # Every old attempt is attributed in full, including stopped or
            # UNKNOWN attempts. Physical occupancy is counted only once.
            for (rid,) in connection.execute('SELECT reservation_id FROM m02_document_dispatches WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s ORDER BY reservation_id',
                    (*scope(project_id,request),work_id)).fetchall():
                self.document_ledger.attach_document_row(connection,project_id,request,reservation_id=str(rid),row_id=row_id,clock=clock)
            entry=plan.setdefault('documentBindingsByWorkId',{}).setdefault(work_id,{'rowIds':[]})
            entry['rowIds']=sorted(set(entry['rowIds'])|set(body['rowIds'])|{row_id})
            connection.execute('INSERT INTO m02_http_work_bindings(project_id,request_id,request_version,work_id,row_id) VALUES(%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING',
                (*scope(project_id,request),work_id,row_id))
            for cid,aid in connection.execute('''SELECT c.checkpoint_id,d.authority_id FROM m02_document_checkpoints c
                JOIN m02_document_dispatches d USING(project_id,dispatch_id)
                JOIN m02_document_dispatch_results x USING(project_id,dispatch_id)
                WHERE c.project_id=%s AND d.request_id=%s AND d.request_version=%s AND d.work_id=%s AND x.admitted''',
                (*scope(project_id,request),work_id)).fetchall():
                link={'format':'M02_DOCUMENT_CHECKPOINT_ROW_V1','projectId':project_id,'requestId':request['requestId'],
                    'requestVersion':request['requestVersion'],'workId':work_id,'rowId':row_id,'checkpointId':cid,'authorityId':aid}
                connection.execute('''INSERT INTO m02_document_checkpoint_rows(project_id,attachment_id,request_id,request_version,work_id,row_id,
                    checkpoint_id,authority_id,body,body_sha256) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING''',
                    (project_id,c.digest(link),request['requestId'],request['requestVersion'],work_id,row_id,cid,aid,Jsonb(link),c.digest(link)))
