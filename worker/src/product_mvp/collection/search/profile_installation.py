"""Compact immutable profile reads; never opens or reparses retained HTML."""
from copy import deepcopy
from urllib.parse import urlsplit

from ..contracts import SERIALIZATION, digest, fail, sha256, strict_integer
from ..discovery import official_candidate
from .installation import snapshot as legacy_snapshot
from .profile_shape import CONFIG_ID, KEY, FORMAT, CAPTURE_KEYS, validate_registry
from .catalog_index_profile import KEY as CATALOG_INDEX, load_index, validate_manifest


def _profile_ref(ref):
    if (not isinstance(ref, dict) or set(ref) != {'kind', 'id', 'version', 'sha256', 'serialization'}
            or ref['kind'] != 'COLLECTION' or ref['id'] != CONFIG_ID
            or not strict_integer(ref['version'], 1) or not sha256(ref['sha256'])
            or ref['serialization'] != SERIALIZATION):
        fail('SEARCH_PASSPORT_REGISTRY_CHANGED', 'Exact persisted COLLECTION profile reference required.', 409)


def is_profile(ref):
    return isinstance(ref, dict) and ref.get('id') == CONFIG_ID


def read_profile(connection, project_id, ref, domains, *, parts=None):
    """Read exact immutable profile bytes, never use a supplied profile body."""
    _profile_ref(ref)
    row = connection.execute('''SELECT body,body_sha256 FROM m02_configuration_versions
        WHERE project_id=%s AND kind=%s AND config_id=%s AND version=%s FOR SHARE''',
        (project_id, 'COLLECTION', CONFIG_ID, ref['version'])).fetchone()
    if not row or digest(row[0]) != row[1] or row[1] != ref['sha256']:
        fail('SEARCH_PASSPORT_REGISTRY_CHANGED', 'Persisted search profile failed its exact revision and SHA pin.', 409)
    collection = row[0]
    result = legacy_snapshot(domains)
    if KEY in collection:
        registry = validate_registry(collection[KEY])
        for host, entry in registry['entries'].items():
            if official_candidate('https://' + host + '/', domains):
                result[host] = {key: deepcopy(entry[key]) for key in ('passport', 'passportSha256', 'installedRef')}
    if CATALOG_INDEX in collection:
        manifest = collection[CATALOG_INDEX]
        origin = validate_manifest(manifest)['passport']['origin']
        if manifest['installEvidence'] is None:
            fail('SEARCH_PASSPORT_REGISTRY_CHANGED', 'Catalog index lacks its immutable installation proof.', 409)
        if official_candidate(origin + '/', domains):
            host = urlsplit(origin).hostname
            if host in result:
                fail('SEARCH_PASSPORT_REGISTRY_CHANGED', 'Catalog index conflicts with an installed passport.', 409)
            result[host] = load_index(connection, project_id, ref['version'], manifest, parts=parts)
    elif KEY not in collection and 'verifiedCatalogV1' not in collection:
        fail('SEARCH_PASSPORT_REGISTRY_CHANGED', 'Installed search profile is missing its immutable route.', 409)
    return result


def frozen_snapshot(connection, project_id, request, domains):
    """Derive the pin from a separately verified immutable SQL request row."""
    row = connection.execute('''SELECT body,fingerprint FROM m02_collection_requests
        WHERE project_id=%s AND request_id=%s AND request_version=%s''',
        (project_id, request['requestId'], request['requestVersion'])).fetchone()
    if (not row or not isinstance(row[0], dict) or row[0] != request
            or row[0].get('projectId') != project_id
            or row[0].get('fingerprint') != row[1]
            or digest({key: value for key, value in row[0].items() if key != 'fingerprint'}) != row[1]):
        fail('SEARCH_PASSPORT_REGISTRY_CHANGED', 'Independent immutable request binding failed verification.', 409)
    ref = row[0].get('collectionPolicyRef')
    parts = tuple(row['partText'] for row in row[0].get('rows', []))
    return read_profile(connection, project_id, ref, domains, parts=parts), deepcopy(ref)


def verify_private_pin(connection, project_id, request, private):
    if not is_profile(request.get('collectionPolicyRef')):
        if 'searchPassportProfileRef' in private:
            fail('SEARCH_PASSPORT_REGISTRY_CHANGED', 'Unexpected search profile pin.', 409)
        from .installation import verify_pin
        return verify_pin(private)
    current, ref = frozen_snapshot(connection, project_id, request, private['sourcePolicy'].get('officialDomains', []))
    if private.get('searchPassportProfileRef') != ref or private.get('searchPassports', {}) != current:
        fail('SEARCH_PASSPORT_REGISTRY_CHANGED', 'Installed search profile differs from protected input.', 409)
    return current
