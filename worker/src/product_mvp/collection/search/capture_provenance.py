"""Read and verify exact admitted capture lineage from SQL and trusted blobs."""
from hashlib import sha256
from urllib.parse import urlsplit

from .. import contracts as c
from ..acquisition import acquisition_byte_cap
from ..blobs import BlobStore, BlobRef
from ..historical_grant import checked, validate_historical_grant
from ..integrity import require_no_blob_integrity_fence
from ..packages import validate_capture, blob_references
from ..sources import resolve_source_roles, scope_matches
from .profile_shape import invalid


def _read(connection, sql, params):
    row = connection.execute(sql, params).fetchone()
    if not row:
        invalid()
    checked(row[0], row[1], 'INVALID_INSTALLED_SEARCH_PASSPORT')
    return row


def retained_capture(connection, project_id, submitted, blob_store):
    """Resolve trusted descriptors from immutable SQL; never open caller paths."""
    if submitted['projectId'] != project_id or type(blob_store) is not BlobStore:
        invalid()
    row = _read(connection, '''SELECT body,body_sha256,response_ref,request_id,request_version,dispatch_id,work_id
        FROM m02_http_captures WHERE project_id=%s AND capture_id=%s''', (project_id, submitted['captureRef']))
    body = row[0]
    dispatch_row = _read(connection, '''SELECT body,body_sha256 FROM m02_http_dispatches
        WHERE project_id=%s AND dispatch_id=%s''', (project_id, submitted['dispatchId']))
    result_row = _read(connection, '''SELECT body,body_sha256,admitted FROM m02_http_dispatch_results
        WHERE project_id=%s AND dispatch_id=%s''', (project_id, submitted['resultId']))
    dispatch, result = dispatch_row[0], result_row[0]
    request_row = connection.execute('''SELECT body,fingerprint FROM m02_collection_requests
        WHERE project_id=%s AND request_id=%s AND request_version=%s''', (project_id, str(row[3]), row[4])).fetchone()
    if (not request_row or request_row[0].get('fingerprint') != request_row[1]
            or c.digest({key: value for key, value in request_row[0].items() if key != 'fingerprint'}) != request_row[1]):
        invalid()
    request = request_row[0]
    work_row = connection.execute('''SELECT body,plan_revision FROM m02_work_items
        WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s''',
        (project_id, request['requestId'], request['requestVersion'], row[6])).fetchone()
    if not work_row:
        invalid()
    plan_row = _read(connection, '''SELECT body,body_sha256 FROM m02_plan_versions
        WHERE project_id=%s AND request_id=%s AND request_version=%s AND plan_revision=%s''',
        (project_id, request['requestId'], request['requestVersion'], work_row[1]))
    work = work_row[0]
    material = submitted['materialStatus']
    if (row[1] != submitted['captureSha256'] or str(row[5]) != submitted['dispatchId']
            or dispatch_row[1] != submitted['dispatchSha256'] or result_row[1] != submitted['resultSha256']
            or work not in plan_row[0]['work'] or dispatch.get('workDefinitionSha256') != c.digest(work)
            or result_row[2] is not True or result.get('admitted') is not True or result.get('historical') is not False
            or result.get('dispatchId') != str(row[5]) or result.get('captureId') != submitted['captureRef']
            or result.get('result', {}).get('response') != body or result['result'].get('responseRef') != row[2]
            or dispatch.get('projectId') != project_id or dispatch.get('requestId') != request['requestId']
            or dispatch.get('requestVersion') != request['requestVersion']
            or dispatch.get('requestFingerprint') != request['fingerprint']
            or dispatch.get('restoreGeneration') != request['preparedTaskRef']['restoreGeneration']
            or body.get('responseId') != submitted['captureRef'] or body.get('workId') != row[6]
            or work.get('stage') != material or work.get('materialClass') != material
            or body.get('intendedMaterialClass') != material
            or body.get('status') != submitted['status'] or body.get('bodyComplete') is not True
            or body.get('method') != 'GET' or body.get('challengeDetected')
            or body.get('redirectProposal') or body.get('redirectChain')
            or any(gap.get('scope') in {'CONTENT_DECODING', 'HTTP_BODY', 'MATERIAL'} for gap in body.get('gaps', []))):
        invalid()
    expected = {'projectId': project_id, 'requestId': request['requestId'],
        'requestVersion': request['requestVersion'], 'requestFingerprint': request['fingerprint'],
        'workId': work['workId'], 'attemptId': dispatch['attemptId'],
        'assignmentGeneration': dispatch['assignmentGeneration'], 'reservationRef': dispatch['reservationId'],
        'grantRef': dispatch['access'], 'sourceRoleRef': dispatch['sourceRole']}
    if any(body.get(key) != value or type(body.get(key)) is not type(value) for key, value in expected.items()):
        invalid()
    validate_capture(body, request)
    target = {**dispatch['work'], **dispatch.get('acquisitionTarget', {})}
    exact = submitted['url']
    # The exact URL is proven by both independent admitted capture hashes and
    # the immutable dispatch's canonical target hash. It supplies no authority.
    if (target.get('workId') != work['workId'] or target['origin'] != 'https://' + urlsplit(exact).netloc
            or target['addressRef']['exactSha256'] != c.digest(exact)
            or body['requestedAddress']['exactSha256'] != sha256(exact.encode()).hexdigest()
            or body['finalAddress']['exactSha256'] != sha256(exact.encode()).hexdigest()):
        invalid()
    validate_historical_grant(connection, project_id, request, target, body, exact)
    role = body['sourceRoleRef']; records = []
    for decision in role.get('decisions', []):
        saved = _read(connection, '''SELECT body,body_sha256 FROM m02_http_source_versions
            WHERE project_id=%s AND source_id=%s AND version=%s''',
            (project_id, decision['sourceId'], decision['version']))
        if (saved[1] != decision['sha256'] or not scope_matches(saved[0], manufacturer=request['manufacturer'],
                origin=target['origin'], path=urlsplit(exact).path or '/', resource_id=target['resourceId'])):
            invalid()
        records.append(saved)
    if (resolve_source_roles(records) != role or role.get('status') != 'SOURCE_ROLE_RECORDED'
            or role.get('role') not in {'MANUFACTURER', 'BRAND', 'REGIONAL'}):
        invalid()
    trusted = body.get('decodedBlob') or (body.get('rawBlob') if body.get('contentEncoding') in ('', 'identity') else None)
    if not trusted:
        invalid()
    ref = BlobRef(trusted['sha256'], trusted['sizeBytes'], trusted['accessDomainHash'])
    byte_cap = (acquisition_byte_cap('SITEMAP', request['effectiveLimits'])
                if material == 'SITEMAP' else request['effectiveLimits']['htmlBytes'])
    if (ref.to_payload() != trusted or ref.sha256 != submitted['bodySha256']
            or submitted['retainedLocator'] != {'kind': 'ADMITTED_CAPTURE_BODY', 'sha256': ref.sha256, 'sizeBytes': ref.size_bytes}
            or ref.size_bytes > byte_cap):
        invalid()
    require_no_blob_integrity_fence(connection, project_id, blob_references(result['result']))
    with blob_store.open_verified(ref, access_domain=dispatch['accessDomain'], byte_limit=max(1, ref.size_bytes)) as stream:
        raw = stream.read(ref.size_bytes + 1)
    if len(raw) != ref.size_bytes or sha256(raw).hexdigest() != ref.sha256:
        invalid()
    return {'url': exact, 'body': raw, 'status': body['status'], 'bodyComplete': True,
        'sourceSha256': ref.sha256, 'captureRef': body['responseId'],
        'evidenceRole': submitted['evidenceRole'], 'responseGaps': [],
        **({'queryPart': submitted['queryPart']} if 'queryPart' in submitted else {})}
