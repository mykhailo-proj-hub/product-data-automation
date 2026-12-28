"""Explicit, immutable negative row resolution. All reads use the caller's snapshot."""
from __future__ import annotations
from copy import deepcopy
import hashlib
import json
import re
from uuid import UUID, uuid4


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
        separators=(',', ':'), allow_nan=False).encode()).hexdigest()


from product_mvp.operator.row_errors import NotFoundError


def command(body):
    if (not isinstance(body, dict) or set(body) != {'requestId','runtimeRunId','expectedRevision'}
            or type(body.get('runtimeRunId')) is not int or body['runtimeRunId'] <= 0
            or not re.fullmatch('[0-9a-f]{64}', str(body.get('expectedRevision','')))):
        raise NotFoundError('INVALID_ROW_NOT_FOUND_COMMAND', status=422)
    try:
        if str(UUID(body['requestId'])) != body['requestId']: raise ValueError()
    except (ValueError, TypeError, AttributeError):
        raise NotFoundError('INVALID_ROW_NOT_FOUND_COMMAND', status=422) from None
    return deepcopy(body)


def cascade_material(a):
    return {k:a.get(k) for k in ('request','plan','work','bindings','events')}


def _projection_cascade_digest(a, cache=None):
    """Reuse only identical common objects within one projection call."""
    material=cascade_material(a)
    if cache is None: return digest(material)
    common=tuple(material.values())
    key=tuple(id(value) for value in common)
    if key not in cache:
        # Retain the objects until the local projection ends, preventing ID reuse.
        cache[key]=(common,digest(material))
    return cache[key][1]


def _canonical_basis_fragment(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
        separators=(',', ':'), allow_nan=False).encode('utf-8')


class _LeaveEmptyBasisFragments:
    """Canonical shared inputs retained only for one explicit projection.

    As with the cascade cache, request/plan/work/bindings/events and their nested
    aliases must remain unchanged during that projection. Row-owned fields are
    encoded freshly on every call; no cache survives into a later projection.
    """
    def __init__(self):
        self.common={}

    def preimage(self, row_fields, cascade):
        fields={name:_canonical_basis_fragment(value) for name,value in row_fields.items()}
        for name,value in cascade.items():
            key=(name,id(value))
            if key not in self.common:
                # Holding the object prevents ID reuse until this scope ends.
                self.common[key]=(value,_canonical_basis_fragment(value))
            fields[name]=self.common[key][1]
        # Joining complete canonical values in sort_keys order preserves the
        # exact ROW_LEAVE_EMPTY_BASIS_V1 preimage, including JSON scalar types.
        return b'{' + b','.join(_canonical_basis_fragment(name)+b':'+fields[name]
            for name in sorted(fields)) + b'}'


def _leave_empty_basis_digest(a, *, _fragments=None):
    material={k:a.get(k) for k in ('projectId','runtimeRunId','runtimeRowId','productRowId',
        'm01RowId','sourceRow','preparedTaskRef','inputSnapshotId','requestRef','frozenBridge',
        'currentAuthorityDigest','sourceReviewRevision','bridge','extraction','m04Decisions')}
    row_fields={'format':'ROW_LEAVE_EMPTY_BASIS_V1',**material}
    if _fragments is None:
        return digest({**row_fields,**cascade_material(a)})
    return hashlib.sha256(_fragments.preimage(row_fields,cascade_material(a))).hexdigest()



def _leave_empty_history(connection,a):
    events=[{'decisionId':str(r[0]),'action':'ROW_LEAVE_EMPTY','revisionBefore':r[1],
        'cascadeDigest':r[2],'basisDigest':r[3],'reasonCode':r[4]} for r in connection.execute(
        'SELECT id,revision_before,cascade_digest,basis_digest,reason_code FROM operator_row_leave_empty_events '
        'WHERE project_id=%s AND m01_row_id=%s AND authority_payload->\'preparedTaskRef\'->>\'snapshotId\'=%s '
        'AND authority_payload->\'preparedTaskRef\'->>\'snapshotHash\'=%s '
        'AND authority_payload->>\'sourceRow\'=%s ORDER BY created_at,id',
        (a['projectId'],a['m01RowId'],a['preparedTaskRef'].get('snapshotId'),
            a['preparedTaskRef'].get('snapshotHash'),str(a['sourceRow'])))]
    # Keep historical HUMAN event bytes while reading agent audits for every omission scope.
    by_id={e['decisionId']:e for e in events}
    if by_id:
        for decision,actor,principal,signature,reviews in connection.execute(
                """SELECT id,authority_payload->>'actorKind',authority_payload->>'actorId',
                          authority_payload->>'agentDecisionSha256',authority_payload->'agentDecision'
                   FROM operator_row_leave_empty_events WHERE project_id=%s AND id=ANY(%s::uuid[])
                   AND (authority_payload->>'actorKind'='AI_AGENT' OR authority_payload ? 'agentDecision')""",
                (a['projectId'],list(by_id))):
            by_id[str(decision)].update(actorKind=actor,actorId=principal,agentDecisionSha256=signature,agentDecision=reviews)
    return events



def revision(a, resolutions=None, *, _cascade_digest=None):
    material = {k:a.get(k) for k in ('projectId','runtimeRunId','runtimeRowId','productRowId',
        'm01RowId','sourceRow','preparedTaskRef','inputSnapshotId','requestRef','frozenBridge',
        'currentAuthorityDigest','sourceReviewRevision')}
    material.update(format='ROW_NOT_FOUND_REVISION_V1',
        cascadeDigest=digest(cascade_material(a)) if _cascade_digest is None else _cascade_digest,
        extractionStateDigest=digest(a.get('extraction',[])), relevantM04DecisionDigest=digest(a.get('m04Decisions',[])),
        rowResolutionDigest=digest(a.get('resolutions',[]) if resolutions is None else resolutions))
    return digest(material)


def _typed_candidate_ref(ref):
    from product_mvp.collection.contracts import sha256, strict_integer
    return (isinstance(ref,dict) and sha256(ref.get('exactSha256')) and (
        ref.get('kind')=='SOURCE_URL' and set(ref)=={'kind','ordinal','exactSha256'} and strict_integer(ref['ordinal'])
        or ref.get('kind')=='DISCOVERED_ADDRESS' and set(ref)=={'kind','exactSha256'}))


def _candidate_bound(a, stage, candidate, associated):
    return next(_bound_candidate_work_ids(a, stage, candidate, associated), None) is not None


def _bound_candidate_work_ids(a, stage, candidate, associated):
    if not _typed_candidate_ref(candidate['addressRef']): return
    for item in a['work']:
        body=item['body'];wid=item['workId']
        if (wid not in associated or item['state']!='SUCCEEDED' or body.get('materialClass')!='HTML'
                or body.get('addressRef')!=candidate['addressRef']): continue
        proofs=[p for p in a.get('candidateSources',[]) if p['workId']==wid
            and p.get('requestRef')=={k:a['request'][k] for k in ('requestId','requestVersion','fingerprint')}]
        replay=None
        if body.get('productDiscoveryStage')!=stage or body.get('productCandidate') is not True:
            if stage!='CATALOG': continue
            for saved in a['plan'].get('catalogReconsumptionsById',{}).values():
                if (saved.get('rowId')==a['m01RowId'] and saved.get('workId')==wid and saved.get('decision')==candidate
                        and saved.get('stage')=='CATALOG' and saved.get('requestFingerprint')==a['request'].get('fingerprint')
                        and any(p['captureId']==saved.get('consumptionRef',{}).get('captureId')
                            and p['inputDigest']==saved['consumptionRef'].get('inputDigest')
                            and p['planRevision']==saved['consumptionRef'].get('planRevision')
                            and digest(candidate) in p.get('candidateDigestsByStage',{}).get('CATALOG',[])
                            for p in a.get('candidateSources',[]))):
                    replay=saved;break
            if replay is None: continue
        for proof in proofs:
            if replay is None and digest(candidate) not in proof.get('candidateDigestsByStage',{}).get(stage,[]): continue
            if replay and replay.get('captureRef')!={'captureId':proof['captureId'],'sha256':proof['captureSha256']}: continue
            expected='originalUrlSha256' if candidate['reason']=='NOT_OFFICIAL_DOMAIN' and replay is None else 'finalUrlSha256'
            if digest(candidate['url'])==proof.get(expected):
                yield wid
                break


