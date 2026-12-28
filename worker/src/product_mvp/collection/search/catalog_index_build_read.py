"""Catalog build orchestration over existing immutable admission and HTTP ledger.

This module never creates M01 inputs, rows, grants, SQL kinds or tables. The
specialized store must be selected explicitly for an authorized prepared task.
The read-only buildRef reader is also usable by installation proof verification.
"""
from copy import deepcopy
from hashlib import sha256
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from .. import contracts as c
from ..historical_grant import checked
from ..http_transport import validate_url, TransportError
from ..exact_url import exact_url
from ..sources import exact_origin, path_scope
from .catalog_index_shape import (PREFIX_BRANCH_KIND, STALE_MANIFEST, UNAVAILABLE_HTML_STATUS,
                                  UNAVAILABLE_HTTP_STATUS_GAP, catalog_manifest_stale, valid_explicit_prefix)

VERSION = 'M02_CATALOG_INDEX_BUILD_V1'
WORK_KIND = 'CATALOG_INDEX_BUILD'


def invalid(reason='CATALOG_INDEX_BUILD_BINDING'):
    c.fail(reason, 'Exact immutable catalog build request, manifest and native work binding required.', 409)


def build_reference(request):
    result = {key: request[key] for key in ('requestId', 'requestVersion', 'fingerprint')}
    try:
        if (str(UUID(result['requestId'])) != result['requestId']
                or not c.strict_integer(result['requestVersion'], 1) or not c.sha256(result['fingerprint'])):
            invalid()
    except (KeyError, TypeError, ValueError, AttributeError):
        invalid()
    return result


def validate_build_spec(value):
    value = c.bounded_json(value, maximum=128000)
    try:
        if set(value) != {'origin', 'branch', 'manifest'}:
            invalid()
        origin = exact_origin(value['origin']); branch = value['branch']; urls = value['manifest']
        branch_fields = {'url', 'productPathPrefix', 'captureRef', 'captureSha256'}
        if (set(branch) not in (branch_fields, branch_fields | {'branchKind'})
                or str(UUID(branch['captureRef'])) != branch['captureRef'] or not c.sha256(branch['captureSha256'])
                or not isinstance(urls, list) or not 1 <= len(urls) <= 512 or len(set(urls)) != len(urls)):
            invalid()
        prefix = branch['productPathPrefix']
        if 'branchKind' in branch:
            if branch['branchKind'] != PREFIX_BRANCH_KIND or not valid_explicit_prefix(prefix):
                invalid()
        elif not path_scope(prefix).endswith('/') or prefix == '/':
            invalid()
        for url in [branch['url'], *urls]:
            parsed = urlsplit(url)
            if (validate_url(url).exact_url != url or parsed.scheme != 'https' or parsed.fragment
                    or 'https://' + parsed.netloc != origin):
                invalid()
        if any(not urlsplit(url).path.startswith(prefix) for url in urls):
            invalid()
    except (KeyError, TypeError, ValueError, AttributeError, TransportError):
        invalid()
    return deepcopy(value)


def _branch_ref(branch):
    return {'urlSha256': c.digest(branch['url']), **{key: branch[key]
        for key in ('productPathPrefix', 'captureRef', 'captureSha256', 'branchKind') if key in branch}}


def _locator(request, spec, url):
    identity = {'format': VERSION, 'buildRef': build_reference(request), 'origin': spec['origin'],
        'branch': _branch_ref(spec['branch']), 'manifestSha256': c.digest(spec['manifest'])}
    return {'kind': WORK_KIND, **identity, 'buildId': c.digest(identity), 'exactSha256': c.digest(url)}


