"""Installation-owner authority for exact offline capture reads."""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
import json
from uuid import NAMESPACE_URL, uuid5

from psycopg.pq import TransactionStatus

from product_mvp.inputs.intake.workflow_store import PostgresWorkflowStore

from . import admin, contracts as c
from .blobs import BlobRef
from .integrity import require_no_blob_integrity_fence, require_no_integrity_fence
from .sources import utc


FORMAT = 'M02_RETAINED_PROCESSING_V1'
REVOCATION = 'M02_RETAINED_PROCESSING_REVOKED_V1'
DECISION = 'DR-392-RETAINED'
VALIDITY = timedelta(days=30)
LIVE02 = '2ff912fe487cbc9c39137a847a2e8b3dedf5c6222274c11f902a91cfbe29cc24'
MANIFESTS = {
    '9f901ca6297f3e87689c2d89ff17fa5e7efb9379788186930b5739aa47858139': 2,
    LIVE02: 86,
}


@dataclass(frozen=True)
class _OwnerRetainedScope:
    project: str
    request: tuple[str, int]
    manifest_sha: str
    decision: str
    member_count: int


# тимчасовий борг одного запуску, specs/013 §4.2
_AL30_727 = _OwnerRetainedScope(
    project='al30-727-5d0d9abfe21e40a295ec2c304753af0d',
    request=('6ad3e492-b454-450e-9424-7d9f8e1cdf8a', 1),
    manifest_sha='457765b11ceb8df6c25185a063672162eb655996b54e283058bdb4bd13e90802',
    decision='DR-731-AL30-727-RETAINED',
    member_count=95,
)


def _receipt_id(project, manifest_sha, purpose):
    return str(uuid5(NAMESPACE_URL, f'product-mvp:{FORMAT}:{project}:{manifest_sha}:{purpose}'))


def _capture_ref(capture, capture_sha):
    return {'requestId': capture['requestId'], 'requestVersion': capture['requestVersion'],
            'captureId': capture['responseId'], 'captureSha256': capture_sha,
            'blobSha256': capture['rawBlob']['sha256']}


def _authorization_ref(receipt):
    return {'authorizationId': receipt['commandId'], 'sha256': c.digest(receipt)}


def _read_receipt(connection, project, receipt_id):
    try:
        return admin.read_receipt(connection, project, receipt_id)['receipt']
    except c.CollectionError as error:
        if error.code != 'RECEIPT_NOT_FOUND':
            raise
        return None


RENEWAL = 'M02_RETAINED_RENEWAL_V1'


def valid_until(connection, project, receipt, key):
    """The last owner-approved end. Every renewal is a separate exact receipt for another 30 days."""
    until, reference, number = utc(receipt['validUntil']), _authorization_ref(receipt), 0
    while True:
        number += 1
        command = key(f'renew:{number}')
        renewal = _read_receipt(connection, project, command)
        if renewal is None:
            return until, number
        start, until = utc(renewal['renewedAt']), utc(renewal['validUntil'])
        decision = renewal['decision']
        if (renewal.get('format') != RENEWAL or renewal.get('projectId') != project or renewal.get('commandId') != command
                or renewal.get('number') != number or renewal.get('authorizationRef') != reference
                or until - start != VALIDITY or start < utc(receipt['installedAt'])
                or decision.get('actorKind') != 'HUMAN' or decision.get('authorizationRef') != reference):
            c.fail('RETAINED_RENEWAL_INVALID', 'A retained renewal receipt differs from its authorization.', 403)


