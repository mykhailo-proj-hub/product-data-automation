"""Read-only verification of retained successor lineage."""
from . import contracts as c, retained_processing_core as retained_processing
from .integrity import require_no_blob_integrity_fence, require_no_integrity_fence
from .packages import blob_references
from .retained_processing_core import LIVE02, successor_authorization_matches


MODE = 'RETAINED_PROCESSING_V1'
FORMAT = 'M02_RETAINED_SUCCESSOR_V1'


def _reference(body):
    return {key: body[key] for key in ('requestId', 'requestVersion', 'fingerprint')}


def _rebase(value, old_ref, new_ref):
    if isinstance(value, dict):
        if value == old_ref:
            return new_ref
        return {key: _rebase(item, old_ref, new_ref) for key, item in value.items()}
    if isinstance(value, list):
        return [_rebase(item, old_ref, new_ref) for item in value]
    return value


class BridgePackageRead:
    """A package validated by the bridge during one retained snapshot read."""

    def __init__(self, restore_generation=None):
        self.binding = None
        self.body = None
        self.digests = None
        self.restore_generation = restore_generation
        self.predecessor_binding = None
        self.predecessor_digests = None

    def load(self, connection, binding):
        from .package_process_cache import VERIFIED_PACKAGES

        return VERIFIED_PACKAGES.load(connection, self.restore_generation, binding)

    def load_successor(self, connection, binding):
        self.body, self.digests = self.load(connection, binding)
        self.binding = binding
        return self.body, self.digests

    def recheck(self, connection, bindings):
        for binding in bindings:
            row = connection.execute('''SELECT fingerprint,content_sha256 FROM m02_package_revisions
                WHERE project_id=%s AND package_id=%s AND revision=%s''',
                binding[:3]).fetchone()
            if row != binding[3:]:
                raise ValueError('Package hash columns changed during retained scan')

    def verify(self, binding, body, digest):
        from product_mvp.inputs.intake.workflow import scoped

        def hashes():
            return (digest({key: value for key, value in body.items() if key != 'fingerprint'}),
                    digest(body['content']))

        self.binding = binding
        self.body = body
        self.digests = scoped((self, binding), hashes)
        return self.digests


