"""Historical exact grant checks shared by discovery and owner installation."""
from dataclasses import dataclass
from urllib.parse import urlsplit
from . import contracts as c
from .item_data import method_for


@dataclass(frozen=True)
class ReviewedCaptures:
    """Pins from the completed, byte-verified review in this transaction only."""
    connection_id: int
    transaction_time: str
    request_sha256: str
    verified: dict
    base: tuple
    package_ref: dict
    project_successor: bool = False

    def prior_snapshot(self, locked, capture):
        # Use only a positively admitted revalidation already seen by the
        # complete package proof. No grant is evaluated at an arbitrary time.
        if (not self.project_successor or capture['status'] != 304
                or self.verified.get(capture['responseId'], (None,))[0] != c.digest(capture)):
            raise ValueError('BRIDGE_RETAINED_REVALIDATION_REQUIRED')
        return (*locked[:4], capture['acquiredAt'])

    def require_request(self, connection, request, authority):
        if (id(connection) != self.connection_id or c.digest(request) != self.request_sha256
                or any(request[k] != authority.get(k) for k in ('grantRefs', 'grantRevision', 'configurationRevision'))
                or connection.execute('SELECT transaction_timestamp()').fetchone()[0].isoformat() != self.transaction_time):
            raise ValueError('GALLERY_REVIEW_BINDING_CHANGED')

    def verify_capture(self, connection, project, request, body, body_hash, response_ref, dispatch):
        if self.verified.get(body['responseId']) != (body_hash, c.digest(dispatch)):
            raise ValueError('GALLERY_REVIEW_CAPTURE_CHANGED')


def checked(body, sha, code='CORRUPT_DISCOVERY_HISTORY'):
    if c.digest(body) != sha:
        c.fail(code, 'Immutable discovery/acquisition history failed integrity.', 503)
    return body


def validate_historical_grant(connection,project_id,request,target,capture,exact_url):
    """Historical grant proof precedes classification of current denial."""
    from .sources import validate_grant,grant_allows
    access=capture['grantRef']
    for action,key in [('READ','read'),('ARCHIVE','archive')]:
        ref=access[key]
        record=connection.execute('''SELECT body,body_sha256 FROM m02_http_access_versions
            WHERE project_id=%s AND grant_id=%s AND version=%s''',
            (project_id,ref['grantId'],ref['version'])).fetchone()
        if not record or checked(*record,'CORRUPT_SOURCE_AUTHORITY') is None or record[1]!=ref['sha256']:
            c.fail('CORRUPT_SOURCE_AUTHORITY','Captured source grant proof differs.',503)
        grant=validate_grant(record[0])
        if (ref.get('originGroup')!=grant['originGroup'] or
                ref.get('accessContextVersion')!=grant['accessContextVersion'] or
                access.get('accessContextVersion')!=grant['accessContextVersion'] or
                not grant_allows(grant,manufacturer=request['manufacturer'],origin=target['origin'],
                    path=urlsplit(exact_url).path or '/',
                    resource_id=target['resourceId'],method=method_for(target['materialClass']),purpose=target['purpose'],
                    material_type=target['materialClass'],access_context_version=access['accessContextVersion'],
                    action=action,now=capture['acquiredAt'])):
            c.fail('CORRUPT_SOURCE_AUTHORITY','Captured grant did not authorize its admitted scope.',503)
