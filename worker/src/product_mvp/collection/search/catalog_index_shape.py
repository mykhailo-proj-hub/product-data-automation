"""Pure bounded sitemap catalog profile shapes."""
from ..contracts import CollectionError, fail, sha256, strict_integer
from ..http_transport import TransportError, validate_url
from ..sources import path_scope
from .compact_robots import decode as decode_robots
from .installation import snapshot as legacy_snapshot

KEY = 'sitemapCatalogIndexV1'
SPEC = 'M02_SITEMAP_CATALOG_INSTALL_V1'
MANIFEST = 'M02_SITEMAP_CATALOG_MANIFEST_V1'
PREFIX_BRANCH_KIND = 'URLSET_PATH_PREFIX'
UNAVAILABLE_HTML_STATUS = frozenset((404, 410))
UNAVAILABLE_HTTP_STATUS_GAP = {'code': 'HTTP_STATUS_REQUIRES_COORDINATOR_DECISION', 'scope': 'HTTP_STATUS'}
STALE_MANIFEST = 'CATALOG_INDEX_BUILD_STALE_MANIFEST'


def catalog_manifest_stale(unavailable, planned_html):
    return unavailable * 10 > planned_html


def valid_explicit_prefix(value):
    """Accept a literal, non-root path prefix with a trailing segment boundary."""
    try:
        path = path_scope(value)
    except CollectionError:
        return False
    return (path != '/' and not path.startswith('//') and path.endswith('/') and '%' not in path
            and not any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in path))


def _invalid():
    fail('INVALID_SITEMAP_CATALOG_INDEX', 'Exact admitted sitemap catalog evidence is required.')


def _origin(origin):
    try:
        address = validate_url(origin + '/')
        if origin != 'https://' + address.host or address.host in legacy_snapshot([address.host]):
            _invalid()
    except (TypeError, ValueError, AttributeError, TransportError):
        _invalid()


def _validate_passport(passport):
    if not isinstance(passport, dict) or set(passport) != {
            'origin', 'userAgent', 'robots', 'effectiveIntervalMilliseconds'}:
        _invalid()
    _origin(passport['origin'])
    if not strict_integer(passport['effectiveIntervalMilliseconds'], 5050, 86400000):
        _invalid()
    try:
        robots = decode_robots(passport['robots'], passport['userAgent'])
    except (KeyError, TypeError, ValueError):
        _invalid()
    if robots.state != 'RULES' or robots.policy.decoding_losses:
        _invalid()


def validate_manifest(manifest):
    if (not isinstance(manifest, dict) or set(manifest) != {
            'format', 'projectId', 'revision', 'passport', 'coverage', 'absencePower',
            'proofSha256', 'partSha256', 'installEvidence'} or manifest['format'] != MANIFEST
            or not isinstance(manifest['projectId'], str) or not manifest['projectId']
            or not strict_integer(manifest['revision'], 1)
            or manifest['coverage'] not in {'COMPLETE', 'INCOMPLETE'}
            or manifest['absencePower'] != 'NONE' or not sha256(manifest['proofSha256'])
            or not isinstance(manifest['partSha256'], list)
            or any(not sha256(value) for value in manifest['partSha256'])):
        _invalid()
    _validate_passport(manifest['passport'])
    evidence = manifest['installEvidence']
    if evidence is not None:
        if not isinstance(evidence, dict) or evidence.get('format') != SPEC:
            _invalid()
        validate_catalog_value(evidence)
        if evidence['origin'] != manifest['passport']['origin']:
            _invalid()
    return manifest


def validate_catalog_value(value):
    if isinstance(value, dict) and value.get('format') == MANIFEST:
        return validate_manifest(value)
    fields = {'format', 'origin', 'productPathPrefix', 'robots', 'branch', 'parent', 'buildRef', 'reusedCaptures'}
    if (not isinstance(value, dict) or set(value) not in (fields, fields | {'branchKind'})
            or value['format'] != SPEC or not isinstance(value['productPathPrefix'], str)
            or not value['productPathPrefix'].startswith('/') or not value['productPathPrefix'].endswith('/')
            or len(value['productPathPrefix']) < 3
            or not isinstance(value['buildRef'], dict) or not isinstance(value['reusedCaptures'], list)
            or len(value['reusedCaptures']) > 32
            or any(not isinstance(item, dict) or not isinstance(item.get('url'), str) for item in value['reusedCaptures'])
            or not isinstance(value['robots'], dict) or not isinstance(value['branch'], dict)
            or value['parent'] is not None and not isinstance(value['parent'], dict)):
        _invalid()
    if ('branchKind' in value and (value['branchKind'] != PREFIX_BRANCH_KIND
            or not valid_explicit_prefix(value['productPathPrefix']) or value['parent'] is not None)):
        _invalid()
    _origin(value['origin'])
    return value
