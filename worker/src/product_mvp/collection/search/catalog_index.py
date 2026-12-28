"""Derive a bounded catalog index from independently admitted retained captures."""

from collections.abc import Mapping
from copy import deepcopy
from hashlib import sha256
from urllib.parse import unquote, urldefrag, urljoin, urlsplit
from xml.etree import ElementTree

from product_mvp.adapter_contract import normalize_part_number

from ..contracts import digest
from ..discovery import product_extraction_failure
from ..html_causal_policy import VERSION as CAUSAL_VERSION
from ..html_extract import html_extract, ordered_extraction
from ..http_transport import TransportError, validate_url
from ..sitemap import NON_HTML_EXTENSIONS, PROTOCOL_BYTE_LIMIT, _expanded_chunks, parse_sitemap
from .catalog_index_shape import (PREFIX_BRANCH_KIND, STALE_MANIFEST, UNAVAILABLE_HTML_STATUS,
                                  UNAVAILABLE_HTTP_STATUS_GAP, catalog_manifest_stale, valid_explicit_prefix)
from .confirmation import confirm_product
from .visible_label import (
    OUTSIDE_MAIN, PAGE_METADATA, _IMAGE_METADATA, _label_matches, catalog_canonical_warnings,
    exact_catalog_canonical, inert_tracker_only, multiple_catalog_canonical_tags,
    unresolved_visible_owner, visible_label_proof,
)


FORMAT = 'M02_CATALOG_INDEX_V1'
_IDENTIFIER_FIELDS = ('sku', 'mpn', 'productID')
_PRODUCT_TYPES = {'Product', 'https://schema.org/Product', 'http://schema.org/Product'}
_LISTING_TYPES = {'ProductGroup', 'ItemList', 'CollectionPage'}
_EXACT_PROOFS = {'EXACT_PART_STRUCTURED_PRODUCT', 'EXACT_PART_MICRODATA_PRODUCT_OWNER_V1'}
_SQL_REFS = ('captureSha256', 'dispatchId', 'dispatchSha256', 'resultId', 'resultSha256')


class _Unclosed(ValueError):
    """Evidence cannot publish a complete branch."""


class _PageExcluded(_Unclosed):
    """Page content cannot provide a safe route."""


def _exact(origin, url):
    try:
        return urlsplit(url).netloc == urlsplit(origin).netloc and validate_url(url).exact_url == url
    except (TransportError, TypeError, ValueError):
        return False


def _capture_body(origin, capture):
    if not isinstance(capture, Mapping):
        raise _Unclosed('CAPTURE_MISSING')
    body = capture.get('body')
    ref = capture.get('captureRef')
    if (type(capture.get('status')) is not int or not isinstance(capture.get('url'), str)
            or not _exact(origin, capture['url']) or not isinstance(ref, str) or not ref.strip()
            or not isinstance(body, bytes) or sha256(body).hexdigest() != capture.get('sourceSha256')):
        raise _Unclosed('CAPTURE_IDENTITY_INVALID')
    return body


def _require_complete(capture, *, allowed_statuses=(200,), allowed_gap=None):
    gaps = capture.get('responseGaps')
    if (capture['status'] not in allowed_statuses or capture.get('bodyComplete') is not True
            or capture.get('challenge') or capture.get('refusal')
            or (gaps and (allowed_gap is None or gaps != [allowed_gap]))
            or capture.get('materialStatus') in ('CHALLENGE', 'ACCESS_DENIED', 'REFUSED')):
        raise _Unclosed('CAPTURE_NOT_COMPLETE')


def _valid_path(path):
    decoded = unquote(path)
    return (path.startswith('/') and not any(x in decoded for x in ('\\', '?', '#', '\x00'))
            and all(segment not in ('.', '..') for segment in decoded.split('/')))


def _xml_locations(body, namespace, compressed):
    """Replay addresses and ordinals after the stock streaming parser accepted XML."""
    parser = ElementTree.XMLPullParser(events=('start', 'end'))
    stack = []
    ordinal = 0
    prefix = f'{{{namespace}}}'
    top = (prefix + 'urlset', prefix + 'url')
    chunks = _expanded_chunks(body, PROTOCOL_BYTE_LIMIT) if compressed else (
        body[offset:offset + 65536] for offset in range(0, len(body), 65536))
    for block in chunks:
        parser.feed(block)
        for event, element in parser.read_events():
            if event == 'start':
                stack.append(element)
                if len(stack) == 2 and tuple(item.tag for item in stack) == top:
                    ordinal += 1
                continue
            if (len(stack) == 3 and element.tag == prefix + 'loc'
                    and tuple(item.tag for item in stack[:2]) == top and element.text):
                yield ordinal, element.text.strip()
            if len(stack) > 1:
                stack[-2].remove(element)
            stack.pop()
    parser.close()