def renew_receipt(connection, project, receipt, decision, key):
    """The caller holds the installation-owner lock and has checked revocation and restore scope."""
    reference = _authorization_ref(receipt)
    if (not isinstance(decision, dict)
            or set(decision) != {'actorKind', 'purpose', 'projectId', 'authorizationRef', 'number', 'decisionRef', 'ownerWords'}
            or decision['actorKind'] != 'HUMAN' or decision['purpose'] != 'RETAINED_PROCESSING_RENEWAL'
            or decision['projectId'] != project or decision['authorizationRef'] != reference
            or type(decision['number']) is not int or decision['number'] < 1
            or any(type(decision[k]) is not str or not decision[k].strip() for k in ('decisionRef', 'ownerWords'))):
        c.fail('RETAINED_RENEWAL_DENIED', 'An exact owner decision for this authorization is required.', 403)
    until, following = valid_until(connection, project, receipt, key)
    earlier = [_read_receipt(connection, project, key(f'renew:{n}'))['decision'] for n in range(1, following)]
    used = [d['decisionRef'] for d in earlier if d['number'] != decision['number']] + [(receipt.get('decision') or receipt).get('decisionRef') or '']
    if decision['decisionRef'].strip().casefold() in {ref.strip().casefold() for ref in used}:
        c.fail('RETAINED_RENEWAL_DENIED', 'One owner decision renews once; a new renewal needs its own.', 403)
    command, sha, previous = admin._command(connection, project, key(f"renew:{decision['number']}"), RENEWAL, decision)
    if previous:
        return previous
    if decision['number'] != following:
        c.fail('RETAINED_RENEWAL_STALE', 'Another renewal was recorded first.', 409)
    now = connection.execute('SELECT clock_timestamp()').fetchone()[0]
    return admin._receipt(connection, project, command, sha, {
        'format': RENEWAL, 'projectId': project, 'commandId': command, 'number': following,
        'authorizationRef': reference, 'decision': decision, 'previousValidUntil': until.isoformat(),
        'renewedAt': now.isoformat(), 'validUntil': (now + VALIDITY).isoformat()})


def _manifest_policy(project, manifest_sha):
    if not isinstance(manifest_sha, str):
        return None, None
    if project == _AL30_727.project or manifest_sha == _AL30_727.manifest_sha:
        if (project, manifest_sha) == (_AL30_727.project, _AL30_727.manifest_sha):
            return _AL30_727.member_count, _AL30_727.decision
        return None, None
    return MANIFESTS.get(manifest_sha), DECISION


def _exact_727_members(members):
    if not isinstance(members, list) or len(members) != _AL30_727.member_count:
        return False
    return (all(isinstance(member, dict)
                and set(member) == {'requestId', 'requestVersion', 'captureId', 'captureSha256', 'blobSha256'}
                and type(member['requestVersion']) is int
                and (member['requestId'], member['requestVersion']) == _AL30_727.request
                and isinstance(member['captureId'], str) and member['captureId']
                and c.sha256(member['captureSha256']) and c.sha256(member['blobSha256'])
                for member in members)
            and len({member['captureId'] for member in members}) == _AL30_727.member_count)


def successor_authorization_matches(project, receipt):
    """Check which already verified offline authorization can back a successor."""
    manifest_sha = receipt.get('manifestSha256')
    if project != _AL30_727.project and manifest_sha == LIVE02:
        return True
    return (project == _AL30_727.project and receipt.get('projectId') == project
            and manifest_sha == _AL30_727.manifest_sha and receipt.get('decisionRef') == _AL30_727.decision
            and _exact_727_members(receipt.get('members')))


def install(connection, project, manifest_bytes):
    """Record this decision once per approved manifest in its source project."""
    if not isinstance(manifest_bytes, bytes) or len(manifest_bytes) > 4 * 1024 * 1024:
        c.fail('RETAINED_MANIFEST_NOT_APPROVED', 'The retained manifest is outside the owner decision.', 403)
    manifest_sha = sha256(manifest_bytes).hexdigest()
    count, decision = _manifest_policy(project, manifest_sha)
    if count is None:
        c.fail('RETAINED_MANIFEST_NOT_APPROVED', 'The retained manifest is outside the owner decision.', 403)
    captures = json.loads(manifest_bytes)['captures']
    if len(captures) != count or any(
            item['capture']['projectId'] != project
            or c.digest(item['capture']) != item['captureSha256'] for item in captures):
        c.fail('RETAINED_MANIFEST_NOT_APPROVED', 'The exact scope belongs to its original project.', 403)
    members = [_capture_ref(item['capture'], item['captureSha256']) for item in captures]
    scope = {'manifestSha256': manifest_sha, 'members': members, 'decisionRef': decision}
    if project == _AL30_727.project and not _exact_727_members(members):
        c.fail('RETAINED_MANIFEST_NOT_APPROVED', 'The retained request or members differ from the owner decision.', 403)
    if len({member['captureId'] for member in members}) != len(members):
        c.fail('RETAINED_MANIFEST_NOT_APPROVED', 'Retained capture identities are not unique.', 403)
    _, guard = admin._lock(connection, project)
    key = _receipt_id(project, manifest_sha, 'install')
    command_id, command_hash, previous = admin._command(connection, project, key, FORMAT, scope)
    if previous:
        return _authorization_ref(previous)
    now = connection.execute('SELECT transaction_timestamp()').fetchone()[0]
    receipt = admin._receipt(connection, project, command_id, command_hash, {
        **scope, 'format': FORMAT, 'commandId': command_id, 'projectId': project,
        'restoreGeneration': guard['restoreGeneration'],
        'installedAt': now.isoformat(), 'validUntil': (now + VALIDITY).isoformat(),
    })
    return _authorization_ref(receipt)


