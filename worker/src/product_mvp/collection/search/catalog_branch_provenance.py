"""Verified declared sitemap branch shared by native admission and admin installation."""
from functools import partial
from urllib.parse import urlsplit

from ..blobs import BlobError
from ..contracts import CollectionError, fail
from ..http_transport import TransportError, validate_url
from ..sitemap import parse_sitemap
from .capture_provenance import retained_capture
from .catalog_index import catalog_branch_urls
from .catalog_index_shape import PREFIX_BRANCH_KIND, valid_explicit_prefix
from .passport import build_passport, robots_allows


def _invalid():
    fail('INVALID_SITEMAP_CATALOG_INDEX', 'Exact admitted sitemap catalog evidence is required.')


def open_catalog_capture(connection, project_id, blob_store, origin, submitted, material):
    try:
        url = submitted['url']
        if (submitted['materialStatus'] != material or validate_url(url).exact_url != url
                or 'https://' + urlsplit(url).netloc != origin):
            _invalid()
        return retained_capture(connection, project_id, submitted, blob_store)
    except CollectionError as error:
        if error.code == 'INVALID_SITEMAP_CATALOG_INDEX':
            raise
        _invalid()
    except (KeyError, TypeError, ValueError, OSError, BlobError, TransportError):
        _invalid()


def verify_catalog_branch(connection, project_id, blob_store, origin, prefix, robots_ref, branch_ref, parent_ref,
                          *, branch_kind=None):
    capture = partial(open_catalog_capture, connection, project_id, blob_store, origin)
    robots = capture(robots_ref, 'ROBOTS')
    if robots['url'] != origin + '/robots.txt' or robots['status'] != 200:
        _invalid()
    body = build_passport(origin, [robots])
    if body['state'] != 'PROPOSED':
        _invalid()
    declared = set(body['robots']['sitemaps'])
    branch = capture(branch_ref, 'SITEMAP')
    address = urlsplit(branch['url'])
    if branch_kind is None:
        if address.path != '/product-sitemap.xml' or address.query or prefix != '/product/':
            _invalid()
    elif (branch_kind != PREFIX_BRANCH_KIND or not valid_explicit_prefix(prefix)
            or address.query or parent_ref is not None):
        _invalid()
    if parent_ref is None:
        if branch['url'] not in declared:
            _invalid()
    else:
        parent = capture(parent_ref, 'SITEMAP')
        parsed = parse_sitemap(parent['body'], sitemap_url=parent['url'],
                               compressed=parent['body'].startswith(b'\x1f\x8b'))
        if (parent['url'] not in declared or not robots_allows(body, parent['url'])
                or not parsed['parseComplete'] or parsed['gaps'] or parsed.get('documentKind') != 'INDEX'
                or not any(item.get('resolvedUrl') == branch['url'] for item in parsed['proposals'])):
            _invalid()
    branch['productPathPrefix'] = prefix
    if branch_kind is not None:
        branch['branchKind'] = branch_kind
    try:
        expected_urls = set(catalog_branch_urls(origin, branch, require_product_leaf=branch_kind is None))
    except ValueError:
        _invalid()
    if not expected_urls or not all(robots_allows(body, url) for url in expected_urls | {branch['url']}):
        _invalid()
    return branch, body, expected_urls