def _lineage(connection, project, request, *, bridge_package=None):
    query = '''SELECT s.body,s.body_sha256,s.successor_run_id,s.predecessor_run_id,
            s.authorization_id,s.context_sha256,new_version.body,new_version.fingerprint,new_version.content_sha256,
            old_version.body,old_version.fingerprint,old_version.content_sha256,o.body,o.fingerprint,
            old_run.project_id,old_run.scope,new_run.project_id,new_run.scope,context.context_sha256
        FROM m02_retained_successors s
        JOIN m02_package_revisions new_version ON new_version.project_id=s.project_id
            AND new_version.package_id=s.package_id AND new_version.revision=s.package_revision
        JOIN m02_package_revisions old_version ON old_version.project_id=s.project_id
            AND old_version.package_id=s.predecessor_package_id AND old_version.revision=s.predecessor_package_revision
        JOIN m02_collection_requests o ON o.project_id=s.project_id AND o.request_id=s.predecessor_request_id
            AND o.request_version=s.predecessor_request_version
        JOIN adapter_runs old_run ON old_run.id=s.predecessor_run_id
        JOIN adapter_runs new_run ON new_run.id=s.successor_run_id
        JOIN project_context_versions context ON context.id=new_run.project_context_version_id
        WHERE s.project_id=%s AND s.request_id=%s AND s.request_version=%s'''
    params = (project, request['requestId'], request['requestVersion'])
    process_cache = bridge_package is not None and bridge_package.restore_generation is not None
    reuse = bridge_package is not None and bridge_package.binding is not None
    if process_cache:
        query = query.replace('new_version.body,', 'NULL,').replace('old_version.body,', 'NULL,')
        query = query.replace('context.context_sha256', 'context.context_sha256,'
            'new_version.project_id,new_version.package_id,new_version.revision,'
            'old_version.project_id,old_version.package_id,old_version.revision', 1)
    elif reuse:
        query = query.replace('context.context_sha256', 'context.context_sha256,'
                              'new_version.project_id,new_version.package_id,new_version.revision', 1)
        # Both reads use the same repeatable snapshot. The SQL row, not JSON,
        # must match before reusing its already decoded and verified value.
        query = query.replace('new_version.body,', '''CASE WHEN
            (new_version.project_id,new_version.package_id,new_version.revision,
             new_version.fingerprint,new_version.content_sha256)=(%s,%s,%s,%s,%s)
            THEN NULL ELSE new_version.body END,''')
        params = (*bridge_package.binding, *params)
    row = connection.execute(query, params).fetchone()
    if row and process_cache:
        binding = (*row[19:22], row[7], row[8])
        if binding != bridge_package.binding:
            return None
        old_binding = (*row[22:25], row[10], row[11])
        try:
            old_body, old_digests = bridge_package.load(connection, old_binding)
        except (ValueError, KeyError, TypeError):
            return None
        bridge_package.predecessor_binding = old_binding
        bridge_package.predecessor_digests = old_digests
        return (*row[:6], bridge_package.body, *row[7:9], old_body, *row[10:19])
    if not row or not reuse:
        return row
    package_key = tuple(row[19:22])
    package = (bridge_package.body if row[6] is None and (*package_key, row[7], row[8]) == bridge_package.binding
               else row[6])
    body_key = (package_key[0], str(package_key[1]), package_key[2])
    if (not isinstance(package, dict)
            or tuple(package.get(key) for key in ('projectId', 'packageId', 'revision')) != body_key):
        return None
    return (*row[:6], package, *row[7:19])


def _valid_package(body, fingerprint, content_hash, request, project, *, digests=None):
    return (body['projectId'] == project and body['fingerprint'] == fingerprint
            and (digests[0] if digests is not None else
                 c.digest({k: v for k, v in body.items() if k != 'fingerprint'})) == fingerprint
            and (digests[1] if digests is not None else
                 c.digest(body['content'])) == body['contentSha256'] == content_hash
            and body['content']['requestRef'] == _reference(request)
            and body['content']['preparedTaskRef'] == request['preparedTaskRef']
            and body['content']['inputBindingsRef']['sha256'] == c.digest(request['inputBindings']))


def _expected_record(project, request, package, parent, old_package, old_run, run, context_sha, ref, receipt):
    return {'format': FORMAT, 'projectId': project,
            'successorRequestRef': _reference(request), 'successorPackageRef': _package_ref(package),
            'predecessorRequestRef': _reference(parent), 'predecessorPackageRef': _package_ref(old_package),
            'predecessorRunId': old_run, 'successorRunId': run, 'contextSha256': context_sha,
            'authorizationRef': ref, 'captureRefsSha256': c.digest(receipt['members']),
            'taskRefSha256': c.digest(request['preparedTaskRef']), 'rowsSha256': c.digest(request['rows'])}


def _package_ref(package):
    return {key: package[key] for key in ('packageId', 'revision', 'fingerprint')}