def catalog_branch_urls(origin, branch, *, require_product_leaf=False, domain_members=None):
    """Recover the exact authorized URLSET scope and native XML locators."""
    if not isinstance(origin, str) or not _exact(origin, origin + '/') or urlsplit(origin).path:
        raise _Unclosed('CATALOG_ORIGIN_INVALID')
    body = _capture_body(origin, branch)
    _require_complete(branch)
    prefix = branch.get('productPathPrefix')
    prefix_branch = 'branchKind' in branch
    if prefix_branch:
        if branch['branchKind'] != PREFIX_BRANCH_KIND or not valid_explicit_prefix(prefix):
            raise _Unclosed('PRODUCT_SCOPE_INVALID')
    elif (not isinstance(prefix, str) or not prefix.endswith('/') or not _valid_path(prefix)
            or '%' in prefix or any(char.isspace() for char in prefix)):
        raise _Unclosed('PRODUCT_SCOPE_INVALID')
    compressed = body.startswith(b'\x1f\x8b')
    parsed = parse_sitemap(body, sitemap_url=branch['url'], compressed=compressed)
    if (parsed['documentKind'] != 'URLSET' or not parsed['parseComplete'] or parsed['gaps']
            or any(item['code'] != 'SITEMAP_RELEVANCE_NOT_ESTABLISHED' for item in parsed['rejectedEntries'])):
        raise _Unclosed('SITEMAP_BRANCH_INCOMPLETE')
    locators = {item['locator']['entryOrdinal']: item for item in parsed['rejectedEntries']}
    members = {}
    for ordinal, url in _xml_locations(body, parsed['rootNamespace'], compressed):
        item = locators.pop(ordinal, None)
        if item is None and not prefix_branch:  # Legacy stock parser excludes non-HTML extensions.
            continue
        path = urlsplit(url).path
        if (item is not None and digest(url) != item['addressSha256']
                or not _exact(origin, url) or not _valid_path(path)):
            raise _Unclosed('SITEMAP_MEMBER_INVALID')
        locator = item['locator'] if item is not None else {'entryOrdinal': ordinal, 'xmlPath': '/urlset/url/loc'}
        if domain_members is not None and not unquote(path).lower().endswith(NON_HTML_EXTENSIONS):
            domain_members.setdefault(url, locator)
        if path.startswith(prefix):
            # All explicit-prefix addresses count toward coverage, including
            # a URL whose suffix the stock HTML proposal parser skipped.
            members.setdefault(url, locator)
        elif require_product_leaf and url != origin + '/shop/':
            raise _Unclosed('SITEMAP_BRANCH_SCOPE_MIXED')
    if locators or not members:
        raise _Unclosed('SITEMAP_BRANCH_INCOMPLETE')
    return members


def _main_node(obj, nodes, *, from_parent=False):
    node = nodes.get(obj['locator']['nodeId'])
    if from_parent and node is not None:
        node = nodes.get(node['parentNodeId'])
    while node is not None:
        if node.get('hiddenSignals') or node['tag'] in OUTSIDE_MAIN:
            return False
        node = nodes.get(node['parentNodeId'])
    return True


def _types(value):
    return {item for item in (value if isinstance(value, (list, tuple)) else [value])
            if isinstance(item, str)}


