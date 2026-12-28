"""Admission of local retained PDFs to the existing document ledger."""

import re
from uuid import NAMESPACE_URL, uuid5

from psycopg.types.json import Jsonb

from . import contracts as c
from .discovery_store import checked, scope
from .document_execution_model import VerifiedDocumentInput
from .document_runtime_contract import retained_basis_ref
from .retained_document_profile import enabled_document_profile, load_document_profiles
from .retained_document_source import (checked_basis, input_basis, scope_snapshot, source_candidate,
    require_retained_document_rows, retained_scope_guard, document_transaction, MODE)


class RetainedDocumentStore:
    def _retained_document_candidates(self, connection, project, request, locked, *, after, limit):
        from .contracts import CollectionError

        try:
            admitted = retained_scope_guard(self, connection, project, request, locked)
            retained = scope_snapshot(connection, project, request, self.runtime_context_settings,
                                      restore_generation=locked[0]['restoreGeneration'])
            profiles = enabled_document_profile(connection, project)
        except CollectionError as error:
            if error.status >= 500:
                raise
            return {'candidates': [], 'cursor': None, 'exhausted': True, 'reasonCode': error.code}
        bound = set(connection.execute('''SELECT capture_id::text FROM m02_retained_document_inputs
            WHERE (project_id,request_id,request_version)=(%s,%s,%s)''', scope(project, request)).fetchall())
        pending = sorted(material['captureId'] for material in retained['package']['content']['materials']
                         if material['materialClass'] == 'PDF' and (material['captureId'],) not in bound
                         and (after is None or material['captureId'] > after))
        candidates = []
        incomplete = []
        for capture_id in pending[:limit]:
            try:
                source = source_candidate(connection, project, request, retained, capture_id, profiles, locked, store=self)
                require_retained_document_rows(connection, project, request, source['rowIds'], admitted)
            except CollectionError as error:
                incomplete.append({'captureId': capture_id, 'reasonCode': error.code})
                continue
            except KeyError:
                incomplete.append({'captureId': capture_id, 'reasonCode': 'RETAINED_DOCUMENT_CANDIDATE_INVALID'})
                continue
            candidates.append({'request': request, 'source': source, 'captureId': capture_id,
                               'snapshotSha256': c.digest(source), 'cursor': capture_id})
        return {'candidates': candidates, 'cursor': pending[min(limit, len(pending))-1] if pending else None,
                'exhausted': len(pending) <= limit, 'incomplete': incomplete, 'request': request}

    def record_retained_document_hold(self, project, request, capture_id, reason):
        from .retained_successor_metadata import _valid_package

        if not isinstance(reason, str) or re.fullmatch(r'[A-Z][A-Z0-9_]{0,99}', reason) is None:
            c.fail('RETAINED_DOCUMENT_HOLD_REASON_INVALID', 'A typed document diagnostic is required.', 409)
        with document_transaction(self, project, retained=True) as connection:
            locked = self._lock(connection, project)
            if locked[0].get('status') != 'READY':
                c.fail('RESTORE_NOT_READY', 'Restore quarantine fences diagnostic writes.', 409)
            pinned = self._request(connection, project, request['requestId'], request['requestVersion'])
            if (pinned != request or request.get('executionMode') != MODE
                    or (locked[3]['requestId'], locked[3]['requestVersion']) != (request['requestId'], request['requestVersion'])):
                c.fail('REQUEST_SUPERSEDED', 'Technical HOLD requires the exact active retained request.', 409)
            row = connection.execute('''SELECT s.body,s.body_sha256,p.body,p.fingerprint,p.content_sha256,c.body,c.body_sha256
                FROM m02_retained_successors s JOIN m02_package_revisions p
                  ON (p.project_id,p.request_id,p.request_version,p.package_id,p.revision)=
                     (s.project_id,s.request_id,s.request_version,s.package_id,s.package_revision)
                JOIN m02_http_captures c ON (c.project_id,c.request_id,c.request_version)=
                     (s.project_id,s.predecessor_request_id,s.predecessor_request_version)
                WHERE (s.project_id,s.request_id,s.request_version)=(%s,%s,%s) AND c.capture_id=%s''',
                (*scope(project, request), capture_id)).fetchone()
            if not row:
                c.fail('RETAINED_DOCUMENT_SOURCE_UNAVAILABLE', 'Exact historical PDF for HOLD is missing.', 409)
            lineage = checked(row[0], row[1], 'CORRUPT_RETAINED_SUCCESSOR')
            package = row[2]
            capture = checked(row[5], row[6], 'CORRUPT_CAPTURE')
            if (not _valid_package(package, row[3], row[4], request, project)
                    or lineage.get('successorPackageRef', {}).get('fingerprint') != row[3]
                    or capture.get('responseId') != capture_id
                    or not any(m['captureId'] == capture_id and m['materialClass'] == 'PDF'
                               for m in package['content']['materials'])):
                c.fail('RETAINED_DOCUMENT_SOURCE_UNAVAILABLE', 'HOLD must identify a PDF in the sealed retained package.', 409)
            # Read the immutable installation record for identity only. A HOLD may
            # report an expired or revoked authorization; it never activates one.
            from .retained_processing_core import _capture_ref, _load
            receipt = _load(connection, project, lineage['authorizationRef'], locked[0])
            if (c.digest(receipt['members']) != lineage['captureRefsSha256']
                    or _capture_ref(capture, row[6]) not in receipt['members']):
                c.fail('RETAINED_DOCUMENT_SOURCE_UNAVAILABLE', 'HOLD capture differs from retained lineage.', 409)
            row_ids = sorted(row['rowId'] for row in package['content']['rows'] if capture_id in row['captureIds'])
            if not row_ids:
                c.fail('RETAINED_DOCUMENT_SOURCE_UNAVAILABLE', 'The retained PDF has no exact package rows.', 409)
            body = {'format': 'M02_RETAINED_DOCUMENT_HOLD_V1', 'state': 'HOLD', 'reasonCode': reason,
                    'captureId': capture_id, 'captureSha256': row[6], 'rowIds': row_ids,
                    'successorSha256': row[1], 'packageRef': lineage['successorPackageRef'],
                    'authorizationRef': lineage['authorizationRef']}
            # This is diagnostic only. No new admission or authorization is asserted.
            event_id = str(uuid5(NAMESPACE_URL, 'M02_RETAINED_DOCUMENT_HOLD:' + c.digest({
                'project': project, 'requestFingerprint': request['fingerprint'], 'hold': body})))
            self._event(connection, project, request, 'RETAINED_DOCUMENT_INPUT_HOLD', body, event_id=event_id)
            return {'captureId': capture_id, 'reasonCode': reason, 'eventId': event_id}

    def _append_retained_document_work(self, connection, project, request, candidate, verification,
                                       composition_manifest, locked, comp):
        if not isinstance(verification, VerifiedDocumentInput):
            c.fail('DOCUMENT_INPUT_VERIFICATION_REQUIRED', 'Exact PROCESS verification required.', 409)
        admitted = retained_scope_guard(self, connection, project, request, locked)
        retained = scope_snapshot(connection, project, request, self.runtime_context_settings,
                                  restore_generation=locked[0]['restoreGeneration'])
        profiles = enabled_document_profile(connection, project)
        source = source_candidate(connection, project, request, retained, candidate['captureId'], profiles, locked, store=self)
        require_retained_document_rows(connection, project, request, source['rowIds'], admitted)
        if c.digest(source) != candidate['snapshotSha256'] or verification.snapshot_sha256 != candidate['snapshotSha256']:
            c.fail('DOCUMENT_SOURCE_CHANGED', 'Retained basis changed during verification.', 409)
        if profiles['bodies']['EXECUTOR']['documentCompositions'].get('NATIVE_TEXT_V1') != composition_manifest:
            c.fail('DOCUMENT_COMPOSITION_CHANGED', 'The exact PROCESS composition must be installed.', 409)
        cap = source['capture']
        capture_ref = {'captureId': cap['captureId'], 'sha256': cap['sha256']}
        blob = cap['body']['rawBlob']
        receipt = verification.receipt
        if receipt.get('captureRef') != capture_ref or receipt.get('inputBlob') != blob:
            c.fail('DOCUMENT_INPUT_VERIFICATION_REQUIRED', 'Verifier must bind the exact original PROCESS bytes.', 409)
        comp_ref = {'id': comp['id'], 'sha256': comp['sha256']}
        work_id = c.digest({'format': 'M02_RETAINED_DOCUMENT_INVENTORY_ID_V1',
                            'requestFingerprint': request['fingerprint'], 'captureRef': capture_ref,
                            'compositionRef': comp_ref})
        identity = {'requestFingerprint': request['fingerprint'], 'sourceWorkId': work_id,
                    'captureRef': capture_ref, 'materialUseRef': None, 'inputBlob': blob}
        input_id = c.digest(identity)
        verification_id = c.digest(receipt)
        prior = connection.execute('SELECT body,body_sha256 FROM m02_document_inputs WHERE project_id=%s AND input_id=%s',
                                   (project, input_id)).fetchone()
        if prior:
            body = checked(*prior)
            checked_basis(connection, project, request, source, body)
            return {'input': body, 'replayed': True}
        basis = input_basis(source, input_id, work_id, verification_id)
        input_body = {'format': 'M02_DOCUMENT_INPUT_V1', 'projectId': project, 'inputId': input_id,
                      'requestId': request['requestId'], 'requestVersion': request['requestVersion'],
                      **identity, 'verificationId': verification_id, 'originalCapturedAt': cap['body']['acquiredAt'],
                      'accessDomain': cap['accessDomain'], 'reuseBasis': c.bounded_json(retained_basis_ref(basis)),
                      'sourceSnapshotSha256': candidate['snapshotSha256'], 'representationKey': None,
                      'currentCachePolicy': None}
        work = {
            'workId': work_id, 'sourceWorkId': work_id, 'inputId': input_id, 'rowIds': source['rowIds'],
            'rowId': source['rowIds'][0], 'stage': 'DOCUMENT_INVENTORY', 'materialClass': 'PDF',
            'operation': 'collection', 'physicalPage': None, 'route': None, 'inventoryCheckpointId': None,
            'pagePlanId': None, 'compositionRef': comp_ref, 'parents': [], 'dependencyRefs': [],
            'reason': 'DOCUMENT_INPUT_VERIFIED',
        }
        context = {'inputId': input_id, 'inventoryCheckpointId': None, 'pagePlanId': None,
                   'operation': 'DOCUMENT_INVENTORY', 'physicalPage': None, 'route': None}
        plan_ref = self._append_document_plan(connection, project, request, [work], [None])
        connection.execute('''INSERT INTO m02_document_compositions(project_id,composition_sha256,body,body_sha256)
            VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING''',
            (project, c.digest(composition_manifest), Jsonb(composition_manifest), c.digest(composition_manifest)))
        connection.execute('''INSERT INTO m02_document_input_verifications(project_id,verification_id,capture_id,body,body_sha256)
            VALUES(%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING''',
            (project, verification_id, cap['captureId'], Jsonb(receipt), verification_id))
        connection.execute('''INSERT INTO m02_document_inputs(project_id,input_id,request_id,request_version,source_work_id,
            capture_id,material_use_id,verification_id,body,body_sha256)
            VALUES(%s,%s,%s,%s,%s,%s,NULL,%s,%s,%s)''',
            (project, input_id, request['requestId'], request['requestVersion'], work_id, cap['captureId'],
             verification_id, Jsonb(input_body), c.digest(input_body)))
        connection.execute('''INSERT INTO m02_retained_document_inputs(project_id,input_id,request_id,request_version,
            capture_id,capture_sha256,blob_sha256,authorization_id,body,body_sha256)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
            (project, input_id, request['requestId'], request['requestVersion'], cap['captureId'],
             cap['sha256'], blob['sha256'], basis['authorizationId'], Jsonb(basis), c.digest(basis)))
        self._insert_document_context(connection, project, request, work, context)
        self._event(connection, project, request, 'DOCUMENT_INPUT_ADMITTED', {'inputId': input_id}, work_id=work_id)
        return {'input': input_body, 'work': work, 'planRef': plan_ref, 'replayed': False}

    def _current_retained_document_source(self, connection, project, request, work, document_input, locked, *,
                                          purpose, scan_memo=None):
        admitted = retained_scope_guard(self, connection, project, request, locked, purpose=purpose)
        require_retained_document_rows(connection, project, request, work['rowIds'], admitted)
        retained = scope_snapshot(connection, project, request, self.runtime_context_settings,
                                  scan_memo=scan_memo, restore_generation=locked[0]['restoreGeneration'])
        pin = connection.execute('''SELECT body,body_sha256 FROM m02_retained_document_inputs
            WHERE (project_id,request_id,request_version,input_id)=(%s,%s,%s,%s)''',
            (*scope(project, request), document_input['inputId'])).fetchone()
        if not pin:
            c.fail('RETAINED_DOCUMENT_BASIS_REQUIRED', 'Exact retained document basis is missing.', 409)
        basis = checked(*pin, 'CORRUPT_RETAINED_DOCUMENT_BASIS')
        profiles = load_document_profiles(connection, project, basis['documentResourceRef'], basis['documentExecutorRef'])
        source = source_candidate(connection, project, request, retained, basis['captureId'], profiles, locked, store=self)
        basis = checked_basis(connection, project, request, source, document_input)
        if work['rowIds'] != basis['rowIds'] or document_input['inputBlob'] != source['capture']['body']['rawBlob']:
            c.fail('RETAINED_DOCUMENT_BASIS_CHANGED', 'Document bytes and rows must match the installed basis.', 409)
        anchor, _ = self._work(connection, project, request, document_input['sourceWorkId'])
        anchor_work = anchor[0]
        if (anchor_work.get('stage') != 'DOCUMENT_INVENTORY' or anchor_work.get('inputId') != document_input['inputId']
                or anchor_work.get('rowIds') != basis['rowIds']):
            c.fail('RETAINED_DOCUMENT_BASIS_CHANGED', 'Inventory anchor differs from the retained input.', 409)
        source.update(retainedBasis=basis, reuseBasis=document_input['reuseBasis'], work=anchor_work)
        return source