def _load(connection, project, reference, guard):
    if (not isinstance(reference, dict) or set(reference) != {'authorizationId', 'sha256'}
            or not c.sha256(reference['sha256'])):
        c.fail('RETAINED_PROCESSING_DENIED', 'An exact retained authorization reference is required.', 403)
    receipt = _read_receipt(connection, project, reference['authorizationId'])
    manifest_sha = receipt.get('manifestSha256') if receipt else None
    count, decision = _manifest_policy(project, manifest_sha)
    if (not receipt or receipt.get('format') != FORMAT or receipt.get('projectId') != project
            or count is None or receipt.get('decisionRef') != decision or _authorization_ref(receipt) != reference
            or receipt.get('commandId') != _receipt_id(project, manifest_sha, 'install')
            or len(receipt.get('members', [])) != count
            or (project == _AL30_727.project and not successor_authorization_matches(project, receipt))
            or guard['status'] != 'READY' or receipt.get('restoreGeneration') != guard['restoreGeneration']):
        c.fail('RETAINED_PROCESSING_DENIED', 'Retained authority or its restore scope differs.', 403)
    return receipt


def document_authority_lock_key(project):
    c.project(project)
    return int.from_bytes(sha256(('M02_RETAINED_DOCUMENT_AUTHORITY:' + project).encode()).digest()[:8],
                          'big', signed=True)


def revoke(connection, project, reference):
    """Revoke only the separate offline authority; preserve every grant/version."""
    connection.execute('SELECT pg_advisory_xact_lock(%s)', (document_authority_lock_key(project),))
    _, guard = admin._lock(connection, project)
    receipt = _load(connection, project, reference, guard)
    key = _receipt_id(project, receipt['manifestSha256'], 'revoke')
    command_id, command_hash, previous = admin._command(connection, project, key, REVOCATION, reference)
    return previous or admin._receipt(connection, project, command_id, command_hash, {
        'format': REVOCATION, 'commandId': command_id, 'projectId': project, 'authorizationRef': reference,
    })


def _historical_capture(connection, project, reference, restore_generation, *, store):
    request_id, version, capture_id = (reference[key] for key in ('requestId', 'requestVersion', 'captureId'))
    row = connection.execute('''SELECT work_id,dispatch_id,body,body_sha256,response_ref
        FROM m02_http_captures WHERE project_id=%s AND request_id=%s AND request_version=%s AND capture_id=%s''',
        (project, request_id, version, capture_id)).fetchone()
    if row is None:
        c.fail('RETAINED_CAPTURE_NOT_CURRENT', 'The exact historical capture is unavailable.', 403)
    work_id, dispatch_id, body, body_sha, response_ref = row
    if (c.digest(body) != body_sha or _capture_ref(body, body_sha) != reference or body['projectId'] != project
            or body['workId'] != work_id or body['bodyComplete'] is not True):
        c.fail('RETAINED_CAPTURE_NOT_CURRENT', 'The retained capture or its blob identity differs.', 403)
    request = store._request(connection, project, request_id, version)
    dispatch = store._dispatch(connection, project, str(dispatch_id))
    result = store._result(connection, project, str(dispatch_id))
    if (not dispatch or not result or result.get('admitted') is not True or result.get('captureId') != capture_id
            or result.get('result', {}).get('response') != body
            or result.get('result', {}).get('responseRef') != response_ref
            or dispatch['projectId'] != project or dispatch['requestId'] != request_id
            or dispatch['requestVersion'] != version or dispatch['workId'] != work_id
            or dispatch['requestFingerprint'] != request['fingerprint']
            or dispatch['attemptId'] != body['attemptId']
            or dispatch['assignmentGeneration'] != body['assignmentGeneration']
            or dispatch['restoreGeneration'] != restore_generation
            or dispatch['access'] != body['grantRef']):
        c.fail('RETAINED_HISTORICAL_GRANT_INVALID', 'The original capture is not bound to its admitted dispatch.', 403)
    target = dict(dispatch['work'])
    if dispatch['acquisitionTarget']:
        target.update(dispatch['acquisitionTarget'])
    store.validate_discovery_grant(connection, project, request, target, body)
    return body, dispatch['accessDomain']