def _page_identity(capture, origin):
    source = {'kind': 'OFFLINE_DERIVATION', 'sha256': capture['sourceSha256'], 'sourceUrl': capture['url']}
    extraction = html_extract(capture['body'], source, 'CATALOG_INDEX_PROOF_V1', causal_policy=CAUSAL_VERSION)
    nodes = {node['nodeId']: node for node in extraction['dom']['nodes']}
    observed_types = {}
    for obs in extraction['observations']:
        if obs.get('rawLabel') == '@type':
            observed_types.setdefault(obs.get('structuredObjectId'), set()).update(_types(obs.get('rawValue')))
    objects = [obj for obj in extraction['structuredObjects']
               if obj['channel'] in ('jsonld', 'microdata') and _main_node(obj, nodes)]
    owners = []
    for obj in objects:
        props = obj.get('rawProperties', {})
        kinds = (_types(props.get('@type')) | observed_types.get(obj['objectId'], set())
                 | set((obj.get('rawAttributes', {}).get('itemtype') or '').split()))
        if any(kind.rsplit('/', 1)[-1] in _LISTING_TYPES for kind in kinds):
            return extraction, ()
        if (kinds & _PRODUCT_TYPES and obj['relation'] in (None, '@graph')
                and (not obj['parentObjectId'] or obj['relation'] == '@graph')):
            owners.append(obj)
    if len(owners) != 1:
        return extraction, ()
    owner = owners[0]
    props = owner.get('rawProperties', {})
    for key in ('url', '@id'):
        if key in props and (not isinstance(props[key], str) or not props[key]
                            or urldefrag(urljoin(capture['url'], props[key])).url != capture['url']):
            raise _PageExcluded('PRODUCT_OWNER_URL_MISMATCH')
    values = {}
    if owner['channel'] == 'jsonld':
        candidates = [props.get(key) for key in _IDENTIFIER_FIELDS]
    else:
        candidates = [obs.get('rawValue') for obs in extraction['observations']
                      if obs.get('channel') == 'microdata' and obs.get('structuredObjectId') == owner['objectId']
                      and obs.get('rawLabel') in _IDENTIFIER_FIELDS]
    for value in candidates:
        if isinstance(value, (str, int)) and not isinstance(value, bool):
            raw = str(value)
            if len(raw) > 2048:
                raise _Unclosed('PRODUCT_IDENTIFIER_UNSUPPORTED')
            if key := normalize_part_number(raw):
                values.setdefault(key, raw)
    return extraction, tuple(values.values())


def _examined_prefix_family(extraction, url, members):
    """Recognize a non-product coverage case with only an inert tracker gap."""
    nodes = {node['nodeId']: node for node in extraction['dom']['nodes']}
    if not inert_tracker_only(extraction, nodes, require_tracker=True, metadata=PAGE_METADATA):
        return False

    descendant_prefix = url.rstrip('/') + '/'
    linked = set()
    for link in extraction['linkProposals']:
        target = link['resolvedUrl']
        node = nodes.get(link['locator']['nodeId'])
        if (target not in members or not target.startswith(descendant_prefix)
                or not node or node['tag'] != 'a' or node.get('hiddenSignals')
                or link.get('contentRole') == 'UI_SOURCE_CONTENT' or not _main_node(link, nodes, from_parent=True)):
            continue
        if any(label.strip().casefold() == 'part number' and value.strip()
               for label, _, value in (line.partition(':') for line in link['rawLabel'].splitlines())):
            linked.add(target)
    return len(linked) >= 2


def _linked_parts(extraction, capture, targets):
    if any('LIMIT' in gap['code'] or 'TRUNCAT' in gap['code'] for gap in extraction['gaps']):
        return
    nodes = {node['nodeId']: node for node in extraction['dom']['nodes']}
    hrefs = {}
    for obj in extraction['structuredObjects']:
        if obj.get('channel') == 'declarative' and obj['relation'] == 'href':
            hrefs.setdefault(obj['parentObjectId'], []).append(obj)
    for obj in extraction['structuredObjects']:
        if obj.get('channel') != 'declarative' or not _main_node(obj, nodes):
            continue
        node = nodes[obj['locator']['nodeId']]
        if node['tag'] != 'script' or node['locator']['endStatus'] != 'EXPLICIT_END_TAG':
            continue
        props = obj['rawProperties']
        part, name, href = props.get('partNumber'), props.get('name'), props.get('href')
        if not isinstance(part, str) or not isinstance(name, str) or not name.strip():
            continue
        children = hrefs.get(obj['objectId'], ())
        if isinstance(href, dict) and len(children) == 1:
            href = children[0]['rawProperties'].get('url')
        if isinstance(href, str) and href:
            url = urljoin(capture['url'], href)
            if url in targets:
                yield part, url, obj['locator']
    for link in extraction['linkProposals']:
        url = link.get('resolvedUrl')
        node = nodes.get(link['locator']['nodeId'], {})
        if (url not in targets or node.get('tag') != 'a' or not _main_node(link, nodes, from_parent=True)
                or node.get('hiddenSignals') or node['locator']['endStatus'] != 'EXPLICIT_END_TAG'
                or link.get('contentRole') == 'UI_SOURCE_CONTENT'):
            continue
        labels = _label_matches(link.get('rawLabel', ''))
        if len(labels) == 1 and not any(n.get('hiddenSignals') or n['tag'] in OUTSIDE_MAIN
                                    for n in nodes.values()
                                    if node['locator']['start'] < n['locator']['start'] < node['locator']['end']):
            yield labels[0].group(2), url, node['locator']


