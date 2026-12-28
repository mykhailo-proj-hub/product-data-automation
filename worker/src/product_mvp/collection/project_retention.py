"""Offline authority for one complete, sealed project manifest. No HTTP capability."""
from typing import NamedTuple
from uuid import NAMESPACE_URL, uuid5

from product_mvp.inputs.intake.workflow_store import PostgresWorkflowStore
from . import admin, contracts as c
from .retained_processing_core import (
    VALIDITY, _authorization_ref, _read_receipt, document_authority_lock_key, renew_receipt, valid_until)
from .sources import _current, utc


FORMAT = 'M02_PROJECT_RETAINED_APPROVAL_V1'
MANIFEST = 'M02_PROJECT_RETAINED_MANIFEST_V1'
PROCESSOR = 'M03_RETAINED_PARTS_V1'


class ProjectInputs(NamedTuple):
    lineage: str
    request: dict
    plan_ref: dict
    members: list


class ProjectMembers(dict):
    """Only capture pins from metadata verified for every project part."""

    def has_revalidation(self, body, sha):
        return (body.get('status') == 304 and body.get('rawBlob') is None
                and self.get(body['responseId']) == capture_ref(body, sha))


def capture_ref(body, sha):
    return {'requestId': body['requestId'], 'requestVersion': body['requestVersion'],
            'captureId': body['responseId'], 'captureSha256': sha,
            'blobSha256': (body.get('rawBlob') or {}).get('sha256')}


def _require(ok):
    if not ok:
        raise ValueError('PROJECT_RETAINED_APPROVAL_REQUIRED')


def lock(connection, project):
    if connection.execute('SHOW transaction_isolation').fetchone()[0] != 'serializable':
        raise ValueError('BRIDGE_SERIALIZABLE_TRANSACTION_REQUIRED')
    connection.execute('SELECT pg_advisory_xact_lock(%s)', (document_authority_lock_key(project),))
    return admin._lock(connection, project)[1]


def _id(project, sha, action):
    return str(uuid5(NAMESPACE_URL, f'{FORMAT}:{project}:{sha}:{action}'))


class _Snapshot:
    # _current normally locks HTTP authority. Metadata reads already own a
    # repeatable snapshot and may run under a read-only database role.
    def __init__(self, connection):
        self.connection = connection

    def execute(self, sql, args):
        return self.connection.execute(sql.removesuffix(' FOR SHARE OF h'), args)


def check_grants(connection, project, request, now):
    # An elapsed acquisition window is allowed only with the sealed admission proof.
    current = list(_current(connection, project, 'access'))
    refs = [{'grantId': g['grantId'], 'version': g['version'], 'sha256': sha} for g, sha in current]
    versions = connection.execute('''SELECT configuration_revision,grant_revision FROM m02_authority_heads
        WHERE project_id=%s''', (project,)).fetchone()
    _require(versions == (request['configurationRevision'], request['grantRevision'])
             and refs and request['grantRefs'] == refs
             and all(not g['revoked'] and utc(g['validFrom']) <= now for g, _ in current))


def _validate(project, manifest, decision):
    _require(isinstance(decision, dict) and set(decision) == {
        'actorKind', 'purpose', 'projectId', 'decisionRef', 'ownerWords', 'manifestSha256'}
        and decision['actorKind'] == 'HUMAN' and decision['purpose'] == 'RETAINED_PROCESSING'
        and decision['projectId'] == manifest['projectId'] == project
        and manifest['format'] == MANIFEST and manifest['processor'] == PROCESSOR
        and all(type(decision[k]) is str and decision[k].strip() for k in ('decisionRef', 'ownerWords'))
        and decision['manifestSha256'] == c.digest(manifest))


def _install(connection, project, manifest, decision):
    """The caller has rebuilt the manifest under the installation-owner lock."""
    _validate(project, manifest, decision)
    key = _id(project, decision['manifestSha256'], 'install')
    command, sha, previous = admin._command(connection, project, key, FORMAT, decision)
    if previous is None:
        now = connection.execute('SELECT clock_timestamp()').fetchone()[0]
        previous = admin._receipt(connection, project, command, sha, {
            'format': FORMAT, 'projectId': project, 'commandId': command,
            'manifest': manifest, 'decision': decision, 'members': manifest['captures'],
            'installedAt': now.isoformat(), 'validUntil': (now + VALIDITY).isoformat()})
    reference = _authorization_ref(previous)
    require_current(connection, project, reference)
    return reference


def _load(connection, project, reference):
    _require(isinstance(reference, dict) and set(reference) == {'authorizationId', 'sha256'})
    receipt = _read_receipt(connection, project, reference['authorizationId'])
    _require(receipt and receipt.get('format') == FORMAT and receipt.get('projectId') == project
             and _authorization_ref(receipt) == reference)
    manifest, decision = receipt['manifest'], receipt['decision']
    _validate(project, manifest, decision)
    _require(receipt['commandId'] == _id(project, decision['manifestSha256'], 'install')
             and receipt['members'] == manifest['captures'])
    return receipt


def require_current(connection, project, reference):
    receipt = _load(connection, project, reference)
    guard = PostgresWorkflowStore('')._guard(connection, lock=False)
    isolation, now = connection.execute("SELECT current_setting('transaction_isolation'),clock_timestamp()").fetchone()
    revoked = _id(project, receipt['decision']['manifestSha256'], 'revoke')
    _require(not connection.autocommit and isolation in ('repeatable read', 'serializable')
             and guard['status'] == 'READY' and guard['restoreGeneration'] == receipt['manifest']['restoreGeneration']
             and utc(receipt['installedAt']) <= now < valid_until(connection, project, receipt, _key(project, receipt))[0]
             and utc(receipt['validUntil']) - utc(receipt['installedAt']) == VALIDITY
             and _read_receipt(connection, project, revoked) is None)
    return receipt