def bind_catalog_index_plan(request, plan, spec, exact_urls, *, branch_evidence_sha256=None,
                            reused_captures_sha256=None, reused_capture_refs=None):
    """Deny-only projection before the ordinary immutable insert; no new work."""
    spec = validate_build_spec(spec)
    result = deepcopy(plan)
    active = [work for work in result['work'] if work['stage'] != 'UNAVAILABLE']
    html = [work for work in active if work['stage'] == 'HTML']
    robots = [work for work in active if work['stage'] == 'ROBOTS']
    if (len(robots) != 1 or len(html) != len(spec['manifest']) or len(active) != len(html) + 1
            or [exact_urls.get(work['workId']) for work in html] != spec['manifest']
            or exact_urls.get(robots[0]['workId']) != spec['origin'] + '/robots.txt'
            or any(work['origin'] != spec['origin'] for work in active)):
        invalid('CATALOG_INDEX_BUILD_PLAN_INCOMPLETE')
    for work in active:
        url = exact_urls[work['workId']]
        if work['addressRef']['exactSha256'] != c.digest(url) or work['resourceId'] != c.digest({'url': url}):
            invalid()
        work['locator'] = _locator(request, spec, url)
    result['catalogIndexBuild'] = {key: active[0]['locator'][key]
        for key in ('format', 'buildRef', 'buildId', 'manifestSha256')}
    if branch_evidence_sha256 is not None:
        if not c.sha256(branch_evidence_sha256):
            invalid()
        result['catalogIndexBuild']['branchEvidenceSha256'] = branch_evidence_sha256
    if reused_captures_sha256 is not None:
        if not c.sha256(reused_captures_sha256) or not isinstance(reused_capture_refs, list) or len(reused_capture_refs) > 32:
            invalid()
        result['catalogIndexBuild']['reusedCapturesSha256'] = reused_captures_sha256
        result['catalogIndexBuild']['reusedCaptureRefs'] = deepcopy(reused_capture_refs)
    result['compatibilityDigest'] = c.digest({key: value for key, value in result.items() if key != 'compatibilityDigest'})
    return result


def _request(connection, project, ref):
    if not isinstance(ref, dict) or set(ref) != {'requestId', 'requestVersion', 'fingerprint'}:
        invalid()
    build_reference(ref)
    row = connection.execute('''SELECT body,fingerprint FROM m02_collection_requests
        WHERE project_id=%s AND request_id=%s AND request_version=%s''',
        (project, ref['requestId'], ref['requestVersion'])).fetchone()
    if (not row or row[0].get('projectId') != project or build_reference(row[0]) != ref
            or row[1] != ref['fingerprint']
            or c.digest({key: value for key, value in row[0].items() if key != 'fingerprint'}) != row[1]):
        invalid()
    return row[0]


def _capture_descriptor(connection, project, capture_id):
    row = connection.execute('''SELECT body,body_sha256,dispatch_id FROM m02_http_captures
        WHERE project_id=%s AND capture_id=%s''', (project, capture_id)).fetchone()
    if not row:
        invalid()
    body = checked(row[0], row[1], 'CORRUPT_CAPTURE')
    dispatch_id = str(row[2])
    dispatch_row = connection.execute('SELECT body,body_sha256 FROM m02_http_dispatches WHERE project_id=%s AND dispatch_id=%s',
        (project, dispatch_id)).fetchone()
    result_row = connection.execute('SELECT body,body_sha256 FROM m02_http_dispatch_results WHERE project_id=%s AND dispatch_id=%s',
        (project, dispatch_id)).fetchone()
    if not dispatch_row or not result_row:
        invalid()
    dispatch = checked(*dispatch_row, 'CORRUPT_DISPATCH')
    result = checked(*result_row, 'CORRUPT_RESULT')
    if (body.get('projectId') != project or body.get('responseId') != capture_id
            or result.get('dispatchId') != dispatch_id or result.get('admitted') is not True
            or result.get('historical') is not False or result.get('captureId') != capture_id
            or result.get('result', {}).get('response') != body
            or any(body.get(key) != dispatch.get(key) for key in
                ('projectId', 'requestId', 'requestVersion', 'requestFingerprint', 'workId', 'attemptId', 'assignmentGeneration'))):
        invalid()
    ref = {key: body[key] for key in ('requestId', 'requestVersion')}
    ref['fingerprint'] = body['requestFingerprint']
    request = _request(connection, project, ref)
    work_row = connection.execute('''SELECT body,plan_revision FROM m02_work_items
        WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s''',
        (project, request['requestId'], request['requestVersion'], body['workId'])).fetchone()
    if not work_row:
        invalid()
    plan_row = connection.execute('''SELECT body,body_sha256 FROM m02_plan_versions
        WHERE project_id=%s AND request_id=%s AND request_version=%s AND plan_revision=%s''',
        (project, request['requestId'], request['requestVersion'], work_row[1])).fetchone()
    if not plan_row or work_row[0] not in checked(*plan_row, 'CORRUPT_PLAN')['work']:
        invalid()
    url = exact_url(connection, project, request, work_row[0])
    blob = body.get('decodedBlob') or (body.get('rawBlob') if body.get('contentEncoding') in ('', 'identity') else None)
    material = work_row[0]['materialClass']
    exact_sha = sha256(url.encode()).hexdigest()
    if (body.get('bodyComplete') is not True or body.get('challengeDetected') is True or not blob
            or body.get('requestedAddress', {}).get('exactSha256') != exact_sha
            or material not in {'ROBOTS', 'HTML', 'SITEMAP'}):
        invalid('CATALOG_INDEX_BUILD_CAPTURE_INCOMPLETE')
    if material == 'HTML' and body.get('status') in UNAVAILABLE_HTML_STATUS:
        if (body.get('redirectProposal') or body.get('redirectChain')
                or (body.get('finalAddress') or {}).get('exactSha256') != exact_sha
                or 'https://' + urlsplit(url).netloc != work_row[0].get('origin')
                or body.get('gaps') not in (None, [], [UNAVAILABLE_HTTP_STATUS_GAP])):
            invalid('CATALOG_INDEX_BUILD_CAPTURE_INCOMPLETE')
    elif (body.get('status') not in ({200, 404, 410} if material == 'ROBOTS' else {200})
            or body.get('gaps') or material in {'HTML', 'SITEMAP'} and not body.get('extractionRef')):
        invalid('CATALOG_INDEX_BUILD_CAPTURE_INCOMPLETE')
    return {'url': url, 'status': body['status'], 'bodyComplete': True, 'bodySha256': blob['sha256'],
        'captureRef': capture_id, 'captureSha256': row[1], 'projectId': project, 'dispatchId': dispatch_id,
        'dispatchSha256': dispatch_row[1], 'resultId': dispatch_id, 'resultSha256': result_row[1],
        'evidenceRole': 'CONFIRMATION' if material == 'HTML' else 'DISCOVERY', 'materialStatus': material,
        'retainedLocator': {'kind': 'ADMITTED_CAPTURE_BODY', 'sha256': blob['sha256'], 'sizeBytes': blob['sizeBytes']}}, body