def eligibility(a, *, ignore_resolution=False):
    if not a.get('current'): return 'RUNTIME_NOT_CURRENT'
    if not a.get('scopeVerified') or not a.get('bridgeVerified'): return 'ROW_SCOPE_MISMATCH'
    if not a.get('authorityCurrent'): return 'AUTHORITY_NOT_CURRENT'
    if a.get('integrityReason'): return a['integrityReason']
    if not a.get('terminal'): return 'DISCOVERY_NOT_COMPLETE'
    if a.get('extraction'): return 'EXTRACTION_PRESENT'
    if a.get('currentLeaveEmpty') or a.get('m04Decisions') or a.get('resolutions') and not ignore_resolution: return 'PRIOR_ROW_DECISION'
    try:
        from product_mvp.collection.completion import classify_work_completion
        completion = classify_work_completion(a['request'],a['plan'],a['work'],a['bindings'])
        if not completion.valid: return 'DISCOVERY_AUTHORITY_INVALID'
        rid=a['m01RowId']
        associated={b['workId'] for b in a['bindings'] if b['rowId']==rid}
        if any(e.get('workId') in associated and _revoked(e.get('body',{})) for e in a['events']):
            return 'SOURCE_ACCESS_REVOKED'
        if not completion.complete or rid not in completion.settled_row_ids: return 'DISCOVERY_NOT_COMPLETE'
        required_candidate_work = set()
        for work in a['work']:
            if work['workId'] not in associated: continue
            if _revoked(work): return 'SOURCE_ACCESS_REVOKED'
            if work['workId'] not in completion.deferred_work_ids and work['state'] != 'SUCCEEDED':
                return 'DISCOVERY_FAILED'
            body = work['body']
            if (work['state'] == 'SUCCEEDED' and body.get('materialClass') == 'HTML'
                    and body.get('productCandidate') is True):
                required_candidate_work.add(work['workId'])
        state=a['plan']['productDiscovery'][rid]
        if (state.get('format')!='M02_PRODUCT_DISCOVERY_V1' or state.get('outcome')!='NOT_FOUND_WITHOUT_FALLBACK'
                or state.get('selected') is not None or len(state['stages'])!=4): return 'DISCOVERY_NOT_COMPLETE'
        bound_candidate_work = set()
        for name,stage in zip(('COMMENT','CATALOG','SITEMAP','SITE_SEARCH'),state['stages'],strict=True):
            if stage.get('stage') != name or stage.get('status') not in {'COMPLETED','SKIPPED'}:
                return 'DISCOVERY_FAILED' if stage.get('status')=='FAILED' else 'DISCOVERY_NOT_COMPLETE'
            if stage['status']=='SKIPPED' and stage.get('reason') not in {
                    'COMMENT': {'NO_COMMENT_LINK'}, 'CATALOG': {'NO_VERIFIED_CATALOG'},
                    'SITEMAP': {'CATALOG_COMPLETE'}, 'SITE_SEARCH': {'NO_VERIFIED_TEMPLATE'}}[name]:
                return 'DISCOVERY_NOT_COMPLETE'
            if not isinstance(stage.get('candidates'),list): return 'DISCOVERY_AUTHORITY_INVALID'
            for candidate in stage['candidates']:
                if (not isinstance(candidate,dict) or set(candidate)!={'url','addressRef','decision','reason'}
                        or candidate['decision']!='REJECTED' or not all(isinstance(candidate[k],str) and candidate[k]
                            for k in ('url','reason'))):
                    return 'DISCOVERY_NOT_COMPLETE'
                bound_work = set(_bound_candidate_work_ids(a, name, candidate, associated))
                if not bound_work:
                    return 'DISCOVERY_NOT_COMPLETE'
                bound_candidate_work.update(bound_work)
        if not required_candidate_work <= bound_candidate_work:
            return 'DISCOVERY_NOT_COMPLETE'
        return None
    except (KeyError,TypeError,ValueError,IndexError):
        return 'DISCOVERY_AUTHORITY_INVALID'


def _revoked(value):
    if isinstance(value,dict): return any(_revoked(v) for v in value.values())
    if isinstance(value,list): return any(_revoked(v) for v in value)
    return value=='SOURCE_ACCESS_REVOKED'


def project_authority(a, *, _cascade_cache=None):
    reason=eligibility(a)
    cascade=_projection_cascade_digest(a,_cascade_cache)
    resolutions=a.get('resolutions',[])
    valid=False
    if len(resolutions)==1 and eligibility(a,ignore_resolution=True) is None:
        event=resolutions[0]
        valid=(event.get('action')=='ROW_NOT_FOUND' and event.get('cascadeDigest')==cascade
               and event.get('revisionBefore')==revision(a,[],_cascade_digest=cascade))
        if not valid: reason='ROW_NOT_FOUND_STALE'
    return {'valid':valid,'canMarkNotFound':reason is None and not resolutions,
        'notFoundRevision':revision(a,_cascade_digest=cascade),'runtimeRunId':a.get('runtimeRunId'),
        'cascadeDigest':cascade,'reason':None if valid else reason,
        **({'resolution':deepcopy(resolutions[0])} if valid else {}),
        'events':deepcopy(resolutions)}


class _UnlockedReads:
    """Reuse the authoritative policy parser with plain SELECTs for read-only GET."""
    def __init__(self, connection): self.connection=connection
    def execute(self, sql, params=None):
        sql = sql.replace(' FOR SHARE OF h', '').replace(' FOR SHARE', '')
        return self.connection.execute(sql.removesuffix(' FOR UPDATE'), params)


def _integrity_reason(connection, project_id, request, package_ref, row_id, *, package_cache=None):
    from product_mvp.collection.contracts import CollectionError
    from product_mvp.collection.integrity import require_no_integrity_fence, require_no_blob_integrity_fence
    from product_mvp.collection.packages import blob_references
    try:
        require_no_integrity_fence(connection,project_id,request['requestId'],request['requestVersion'],row_ids=[row_id])
        if package_ref is not None:
            key = (project_id, package_ref['packageId'], package_ref['revision'], package_ref['fingerprint'])
            saved = package_cache.get(key) if package_cache is not None else None
            cached = saved is not None
            if not cached:
                saved=connection.execute('SELECT body,fingerprint,content_sha256 FROM m02_package_revisions '
                    'WHERE project_id=%s AND package_id=%s AND revision=%s',
                    (project_id,package_ref['packageId'],package_ref['revision'])).fetchone()
            if (not saved or any(saved[0].get(k)!=package_ref[k] for k in ('packageId','revision','fingerprint'))
                    or saved[1]!=package_ref['fingerprint'] or saved[0].get('fingerprint')!=saved[1]
                    or not cached and digest({k:v for k,v in saved[0].items() if k!='fingerprint'})!=saved[1]
                    or not cached and digest(saved[0]['content'])!=saved[2]
                    or saved[0]['content'].get('requestRef')!={k:request[k] for k in ('requestId','requestVersion','fingerprint')}):
                raise NotFoundError('ROW_NOT_FOUND_UNAVAILABLE',status=503)
            if package_cache is not None:
                package_cache[key] = saved
            content=saved[0]['content']
            rows=[r for r in content['rows'] if r['rowId']==row_id]
            if len(rows)!=1: raise NotFoundError('ROW_NOT_FOUND_UNAVAILABLE',status=503)
            captures=set(rows[0]['captureIds'])
            materials=[m for m in content['materials'] if m['captureId'] in captures]
            if {m['captureId'] for m in materials}!=captures:
                raise NotFoundError('ROW_NOT_FOUND_UNAVAILABLE',status=503)
            require_no_blob_integrity_fence(connection,project_id,blob_references([rows,materials]))
    except CollectionError as error:
        return error.code
    return None


def _field_empty_media_binding(package, row_id, selected, sources, closure):
    """Rebuild the existing producer binding from already verified metadata."""
    from product_mvp.evidence.images import MAX_BYTES, MAX_PIXELS
    content = package['content']
    rows = [r for r in content['rows'] if r['rowId'] == row_id]
    proofs = [p for p in sources if p.get('finalUrlSha256') == digest(selected['url'])
        and closure.get('work', {}).get(p['workId'], {}).get('captureId') == p['captureId']]
    if len(rows) != 1 or len(proofs) != 1:
        return None
    ids = set(rows[0]['captureIds']); proof = proofs[0]
    materials = [m for m in content['materials'] if m['captureId'] in ids]
    primary = [m for m in materials if m['captureId'] == proof['captureId']]
    if len(primary) != 1:
        return None
    return digest({'packageRef': {k: package[k] for k in ('packageId', 'revision', 'fingerprint')},
        'rowId': row_id, 'selectedPrimary': {'captureId': proof['captureId'],
            'responseRef': primary[0]['responseRef'], 'responseSha256': proof['captureSha256']},
        'media': sorted([m for m in materials if m.get('materialClass') in {'IMAGE', 'PDF'}], key=lambda m: m['captureId']),
        'limits': {'maxAssetsPerRow': 12, 'maxAssetBytes': MAX_BYTES, 'maxImagePixels': MAX_PIXELS}})


def _partial_package(db, packages, project, authority, mid, output):
    """Use the same sealed package as the producer, including on a successor."""
    from product_mvp.collection.contracts import CollectionError
    try:
        graph = authority.get('retainedFieldInputs', authority)
        closure = graph['materialClosure']
        if closure.get('ledgerSettled') is not True or closure.get('integrityReason'):
            return None
        ref = authority['frozenBridge']['packageRef']
        package = packages[(project, ref['packageId'], ref['revision'], ref['fingerprint'])][0]
        if graph is not authority:
            ref = package['content']['predecessorPackageRef']
            if _integrity_reason(db, project, graph['request'], ref, mid, package_cache=packages):
                return None
            package = packages[(project, ref['packageId'], ref['revision'], ref['fingerprint'])][0]
        selected = graph['plan']['productDiscovery'][mid]['selected']
        pin = _field_empty_media_binding(package, mid, selected, graph['candidateSources'], closure)
        if pin and pin == output['bridgeMediaBindingSha256']:
            return package
    except (CollectionError, KeyError, IndexError, TypeError, ValueError, AttributeError):
        return None


def _field_empty_material_outcome(capture, head):
    """Classify only after the caller verified dispatch/access/settlement closure."""
    from product_mvp.collection.material_status import ACQUIRED_MATERIAL_STATUSES
    gaps = {gap.get('code') for gap in capture.get('gaps', [])}
    outcome = 'UNCLASSIFIED'
    if capture.get('status') in (401, 403, 408, 429) or capture.get('materialStatus') in {'CHALLENGE', 'LOGIN_REQUIRED'}:
        outcome = 'ACCESS_DENIED'
    elif (capture.get('status') == 200 and capture.get('bodyComplete') is True
            and capture.get('validationRequired') is False
            and isinstance(capture.get('rawBlob'), dict)
            and re.fullmatch('[0-9a-f]{64}', str(capture['rawBlob'].get('sha256', '')))
            and type(capture['rawBlob'].get('sizeBytes')) is int and capture['rawBlob']['sizeBytes'] >= 0):
        if (head.get('state') == 'GAP' and head.get('decision', {}).get('code') == 'TYPE_MISMATCH'
                and capture.get('materialStatus') == 'TYPE_MISMATCH' and 'MATERIAL_TYPE_MISMATCH' in gaps
                and gaps <= {'MATERIAL_TYPE_MISMATCH', 'SVG_RENDERING_UNSUPPORTED'}):
            outcome = 'MATERIAL_REFUSAL'
        elif head.get('state') == 'VERIFY_NEW_CAPTURE' and capture.get('materialStatus') in (ACQUIRED_MATERIAL_STATUSES | {'SITEMAP_PARSED', 'CATALOG_PARSED'}) and gaps <= {
                'IMAGE_CONTENT_READING_PENDING', 'PDF_STRUCTURE_AND_READING_PENDING'}:
            outcome = 'ACQUIRED'
    return outcome


