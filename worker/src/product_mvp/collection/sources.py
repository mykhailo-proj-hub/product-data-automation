"""Independent access and source-role decisions; no product identity inference."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import ipaddress
import re
from urllib.parse import urlsplit, unquote
from .contracts import SERIALIZATION, bounded_json, digest, fail, strict_integer
from .item_data import MATERIAL as ITEM_DATA

GRANT_KEYS = {'format', 'grantId', 'version', 'manufacturer', 'origin', 'pathPrefix',
    'resourceId', 'methods', 'purposes', 'materialTypes', 'actions', 'accessContextVersion',
    'validFrom', 'validUntil', 'revoked', 'proofRefs', 'originGroup'}
DECISION_KEYS = {'format', 'sourceId', 'version', 'manufacturer', 'origin', 'pathPrefix',
    'resourceId', 'role', 'region', 'basis', 'proofRefs', 'revoked'}
ROLES = {'MANUFACTURER', 'BRAND', 'REGIONAL', 'EXACT_LINKED_RESOURCE', 'UNCONFIRMED_CANDIDATE'}
BASES = {'PROJECT_DECISION', 'CONFIRMED_PARENT_CONTEXTUAL_LINK', 'MANUAL_OPERATOR_CONFIRMATION'}


def utc(value):
    try:
        result = datetime.fromisoformat(value.replace('Z', '+00:00')) if isinstance(value, str) else value
        if not isinstance(result, datetime) or result.tzinfo is None or result.utcoffset().total_seconds() != 0:
            raise ValueError()
        return result.astimezone(timezone.utc)
    except (ValueError, TypeError, AttributeError):
        fail('INVALID_TIMESTAMP', 'An explicit UTC timestamp is required.')


def exact_origin(value):
    """Strict hostname origin; DNS/socket checks belong to the transport too."""
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        if (not isinstance(value, str) or not host or parsed.scheme != 'https' or parsed.username
                or parsed.password or parsed.path or parsed.query or parsed.fragment
                or parsed.port not in {None, 443} or any(c in value for c in '\\ \r\n\t%')):
            raise ValueError()
        # IP grants are unnecessary for this production composition and easily
        # confused with hostname grants. Public IP literals remain unsupported.
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            raise ValueError()
        encoded = host.encode('idna').decode('ascii').lower()
        if host.endswith('.') or not re.fullmatch(r'[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?', encoded):
            raise ValueError()
        normalized = 'https://' + encoded
        if value != normalized:
            raise ValueError()
        return normalized
    except (ValueError, TypeError, UnicodeError, AttributeError):
        fail('INVALID_ORIGIN', 'Use an exact normalized HTTPS hostname origin.')


def path_scope(path):
    if (not isinstance(path, str) or not path.startswith('/') or len(path) > 4096
            or any(c in path for c in '\\?#\r\n\x00')
            or any(part in {'.', '..'} for part in unquote(path).split('/'))
            or re.search(r'%2f|%5c', path, re.I)):
        fail('INVALID_PATH_SCOPE', 'An unambiguous absolute path scope is required.')
    return path


def text(value, maximum=128):
    return isinstance(value, str) and 1 <= len(value) <= maximum and not any(ord(c) < 32 for c in value)


def _scope(body):
    if (not text(body.get('manufacturer')) or not text(body.get('originGroup', body.get('sourceId')))
            or body.get('resourceId') is not None and not text(body['resourceId'], 512)):
        fail('INVALID_SOURCE_SCOPE', 'Manufacturer, origin group and optional exact resource need stable identities.')
    exact_origin(body['origin']); path_scope(body['pathPrefix'])
    proofs = body.get('proofRefs')
    if (not isinstance(proofs, list) or not 1 <= len(proofs) <= 32
            or any(not text(p, 512) for p in proofs) or len(set(proofs)) != len(proofs)):
        fail('SOURCE_PROOF_REQUIRED', 'An explicit recorded decision or contextual proof reference is required.')
    if type(body.get('revoked')) is not bool or not strict_integer(body.get('version'), 1):
        fail('INVALID_SOURCE_SCOPE', 'Version and revocation flag are required.')


def validate_grant(body):
    body = bounded_json(body, maximum=32000)
    if not isinstance(body, dict) or set(body) != GRANT_KEYS or body['format'] != 'M02_ACCESS_GRANT_V1':
        fail('INVALID_ACCESS_GRANT', 'Complete versioned access grant required.')
    _scope(body)
    if not text(body['grantId']) or not text(body['accessContextVersion']):
        fail('INVALID_ACCESS_GRANT', 'Grant and access-context identity required.')
    allowed = {'methods': {'GET', 'POST'}, 'purposes': {'CANDIDATE_RESEARCH', 'PRODUCT', 'ROBOTS', 'SITEMAP', 'CATALOG', 'SEARCH'},
        'materialTypes': {'HTML', 'ROBOTS', 'SITEMAP', 'PDF', 'IMAGE', 'CATALOG_JSON', ITEM_DATA},
        'actions': {'READ', 'ARCHIVE', 'REDISPLAY', 'REUSE'}}
    for key, choices in allowed.items():
        values = body[key]
        if (not isinstance(values, list) or not values or any(not isinstance(v, str) or v not in choices for v in values)
                or len(set(values)) != len(values)):
            fail('INVALID_ACCESS_GRANT', 'Unsupported or duplicate grant operation.', path=key)
    # POST exists only for one exact item-data address; it never widens another grant.
    if (('POST' in body['methods'] or ITEM_DATA in body['materialTypes'])
            and (body['methods'], body['materialTypes'], body['purposes']) != (['POST'], [ITEM_DATA], ['CANDIDATE_RESEARCH'])
            or body['methods'] == ['POST'] and body['resourceId'] is None):
        fail('INVALID_ACCESS_GRANT', 'POST requires its own grant for one exact item-data address.')
    if utc(body['validUntil']) <= utc(body['validFrom']):
        fail('INVALID_ACCESS_GRANT', 'Grant validity must be a finite positive interval.')
    return body


def validate_source_decision(body):
    body = bounded_json(body, maximum=32000)
    if not isinstance(body, dict) or set(body) != DECISION_KEYS or body['format'] != 'M02_SOURCE_DECISION_V1':
        fail('INVALID_SOURCE_DECISION', 'Complete versioned source-role decision required.')
    _scope(body)
    if (not text(body['sourceId']) or not isinstance(body['role'],str) or body['role'] not in ROLES
            or not isinstance(body['basis'],str) or body['basis'] not in BASES
            or body['region'] is not None and not text(body['region'])):
        fail('INVALID_SOURCE_DECISION', 'Recorded provenance and supported source role required.')
    if body['role'] == 'EXACT_LINKED_RESOURCE' and body['resourceId'] is None:
        fail('INVALID_SOURCE_DECISION', 'A shared CDN decision requires the exact contextual resource.')
    return body


def scope_matches(body, *, manufacturer, origin, path, resource_id):
    exact_origin(origin); path_scope(path)
    prefix = body['pathPrefix']
    return (not body['revoked'] and body['manufacturer'] == manufacturer and body['origin'] == origin
        and (path == prefix or path.startswith(prefix if prefix.endswith('/') else prefix + '/'))
        and (body['resourceId'] is None or body['resourceId'] == resource_id))


def grant_allows(body, *, manufacturer, origin, path, resource_id, method, purpose,
                 material_type, access_context_version, action, now):
    return (scope_matches(body, manufacturer=manufacturer, origin=origin, path=path, resource_id=resource_id)
        and utc(body['validFrom']) <= utc(now) < utc(body['validUntil'])
        and method in body['methods'] and purpose in body['purposes'] and material_type in body['materialTypes']
        and action in body['actions'] and access_context_version == body['accessContextVersion'])


class _CurrentAuthorityReadMemo:
    """Private, nonescaping memo owned by one READ ONLY authority reader."""
    def __init__(self, reader):
        self._reader = reader
        self._entries = {}

    @classmethod
    def bind(cls, reader):
        from psycopg.pq import TransactionStatus
        owner = reader.connection
        if (getattr(owner, 'autocommit', None) is not False
                or getattr(getattr(owner, 'info', None), 'transaction_status', None)
                != TransactionStatus.INTRANS):
            return None
        row = owner.execute("SELECT current_setting('transaction_isolation'), "
                            "current_setting('transaction_read_only')").fetchone()
        if (type(row) not in (tuple, list) or len(row) != 2
                or row[0] not in ('repeatable read', 'serializable') or row[1] != 'on'
                or owner.autocommit is not False
                or owner.info.transaction_status != TransactionStatus.INTRANS):
            return None
        return cls(reader)

    def _accepts(self, reader):
        from psycopg.pq import TransactionStatus
        return (reader is self._reader and reader.connection.autocommit is False
                and reader.connection.info.transaction_status == TransactionStatus.INTRANS)


def _current(connection, project_id, kind):
    memo = getattr(connection, '_current_authority_memo', None)
    if not isinstance(memo, _CurrentAuthorityReadMemo) or not memo._accepts(connection):
        memo = None
    key = (project_id, kind)
    if memo is not None and key in memo._entries:
        yield from deepcopy(memo._entries[key])
        return
    # kind is installation code, never an interpolated user supplied identifier.
    table, identity = ('access', 'grant_id') if kind == 'access' else ('source', 'source_id')
    if connection.execute(f'''SELECT EXISTS(SELECT 1 FROM (
        SELECT project_id,{identity},max(version) AS version FROM m02_http_{table}_versions
        WHERE project_id=%s GROUP BY project_id,{identity}) latest
        LEFT JOIN m02_http_{table}_heads h USING(project_id,{identity})
        WHERE h.version IS DISTINCT FROM latest.version)''',(project_id,)).fetchone()[0]:
        fail('CORRUPT_SOURCE_AUTHORITY', 'A required current source-authority head is missing or stale.',503)
    rows = connection.execute(f'''SELECT v.body,v.body_sha256 FROM m02_http_{table}_heads h
        JOIN m02_http_{table}_versions v USING(project_id,{identity},version)
        WHERE h.project_id=%s ORDER BY {identity} FOR SHARE OF h''', (project_id,)).fetchall()
    verified = [] if memo is not None else None
    for body, body_hash in rows:
        if digest(body) != body_hash:
            fail('CORRUPT_SOURCE_AUTHORITY', 'Source authority history failed integrity verification.', 503)
        if verified is not None:
            verified.append((deepcopy(body), body_hash))
        yield body, body_hash
    # Exhaustion proves every original digest check ran; failures never publish.
    if memo is not None and memo._accepts(connection):
        memo._entries[key] = tuple(verified)


def require_access(connection, project_id, *, manufacturer, origin, path, resource_id=None,
                   method='GET', purpose, material_type, access_context_version, action='READ', now=None,
                   exact_resource=False):
    """Caller holds shared guard/M01/authority/M02 locks on this connection."""
    now = now or connection.execute('SELECT clock_timestamp()').fetchone()[0]
    for body, body_hash in _current(connection, project_id, 'access'):
        validate_grant(body)
        if exact_resource and (resource_id is None or body['resourceId'] != resource_id):
            continue
        if grant_allows(body, manufacturer=manufacturer, origin=origin, path=path, resource_id=resource_id,
                method=method, purpose=purpose, material_type=material_type,
                access_context_version=access_context_version, action=action, now=now):
            return {'grantId': body['grantId'], 'version': body['version'], 'sha256': body_hash,
                'serialization': SERIALIZATION, 'originGroup': body['originGroup'],
                'accessContextVersion': body['accessContextVersion']}
    fail('SOURCE_ACCESS_DENIED', 'No current grant permits this exact action and scope.', 403)


def source_role(connection, project_id, *, manufacturer, origin, path, resource_id=None):
    matches = []
    for body, body_hash in _current(connection, project_id, 'source'):
        validate_source_decision(body)
        if scope_matches(body, manufacturer=manufacturer, origin=origin, path=path, resource_id=resource_id):
            matches.append((body,body_hash))
    return resolve_source_roles(matches)


def resolve_source_roles(records):
    """Preserve overlapping current decisions and expose incompatible roles.

    Selection order or a narrower path cannot silently resolve contradictory
    administrator/operator evidence. Read permission remains a separate query.
    """
    decisions = []
    for body, body_hash in records:
        validate_source_decision(body)
        if digest(body) != body_hash:
            fail('CORRUPT_SOURCE_AUTHORITY', 'Source-role decision failed integrity verification.',503)
        if body['revoked']:
            continue
        decisions.append({'sourceId':body['sourceId'],'version':body['version'],'sha256':body_hash,
            'role':body['role'],'region':body['region'],'basis':body['basis'],'proofRefs':body['proofRefs'],
            'scope':{key:body[key] for key in ('manufacturer','origin','pathPrefix','resourceId')}})
    decisions.sort(key=lambda decision:(decision['sourceId'],decision['version']))
    if not decisions:
        return {'role':'UNCONFIRMED_CANDIDATE','status':'SOURCE_ROLE_UNCONFIRMED',
            'decisions':[],'productIdentity':'UNRESOLVED'}
    roles = {(decision['role'],decision['region']) for decision in decisions}
    if len(roles) != 1:
        return {'role':'AMBIGUOUS','status':'SOURCE_ROLE_DECISION_REQUIRED',
            'reasonCode':'CONFLICTING_SOURCE_ROLE_DECISIONS','decisions':decisions,
            'productIdentity':'UNRESOLVED'}
    first = decisions[0]
    return {key:first[key] for key in ('sourceId','version','sha256','role','region','basis','proofRefs')} | {
        'decisions':decisions,'status':'SOURCE_ROLE_RECORDED','productIdentity':'UNRESOLVED'}


class CurrentSourceSnapshot:
    """One writer-owned current authority snapshot, indexed by exact origin.

    Construct from _current under the existing RR/authority locks. The caller
    supplies no classification/grant flags. Source roles remain separate data.
    """
    def __init__(self, grants, decisions):
        self.grants, self.decisions = {}, {}
        for body, sha in grants:
            validate_grant(body)
            if digest(body)!=sha: fail('CORRUPT_SOURCE_AUTHORITY','Access grant failed integrity.',503)
            self.grants.setdefault((body['manufacturer'],body['origin']),[]).append((body,sha))
        for body, sha in decisions:
            validate_source_decision(body)
            if digest(body)!=sha: fail('CORRUPT_SOURCE_AUTHORITY','Source decision failed integrity.',503)
            self.decisions.setdefault((body['manufacturer'],body['origin']),[]).append((body,sha))
        for records in self.grants.values(): records.sort(key=lambda x:x[0]['grantId'])

    @classmethod
    def load(cls, connection, project_id):
        return cls(list(_current(connection,project_id,'access')),list(_current(connection,project_id,'source')))

    def evaluate(self, *, manufacturer, origin, path, resource_id, purpose, material_type, now, method='GET',
                 exact_resource=False):
        # Validate the same exact scope as _access even if there are no matches.
        exact_origin(origin); path_scope(path)
        records=self.grants.get((manufacturer,origin),())
        if exact_resource:
            records=[(body,sha) for body,sha in records if resource_id is not None and body['resourceId']==resource_id]
        roles=resolve_source_roles([(body,sha) for body,sha in self.decisions.get((manufacturer,origin),())
            if scope_matches(body,manufacturer=manufacturer,origin=origin,path=path,resource_id=resource_id)])
        contexts=sorted({body['accessContextVersion'] for body,sha in records})
        args={'manufacturer':manufacturer,'origin':origin,'path':path,'resource_id':resource_id,
              'method':method,'purpose':purpose,'material_type':material_type,'now':now}
        def first(action, context):
            for body, sha in records:
                if grant_allows(body,**args,access_context_version=context,action=action):
                    return {'grantId':body['grantId'],'version':body['version'],'sha256':sha,
                        'serialization':SERIALIZATION,'originGroup':body['originGroup'],'accessContextVersion':context}
        for context in contexts:
            read,archive=first('READ',context),first('ARCHIVE',context)
            if not read or not archive: continue
            if read['originGroup']!=archive['originGroup']:
                fail('INCONSISTENT_ACCESS_SCOPE','Read and retention origin groups disagree.',403)
            return {'access':{'read':read,'archive':archive,'accessContextVersion':context},'sourceRole':roles}
        return {'access':None,'sourceRole':roles}
