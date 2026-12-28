"""Capture-time grant proof for one current, sealed HTTP review snapshot."""
import json
from hashlib import sha256

from product_mvp.collection.blobs import BlobError, BlobRef, BlobStore
from product_mvp.collection.contracts import digest
from product_mvp.collection.historical_grant import validate_historical_grant
from product_mvp.collection.integrity import require_no_blob_integrity_fence
from product_mvp.collection.packages import blob_references, capture_projection, validate_capture

from .row_errors import NotFoundError


def _require(condition):
    if not condition:
        raise NotFoundError('REVIEW_CAPTURE_PROOF_INVALID', status=503)


def _verify_use(connection, request, use, original, current):
    """Only a pinned material use can attach an older capture to this work."""
    params = (request['projectId'], request['requestId'], request['requestVersion'], use['identity'])
    saved = connection.execute('''SELECT work_id,body,body_sha256 FROM m02_material_uses
        WHERE project_id=%s AND request_id=%s AND request_version=%s AND use_id=%s''', params).fetchone()
    _require(saved and saved[0] == use['workId'] and digest(saved[1]) == saved[2] == use['restrictedRef']['sha256'])
    decision = saved[1].get('decision', saved[1])
    _require(decision['priorCaptureRef']['captureId'] == use['priorCaptureId'] == original['captureId']
             and decision['priorCaptureRef']['sha256'] == original['responseRef']['sha256']
             and decision['newBody'] is use['newBody'] is False and decision['freshness'] == use['freshness']
             and decision['acquiredAt'] == use['acquiredAt'] == original['capture']['acquiredAt']
             and decision['verifiedBytesRef'] == (original['capture'].get('decodedBlob') or original['capture']['rawBlob']))
    if decision['disposition'] == 'USE_VALIDATED_PRIOR':
        validation = decision['validationRef']
        record = connection.execute('''SELECT work_id,body,body_sha256 FROM m02_representation_validations
            WHERE project_id=%s AND request_id=%s AND request_version=%s AND validation_id=%s''',
            (*params[:3], validation['validationId'])).fetchone()
        _require(record and record[0] == use['workId'] and validation['validationId'] == use['validationId']
                 and use['freshness'] == 'NETWORK_VALIDATED' and record[1]['priorCaptureRef'] == decision['priorCaptureRef']
                 and digest(record[1]) == record[2] == validation['sha256'])
        cid = record[1]['captureId']
        intent = record[1]['conditionalIntent']
        _require(current[cid]['capture']['status'] == 304 and current[cid]['capture']['rawBlob'] is None
                 and record[1]['representationKeySha256'] == decision['representationKeySha256'])
        dispatch_id = record[1]['dispatchId']
    else:
        cid = saved[1]['failedCaptureRef']['captureId']
        intent = saved[1].get('priorIntent') or saved[1]['conditionalIntent']
        _require(decision['disposition'] == 'STALE_PRIOR_ONLY' and use['freshness'] == 'STALE_UNCERTAIN'
                 and current[cid]['capture']['status'] not in (200, 304)
                 and saved[1]['failedCaptureRef']['sha256'] == current[cid]['responseRef']['sha256'])
        dispatch_id = saved[1]['dispatchId']
    _require(current[cid]['workId'] == use['workId'] and intent['priorCaptureRef'] == decision['priorCaptureRef'])
    return cid, (dispatch_id, intent, original['capture']['grantBindingSha256'], decision)


def _match_revalidation(proof, dispatch):
    did, intent, grant_sha, decision = proof
    conditional = dispatch.get('conditionalRevalidation')
    if decision['disposition'] == 'STALE_PRIOR_ONLY':
        conditional = dispatch.get('stalePriorIntent') or conditional
    else:
        _require(decision['currentGrantRefs'] == [dispatch['access']])
    _require(did == dispatch['dispatchId'] and conditional == intent and digest(dispatch['access']) == grant_sha)


def _published_refs(connection, project, package):
    """The document completion also pins derivatives not in the public projection."""
    content = package['content']
    derivatives = []
    for material in content['materials']:
        for evidence in material.get('documentEvidence', ()):
            ref = evidence['completionRef']
            saved = connection.execute('''SELECT canonical_body,body_sha256,completion_blob_ref
                FROM m02_document_completions WHERE project_id=%s AND dispatch_id=%s AND completion_sha256=%s''',
                (project, ref['id'], ref['sha256'])).fetchone()
            _require(saved and saved[2] == evidence['completionBlobRef'])
            body = json.loads(saved[0])
            _require(digest(body) == saved[1] == ref['sha256'] == saved[2]['sha256'])
            if body['resultKind'] == 'PAGE' and body['result'] is not None:
                derivatives.extend(item['blob'] for item in body['result']['derivatives'])
    refs = blob_references([content, derivatives])
    pins = set(connection.execute('''SELECT access_domain_hash,blob_sha256,size_bytes,storage_key
        FROM m02_package_blob_pins WHERE project_id=%s AND package_id=%s AND revision=%s''',
        (project, package['packageId'], package['revision'])))
    _require(pins == {(r['accessDomainHash'], r['sha256'], r['sizeBytes'], r['storageKey']) for r in refs})
    require_no_blob_integrity_fence(connection, project, refs)
    return refs