def _read_binding(connection, project, build_ref):
    request = _request(connection, project, build_ref)
    params = (project, request['requestId'], request['requestVersion'])
    row = connection.execute('''SELECT body,body_sha256 FROM m02_plan_versions
        WHERE project_id=%s AND request_id=%s AND request_version=%s AND plan_revision=1''', params).fetchone()
    if not row:
        invalid()
    plan = checked(*row, 'CORRUPT_PLAN')
    evidence_sha = plan.get('catalogIndexBuild', {}).get('branchEvidenceSha256')
    reused_sha = plan.get('catalogIndexBuild', {}).get('reusedCapturesSha256')
    reused_refs = plan.get('catalogIndexBuild', {}).get('reusedCaptureRefs')
    if (not c.sha256(evidence_sha) or not c.sha256(reused_sha)
            or not isinstance(reused_refs, list) or len(reused_refs) > 32):
        invalid()
    active = [work for work in plan['work'] if work['stage'] != 'UNAVAILABLE']
    if not active or any(work.get('locator', {}).get('kind') != WORK_KIND for work in active):
        invalid()
    marker = active[0]['locator']
    branch_ref = marker['branch']
    branch_capture, _ = _capture_descriptor(connection, project, branch_ref['captureRef'])
    if branch_capture['captureSha256'] != branch_ref['captureSha256'] or c.digest(branch_capture['url']) != branch_ref['urlSha256']:
        invalid()
    spec = {'origin': active[0]['origin'], 'branch': {'url': branch_capture['url'],
        **{key: branch_ref[key] for key in ('productPathPrefix', 'captureRef', 'captureSha256', 'branchKind')
           if key in branch_ref}},
        'manifest': [exact_url(connection, project, request, work)
            for work in active if work['stage'] == 'HTML']}
    urls = {work['workId']: exact_url(connection, project, request, work) for work in active}
    reused_urls, reused_ids = set(), set()
    reused_html_statuses = []
    for ref in reused_refs:
        if not isinstance(ref, dict) or set(ref) != {'captureRef', 'captureSha256', 'exactSha256'}:
            invalid()
        reused, _ = _capture_descriptor(connection, project, ref['captureRef'])
        if (reused['captureSha256'] != ref['captureSha256'] or c.digest(reused['url']) != ref['exactSha256']
                or reused['materialStatus'] != 'HTML' or reused['url'] in spec['manifest']
                or reused['url'] in reused_urls or ref['captureRef'] in reused_ids):
            invalid()
        reused_urls.add(reused['url']); reused_ids.add(ref['captureRef'])
        reused_html_statuses.append(reused['status'])
    expected = bind_catalog_index_plan(request, plan, spec, urls, branch_evidence_sha256=evidence_sha,
        reused_captures_sha256=reused_sha, reused_capture_refs=reused_refs)
    if expected != plan:
        invalid()
    rows = connection.execute('''SELECT work_id,body,state FROM m02_work_items
        WHERE project_id=%s AND request_id=%s AND request_version=%s''', params).fetchall()
    by_work = {work_id: (body, state) for work_id, body, state in rows}
    if any(work['workId'] not in by_work or by_work[work['workId']][0] != work for work in active):
        invalid()
    return request, plan, spec, active, urls, by_work, reused_html_statuses