def _field_empty_material_closure(connection, project, request, work, bindings, now, *,
        source_url_scope=None, authority_read=None, retained_refs=None, retained_lineage=None, sealed=None,
        settings=None):
    """One FIELD_EMPTY metadata snapshot; no blobs, writes, or per-field SQL."""
    from product_mvp.collection.production_store import ProductionCollectionStore
    from product_mvp.collection.package_store import PostgresPackageStore
    from product_mvp.collection.ledger import ResourceLedger
    from product_mvp.collection.sources import source_role
    from urllib.parse import urlsplit
    store = ProductionCollectionStore('', runtime_context_settings=settings)
    read = authority_read if authority_read is not None else _UnlockedReads(connection)
    if source_url_scope is not None:
        source_url_scope.register_alias(connection, read)
    params = (project, request['requestId'], request['requestVersion'])
    usage = ResourceLedger._usage(connection,
        'r.project_id=%s AND r.request_id=%s AND r.request_version=%s', params)
    result = {'format': 'FIELD_EMPTY_MATERIAL_CLOSURE_V1', 'ledgerSettled': usage[3] == 0, 'work': {}}
    reservations = {str(rid): (state, sha, body) for rid, state, sha, body in connection.execute(
        """SELECT r.reservation_id,h.state,h.settlement_sha256,e.body
        FROM m02_http_resource_reservations r JOIN m02_http_resource_heads h USING(project_id,reservation_id)
        LEFT JOIN m02_http_resource_events e ON e.project_id=r.project_id AND e.reservation_id=r.reservation_id
          AND e.body_sha256=h.settlement_sha256 AND e.body->>'format'='M02_RESOURCE_SETTLEMENT_V1'
        WHERE r.project_id=%s AND r.request_id=%s AND r.request_version=%s""", params)}
    if any(state != 'SETTLED' or not isinstance(body, dict) or digest(body) != sha or body.get('outcomeKnown') is not True
           for state, sha, body in reservations.values()):
        result['ledgerSettled'] = False
    acquisition_events = {}
    for wid, sequence, body, sha in connection.execute('''SELECT work_id,sequence,body,body_sha256 FROM m02_acquisition_events
        WHERE project_id=%s AND request_id=%s AND request_version=%s ORDER BY work_id,sequence''', params):
        if digest(body) != sha: raise NotFoundError('FIELD_EMPTY_ACQUISITION_CORRUPT', status=503)
        acquisition_events[(wid, sequence)] = (body, sha)
    if sealed is not None:
        sealed.bind_events(acquisition_events)
    heads = {}
    for wid, body, sha, sequence in connection.execute('''SELECT work_id,body,body_sha256,sequence FROM m02_acquisition_heads
        WHERE project_id=%s AND request_id=%s AND request_version=%s ORDER BY work_id''', params):
        if digest(body) != sha or acquisition_events.get((wid, sequence)) != (body, sha):
            raise NotFoundError('FIELD_EMPTY_ACQUISITION_CORRUPT', status=503)
        heads[wid] = body
    definitions = {w['workId']: w for w in work}
    consumers = {wid: [] for wid in definitions}
    for binding in bindings:
        consumers[binding['workId']].append(binding['rowId'])
    consumers = {wid: sorted(rows) for wid, rows in consumers.items()}
    for cid, wid, did, capture, sha, response_ref in connection.execute('''
        SELECT capture_id,work_id,dispatch_id,body,body_sha256,response_ref FROM m02_http_captures
        WHERE project_id=%s AND request_id=%s AND request_version=%s ORDER BY capture_id''', params):
        cid, did = str(cid), str(did)
        item = definitions.get(wid); head = heads.get(wid)
        if not item or digest(capture) != sha:
            raise NotFoundError('FIELD_EMPTY_CAPTURE_CORRUPT', status=503)
        latest = head and head.get('lastCaptureId') == cid
        if not latest and sealed is None: continue
        if not head: raise NotFoundError('FIELD_EMPTY_ACQUISITION_CORRUPT', status=503)
        dispatch = store._dispatch(connection, project, did); admitted = store._result(connection, project, did)
        reservation = reservations.get(dispatch.get('reservationId')) if dispatch else None
        attempt_ref = dispatch.get('acquisitionRef', {}) if dispatch else {}
        start = acquisition_events.get((wid, attempt_ref.get('sequence')))
        effective = {**item['body'], 'rowIds': consumers[wid], 'workDefinitionSha256': digest(item['body'])}
        if (not dispatch or not admitted or admitted.get('admitted') is not True
                or admitted.get('captureId') != cid or admitted.get('result', {}).get('response') != capture
                or admitted.get('result', {}).get('responseRef') != response_ref
                or capture.get('responseId') != cid or capture.get('workId') != wid or capture.get('projectId') != project
                or any(capture.get(k) != request[k] for k in ('requestId', 'requestVersion'))
                or capture.get('requestFingerprint') != request['fingerprint']
                or dispatch.get('workId') != wid or dispatch.get('requestFingerprint') != request['fingerprint']
                or dispatch.get('projectId') != project
                or any(dispatch.get(k) != request[k] for k in ('requestId', 'requestVersion'))
                or capture.get('attemptId') != dispatch.get('attemptId')
                or capture.get('reservationRef') != dispatch.get('reservationId')
                or capture.get('intendedMaterialClass') != item['body']['materialClass']
                or capture.get('assignmentGeneration') != dispatch.get('assignmentGeneration')
                or (latest and dispatch.get('assignmentGeneration') != item['assignmentGeneration'])
                or (not latest and dispatch['assignmentGeneration'] >= item['assignmentGeneration'])
                or capture.get('grantRef') != dispatch.get('access')
                or not PostgresPackageStore._dispatch_work_matches(dispatch.get('work'), effective)
                or not start or attempt_ref.get('kind') != 'ACQUISITION_EVENT' or attempt_ref.get('workId') != wid
                or attempt_ref.get('sha256') != start[1] or start[0].get('attempt') != dispatch.get('logicalAttempt')
                or (latest and head.get('attempt') != dispatch.get('logicalAttempt'))
                or start[0].get('logicalAcquisitionId') != dispatch.get('logicalAcquisitionId')
                or start[0].get('target') != dispatch.get('acquisitionTarget')
                or dispatch.get('hopOrdinal') != dispatch.get('logicalAttempt', {}).get('hopOrdinal')
                or dispatch.get('workDefinitionSha256') != digest(item['body'])
                or not reservation or reservation[0] != 'SETTLED' or admitted.get('settlement') != reservation[2]):
            raise NotFoundError('FIELD_EMPTY_CAPTURE_BINDING_INVALID', status=503)
        target = dispatch.get('acquisitionTarget') or {}
        if not isinstance(target, dict) or set(target) - {'addressRef', 'origin', 'resourceId', 'parents', 'dependencyRefs'}:
            raise NotFoundError('FIELD_EMPTY_TARGET_INVALID', status=503)
        scope = {**item['body'], **target}
        if sealed is not None:
            url = store._exact_url(read, project, request, scope, source_url_scope=source_url_scope)
            sealed.check(read, request, scope, url, capture, response_ref, did, dispatch, admitted, acquisition_events)
        elif retained_refs is None:
            if store._access(read, project, request, scope, now,
                    **({'source_url_scope': source_url_scope} if source_url_scope is not None else {})) != dispatch['access']:
                raise NotFoundError('SOURCE_ACCESS_REVOKED', status=503)
        else:
            from product_mvp.collection.retained_processing import _capture_ref
            from product_mvp.collection.project_retention import ProjectMembers
            # A sealed 304 has no new body. It still classifies as UNCLASSIFIED,
            # never ACQUIRED or proof of absence, even with an approved parent.
            matched = (retained_refs.get(cid) == _capture_ref(capture, sha)
                       if isinstance(capture.get('rawBlob'), dict)
                       else isinstance(retained_refs, ProjectMembers) and retained_refs.has_revalidation(capture, sha))
            if not retained_lineage or not matched:
                raise NotFoundError('RETAINED_PROCESSING_DENIED', status=503)
            store.validate_discovery_grant(read, project, request, scope, capture)
        role = source_role(read, project, manufacturer=request['manufacturer'], origin=scope['origin'],
            path=urlsplit(store._exact_url(read, project, request, scope,
                **({'source_url_scope': source_url_scope} if source_url_scope is not None else {}))).path or '/', resource_id=scope['resourceId'])
        if role != dispatch['sourceRole'] or capture.get('sourceRoleRef') != role:
            raise NotFoundError('SOURCE_ACCESS_REVOKED', status=503)
        if not latest: continue  # earlier hops prove lineage only
        material = item['body']['materialClass']; material = 'DOCUMENT' if material in {'PDF', 'DOCUMENT'} else material
        outcome = _field_empty_material_outcome(capture, head)
        if retained_refs is not None and material == 'DOCUMENT':
            # Transport completeness does not prove the retained PDF was read.
            outcome = 'UNCLASSIFIED'
        policy_proof = None
        if material == 'ROBOTS':
            from product_mvp.operator.robots_policy import policy_only_robots_proof, robots_policy_shape
            bound_head = {**head, 'workId': wid}
            if robots_policy_shape(item, capture, bound_head):
                if retained_refs is None:
                    store.validate_discovery_grant(read, project, request, scope, capture)
                basis = {'projectId': project, 'requestId': request['requestId'],
                         'requestVersion': request['requestVersion'], 'workId': wid,
                         'definitionSha256': digest(item['body']), 'captureSha256': sha,
                         'dispatchSha256': digest(dispatch), 'resultSha256': digest(admitted),
                         'acquisitionSha256': digest(head), 'settlementSha256': reservation[1],
                         'access': dispatch['access'], 'retainedLineage': retained_lineage}
                policy_proof = policy_only_robots_proof(item, capture, bound_head, authority={
                    'kind': 'RETAINED_PROCESSING' if retained_refs is not None else 'HISTORICAL_READ_ARCHIVE',
                    'sha256': digest(basis),
                    'captureSha256': sha, 'headSha256': digest(bound_head)})
        result['work'][wid] = {'material': material, 'outcome': outcome, 'captureSha256': sha,
            **({'policyProof': policy_proof} if policy_proof is not None else {}),
            'captureId': cid, 'dispatchSha256': digest(dispatch), 'resultSha256': digest(admitted),
            'acquisitionSha256': digest(head), 'settlementSha256': reservation[1],
            'discoveryAddressSha256': item['body'].get('addressRef', {}).get('exactSha256'),
            'httpAddressSha256': hashlib.sha256(store._exact_url(read, project, request, item['body'],
                **({'source_url_scope': source_url_scope} if source_url_scope is not None else {})).encode('utf-8')).hexdigest()}
    reused = [item for item in work if item.get('reason') == 'RETAINED_CAPTURE_REUSED']
    if reused:
        from product_mvp.inputs.prepared import resolve_prepared_readonly
        resolved = resolve_prepared_readonly(connection, project, request['preparedTaskRef']['taskId'])
        active, version = read.execute('''SELECT active_request_id,active_request_version
            FROM m02_collection_heads WHERE project_id=%s''', (project,)).fetchone()
        head = {'requestId': str(active), 'requestVersion': version}
        snapshot = (resolved['guard'], resolved['head'], store.authority.read_locked(read, project), head, now)
        for item in reused:
            wid, definition = item['workId'], item['body']
            source = store.read_retained_association(read, project, request, definition, snapshot,
                purpose='PRODUCER_READ', sealed_review=sealed is not None, resolved=resolved)
            if not source or wid in result['work'] or wid in heads:
                raise NotFoundError('FIELD_EMPTY_CAPTURE_BINDING_INVALID', status=503)
            if sealed is not None:
                sealed.check_retained(source)
            proof = source['retainedUse']
            kind = 'DOCUMENT' if definition['materialClass'] == 'PDF' else definition['materialClass']
            result['work'][wid] = {'material': kind, 'outcome': 'ACQUIRED', 'captureSha256':source['sha256'],
                'captureId':source['captureId'], 'retainedUseRef':{'useId':proof['identity'],'sha256':proof['sha256']},
                'dispatchSha256':source['dispatchSha256'], 'resultSha256':source['resultSha256'],
                'discoveryAddressSha256':definition['addressRef']['exactSha256'],
                'httpAddressSha256':proof['body']['httpAddressSha256']}
    result['sha256'] = digest(result)
    return result