def _key(project, receipt):
    return lambda action: _id(project, receipt['decision']['manifestSha256'], action)


def renew(connection, project, reference, decision):
    """Another 30 days for the same sealed manifest. It adds no page, no request and no approval of facts."""
    guard = lock(connection, project)
    receipt = _load(connection, project, reference)
    _require(guard['status'] == 'READY' and guard['restoreGeneration'] == receipt['manifest']['restoreGeneration']
             and _read_receipt(connection, project, _key(project, receipt)('revoke')) is None)
    return renew_receipt(connection, project, receipt, decision, _key(project, receipt))


def revoke(connection, project, reference):
    """An immutable tombstone for this approval only, independent of dispatch grants."""
    lock(connection, project)
    receipt = _load(connection, project, reference)
    key = _id(project, receipt['decision']['manifestSha256'], 'revoke')
    kind = 'M02_PROJECT_RETAINED_REVOCATION_V1'
    command, sha, previous = admin._command(connection, project, key, kind, reference)
    if previous:
        return previous
    # A writer whose serializable snapshot predates this tombstone must
    # conflict on the same locked head even though its revision is unchanged.
    connection.execute('UPDATE m02_collection_heads SET revision=revision WHERE project_id=%s', (project,))
    return admin._receipt(connection, project, command, sha, {
        'format': kind, 'projectId': project, 'commandId': command, 'authorizationRef': reference})


def predecessor_parts(catalogue):
    parts = catalogue['parts']
    if not parts or any(part['completedRowCount'] != part['rowCount']
                        or part['status'] not in ('WAITING_FOR_APPROVAL', 'SUCCEEDED') for part in parts):
        raise ValueError('BRIDGE_RETAINED_INCOMPLETE_PART')
    return [{'number': p['number'], 'rowCount': p['rowCount'], 'predecessorRunId': p['adapterRunId'],
             'partSha256': c.digest(p['bridgePart'])} for p in parts]


def pairs(source, target):
    old, new = predecessor_parts(source), predecessor_parts(target)
    if source['inputSnapshotId'] != target['inputSnapshotId'] or source['contextSha256'] != target['contextSha256']:
        raise ValueError('BRIDGE_RETAINED_LINEAGE_INVALID')
    return [{**a, 'successorRunId': b['predecessorRunId'], 'successorPartSha256': b['partSha256']}
            for a, b in zip(old, new, strict=True)]


def identity(reference, manifest):
    return c.digest({'format': PROCESSOR, 'projectId': manifest['projectId'],
                     'authorizationRef': reference, 'manifestSha256': c.digest(manifest)})


def request_id(key):
    return str(uuid5(NAMESPACE_URL, key + ':request'))


def verify_parts(connection, project, request, parent, old_scope, frozen, receipt, ref):
    """043 anchors the first pair. Rebuild both complete ordered cohorts, including every other pair."""
    from product_mvp.runtime.bridge_scope import load_bridge_parts
    from .discovery_store import DiscoveryStore
    from .store import PostgresCollectionStore

    manifest = receipt['manifest']
    key = identity(ref, manifest)
    _require(request['requestId'] == request_id(key) and request['requestVersion'] == 1
             and request['grantRefs'] == request['availableMethods'] == []
             and request['predecessorRef'] == manifest['requestRef'] and old_scope == manifest['frozenBridge']
             and frozen['packageRef']['packageId'] == str(uuid5(NAMESPACE_URL, key + ':package')))
    check_grants(_Snapshot(connection), project, parent, connection.execute('SELECT transaction_timestamp()').fetchone()[0])
    rows = sorted(parent['rows'], key=lambda r: r['sourceRow'])
    _require([{k: r[k] for k in ('rowId', 'sourceRow', 'partText')} for r in rows] == manifest['rows'])
    old = load_bridge_parts(connection, project, old_scope, rows, context_sha256=manifest['contextSha256'])
    new = load_bridge_parts(connection, project, frozen, request['rows'], context_sha256=manifest['contextSha256'])
    _require(old and new and old['inputSnapshotId'] == manifest['inputSnapshotId']
             and predecessor_parts(old) == manifest['parts'])
    for dep in manifest['dependencies']:
        original = dep['requestRef']
        params = project, original['requestId'], original['requestVersion']
        ancestor = PostgresCollectionStore._request(connection, *params)
        version = connection.execute('''SELECT h.package_id,h.revision,p.fingerprint
            FROM m02_package_heads h JOIN m02_package_revisions p USING(project_id,package_id,revision)
            WHERE h.project_id=%s AND h.request_id=%s AND h.request_version=%s''', params).fetchone()
        _require(version and {k: ancestor[k] for k in ('requestId', 'requestVersion', 'fingerprint')} == original
                 and dep['packageRef'] == {'packageId': str(version[0]), 'revision': version[1], 'fingerprint': version[2]}
                 and c.digest(DiscoveryStore.latest_plan(connection, project, ancestor)) == dep['planSha256'])
    previous = DiscoveryStore.latest_plan(connection, project, parent)
    plan = DiscoveryStore.latest_plan(connection, project, request)
    _require(c.digest(previous) == old_scope['planRef']['sha256']
             and c.digest(plan) == frozen['planRef']['sha256']
             and plan == {'format': 'M02_PLAN_V1', 'planRevision': 1, 'requestFingerprint': request['fingerprint'],
                          'work': [], 'productDiscovery': previous['productDiscovery']})
    return pairs(old, new)