def _product_entry(origin, capture, locator, *, prefix_family_members=None, record_canonical_conflict=None,
                   page_identity=None):
    _require_complete(capture)
    extraction, identities = page_identity if page_identity is not None else _page_identity(capture, origin)
    if len(identities) > 1:
        raise _PageExcluded('PRODUCT_IDENTITY_AMBIGUOUS')
    if identities:
        sku = identities[0]
        proof = confirm_product(capture, sku, origin)
        if not proof or proof['gateReason'] == 'EXTRACTION_INCOMPLETE':
            raise _Unclosed('EXTRACTION_INCOMPLETE')
        if proof['decision'] != 'ACCEPTED' or proof['gateReason'] not in _EXACT_PROOFS:
            return None
        visible = None
    else:
        try:
            extraction = ordered_extraction(extraction, capture['body'])
        except (ValueError, TypeError, KeyError):
            raise _Unclosed('EXTRACTION_INCOMPLETE')
        visible = visible_label_proof(extraction, capture['url'], origin, capture['sourceSha256'])
        if visible is None:
            if (multiple_catalog_canonical_tags(extraction)
                    and not exact_catalog_canonical(extraction, capture['url'])
                    and not catalog_canonical_warnings(extraction, capture['url'], origin)):
                raise _PageExcluded('PRODUCT_CANONICAL_NOT_EXACT')
            if unresolved_visible_owner(extraction, capture['url'], origin):
                raise _Unclosed('EXTRACTION_INCOMPLETE')
            if product_extraction_failure(extraction) and not (
                    prefix_family_members is not None
                    and _examined_prefix_family(extraction, capture['url'], prefix_family_members)):
                nodes = {node['nodeId']: node for node in extraction['dom']['nodes']}
                if inert_tracker_only(extraction, nodes, require_tracker=True,
                                      metadata=PAGE_METADATA | _IMAGE_METADATA):
                    raise _PageExcluded('EXTRACTION_INCOMPLETE')
                raise _Unclosed('EXTRACTION_INCOMPLETE')
            return None
        sku = visible['sku']
    warnings = catalog_canonical_warnings(extraction, capture['url'], origin)
    if not warnings and not exact_catalog_canonical(extraction, capture['url']):
        if record_canonical_conflict is not None:
            record_canonical_conflict(sku)
        raise _PageExcluded('PRODUCT_CANONICAL_NOT_EXACT')
    return {'sku': sku, 'url': capture['url'], 'captureRef': capture['captureRef'],
            **{key: capture[key] for key in _SQL_REFS if key in capture},
            'sourceSha256': capture['sourceSha256'], 'sitemapLocator': locator,
            **({'canonicalWarnings': warnings} if warnings else {}),
            **({'identityProof': visible} if visible else {})}