def _candidate_sources(connection, project_id, request, plan, work, events, row_id, associated, *, include_capture_status=False,
                       document_limit=None, source_url_scope=None, retained_work=None):
    """Verify consumed metadata and exact original/final targets without reading source bodies."""
    from product_mvp.collection.production_store import ProductionCollectionStore
    from product_mvp.collection.http_transport import validate_url
    definitions={item['workId']:item['body'] for item in work}
    ids=[wid for wid in associated if definitions[wid].get('materialClass')=='HTML']
    replay_captures=[saved['consumptionRef']['captureId'] for saved in plan.get('catalogReconsumptionsById',{}).values()
        if saved.get('rowId')==row_id]
    if not ids and not replay_captures: return []
    records=connection.execute("""SELECT d.capture_id,p.work_id,p.body,p.body_sha256,d.body,d.body_sha256,
        d.input_sha256,d.plan_revision,h.body,h.body_sha256,h.response_ref,v.body,v.body_sha256
        FROM m02_discovery_consumptions d JOIN m02_discovery_pending p USING(project_id,request_id,request_version,capture_id)
        JOIN m02_http_captures h ON h.project_id=d.project_id AND h.capture_id=d.capture_id
        JOIN m02_plan_versions v ON v.project_id=d.project_id AND v.request_id=d.request_id
            AND v.request_version=d.request_version AND v.plan_revision=d.plan_revision
        WHERE d.project_id=%s AND d.request_id=%s AND d.request_version=%s
        AND (p.work_id=ANY(%s::text[]) OR d.capture_id::text=ANY(%s::text[])) ORDER BY d.plan_revision,d.capture_id""",
        (project_id,request['requestId'],request['requestVersion'],ids,replay_captures)).fetchall()
    store=ProductionCollectionStore('');result=[]
    for cid,wid,pending,pending_sha,consumed,consumed_sha,input_sha,revision,capture,capture_sha,response_ref,consumed_plan,consumed_plan_sha in records:
        cid=str(cid)
        from product_mvp.collection import discovery_input as discovery_inputs
        try:
            discovery_inputs.receipt_input_format(consumed)
            from product_mvp.collection.link_admission import validate_receipt as validate_html_admission
            validate_html_admission(consumed,row_ids={r['rowId'] for r in request['rows']})
        except (discovery_inputs.DiscoveryInputError,ValueError):
            raise NotFoundError('ROW_NOT_FOUND_UNAVAILABLE',status=503) from None
        no_expansion=consumed.get('format')=='M02_DISCOVERY_NO_EXPANSION_V1'
        input_limit=consumed.get('format')==discovery_inputs.LIMIT_RECEIPT
        expected_extraction=capture.get('extractionRef')
        definition=definitions.get(wid,{})
        use = (retained_work or {}).get(wid, {})
        retained = (bool(use.get('retainedUseRef')) and use.get('captureId') == cid
                    and use.get('captureSha256') == capture_sha
                    and use.get('discoveryAddressSha256') == definition.get('addressRef', {}).get('exactSha256'))
        if expected_extraction is None and (definition.get('stage'),definition.get('materialClass'))==('ROBOTS','ROBOTS'):
            expected_extraction=response_ref
        if (wid not in associated or wid not in definitions or digest(consumed_plan)!=consumed_plan_sha
                or consumed_plan.get('planRevision')!=revision or consumed_plan.get('requestFingerprint')!=request['fingerprint']
                or digest(pending)!=pending_sha or digest(consumed)!=consumed_sha
                or digest(capture)!=capture_sha or capture.get('responseId')!=cid or capture.get('projectId')!=project_id
                or (not retained and (capture.get('workId')!=wid or any(capture.get(k)!=request[k]
                    for k in ('requestId','requestVersion')) or capture.get('requestFingerprint')!=request['fingerprint']))
                or pending.get('format')!='M02_DISCOVERY_PENDING_V1'
                or consumed.get('inputFormat',discovery_inputs.VERSION)!=discovery_inputs.VERSION
                or consumed.get('format')!=(discovery_inputs.LIMIT_RECEIPT if input_limit else
                    'M02_DISCOVERY_NO_EXPANSION_V1' if no_expansion else 'M02_DISCOVERY_CONSUMPTION_V1')
                or pending.get('captureId')!=cid or pending.get('workId')!=wid or pending.get('captureSha256')!=capture_sha
                or pending.get('extractionRef')!=capture.get('extractionRef')
                or pending.get('materialClass')!=definitions[wid]['materialClass']
                or consumed.get('captureId')!=cid or consumed.get('inputDigest')!=input_sha or consumed.get('planRevision')!=revision
                or consumed.get('parentRef')!={'captureId':cid,'sha256':capture_sha}
                or consumed.get('extractionRef')!=expected_extraction
                or (not no_expansion and not input_limit and expected_extraction is None)
                or revision>plan['planRevision']
                or {'kind':'DISCOVERY_CONSUMPTION','captureId':cid,'sha256':consumed_sha} not in plan.get('expansionRefs',[])
                or not any(e.get('workId')==wid and e.get('kind')=='PLAN_EXPANDED' and e.get('body')=={
                    'planRevision':revision,'consumptionSha256':consumed_sha} for e in events)):
            raise NotFoundError('ROW_NOT_FOUND_UNAVAILABLE',status=503)
        if no_expansion or input_limit:
            # The trigger proves metadata progress only. Resolve its actual
            # preceding persisted plan and current additive binding scope.
            from product_mvp.collection.contracts import CollectionError
            from product_mvp.collection.packages import no_expansion_continuation
            basis=connection.execute("""SELECT v.body,v.body_sha256,ARRAY(
                SELECT b.row_id FROM m02_http_work_bindings b WHERE b.project_id=v.project_id
                    AND b.request_id=v.request_id AND b.request_version=v.request_version
                    AND b.work_id=%s ORDER BY b.row_id)
                FROM m02_plan_versions v WHERE v.project_id=%s AND v.request_id=%s
                    AND v.request_version=%s AND v.plan_revision=%s""",
                (wid,project_id,request['requestId'],request['requestVersion'],revision-1)).fetchone()
            if not basis or digest(basis[0])!=basis[1]:
                raise NotFoundError('ROW_NOT_FOUND_UNAVAILABLE',status=503)
            try:
                if input_limit:
                    discovery_inputs.validate_limit_receipt(consumed,request=request,work={**definition,'rowIds':basis[2]},
                        capture=capture,basis=basis[0],consumed_plan=consumed_plan)
                else:
                    no_expansion_continuation(request,{**definition,'rowIds':basis[2]},capture,consumed,
                        basis[0],consumed_plan,consumed_sha)
            except (CollectionError,discovery_inputs.DiscoveryInputError):
                raise NotFoundError('ROW_NOT_FOUND_UNAVAILABLE',status=503) from None
        proof={'workId':wid,'captureId':cid,'captureSha256':capture_sha,'consumptionSha256':consumed_sha,
            'inputDigest':input_sha,'planRevision':revision,
            'requestRef':{k:request[k] for k in ('requestId','requestVersion','fingerprint')},
            'candidateDigestsByStage':{stage['stage']:[digest(c) for c in stage['candidates']] for stage in
                consumed_plan.get('productDiscovery',{}).get(row_id,{}).get('stages',[])}}
        if include_capture_status:
            proof['response'] = {key: capture.get(key) for key in ('status', 'bodyComplete', 'validationRequired', 'gaps')}
            proof['documentLimits'] = []
            rejected = consumed.get('rejectedEdges', [])
            known_rows = {item['rowId'] for item in request['rows']}
            if not isinstance(rejected, list) or any(not isinstance(edge, dict) for edge in rejected):
                raise NotFoundError('FIELD_EMPTY_DOCUMENT_LIMIT_INVALID', status=503)
            for edge in rejected:
                if edge.get('code') != 'ROW_MATERIAL_LIMIT' or edge.get('resource') != 'rowDocuments': continue
                rows = edge.get('rowIds')
                if (not isinstance(rows, list) or not rows or any(not isinstance(rid, str) for rid in rows)
                        or len(set(rows)) != len(rows) or not set(rows) <= known_rows
                        or not isinstance(edge.get('locator'), dict) or not edge['locator']
                        or not re.fullmatch('[0-9a-f]{64}', str(edge.get('proposalId', '')))
                        or type(document_limit) is not int or document_limit < 1
                        or any(consumed_plan.get('usageByRow', {}).get(rid, {}).get('rowDocuments', -1) < document_limit for rid in rows)):
                    raise NotFoundError('FIELD_EMPTY_DOCUMENT_LIMIT_INVALID', status=503)
                if row_id not in rows:
                    continue  # Valid shared-capture sibling receipt is not this row's omission.
                # No rejected URL is retained. Use its exact typed proposal,
                # and exclude any current-row admission of the same address.
                admitted_later = any(w['workId'] in associated
                    and w['body'].get('materialClass') == 'PDF' and w['body'].get('addressRef')
                    and digest({'parentRef': consumed['parentRef'], 'extractionRef': consumed['extractionRef'],
                        'locator': edge['locator'], 'kind': 'PDF', 'exactSha256': w['body']['addressRef']['exactSha256']}) == edge['proposalId']
                    for w in work)
                current_binding = plan.get('bindingsByProposalId', {}).get(edge['proposalId'], {})
                if row_id in current_binding.get('rowIds', []) or admitted_later: continue
                proof['documentLimits'].append({'material': 'DOCUMENT', 'rowIds': edge['rowIds'],
                    'proposalId': edge['proposalId'], 'code': edge['code'], 'resource': edge['resource'],
                    'receiptSha256': consumed_sha, 'edgeSha256': digest(edge), 'parentRef': consumed['parentRef'],
                    'extractionRef': consumed['extractionRef'], 'locatorSha256': digest(edge['locator'])})
        if definitions[wid].get('materialClass')=='HTML':
            original=store._exact_url(connection,project_id,request,definitions[wid],
                **({'source_url_scope': source_url_scope} if source_url_scope is not None else {}))
            target=definitions[wid] if retained else store.captured_work(connection,project_id,request,definitions[wid],capture,
                **({'source_url_scope': source_url_scope} if source_url_scope is not None else {}))
            final=store._exact_url(connection,project_id,request,target,
                **({'source_url_scope': source_url_scope} if source_url_scope is not None else {}))
            proof.update(originalUrlSha256=digest(validate_url(original).safe_url),finalUrlSha256=digest(validate_url(final).safe_url))
        result.append(proof)
    return result


