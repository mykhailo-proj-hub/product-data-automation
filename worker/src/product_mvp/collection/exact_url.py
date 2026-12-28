"""Exact restricted URL resolution inside its verified SQL snapshot."""
from . import contracts as c
from .domain_boundary import split_address


class _SourceUrlReadScope:
    """Private URL strings verified within one nonescaping authority snapshot."""
    __slots__ = ('_owner', '_aliases', '_entries')

    def __init__(self, owner):
        self._owner = owner
        self._aliases = []
        self._entries = {}

    @classmethod
    def create(cls, connection):
        from psycopg.pq import TransactionStatus
        if (getattr(connection, 'autocommit', None) is not False
                or getattr(getattr(connection, 'info', None), 'transaction_status', None)
                != TransactionStatus.INTRANS):
            return None
        row = connection.execute("SELECT current_setting('transaction_isolation')").fetchone()
        if (type(row) not in (tuple, list) or len(row) != 1 or type(row[0]) is not str
                or row[0] not in ('repeatable read', 'serializable')
                or connection.autocommit is not False
                or connection.info.transaction_status != TransactionStatus.INTRANS):
            return None
        return cls(connection)

    def register_alias(self, owner, alias):
        # Only the authority reader registers its known _UnlockedReads wrapper.
        if owner is self._owner and getattr(alias, 'connection', None) is owner:
            self._aliases.append(alias)

    def _accepts(self, connection):
        from psycopg.pq import TransactionStatus
        return ((connection is self._owner or any(connection is alias for alias in self._aliases))
                and self._owner.autocommit is False
                and self._owner.info.transaction_status == TransactionStatus.INTRANS)

    @staticmethod
    def _key(project_id, request):
        if type(project_id) is not str or type(request) is not dict:
            return None
        request_id, version = request.get('requestId'), request.get('requestVersion')
        if type(request_id) is str and type(version) is int:
            return project_id, request_id, version
        return None

    def lookup(self, connection, project_id, request):
        if not self._accepts(connection):
            return None
        key = self._key(project_id, request)
        entry = self._entries.get(key) if key is not None else None
        if entry is None:
            return None
        # A hit still observes this call's expected hash and original exceptions.
        if entry[0] != request['privateInputRef']['sha256']:
            c.fail('CORRUPT_PRIVATE_INPUT','Controlled source input failed integrity.',503)
        return entry[1]

    def publish(self, connection, project_id, request, verified_sha, urls):
        key = self._key(project_id, request)
        if self._accepts(connection) and key is not None and type(verified_sha) is str:
            self._entries[key] = (verified_sha, urls)


def checked_source_policy(connection, project_id, request):
    row = connection.execute('''SELECT body,body_sha256 FROM m02_http_private_inputs
        WHERE project_id=%s AND request_id=%s AND request_version=%s''',
        (project_id, request['requestId'], request['requestVersion'])).fetchone()
    if not row or c.digest(row[0]) != row[1] or row[1] != request['privateInputRef']['sha256']:
        c.fail('CORRUPT_PRIVATE_INPUT', 'Product discovery requires controlled input evidence.', 503)
    return row[0]['sourcePolicy']


def exact_url(connection, project_id, request, work, *, source_url_scope=None, split=split_address):
    ref=work['addressRef']
    staged_urls = None
    url_scope = source_url_scope if type(source_url_scope) is _SourceUrlReadScope else None
    if ref['kind']=='ROBOTS_BOOTSTRAP':
        url=work['origin']+'/robots.txt'
    elif ref['kind']=='SOURCE_URL':
        urls = url_scope.lookup(connection, project_id, request) if url_scope is not None else None
        if urls is None:
            private=connection.execute('''SELECT body,body_sha256 FROM m02_http_private_inputs
            WHERE project_id=%s AND request_id=%s AND request_version=%s''',
                (project_id,request['requestId'],request['requestVersion'])).fetchone()
            if not private or c.digest(private[0])!=private[1] or private[1]!=request['privateInputRef']['sha256']:
                c.fail('CORRUPT_PRIVATE_INPUT','Controlled source input failed integrity.',503)
            urls=private[0].get('seedUrls', private[0]['sourcePolicy']['sourceUrls']['value'])
            if (url_scope is not None and url_scope._accepts(connection)
                    and url_scope._key(project_id, request) is not None and type(urls) in (list, tuple)
                    and all(type(value) is str for value in urls)):
                staged_urls = (private[1], tuple(urls))
        if not c.strict_integer(ref.get('ordinal'),0,len(urls)-1):
            c.fail('CORRUPT_SOURCE_REFERENCE','Source ordinal is invalid.',503)
        url=split(urls[ref['ordinal']])[0]
    elif ref['kind']=='DISCOVERED_ADDRESS':
        found=connection.execute('''SELECT body,body_sha256 FROM m02_discovery_addresses
            WHERE project_id=%s AND request_id=%s AND request_version=%s AND exact_sha256=%s''',
            (project_id,request['requestId'],request['requestVersion'],ref['exactSha256'])).fetchone()
        if not found or c.digest(found[0])!=found[1]:
            c.fail('CORRUPT_SOURCE_REFERENCE','Restricted discovered address failed integrity.',503)
        url=found[0]['exactUrl']
    else:
        c.fail('CORRUPT_SOURCE_REFERENCE','Unknown controlled address reference.',503)
    if c.digest(url)!=ref['exactSha256']:
        c.fail('CORRUPT_SOURCE_REFERENCE','Exact URL differs from its immutable reference.',503)
    if staged_urls is not None:
        url_scope.publish(connection, project_id, request, *staged_urls)
    return url