def current_metadata(connection, project, request, adapter_run_id, frozen_scope, *,
                     material_inputs=False, return_package=False, bridge_package=None):
    """Validate current lineage in the caller's snapshot. No blob or HTTP reads."""
    if request.get('executionMode') != MODE:
        return None
    row = (_lineage(connection, project, request, bridge_package=bridge_package) if bridge_package is not None
           else _lineage(connection, project, request))
    if not row:
        return None
    (body, body_sha, successor_id, predecessor_id, authorization_id, context_sha,
     package, package_sha, package_content_sha, old_package, old_sha, old_content_sha, parent,
     parent_sha, old_project, old_scope, new_project, new_scope, run_context_sha) = row
    try:
        authority_ref = body.get('authorizationRef', {})
        grouped = 'parts' in body
        if (body_sha != c.digest(body) or (not grouped and successor_id != adapter_run_id)
                or old_project != project or new_project != project
                or context_sha != run_context_sha or str(authorization_id) != authority_ref.get('authorizationId')
                or c.digest({k: v for k, v in parent.items() if k != 'fingerprint'}) != parent_sha
                or parent['fingerprint'] != parent_sha
                or not (parent['executionMode'] == 'HTTP_HTML_V1'
                        or grouped and parent['executionMode'] == 'HTTP_DOCUMENT_V2')
                or c.digest({k: v for k, v in request.items() if k != 'fingerprint'}) != request['fingerprint']
                or parent['preparedTaskRef'] != request['preparedTaskRef']
                or _rebase(parent['rows'], parent['privateInputRef'], request['privateInputRef']) != request['rows']
                or _rebase(parent['inputBindings'], parent['privateInputRef'], request['privateInputRef']) != request['inputBindings']
                or not _valid_package(old_package, old_sha, old_content_sha, parent, project,
                    digests=bridge_package.predecessor_digests if bridge_package is not None else None)
                or not _valid_package(package, package_sha, package_content_sha, request, project,
                                       digests=(bridge_package.digests if bridge_package is not None
                                                and package is bridge_package.body else None))
                or request['predecessorRef'] != _reference(parent)
                or package['content']['predecessorPackageRef'] != _package_ref(old_package)
                or package['content']['materials'] != old_package['content']['materials']
                or old_scope['frozenBridge']['packageRef'] != _package_ref(old_package)
                or new_scope['frozenBridge'] != frozen_scope or frozen_scope['packageRef'] != _package_ref(package)):
            return None
        if grouped:
            from . import project_retention
            receipt = project_retention.require_current(connection, project, authority_ref)
            parts = project_retention.verify_parts(connection, project, request, parent,
                old_scope['frozenBridge'], frozen_scope, receipt, authority_ref)
            refs = receipt['manifest']['blobRefs']
            require_no_blob_integrity_fence(connection, project, refs)
            if (package['content']['verifiedBlobRefs'] != refs or blob_references(package['content']) != refs
                    or parts[0]['predecessorRunId'] != predecessor_id or parts[0]['successorRunId'] != successor_id
                    or adapter_run_id not in {p['successorRunId'] for p in parts}
                    or context_sha != receipt['manifest']['contextSha256']
                    or old_package['content']['sourceBindingSha256'] != receipt['manifest']['sourceBindingSha256']
                    or package['content'].get('materialUses', []) != old_package['content'].get('materialUses', [])):
                return None
        else:
            receipt = retained_processing.require_current(connection, project, authority_ref)
            if not successor_authorization_matches(project, receipt):
                return None
        expected = _expected_record(project, request, package, parent, old_package, predecessor_id,
                                    successor_id, context_sha, authority_ref, receipt)
        if grouped:
            expected['parts'] = parts
        if body != expected or any((m['requestId'], m['requestVersion']) !=
                (parent['requestId'], parent['requestVersion']) for m in receipt['members']):
            return None
        require_no_integrity_fence(connection, project, request['requestId'], request['requestVersion'])
        require_no_integrity_fence(connection, project, parent['requestId'], parent['requestVersion'])
        require_no_blob_integrity_fence(connection, project, blob_references(old_package['content']))
    except (c.CollectionError, ValueError, KeyError, TypeError):
        return None
    if material_inputs:
        if grouped:
            return project_retention.ProjectInputs(body_sha, parent, old_scope['frozenBridge']['planRef'], receipt['members'])
        return body_sha, parent, old_scope['frozenBridge']['planRef'], receipt['members']
    if return_package:
        return body_sha, package
    return body_sha