def derive_catalog_index(origin, branch, products, *, isolate_pages=False, domain_candidates=False):
    """Preserve verified evidence while requiring complete coverage for routing."""
    result = {'format': FORMAT, 'origin': origin, 'state': 'INCOMPLETE',
              'absencePower': 'NONE', 'entries': {}, 'ambiguous': {}, 'ambiguousProofs': {}}
    try:
        domain = {} if domain_candidates and branch.get('branchKind') == PREFIX_BRANCH_KIND else None
        members = catalog_branch_urls(origin, branch, domain_members=domain)
        targets = {url: locator for url, locator in (domain or {}).items() if url not in members}
        by_url = {}
        for capture in products:
            _capture_body(origin, capture)
            url = capture['url']
            if url not in members or (url in by_url and by_url[url] != capture):
                raise _Unclosed('PRODUCT_SCOPE_MISMATCH')
            by_url[url] = capture
    except _Unclosed as error:
        return result | {'reason': str(error)}

    reason = 'PRODUCT_COVERAGE_INCOMPLETE' if by_url.keys() != members.keys() else None
    prefix_branch = branch.get('branchKind') == PREFIX_BRANCH_KIND
    by_part = {}
    errors = {}
    unavailable = {}
    canonical_conflicts = {}
    linked = {}
    for url in sorted(by_url):
        capture = by_url[url]

        def record_canonical_conflict(sku):
            canonical_conflicts.setdefault(normalize_part_number(sku), []).append({
                'url': url, 'captureRef': capture['captureRef'], 'sourceSha256': capture['sourceSha256'],
                'sitemapLocator': members[url], **{key: capture[key] for key in _SQL_REFS if key in capture},
            })

        try:
            if capture['status'] in UNAVAILABLE_HTML_STATUS:
                _require_complete(capture, allowed_statuses=UNAVAILABLE_HTML_STATUS,
                                  allowed_gap=UNAVAILABLE_HTTP_STATUS_GAP)
                unavailable[url] = {'status': capture['status'], 'captureRef': capture['captureRef'],
                                    'sourceSha256': capture['sourceSha256'], 'sitemapLocator': members[url]}
                continue
            _require_complete(capture)
            identity = _page_identity(capture, origin)
            entry = _product_entry(origin, capture, members[url], page_identity=identity,
                prefix_family_members=members if prefix_branch else None,
                record_canonical_conflict=record_canonical_conflict)
        except _Unclosed as error:
            errors[url] = str(error)
            if not isolate_pages or not isinstance(error, _PageExcluded):
                reason = reason or str(error)
            continue
        if entry:
            by_part.setdefault(normalize_part_number(entry['sku']), []).append(entry)
        for sku, target, locator in _linked_parts(identity[0], capture, targets) if targets else ():
            key = normalize_part_number(sku)
            if key and len(sku) <= 2048:
                linked.setdefault(key, {}).setdefault(target, {
                    'sku': sku, 'url': target, 'sitemapLocator': targets[target],
                    'linkProof': {'sourceUrl': url, 'sourceSha256': capture['sourceSha256'],
                                  'sourceCaptureRef': capture['captureRef'], 'locator': dict(locator)}})
    if catalog_manifest_stale(len(unavailable), len(members)):
        reason = STALE_MANIFEST
    entries = {key: values[0] for key, values in sorted(by_part.items()) if len(values) == 1}
    if isolate_pages:
        for key in canonical_conflicts:
            entries.pop(key, None)
    ambiguous = {key: values for key, values in sorted(by_part.items()) if len(values) > 1}
    return result | {
        'state': 'INCOMPLETE' if reason else 'COMPLETE',
        **({'reason': reason} if reason else {}),
        **({'unclosedProducts': errors} if errors else {}),
        **({'examinedUnavailable': unavailable} if unavailable else {}),
        **({'canonicalConflicts': canonical_conflicts} if canonical_conflicts else {}),
        'branch': {'url': branch['url'], 'captureRef': branch['captureRef'],
                   'sourceSha256': branch['sourceSha256'], 'productPathPrefix': branch['productPathPrefix'],
                   **({'branchKind': PREFIX_BRANCH_KIND} if prefix_branch else {}),
                   **{key: branch[key] for key in _SQL_REFS if key in branch}},
        'entries': entries,
        'linkedCandidates': {key: next(iter(values.values())) for key, values in linked.items()
                             if len(values) == 1 and key not in by_part and key not in canonical_conflicts},
        'ambiguous': {key: [entry['url'] for entry in values] for key, values in ambiguous.items()},
        'ambiguousProofs': ambiguous,
    }


def lookup_catalog_index(index, part):
    """Resolve an exact candidate, not a product decision or an absence claim."""
    result = {'state': 'NOT_EXAMINED', 'absencePower': 'NONE'}
    if not isinstance(part, str):
        return result
    key = normalize_part_number(part)
    if key in index['ambiguous']:
        return result | {'state': 'REVIEW_AMBIGUOUS'}
    if index.get('state') == 'COMPLETE' and key in index['entries']:
        return result | {'state': 'CANDIDATE', 'entry': deepcopy(index['entries'][key])}
    if index.get('state') == 'COMPLETE' and key in index.get('linkedCandidates', {}):
        return result | {'state': 'CANDIDATE', 'entry': deepcopy(index['linkedCandidates'][key])}
    return result