def read_authority(connection, envelope, *, locked=None, settings=None):
    return _read_authority(connection, envelope, locked=locked, family='ROW_NOT_FOUND', settings=settings)


def _read_evidence_graph(connection, params, request, plan, *, plan_scope=None):
    # One statement snapshot; transmit each immutable plan only once.
    from product_mvp.operator.collection_plan_reads import read_work_plans
    records,plan_records=read_work_plans(connection,params,plan_scope=plan_scope)
    origins={}
    for rev,origin,sha in plan_records:
        if (rev in origins or digest(origin)!=sha
                or origin.get('requestFingerprint')!=request['fingerprint'] or rev>plan['planRevision']):
            raise NotFoundError('ROW_NOT_FOUND_UNAVAILABLE',status=503)
        indexed={}
        for item in origin['work']:
            indexed.setdefault(item['workId'],[]).append(item)
        origins[rev]=indexed
    work=[]
    for wid,body,state,reason,attempt,generation,rev in records:
        if rev not in origins or origins[rev].get(wid,[])!=[body]:
            raise NotFoundError('ROW_NOT_FOUND_UNAVAILABLE',status=503)
        work.append(dict(workId=wid,body=body,state=state,reason=reason,attemptCount=attempt,
                         assignmentGeneration=generation,planRevision=rev))
    bindings=[{'workId':r[0],'rowId':r[1]} for r in connection.execute('SELECT work_id,row_id FROM m02_http_work_bindings '
        'WHERE project_id=%s AND request_id=%s AND request_version=%s ORDER BY work_id,row_id',params)]
    events=[{'eventId':str(r[0]),'workId':r[1],'kind':r[2],'body':r[3],'_sha':r[4]} for r in connection.execute(
        'SELECT event_id,work_id,kind,body,body_sha256 FROM m02_work_events WHERE project_id=%s AND request_id=%s '
        'AND request_version=%s ORDER BY sequence',params)]
    if any(digest(e['body'])!=e.pop('_sha') for e in events):
        raise NotFoundError('ROW_NOT_FOUND_UNAVAILABLE',status=503)
    if request.get('executionMode') == 'RETAINED_PROCESSING_V1':
        # Keep integrity validation above; these operational diagnostics carry no row evidence.
        events = [event for event in events if not (
            event['workId'] is None and event['kind'] == 'RETAINED_DOCUMENT_INPUT_HOLD'
            and event['body'].get('format') == 'M02_RETAINED_DOCUMENT_HOLD_V1')]
    return work, bindings, events


def _retained_field_graph(connection, authority_read, project, retained_inputs, authority, now):
    from product_mvp.collection.project_retention import ProjectInputs, ProjectMembers
    lineage_sha, parent, plan_ref, members = retained_inputs
    refs = {member['captureId']: member for member in members}
    params = (project, parent['requestId'], parent['requestVersion'])
    record = connection.execute('''SELECT body,body_sha256 FROM m02_plan_versions
        WHERE project_id=%s AND request_id=%s AND request_version=%s AND plan_revision=%s''',
        (*params, plan_ref['planRevision'])).fetchone()
    if (not record or digest(record[0]) != record[1] or record[1] != plan_ref['sha256']
            or record[0].get('requestFingerprint') != parent['fingerprint']
            or parent.get('resourcePolicyRef') != authority['refs'].get('RESOURCE')):
        raise NotFoundError('RETAINED_FIELD_GRAPH_NOT_CURRENT', status=503)
    plan = record[0]
    work, bindings, events = _read_evidence_graph(connection, params, parent, plan)
    closure = _field_empty_material_closure(connection, project, parent, work, bindings, now,
        authority_read=authority_read,
        retained_refs=ProjectMembers(refs) if isinstance(retained_inputs, ProjectInputs) else refs,
        retained_lineage=lineage_sha)
    from product_mvp.operator.denied_image_dependencies import denied_image_dependencies
    try:
        denied = denied_image_dependencies(authority_read, project, parent, plan_ref, work, bindings, events,
                                           lineage=lineage_sha)
    except (KeyError, TypeError, ValueError) as error:
        raise NotFoundError('RETAINED_FIELD_GRAPH_NOT_CURRENT', status=503) from error
    return {'request': parent, 'plan': plan, 'work': work, 'bindings': bindings, 'events': events,
            'materialClosure': closure, 'deniedDependenciesByRow': denied}


def _retained_row_field_graph(connection, project, parent, row_id, document_limit):
    from product_mvp.collection.contracts import CollectionError

    related = {item['workId'] for item in parent['bindings'] if item['rowId'] == row_id}
    try:
        sources = _candidate_sources(connection, project, parent['request'], parent['plan'],
            parent['work'], parent['events'], row_id, related, include_capture_status=True,
            document_limit=document_limit)
    except (CollectionError, NotFoundError):
        return None
    if not sources:
        return None
    limits = {limit['proposalId']: limit for source in sources for limit in source['documentLimits']}
    denied = parent['deniedDependenciesByRow'].get(row_id, [])
    return {**{key: value for key, value in parent.items() if key != 'deniedDependenciesByRow'},
            'candidateSources': sources, 'deniedDependencies': denied,
            'materialClosure': {**parent['materialClosure'], 'documentLimits': list(limits.values())}}