def require_current(connection, project, authorization_ref):
    """Metadata authority. This never opens bytes, allocates work, or dispatches."""
    if connection.autocommit is not False or connection.info.transaction_status != TransactionStatus.INTRANS:
        c.fail('RETAINED_SNAPSHOT_REQUIRED', 'Retained processing requires an active consistent snapshot.', 409)
    isolation, now = connection.execute("SELECT current_setting('transaction_isolation'), clock_timestamp()").fetchone()
    if isolation not in ('repeatable read', 'serializable'):
        c.fail('RETAINED_SNAPSHOT_REQUIRED', 'Retained processing requires repeatable read or serializable.', 409)
    guard = PostgresWorkflowStore('')._guard(connection, lock=False)
    receipt = _load(connection, project, authorization_ref, guard)
    revoked = _receipt_id(project, receipt['manifestSha256'], 'revoke')
    if (_read_receipt(connection, project, revoked) is not None
            or not utc(receipt['installedAt']) <= now < valid_until(connection, project, receipt,
                lambda purpose: _receipt_id(project, receipt['manifestSha256'], purpose))[0]
            or utc(receipt['validUntil']) - utc(receipt['installedAt']) != VALIDITY):
        c.fail('RETAINED_PROCESSING_DENIED', 'The exact retained authority is expired, revoked or out of scope.', 403)
    return receipt


def renew(connection, project, reference, decision):
    connection.execute('SELECT pg_advisory_xact_lock(%s)', (document_authority_lock_key(project),))
    _, guard = admin._lock(connection, project)
    receipt = _load(connection, project, reference, guard)
    if _read_receipt(connection, project, _receipt_id(project, receipt['manifestSha256'], 'revoke')) is not None:
        c.fail('RETAINED_PROCESSING_DENIED', 'A revoked authority cannot be renewed.', 403)
    return renew_receipt(connection, project, receipt, decision,
                         lambda purpose: _receipt_id(project, receipt['manifestSha256'], purpose))


@contextmanager
def open_capture(connection, blobs, project, authorization_ref, capture_ref, *, action, store):
    """Open only the original local bytes inside the caller's RR snapshot."""
    if action != 'PROCESS':
        c.fail('RETAINED_PROCESSING_NETWORK_FORBIDDEN', 'Retained authority only authorizes local processing.', 403)
    receipt = require_current(connection, project, authorization_ref)
    if capture_ref not in receipt['members']:
        c.fail('RETAINED_PROCESSING_DENIED', 'The exact retained authority is out of scope.', 403)
    capture, domain = _historical_capture(connection, project, capture_ref, receipt['restoreGeneration'], store=store)
    raw = capture['rawBlob']
    require_no_integrity_fence(connection, project, capture_ref['requestId'], capture_ref['requestVersion'])
    require_no_blob_integrity_fence(connection, project, [raw])
    ref = BlobRef(raw['sha256'], raw['sizeBytes'], raw['accessDomainHash'])
    if ref.to_payload() != raw:
        c.fail('RETAINED_CAPTURE_NOT_CURRENT', 'Retained bytes failed canonical blob binding.', 403)
    with blobs.open_verified(ref, access_domain=domain, byte_limit=max(1, ref.size_bytes)) as stream:
        yield stream