class SealedReview:
    """Each current capture, including earlier hops, must have its own admission."""

    def __init__(self, connection, request, package, bindings):
        project = request['projectId']
        content = package['content']
        _require(package['projectId'] == content['projectId'] == project
                 and content['preparedTaskRef'] == request['preparedTaskRef']
                 and content['inputBindingsRef']['sha256'] == digest(request['inputBindings'])
                 and package['contentSha256'] == digest(content))
        rows = {r['rowId']: r for r in content['rows']}
        _require(rows and len(rows) == len(content['rows']) == len(request['rows'])
                 and rows.keys() == {r['rowId'] for r in request['rows']})
        materials = {m['captureId']: m for m in content['materials']}
        _require(materials and len(materials) == len(content['materials']))
        self.originals = {cid: m for cid, m in materials.items() if m.get('origin') == 'PRIOR_CAPTURE'}
        from product_mvp.collection.retained_capture_reuse import ORIGIN
        self.pending = {cid: m for cid, m in materials.items() if cid not in self.originals}
        dispatched = {cid: m for cid, m in self.pending.items() if m.get('origin') != ORIGIN}
        self.work_ids = {m['workId'] for m in self.pending.values()}
        by_work = {}
        for cid, item in self.pending.items():
            by_work.setdefault(item['workId'], set()).add(cid)
        uses = {cid: set() for cid in self.originals}
        self.revalidations = {}
        for use in content.get('materialUses', []):
            cid = use['priorCaptureId']
            response, proof = _verify_use(connection, request, use, self.originals[cid], dispatched)
            _require(response not in self.revalidations)
            self.revalidations[response] = proof
            uses[cid].add(use['identity'])
            by_work.setdefault(use['workId'], set()).add(cid)
        for cid, refs in uses.items():
            _require(refs and refs == set(self.originals[cid]['materialUseIds']))
        members = {rid: set() for rid in rows}
        for b in bindings:
            members[b['rowId']].add(b['workId'])
        used = set()
        for rid, row in rows.items():
            ids = {cid for wid in members[rid] for cid in by_work.get(wid, ())}
            _require(members[rid] == set(row['workIds']) and len(ids) == len(row['captureIds'])
                     and ids == set(row['captureIds']))
            used.update(ids)
        _require(used == materials.keys())
        self.admissions = {str(cid): str(did) for cid, did in connection.execute('''
            SELECT c.capture_id,c.dispatch_id FROM m02_http_captures c
            JOIN m02_http_dispatch_results r USING(project_id,dispatch_id)
            WHERE c.project_id=%s AND c.request_id=%s AND c.request_version=%s AND r.admitted''',
            (project, request['requestId'], request['requestVersion']))}
        _require(self.admissions.keys() == dispatched.keys())
        self.events = {e['identity']: e['restrictedRef']['sha256'] for e in content['acquisitionEvents']}
        _require(len(self.events) == len(content['acquisitionEvents']))
        self.domains = {}
        self.verified = {}
        self.refs = _published_refs(connection, project, package)

    def check_retained(self, retained):
        from product_mvp.collection.retained_capture_reuse import projection
        cid, body, domain = retained['captureId'], retained['body'], retained['accessDomain']
        material = self.pending.pop(cid)
        refs = blob_references([body, retained['responseRef']])
        _require(material['workId'] == retained['workId'] and material['capture'] == capture_projection(body)
                 and material['responseRef'] == retained['responseRef'] and material['blobRefs'] == refs
                 and all(material.get(key) == value for key, value in projection(retained['retainedUse']).items()))
        key = sha256(domain.encode()).hexdigest()
        _require(refs and all(item['accessDomainHash'] == key for item in refs)
                 and self.domains.setdefault(key, domain) == domain)

    def bind_events(self, events):
        _require(self.events == {wid + ':' + str(seq): sha for (wid, seq), (_, sha) in events.items()})

    def check(self, read, request, scope, url, capture, response_ref, did, dispatch, admitted, events):
        wid, cid = capture['workId'], capture['responseId']
        material = self.pending.pop(cid)
        validate_capture(capture, request)
        settlement = admitted['settlement']
        _require(self.admissions[cid] == did == dispatch['dispatchId'] == admitted['dispatchId']
                 and admitted['historical'] is False and admitted['reasonCodes'] == []
                 and settlement['reservationId'] == dispatch['reservationId']
                 and settlement['dispatched'] is True and settlement['limitExceeded'] is False
                 and settlement['evidenceRefs'] == ['closed-http-result:' + digest(admitted['result'])]
                 and capture['requestedAddress']['exactSha256'] == sha256(url.encode()).hexdigest()
                 and material['capture'] == capture_projection(capture)
                 and material['workId'] == wid and material['materialClass'] == capture['intendedMaterialClass']
                 and material['responseRef'] == response_ref and response_ref['sha256'] == digest(capture))
        start, end = dispatch['acquisitionRef'], admitted['acquisitionDecision']['ref']
        closed, sha = events[wid, end['sequence']]
        _require(end['kind'] == 'ACQUISITION_EVENT' and end['workId'] == wid
                 and end['sequence'] == start['sequence'] + 1
                 and end['sha256'] == sha
                 and closed['attempt'] == dispatch['logicalAttempt'] and closed['lastCaptureId'] == cid
                 and closed['decision'] == admitted['acquisitionDecision']['decision'])
        for action in ('read', 'archive'):
            ref = capture['grantRef'][action]
            _require({k: ref[k] for k in ('grantId', 'version', 'sha256')} in request['grantRefs'])
        validate_historical_grant(read, request['projectId'], request, scope, capture, url)
        refs = blob_references([capture, response_ref])
        _require(refs and refs == material['blobRefs'])
        if cid in self.revalidations:
            _match_revalidation(self.revalidations.pop(cid), dispatch)
        domain = dispatch['accessDomain']
        key = sha256(domain.encode()).hexdigest()
        _require(all(item['accessDomainHash'] == key for item in refs) and self.domains.setdefault(key, domain) == domain)
        self.verified[cid] = (response_ref['sha256'], digest(dispatch))

    def parents(self, connection, request):
        """Require an earlier sealed package for the original bytes, not just a reuse decision."""
        from product_mvp.collection.production_store import ProductionCollectionStore
        from product_mvp.collection.sources import utc
        grouped = {}
        for item in self.originals.values():
            capture = item['capture']
            params = (request['projectId'], capture['requestId'], capture['requestVersion'])
            grouped.setdefault(params, []).append(item)
        for params, items in grouped.items():
            parent = ProductionCollectionStore._request(connection, *params)
            _require(parent['manufacturer'] == request['manufacturer']
                     and utc(parent['createdAt']) < utc(request['createdAt'])
                     and all(ref in request['grantRefs'] for ref in parent['grantRefs']))
            head = connection.execute('''SELECT h.package_id,h.revision,p.fingerprint FROM m02_package_heads h
                JOIN m02_package_revisions p USING(project_id,package_id,revision)
                WHERE h.project_id=%s AND h.request_id=%s AND h.request_version=%s''', params).fetchone()
            _require(head)
            yield parent, dict(packageId=str(head[0]), revision=head[1], fingerprint=head[2]), items

    def require_originals(self, items):
        for item in items:
            original = self.pending[item['captureId']]
            _require(item['captureId'] in self.admissions and all(original[k] == item[k] for k in
                         ('workId', 'materialClass', 'capture', 'responseRef', 'blobRefs', 'extraction')))

    def finish(self, closure, settings, *, verify_bytes):
        _require(not self.pending and not self.revalidations and closure['ledgerSettled']
                 and closure['work'].keys() == self.work_ids
                 and all(r['accessDomainHash'] in self.domains for r in self.refs))
        # Recheck the whole file closure for operator reads and M04 decisions.
        # Under M02 collection locks use only the fenced, verified publication pins.
        if not verify_bytes:
            return
        root = getattr(settings, 'collection_storage_root', None)
        _require(root and root.is_dir())
        try:
            store = BlobStore(root)
            for item in self.refs:
                domain = self.domains[item['accessDomainHash']]
                ref = BlobRef(item['sha256'], item['sizeBytes'], item['accessDomainHash'])
                with store.open_verified(ref, access_domain=domain, byte_limit=max(1, ref.size_bytes)):
                    pass
        except (BlobError, OSError) as error:
            raise NotFoundError('REVIEW_CAPTURE_BYTES_INVALID', status=503) from error