def _sealed_proof(connection, read, request, plan, bindings, frozen, now, settings, packages, *, verify_bytes):
    """Bind the current seal and verify any earlier packages on which it relies."""
    from product_mvp.collection.production_store import ProductionCollectionStore
    from .review_expiry import SealedReview
    project = request['projectId']

    def load(req, ref, model, links):
        if not req['rows'] or any(_integrity_reason(connection, project, req, ref, row['rowId'], package_cache=packages)
                                  for row in req['rows']):
            raise NotFoundError('REVIEW_PACKAGE_INVALID', status=503)
        package = packages[project, ref['packageId'], ref['revision'], ref['fingerprint']][0]
        if package['content']['planRef']['sha256'] != digest(model):
            raise NotFoundError('REVIEW_PACKAGE_INVALID', status=503)
        return SealedReview(connection, req, package, links)

    if (frozen['planRef']['sha256'] != digest(plan) or frozen['preparedTaskRef'] != request['preparedTaskRef']
            or frozen['inputBindingsRef']['sha256'] != digest(request['inputBindings'])):
        raise NotFoundError('REVIEW_PACKAGE_INVALID', status=503)
    root = load(request, frozen['packageRef'], plan, bindings)
    queue = list(root.parents(connection, request))
    checked = set()
    while queue:
        req, ref, originals = queue.pop()
        params = (project, req['requestId'], req['requestVersion'])
        model = ProductionCollectionStore.latest_plan(connection, project, req)
        work, links, events = _read_evidence_graph(connection, params, req, model)
        if _revoked(events) or _revoked(work):
            raise NotFoundError('SOURCE_ACCESS_REVOKED', status=503)
        proof = load(req, ref, model, links)
        proof.require_originals(originals)
        if params not in checked:
            closure = _field_empty_material_closure(connection, project, req, work, links, now,
                authority_read=read, sealed=proof, settings=settings)
            proof.finish(closure, settings, verify_bytes=verify_bytes)
            checked.add(params)
            queue.extend(proof.parents(connection, req))
    return root


