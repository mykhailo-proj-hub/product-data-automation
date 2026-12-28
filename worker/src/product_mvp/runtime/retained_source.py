"""M03-only reader of an exact owner-authorized predecessor."""
from contextlib import contextmanager

from product_mvp.collection import contracts as c, retained_processing
from product_mvp.collection.packages import blob_references

from product_mvp.collection.retained_processing_core import LIVE02, successor_authorization_matches


class RetainedSource:
    def __init__(self, connection, blobs, project, reference, *, sealed_project=False):
        self.connection = connection
        self.blobs = blobs
        self.project = project
        self.reference = reference
        if sealed_project:
            from product_mvp.collection.project_retention import require_current
            self.authorization = require_current(connection, project, reference)
        else:
            self.authorization = retained_processing.require_current(connection, project, reference)
            if not successor_authorization_matches(project, self.authorization):
                raise ValueError('BRIDGE_RETAINED_PREDECESSOR_NOT_APPROVED')
        self.members = {r['captureId']: r for r in self.authorization['members']}
        self.verified = set()
        self.raw = {}
        self.derivatives = set()
        self.source = None
        self.successor = None

    def bind_verified(self, package, snapshot, successor, proof):
        # The project's read has completed the full ADR 0032 byte replay.
        from product_mvp.collection.retained_successor_metadata import _package_ref
        approved = self.authorization['manifest']
        if (approved['frozenBridge']['packageRef'] != _package_ref(package)
                or successor['content']['predecessorPackageRef'] != _package_ref(package)
                or approved['sourceBindingSha256'] != snapshot['semanticHash']
                or set(self.members) != set(proof.verified)
                or any(self.members[k]['captureSha256'] != v[0] for k, v in proof.verified.items())
                or approved['blobRefs'] != proof.refs):
            raise ValueError('BRIDGE_RETAINED_LINEAGE_INVALID')
        self.derivatives = {(ref['storageKey'], proof.domains[ref['accessDomainHash']]) for ref in proof.refs}
        self.source = package, snapshot
        self.successor = successor

    @property
    def root(self):
        return self.blobs.root

    def verify_capture(self, connection, project, request, body, body_hash, response_ref, dispatch):
        member = self.members.get(body['responseId'])
        if (connection is not self.connection or project != self.project
                or not member or (member['requestId'], member['requestVersion'])
                != (request['requestId'], request['requestVersion'])
                or member != retained_processing._capture_ref(body, body_hash)):
            raise ValueError('BRIDGE_RETAINED_LINEAGE_INVALID')
        with retained_processing.open_capture(connection, self.blobs, project, self.reference, member, action='PROCESS'):
            pass
        domain = dispatch['accessDomain']
        raw_key = (body['rawBlob']['storageKey'], domain)
        self.raw[raw_key] = member
        self.derivatives.update((ref['storageKey'], domain) for ref in blob_references([body, response_ref]))
        self.verified.add(member['captureId'])

    def bind(self, package, snapshot, successor):
        if self.verified != set(self.members) or snapshot['discovery'].get('materialUses'):
            raise ValueError('BRIDGE_RETAINED_LINEAGE_INVALID')
        self.source = package, snapshot
        self.successor = successor

    @contextmanager
    def open_verified(self, ref, *, access_domain, byte_limit, deadline_monotonic=None):
        key = ref.storage_key, access_domain
        if ref.size_bytes > byte_limit or key not in self.derivatives:
            c.fail('RETAINED_PROCESSING_DENIED', 'Blob is outside the verified retained inputs.', 403)
        if key in self.raw:
            member = self.raw[key]
            with retained_processing.open_capture(self.connection, self.blobs, self.project, self.reference,
                                                  member, action='PROCESS') as stream:
                yield stream
        else:
            with self.blobs.open_verified(ref, access_domain=access_domain, byte_limit=byte_limit,
                                          deadline_monotonic=deadline_monotonic) as stream:
                yield stream
