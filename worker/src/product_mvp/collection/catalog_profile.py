"""Install-only retained robots proof for bounded stock Shopify catalog hints."""
from copy import deepcopy
import re

from .contracts import digest, fail
from .catalog import snapshot
from .profiles import VERIFIED_CATALOG_FEED
from .domain_boundary import official_candidate

from .catalog_profile_shape import KEY, FORMAT, invalid
from .catalog_profile_shape import validate_registry as validate_shape


def validate_registry(value):
    return validate_shape(value, legacy_catalog=VERIFIED_CATALOG_FEED)


def require_retained_provenance(connection, project_id, registry, *, blob_store):
    from .search.capture_provenance import retained_capture
    from .blobs import BlobError
    registry = validate_registry(registry)
    try:
        for host, item in registry['entries'].items():
            capture = retained_capture(connection, project_id, item['capture'], blob_store)
            text = capture['body'].decode('utf-8')
            # Shopify's retained first line has descriptive text after the marker.
            if not re.match(r'\A# Shopify storefront(?=[^\w]|$)', text):
                invalid()
    except (KeyError, TypeError, ValueError, AttributeError, OSError, BlobError):
        invalid()


def read_profile(connection, project_id, ref, domains):
    """Effective stock + installed descriptor snapshot; no retained body reparse."""
    from .search.profile_installation import _profile_ref
    from .search.profile_shape import CONFIG_ID
    _profile_ref(ref)
    row = connection.execute('''SELECT body,body_sha256 FROM m02_configuration_versions
        WHERE project_id=%s AND kind=%s AND config_id=%s AND version=%s FOR SHARE''',
        (project_id, 'COLLECTION', CONFIG_ID, ref['version'])).fetchone()
    if not row or digest(row[0]) != row[1] or row[1] != ref['sha256']:
        fail('CATALOG_REGISTRY_CHANGED', 'Exact immutable catalog profile pin required.', 409)
    feeds = snapshot(domains, VERIFIED_CATALOG_FEED)
    if KEY in row[0]:
        for host, item in validate_registry(row[0][KEY])['entries'].items():
            if official_candidate('https://' + host + '/', domains):
                if item['capture']['projectId'] != project_id:
                    invalid()
                feeds[host] = deepcopy(item['descriptor'])
    return feeds


def frozen_snapshot(connection, project_id, request, domains):
    from .search.profile_installation import frozen_snapshot as frozen_search
    _, ref = frozen_search(connection, project_id, request, domains)
    return read_profile(connection, project_id, ref, domains)


def verify_private_pin(connection, project_id, request, private):
    from .search.profile_installation import is_profile
    domains = private['sourcePolicy'].get('officialDomains', [])
    expected = (frozen_snapshot(connection, project_id, request, domains)
        if is_profile(request.get('collectionPolicyRef')) else snapshot(domains, VERIFIED_CATALOG_FEED))
    if private.get('catalogFeeds', {}) != expected:
        fail('CATALOG_REGISTRY_CHANGED', 'Installed catalog differs from protected input.', 409)
    return expected