def _read_authority(connection, envelope, *, locked=None, family, settings=None, _plan_scope=None, _media_jobs=None):
    """Common frozen snapshot reads; each action validates its own outcome policy."""
    from product_mvp.runtime.bridge_scope import resolve_current_bridge_selection
    from product_mvp.inputs.prepared import resolve_prepared_readonly
    from product_mvp.inputs.store import _snapshot_integrity
    from product_mvp.collection.production_store import ProductionCollectionStore, production_gate, _SourceUrlReadScope
    from product_mvp.collection.production_authority import ProductionAuthority
    envelope.pop('_galleryReplay', None)
    report=envelope['report']; project=report['projectId']; runtime=report.get('adapterRunId')
    if type(runtime) is not int: return {}
    run=connection.execute('SELECT scope,input_snapshot_id,status FROM adapter_runs WHERE id=%s AND project_id=%s',
        (runtime,project)).fetchone()
    if not run or run[0].get('orchestrator')!='m02-bridge-v1': return {}
    frozen=run[0]['frozenBridge']
    retained = (_plan_scope.retained_for(connection, settings, project, adapter_run_id=runtime)
                if _plan_scope is not None and locked is None else None)
    current = (retained[0]['selected'] if retained is not None else
               resolve_current_bridge_selection(connection, project, settings=settings, adapter_run_id=runtime)['selected'])
    resolved=resolve_prepared_readonly(connection,project,frozen['preparedTaskRef']['taskId'])
    with connection.cursor() as cursor:
        if not _snapshot_integrity(cursor,run[1])['verified']:
            raise NotFoundError('ROW_NOT_FOUND_UNAVAILABLE',status=503)
    head=connection.execute('SELECT active_request_id,active_request_version,revision FROM m02_collection_heads WHERE project_id=%s',
        (project,)).fetchone()
    if not head or not head[0]: raise NotFoundError('ROW_NOT_FOUND_UNAVAILABLE',status=503)
    request=ProductionCollectionStore._request(connection,project,head[0],head[1])
    from product_mvp.runtime.retained_successor import MODE, current_metadata
    retained_mode = request.get('executionMode') == MODE
    retained_inputs = None
    if retained_mode and current and current['adapterRunId'] == runtime:
        if retained is not None and retained[1] == request and current['frozenBridge'] == frozen:
            retained_inputs = retained[2]
        else:
            retained_inputs = current_metadata(connection, project, request, runtime, frozen, material_inputs=True)
    retained_authority = retained_inputs[0] if retained_inputs is not None else None
    params=(project,str(head[0]),head[1])
    plan_record=connection.execute('SELECT body,body_sha256 FROM m02_plan_versions WHERE project_id=%s AND request_id=%s '
        'AND request_version=%s ORDER BY plan_revision DESC LIMIT 1',params).fetchone()
    if not plan_record or digest(plan_record[0])!=plan_record[1] or plan_record[0].get('requestFingerprint')!=request['fingerprint']:
        raise NotFoundError('ROW_NOT_FOUND_UNAVAILABLE',status=503)
    plan=plan_record[0]
    stored_rows=connection.execute('SELECT row_id,ordinal,body,body_sha256 FROM m02_collection_rows '
        'WHERE project_id=%s AND request_id=%s AND request_version=%s ORDER BY ordinal',params).fetchall()
    if (len(stored_rows)!=len(request['rows']) or any(rid!=expected['rowId'] or ordinal!=index
            or body!=expected or digest(body)!=sha for index,((rid,ordinal,body,sha),expected)
            in enumerate(zip(stored_rows,request['rows'],strict=True)))):
        raise NotFoundError('ROW_NOT_FOUND_UNAVAILABLE',status=503)
    work, bindings, events = _read_evidence_graph(connection, params, request, plan, plan_scope=_plan_scope)
    from product_mvp.collection.sources import _CurrentAuthorityReadMemo
    authority_read = _UnlockedReads(connection)
    if locked is None:
        authority_read._current_authority_memo = _CurrentAuthorityReadMemo.bind(authority_read)
    from product_mvp.collection.contracts import CollectionError
    from product_mvp.collection.sources import _current, utc
    try:
        authority = locked[2] if locked else ProductionAuthority().read_locked(authority_read, project)
        grants = list(_current(authority_read, project, 'access'))
    except CollectionError as error:
        if retained_mode or error.code != 'CORRUPT_SOURCE_AUTHORITY':
            raise
        # _current uses the same code for missing heads, stale heads and bad bytes.
        # Only an expired, still pinned grant with a missing head is a closed review.
        latest = connection.execute('''SELECT DISTINCT ON (v.grant_id)
                v.grant_id,v.version,v.body_sha256,v.body,h.version
            FROM m02_http_access_versions v LEFT JOIN m02_http_access_heads h USING (project_id,grant_id)
            WHERE v.project_id=%s ORDER BY v.grant_id,v.version DESC''', (project,)).fetchall()
        missing = [body for _, _, _, body, current_version in latest if current_version is None]
        pins = [{'grantId': gid, 'version': version, 'sha256': sha} for gid, version, sha, _, _ in latest]
        if (not missing or pins != request['grantRefs']
                or any(current_version not in (None, version) or digest(body) != sha
                       for _, version, sha, body, current_version in latest)):
            raise
        instant = connection.execute('SELECT transaction_timestamp()').fetchone()[0]
        if any(utc(body['validUntil']) > instant for body in missing):
            raise
        return {}
    now=connection.execute('SELECT transaction_timestamp()').fetchone()[0].isoformat()
    gate=production_gate(resolved,authority,resolved['guard'],now,request,
        active=(str(head[0]),head[1])==(request['requestId'],request['requestVersion']),purpose='PRODUCER_READ')
    refs = [{'grantId': g['grantId'], 'version': g['version'], 'sha256': sha} for g, sha in grants]
    same = (request.get('grantRefs') == authority['grantRefs'] == refs
            and all(not g['revoked'] and utc(g['validFrom']) <= utc(now) for g, _ in grants))
    grants_current = same and all(utc(now) < utc(g['validUntil']) for g, _ in grants)
    replay = (same and not grants_current and not retained_mode and gate['allowed']
              and request['grantRevision'] == authority['grantRevision']
              and request['configurationRevision'] == authority['configurationRevision']
              and run[2] in {'SUCCEEDED', 'WAITING_FOR_APPROVAL'}
              and current and current['adapterRunId'] == runtime and current['frozenBridge'] == frozen
              and not _revoked(events) and not _revoked(work))
    stable={'grantsCurrent':grants_current,'guard':resolved['guard'],
            'head':{k:resolved['head'][k] for k in ('activeTaskId','producerGeneration','appliedBasis','markRevision')},
            'authority':{k:authority[k] for k in ('configurationRevision','grantRevision','refs','grantRefs','status')},
            'collectionHeadRevision':head[2]}
    if retained_mode:
        stable['retainedSuccessorSha256'] = retained_authority
    # One snapshot; retain exactly the historical target-map observation.
    from product_mvp.operator.revision_store import m04_history_statement
    m04_rows=connection.execute(m04_history_statement(connection, '''WITH scoped_m04 AS (
        SELECT e.id,e.target_key,e.action,e.run_id,e.revision_sha256
        FROM operator_review_events e JOIN operator_review_revisions r
            ON r.run_id=e.run_id AND r.revision_sha256=e.revision_sha256
        WHERE e.run_id=%s
    ), referenced_m04_revisions AS (
        SELECT r.revision_sha256,jsonb_typeof(r.payload) AS payload_type,
            r.payload ? 'reviewTargets' AS targets_present,
            r.payload->'reviewTargets' AS review_targets
        FROM operator_review_revisions r JOIN (
            SELECT DISTINCT run_id,revision_sha256 FROM scoped_m04
        ) e USING(run_id,revision_sha256)
    ) SELECT 0 AS record_kind,id,target_key,action,revision_sha256,
             NULL::text AS payload_type,NULL::boolean AS targets_present,
             NULL::jsonb AS review_targets FROM scoped_m04
      UNION ALL
      SELECT 1 AS record_kind,NULL::bigint AS id,NULL::text AS target_key,
             NULL::text AS action,revision_sha256,payload_type,targets_present,
             review_targets FROM referenced_m04_revisions
      ORDER BY record_kind,id,revision_sha256'''),(report['runId'],))
    m04_records=[]
    m04_payloads={}
    for kind,i,key,action,revision,payload_type,present,targets in m04_rows:
        if kind==0:
            m04_records.append((i,key,action,revision))
        elif kind==1:
            if revision in m04_payloads or payload_type!='object' or type(present) is not bool:
                raise NotFoundError('ROW_NOT_FOUND_UNAVAILABLE',status=503)
            # Preserve absence versus explicit null and every malformed map value.
            m04_payloads[revision]={'reviewTargets':targets} if present else {}
        else:
            raise NotFoundError('ROW_NOT_FOUND_UNAVAILABLE',status=503)
    if set(m04_payloads)!={revision for _,_,_,revision in m04_records}:
        raise NotFoundError('ROW_NOT_FOUND_UNAVAILABLE',status=503)
    m04=[(i,k,action,m04_payloads[revision]) for i,k,action,revision in m04_records]
    source_url_scope = _SourceUrlReadScope.create(connection)
    material_closure = None
    retained_graph = None
    from product_mvp.collection.project_retention import ProjectInputs
    project_replay = isinstance(retained_inputs, ProjectInputs)
    if retained_inputs is not None and (family == 'FIELD_EMPTY' or project_replay and family in {
            'ROW_LEAVE_EMPTY', 'ROW_RESOLUTIONS'}):
        from product_mvp.collection.contracts import CollectionError
        try:
            retained_graph = _retained_field_graph(connection, authority_read, project, retained_inputs,
                                                   authority, now)
        except (CollectionError, NotFoundError):
            pass  # Current row audit is still readable; field absence stays closed.
    package_cache = {} if family == 'FIELD_EMPTY' or replay else None
    if replay or any(item.get('reason') == 'RETAINED_CAPTURE_REUSED' for item in work) or (not retained_mode and family == 'FIELD_EMPTY'
                  and any(r.get('bridge', {}).get('outcome') == 'FOUND' for r in report['rows'])):
        from product_mvp.collection.contracts import CollectionError
        try:
            if replay:
                proof = _sealed_proof(connection, authority_read, request, plan, bindings, frozen, now, settings,
                    package_cache, verify_bytes=locked is None)
            material_closure = _field_empty_material_closure(connection, project, request, work, bindings, now, authority_read=authority_read,
                sealed=proof if replay else None, settings=settings,
                **({'source_url_scope': source_url_scope} if source_url_scope is not None else {}))
            if replay:
                proof.finish(material_closure, settings, verify_bytes=locked is None)
                if locked is None and family == 'FIELD_EMPTY':
                    # Server-private. Never hand off a pins-only M02 check or a partial replay.
                    from product_mvp.collection.historical_grant import ReviewedCaptures
                    envelope['_galleryReplay'] = ReviewedCaptures(
                        id(connection), now, digest(request), proof.verified,
                        (project, report['runId'], runtime, envelope['revisionSha256']), frozen['packageRef'])
                stable['grantsCurrent'] = grants_current = True
        except (CollectionError, KeyError, TypeError, ValueError, AttributeError, IndexError) as error:
            if not replay and not isinstance(error, (CollectionError, NotFoundError)):
                raise
            material_closure = {'format': 'FIELD_EMPTY_MATERIAL_CLOSURE_V1', 'ledgerSettled': False,
                'work': {}, 'integrityReason': getattr(error, 'code', 'REVIEW_CAPTURE_PROOF_INVALID')}
    media_resolver = None
    if family == 'FIELD_EMPTY' and _media_jobs and material_closure is not None:
        from product_mvp.operator.media_alias_authority import MediaAliasAuthority
        media_resolver = MediaAliasAuthority(connection,project=project,request=request,resolved=resolved,settings=settings,
            work=work,bindings=bindings,closure=material_closure,plan=plan,source_url_scope=source_url_scope)
    inventory_reader = media_resolver
    if family == 'FIELD_EMPTY' and _media_jobs and retained_graph is not None:
        from product_mvp.operator.media_alias_authority import MediaAliasAuthority
        # This reader addresses a different request. Never share the current URL scope.
        inventory_reader = MediaAliasAuthority(connection, project=project, request=retained_graph['request'],
            resolved=resolved, settings=settings, work=retained_graph['work'], bindings=retained_graph['bindings'],
            closure=retained_graph['materialClosure'], plan=retained_graph['plan'])
    basis_fragments=_LeaveEmptyBasisFragments()
    output={}
    for row in report['rows']:
        rid=row['rowId']; match=re.fullmatch(r'runtime-row-([1-9][0-9]*)',rid)
        if not match: continue
        rr=int(match[1])
        record=connection.execute('''SELECT r.product_row_id,r.status,p.source_row_number,p.part_number,p.input_snapshot
            FROM adapter_row_runs r JOIN product_rows p ON p.id=r.product_row_id
            WHERE r.id=%s AND r.adapter_run_id=%s AND p.input_snapshot_id=%s''',(rr,runtime,run[1])).fetchone()
        if not record: raise NotFoundError('ROW_NOT_FOUND_UNAVAILABLE',status=503)
        product,status,source,part,raw=record; m01=raw.get('m01',{}); mid=m01.get('rowId')
        selected=[r for r in resolved['task']['manifest']['rows'] if r['rowId']==mid]
        bridge=row.get('bridge',{})
        negative=bridge.get('outcome')=='NOT_FOUND_WITHOUT_FALLBACK'
        leave_empty=bridge.get('outcome')=='INCOMPLETE' or bridge.get('status') in {'HOLD','NEEDS_OPERATOR'}
        applicable={'ROW_NOT_FOUND':negative,'ROW_LEAVE_EMPTY':leave_empty,
            'ROW_RESOLUTIONS':negative or leave_empty,
            # One verified snapshot serves existing row resolutions and the
            # separate field-empty projector. Their eligibility stays separate.
            'FIELD_EMPTY':negative or leave_empty or bridge.get('outcome')=='FOUND' and bridge.get('identityStatus')=='EXACT'}[family]
        integrity_reason = None
        if current and current['adapterRunId'] == runtime and applicable:
            integrity_reason = (material_closure.get('integrityReason') if replay else
                _integrity_reason(connection, project, request, frozen.get('packageRef'), mid, package_cache=package_cache))
        associated={b['workId'] for b in bindings if b['rowId']==mid}
        state=plan.get('productDiscovery',{}).get(mid,{})
        candidate_sources=(_candidate_sources(connection,project,request,plan,work,events,mid,associated,
                include_capture_status=family=='FIELD_EMPTY' and bridge.get('outcome')=='FOUND' and bridge.get('identityStatus')=='EXACT',
                document_limit=authority['bodies']['RESOURCE'].get('rowDocuments') if family=='FIELD_EMPTY' else None,
                retained_work=(material_closure or {}).get('work'),
                **({'source_url_scope': source_url_scope} if source_url_scope is not None else {}))
            if not retained_mode and applicable and current and current['adapterRunId']==runtime
            and (not replay or grants_current)
            and any(stage.get('candidates') for stage in state.get('stages',[])) else [])
        extracted=[]
        for table in ('evidence','field_candidates','assets'):
            for item in connection.execute(f'SELECT x.id FROM {table} x JOIN job_runs j ON j.id=x.created_by_job_run_id '
                'WHERE j.adapter_run_id=%s AND j.adapter_row_run_id=%s ORDER BY x.id',(runtime,rr)):
                extracted.append({'kind':table,'id':int(item[0])})
        for item in connection.execute('SELECT id FROM candidate_identity_decisions WHERE adapter_row_run_id=%s ORDER BY id',(rr,)):
            extracted.append({'kind':'identity','id':int(item[0])})
        for item in connection.execute('SELECT product_row_id FROM bridge_row_bindings WHERE project_id=%s AND runtime_run_id=%s '
                'AND product_row_id=%s',(project,runtime,product)):
            extracted.append({'kind':'binding','id':int(item[0])})
        for item in connection.execute("SELECT id,output FROM job_runs WHERE adapter_run_id=%s AND adapter_row_run_id=%s "
                "AND stage_code='EXTRACTION' AND (status<>'CANCELLED' OR output IS NOT NULL) ORDER BY id",(runtime,rr)):
            extracted.append({'kind':'extraction-job','id':int(item[0]),'output':item[1]})
        resolutions=[{'decisionId':str(r[0]),'action':'ROW_NOT_FOUND','revisionBefore':r[1],'cascadeDigest':r[2]}
            for r in connection.execute('SELECT id,revision_before,cascade_digest FROM operator_row_not_found_events '
                'WHERE project_id=%s AND adapter_run_id=%s AND adapter_row_run_id=%s ORDER BY created_at,id',(project,runtime,rr))]
        relevant=[]
        for i,k,action,saved in m04:
            target=envelope['reviewTargets'].get(k) or saved.get('reviewTargets',{}).get(k,{})
            if target.get('rowId')==rid or target.get('kind')=='RUN' and action in {'STOP','REJECT'}:
                relevant.append({'id':int(i),'targetKey':k,'action':action})
        # Raw bridge projection has already verified the persisted IDENTITY output.
        a={'projectId':project,'runtimeRunId':runtime,'runtimeRowId':rid,'productRowId':int(product),
            'm01RowId':mid,'sourceRow':source,'preparedTaskRef':frozen['preparedTaskRef'],
            'inputSnapshotId':run[1],'requestRef':{k:request[k] for k in ('requestId','requestVersion','fingerprint')},
            'frozenBridge':frozen,'sourceReviewRevision':envelope['revisionSha256'],
            'currentAuthorityDigest':digest({**stable,**({'candidateSources':candidate_sources} if candidate_sources else {})}),
            'current':bool(current and current['adapterRunId']==runtime),
            'scopeVerified':len(selected)==1 and selected[0]['sourceRow']==source and selected[0]['partText']==part,
            'authorityCurrent':retained_authority is not None if retained_mode else gate['allowed'] and grants_current,
            'integrityReason':integrity_reason,'terminal':run[2] in {'SUCCEEDED','WAITING_FOR_APPROVAL'} and status=='SUCCEEDED',
            'bridgeVerified':negative,
            'bridge':deepcopy(bridge),
            'request':request,'plan':plan,'work':work,'bindings':bindings,'events':events,'candidateSources':candidate_sources,
            'extraction':extracted,'m04Decisions':relevant,'resolutions':resolutions}
        if (family == 'FIELD_EMPTY' and material_closure is not None
                and bridge.get('outcome') == 'FOUND' and bridge.get('identityStatus') == 'EXACT'):
            a['materialClosure'] = {**material_closure, 'documentLimits': list({entry['proposalId']: entry
                for source in candidate_sources for entry in source.get('documentLimits', [])}.values())}
            a['currentAuthorityDigest'] = digest({'authority': a['currentAuthorityDigest'],
                'materialClosure': material_closure.get('sha256'), 'documentLimits': a['materialClosure']['documentLimits']})
            ref = frozen.get('packageRef') or {}
            saved = package_cache.get((project, ref.get('packageId'), ref.get('revision'), ref.get('fingerprint')))
            selected = state.get('selected')
            if saved and selected and not integrity_reason:
                a['mediaBindingSha256'] = _field_empty_media_binding(saved[0], mid, selected, candidate_sources, material_closure)
                if (media_resolver is not None and rid in _media_jobs and a['mediaBindingSha256']
                        and all(a.get(k) is True for k in ('current','scopeVerified','authorityCurrent','terminal'))
                        and not material_closure.get('integrityReason')):
                    a['mediaAliasAuthority'] = media_resolver.resolve(package=saved[0],row_id=mid,selected=selected,
                        sources=candidate_sources,output=_media_jobs[rid]['output'],assets=row.get('assets',[]),
                        asset_issues=row.get('assetIssues',[]),document_limits=a['materialClosure']['documentLimits'])
                    a['currentAuthorityDigest'] = digest({'authority':a['currentAuthorityDigest'],
                        'mediaAliasAuthority':a['mediaAliasAuthority']})
        if (retained_graph is not None and not integrity_reason and bridge.get('outcome') == 'FOUND'
                and bridge.get('identityStatus') == 'EXACT'):
            historical = _retained_row_field_graph(connection, project, retained_graph, mid,
                authority['bodies']['RESOURCE'].get('rowDocuments'))
            if historical is not None:
                a['retainedFieldInputs'] = historical
        if (inventory_reader is not None and rid in _media_jobs and not integrity_reason
                and bridge.get('outcome') == 'FOUND' and bridge.get('identityStatus') == 'EXACT'
                and all(a.get(k) is True for k in ('current', 'scopeVerified', 'authorityCurrent', 'terminal'))
                and not a.get('mediaAliasAuthority', {}).get('verified')):
            # Separate from V3 completeness. A blocked download can still leave
            # a verified manifest of candidates on the retained product page.
            from product_mvp.operator.unconfirmed_inventory import partial_manifest
            job_output = _media_jobs[rid]['output']
            inventory_package = _partial_package(connection, package_cache, project, a, mid, job_output)
            if inventory_package is not None:
                a['partialInventorySha256'] = partial_manifest(inventory_reader, inventory_package,
                    a.get('retainedFieldInputs', a), mid, row, job_output)
        if (project_replay and retained_graph is not None and not integrity_reason
                and bridge.get('outcome') == 'FOUND' and bridge.get('status') == 'HOLD'):
            # A retained request itself has no work. For an explicit human
            # leave-empty question, expose only the verified predecessor graph.
            # Keep the successor requestRef, bridge and authority in the basis.
            historical = _retained_row_field_graph(connection, project, retained_graph, mid,
                authority['bodies']['RESOURCE'].get('rowDocuments'))
            if historical is not None:
                a.update(cascade_material(historical), candidateSources=historical['candidateSources'])
                a['currentAuthorityDigest'] = digest({'successor': a['currentAuthorityDigest'],
                    'predecessor': retained_authority, 'closure': historical['materialClosure']['sha256'],
                    'candidateSources': historical['candidateSources']})
        a['leaveEmptyHistory']=_leave_empty_history(connection,a)
        a['currentLeaveEmpty']=any(e['basisDigest']==_leave_empty_basis_digest(a,_fragments=basis_fragments) for e in a['leaveEmptyHistory'])
        output[rid]=a
    return output