def read_catalog_index_build(connection, project_id, build_ref):
    """Read-only SQL proof envelope. Blob/grant/content proof is installation's job."""
    request, plan, spec, active, urls, by_work, reused_html_statuses = _read_binding(connection, project_id, build_ref)
    params = (project_id, request['requestId'], request['requestVersion'])
    rows = connection.execute('''SELECT capture_id,work_id FROM m02_http_captures
        WHERE project_id=%s AND request_id=%s AND request_version=%s ORDER BY created_at,capture_id''', params).fetchall()
    allowed = {work['workId'] for work in active}
    captures, seen, failures = [], set(), []
    for capture_id, work_id in rows:
        if work_id not in allowed:
            continue
        try:
            descriptor, body = _capture_descriptor(connection, project_id, str(capture_id))
        except c.CollectionError as error:
            if error.code != 'CATALOG_INDEX_BUILD_CAPTURE_INCOMPLETE':
                raise
            failures.append({'captureRef': str(capture_id), 'workId': work_id,
                'url': urls[work_id], 'reason': error.code})
            continue
        if descriptor['url'] != urls[work_id] or work_id in seen:
            invalid()
        seen.add(work_id); captures.append(descriptor)
    count = connection.execute('''SELECT count(*) FROM m02_http_dispatches
        WHERE project_id=%s AND request_id=%s AND request_version=%s''', params).fetchone()[0]
    if count > len(spec['manifest']) + 1:
        invalid('CATALOG_INDEX_BUILD_ATTEMPT_BOUND')
    order = {url: index for index, url in enumerate([spec['origin'] + '/robots.txt', *spec['manifest']])}
    captures.sort(key=lambda item: order[item['url']])
    html_statuses = [*reused_html_statuses,
                     *(item['status'] for item in captures if item['materialStatus'] == 'HTML')]
    unavailable = sum(status in UNAVAILABLE_HTML_STATUS for status in html_statuses)
    planned_html = len(spec['manifest']) + len(reused_html_statuses)
    stale = catalog_manifest_stale(unavailable, planned_html)
    if stale:
        failures.append({'reason': STALE_MANIFEST, 'unavailable': unavailable, 'plannedHtml': planned_html})
    return {'format': VERSION, 'status': 'COMPLETE' if len(seen) == len(active) and not stale else 'INCOMPLETE',
        **({'reason': STALE_MANIFEST} if stale else {}),
        'buildRef': build_reference(request), 'buildId': active[0]['locator']['buildId'],
        **({'projectCatalog': True} if plan.get('projectCatalog', {}).get('build') else {}),
        'branchEvidenceSha256': plan['catalogIndexBuild']['branchEvidenceSha256'],
        'reusedCapturesSha256': plan['catalogIndexBuild']['reusedCapturesSha256'],
        'origin': spec['origin'], 'branch': spec['branch'], 'manifest': spec['manifest'], 'captures': captures,
        'failures': failures,
        'attemptedRequests': count, 'requiredRequests': len(active) - len(seen),
        'inFlight': any(by_work[work['workId']][1] in {'RUNNING', 'RECONCILIATION_REQUIRED'} for work in active)}