def project(report, authority):
    cascade_cache={}
    projections={rid:project_authority(a,_cascade_cache=cascade_cache) for rid,a in authority.items()}
    for row in report.get('rows',[]):
        row.pop('rowNotFound',None); row.pop('canMarkNotFound',None); row.pop('notFoundRevision',None)
        if row['rowId'] in projections: row['rowNotFound']=projections[row['rowId']]
    retained=[{'rowId':rid,'events':p['events'],'valid':p['valid'],'revision':p['notFoundRevision']}
              for rid,p in sorted(projections.items()) if p['events']]
    report.pop('rowResolutionDigest',None)
    if retained: report['rowResolutionDigest']=digest(retained)


def append(store, project_id, row_id, body, session):
    import psycopg
    from psycopg.types.json import Jsonb
    from product_mvp.collection.production_store import ProductionCollectionStore
    body=command(body)
    if not re.fullmatch(r'runtime-row-[1-9][0-9]*',row_id):
        raise NotFoundError('ROW_NOT_FOUND_NOT_ALLOWED','ROW_SCOPE_MISMATCH')
    payload={'rowId':row_id,**body}
    for attempt in range(3):
        try:
            with store.connect() as connection:
                connection.execute('SET TRANSACTION ISOLATION LEVEL SERIALIZABLE')
                connection.execute("SET LOCAL lock_timeout='5s'")
                connection.execute("SET LOCAL statement_timeout='30s'")
                connection.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,11))',
                    (f'q9-command:{project_id}:{body["requestId"]}',))
                replay=connection.execute('SELECT request_payload,response_payload FROM operator_row_not_found_events '
                    'WHERE project_id=%s AND request_id=%s',(project_id,body['requestId'])).fetchone()
                if replay:
                    if replay[0]!=payload: raise NotFoundError('ROW_NOT_FOUND_REQUEST_REUSED')
                    return replay[1]
                collection=ProductionCollectionStore('',connection_factory=store.connect)
                locked=collection._lock(connection,project_id)
                run_id=f'{project_id}-runtime-{body["runtimeRunId"]}'
                connection.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,11))',(run_id,))
                connection.execute('SELECT id FROM adapter_runs WHERE id=%s AND project_id=%s FOR UPDATE',
                    (body['runtimeRunId'],project_id)).fetchone()
                connection.execute('SELECT id FROM adapter_row_runs WHERE id=%s AND adapter_run_id=%s FOR UPDATE',
                    (int(row_id.removeprefix('runtime-row-')),body['runtimeRunId'])).fetchone()
                envelope=store._raw_envelope(connection,run_id)
                a=read_authority(connection,envelope,locked=locked,settings=getattr(store,'settings',None)).get(row_id)
                if a is None: raise NotFoundError('ROW_NOT_FOUND_NOT_ALLOWED','NOT_M01')
                p=project_authority(a)
                if not p['canMarkNotFound']: raise NotFoundError('ROW_NOT_FOUND_NOT_ALLOWED',p['reason'])
                if body['expectedRevision']!=p['notFoundRevision']: raise NotFoundError('REVISION_CHANGED')
                decision=str(uuid4())
                resolution={'decisionId':decision,'action':'ROW_NOT_FOUND','cascadeDigest':p['cascadeDigest'],
                            'revisionBefore':p['notFoundRevision']}
                after=revision(a,[resolution])
                now=connection.execute('SELECT clock_timestamp()').fetchone()[0]
                response={'requestId':body['requestId'],'projectId':project_id,'rowId':row_id,
                    'runtimeRunId':body['runtimeRunId'],'decisionId':decision,'rowState':'notFound',
                    'canMarkNotFound':False,'revisionBefore':p['notFoundRevision'],'revisionAfter':after,
                    'cascadeDigest':p['cascadeDigest'],'decidedAt':now.isoformat()}
                inserted=connection.execute('''INSERT INTO operator_row_not_found_events
                    (id,project_id,adapter_run_id,adapter_row_run_id,product_row_id,m01_row_id,request_id,
                     request_payload,session_sha256,created_at,revision_before,revision_after,cascade_digest,
                     authority_payload,response_payload) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING response_payload''',
                    (decision,project_id,a['runtimeRunId'],int(row_id.removeprefix('runtime-row-')),a['productRowId'],
                     a['m01RowId'],body['requestId'],Jsonb(payload),hashlib.sha256(session.encode()).hexdigest(),now,
                     p['notFoundRevision'],after,p['cascadeDigest'],Jsonb({k:a[k] for k in ('preparedTaskRef',
                     'requestRef','frozenBridge','currentAuthorityDigest','inputSnapshotId','sourceRow')}),Jsonb(response)))
                return inserted.fetchone()[0]
        except psycopg.errors.SerializationFailure:
            if attempt==2: raise NotFoundError('ROW_NOT_FOUND_UNAVAILABLE',status=503) from None
        except psycopg.errors.UniqueViolation as error:
            if (error.diag.table_name!='operator_row_not_found_events'
                    or error.diag.constraint_name!='operator_row_not_found_events_project_id_request_id_key'):
                raise
            if attempt==2: raise NotFoundError('ROW_NOT_FOUND_UNAVAILABLE',status=503) from None
