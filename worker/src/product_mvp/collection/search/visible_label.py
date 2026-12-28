"""Literal visible product-owner proof for installed sitemap catalog routes."""

import re
from urllib.parse import urljoin, urlsplit

from product_mvp.adapter_contract import normalize_part_number

from ..contracts import digest, sha256
from ..discovery import PRODUCT_DEPENDENCY_GAPS
from ..http_transport import TransportError, validate_url
from ..identifier_conflicts import (
    _LABELS, _BLOCKS, _subtree, exact_origin, _is_landmark, _normalized_text, _inside, _visible_node,
    _link_targets, _ordered_text, _area_labels, _raw_context_shapes, identifier_findings,
)


METHOD = 'EXACT_PART_VISIBLE_LABEL_V1'
OUTSIDE_MAIN = {'iframe', 'template', 'noscript', 'nav', 'header', 'footer', 'aside', 'a'}
PAGE_METADATA = {'og:title', 'og:description', 'og:site_name', 'og:url', 'og:type', 'og:locale',
                 'article:published_time', 'article:modified_time'}
_IMAGE_METADATA = {'og:image', 'og:image:width', 'og:image:height'}
_INLINE = {'span', 'b', 'strong', 'em', 'i', 'small', 'abbr', 'code', 'samp', 'wbr'}
_RASTER = {'.jpg', '.jpeg', '.png', '.gif', '.webp', '.avif', '.bmp'}


def inert_tracker_only(extraction, nodes, *, require_tracker, metadata):
    frames = [node for node in nodes.values() if node['tag'] == 'iframe']
    frame_gaps = [gap.get('locator', {}).get('nodeId') for gap in extraction['gaps']
                  if gap.get('code') == 'FRAME_CONTENT_NOT_READ']
    if frames or frame_gaps or require_tracker:
        if len(frames) != 1:
            return False
        frame = frames[0]
        parent = nodes.get(frame['parentNodeId'])
        attrs = frame['attributes']
        if (not parent or parent['tag'] != 'noscript' or 'srcdoc' in attrs
                or attrs.get('name') != 'Google Tag Manager' or attrs.get('height') != '0'
                or attrs.get('width') != '0' or frame_gaps != [frame['nodeId']]
                or not re.fullmatch(r'(?:https:)?//www\.googletagmanager\.com/ns\.html\?id=GTM-[A-Za-z0-9]+',
                                    attrs.get('src') or '')):
            return False
    for gap in extraction['gaps']:
        code = gap.get('code')
        if code not in PRODUCT_DEPENDENCY_GAPS | {'FRAME_CONTENT_NOT_READ'}:
            return False
        if code == 'PROPERTY_OWNER_UNKNOWN':
            meta = nodes.get(gap.get('locator', {}).get('nodeId'))
            head = nodes.get(meta['parentNodeId']) if meta else None
            if (not meta or meta['tag'] != 'meta' or not head or head['tag'] != 'head'
                    or 'itemprop' in meta['attributes'] or meta['attributes'].get('property') not in metadata):
                return False
    return True


def _main_path(node, nodes, *, include_anchors=False):
    path = []
    while node is not None:
        if (node.get('hiddenSignals') or node['tag'] in OUTSIDE_MAIN
                and (node['tag'] != 'a' or not include_anchors)):
            return ()
        path.append(node['nodeId'])
        node = nodes.get(node['parentNodeId'])
    return tuple(path)


def _is_owner(node):
    attrs = node['attributes']
    product = {'Product', 'https://schema.org/Product', 'http://schema.org/Product'}
    return (node['tag'] in {'section', 'article'} or attrs.get('role') == 'article'
            or 'itemscope' in attrs and bool(product.intersection((attrs.get('itemtype') or '').split())))


def _main_boundary(nodes, observations):
    landmarks = [node['nodeId'] for node in nodes.values() if _is_landmark(node)]
    if any(not _main_path(nodes[node_id], nodes) for node_id in landmarks):
        return None
    if not landmarks:
        landmarks = [node['nodeId'] for node in nodes.values() if node['tag'] == 'body' and _main_path(node, nodes)]
    if len(landmarks) != 1:
        return None
    candidates = [(node, path) for node in nodes.values() if node['tag'] == 'h1'
                  and landmarks[0] in (path := _main_path(node, nodes))]
    if len(candidates) != 1:
        return None
    heading, path = candidates[0]
    owner = next(nodes[node_id] for node_id in path[1:]
                 if node_id == landmarks[0] or _is_owner(nodes[node_id]))
    return heading, owner


def _raster_url(value, base, origin):
    if not value or ',' in value or any(char.isspace() for char in value):
        return None
    target = urljoin(base, value)
    if not exact_origin(origin, target) or not any(urlsplit(target).path.casefold().endswith(ext) for ext in _RASTER):
        return None
    return target


def _empty_picture_zoom(node, parent, nodes, url, origin, target):
    icon = list(_subtree(nodes, node))[1:]
    if (not icon or not any(item['tag'] == 'svg' for item in icon)
            or any(item['tag'] not in {'svg', 'path'} or ''.join(item['directText']).strip() for item in icon)):
        return False
    basename = urlsplit(target).path.rsplit('/', 1)[-1]
    images = []
    for sibling_id in parent.get('childNodeIds', ()):
        sibling = nodes[sibling_id]
        if sibling_id == node['nodeId'] or sibling['tag'] not in {'div', 'figure', 'picture'}:
            continue
        for item in _subtree(nodes, sibling):
            if item['tag'] == 'picture':
                images.extend(nodes[child] for child in item['childNodeIds'] if nodes[child]['tag'] == 'img')
    return any((image := _raster_url(item['attributes'].get('src'), url, origin))
               and urlsplit(image).path.rsplit('/', 1)[-1] == basename for item in images)


def _image_dependency(gap, node, parent, proposal, nodes, url, origin):
    attrs = node['attributes']
    if gap['code'] == 'SRCSET_NOT_PARSED':
        return (node['tag'] == 'source' and parent.get('tag') == 'picture'
                and gap.get('locator', {}).get('attribute') == 'srcset' and not attrs.get('src')
                and bool(_raster_url(attrs.get('srcset'), url, origin)))
    if gap['code'] != 'LINKED_RESOURCE_NOT_ACQUIRED_OR_READ' or proposal.get('kind') != 'media_links':
        return False
    attribute = {'img': 'src', 'a': 'href'}.get(node['tag'])
    if not attribute or proposal.get('locator', {}).get('attribute') != attribute:
        return False
    target = _raster_url(attrs.get(attribute), url, origin)
    if target is None or target != proposal.get('resolvedUrl'):
        return False
    if node['tag'] == 'img':
        return True
    tree = list(_subtree(nodes, node))
    if any(''.join(item['directText']).strip() for item in tree):
        return False
    return (any(item['tag'] == 'img' for item in tree)
            and all(item['tag'] in {'a', 'picture', 'source', 'img', 'div', 'span'} for item in tree)
            or _empty_picture_zoom(node, parent, nodes, url, origin, target))


def _owner_has_unresolved_gap(extraction, nodes, owner, url, origin, *, protected=()):
    owner_nodes = {node['nodeId'] for node in _subtree(nodes, owner)}
    protected_nodes = {item['nodeId'] for node in protected for item in _subtree(nodes, node)}
    proposals = {link['proposalId']: link for link in extraction['linkProposals']}
    for gap in extraction['gaps']:
        proposal = proposals.get(gap.get('proposalId'), {})
        node = nodes.get((gap.get('locator') or proposal.get('locator') or {}).get('nodeId'))
        if not node or node['nodeId'] not in owner_nodes or gap['code'] == 'FRAME_CONTENT_NOT_READ':
            continue  # Frames have the separate, exact inert tracker check.
        if (node['nodeId'] in protected_nodes or not _image_dependency(
                gap, node, nodes.get(node['parentNodeId'], {}), proposal, nodes, url, origin)):
            return True
    return False


def unresolved_visible_owner(extraction, url, origin):
    """An unread owner cannot contribute product-prefix coverage."""
    if not exact_origin(origin, url):
        return False
    from ..gate_html5 import gate_projection
    bound_extraction = extraction
    extraction = gate_projection(extraction)
    if not extraction or not extraction.get('_gate_html5_complete'):
        return False
    nodes = {node['nodeId']: node for node in extraction['dom']['nodes']}
    boundary = _main_boundary(nodes, extraction['observations'])
    if not boundary:
        return False
    heading, owner = boundary
    # Only a complete literal label block can make an unread script relevant.
    if not _literal_candidates(extraction, nodes, heading, owner, url, origin):
        return False
    return any(gap.get('code') == 'EXECUTABLE_SCRIPT_NOT_EVALUATED'
               and _inside(nodes.get(gap.get('locator', {}).get('nodeId')), owner, nodes)
               for gap in extraction['gaps'])


_LABEL_PATTERN = re.compile(r'(?<!\w)(part\s+number|part\s+no\.|sku|model\s+no\.|model\s+number)(?!\w)\s*:?[\s]*([^\s:]+)', re.IGNORECASE)


def _label_matches(text):
    return [match for match in _LABEL_PATTERN.finditer(_normalized_text(text))
            if ' '.join(match.group(1).casefold().split()) in _LABELS]


def _literal_candidates(extraction, nodes, heading, owner, url, origin):
    if (extraction['dom'].get('orderedInputSha256') != extraction.get('bodySha256')
            or any('content' not in node for node in nodes.values())):
        return []
    targets = _link_targets(extraction)
    candidates = []
    for node in _subtree(nodes, owner):
        if (node['nodeId'] == owner['nodeId'] or _inside(heading, node, nodes)
                or _inside(node, heading, nodes) or node['tag'] not in _BLOCKS
                or not _visible_node(node, nodes)
                or owner['nodeId'] not in _main_path(node, nodes)):
            continue
        path = _main_path(node, nodes)
        if any(_is_owner(nodes[item]) for item in path[:path.index(owner['nodeId'])]):
            continue
        if any(nodes[child]['tag'] not in _INLINE for child in node['childNodeIds']):
            continue
        descendants = list(_subtree(nodes, node))[1:]
        if any(child['tag'] not in _INLINE or not _visible_node(child, nodes) for child in descendants):
            continue
        if len(_area_labels(nodes, node, url, origin, targets)) != 1:
            continue
        literal = _ordered_text(nodes, node, url, origin).strip()
        complete = _label_matches(literal)
        if len(complete) != 1 or complete[0].start() != 0:
            continue
        label, sku = complete[0].group(1), literal[complete[0].start(2):].strip()
        if len(sku.split()) == 1:
            candidates.append((node, label, sku))
    return [(node, label, sku) for node, label, sku in candidates
            if not any(other['nodeId'] != node['nodeId'] and _inside(other, node, nodes)
                       for other, _, _ in candidates)]


def _catalog_canonical_addresses(extraction, *, require_head):
    def canonical(attrs):
        return 'canonical' in (attrs.get('rel') or '').casefold().split()

    links = [link for link in extraction['linkProposals'] if canonical(link.get('rawAttributes', {}))]
    if not links or any(not link.get('rawAttributes', {}).get('href') for link in links):
        return ()
    nodes = {node['nodeId']: node for node in extraction['dom']['nodes']}
    declared = {node['nodeId'] for node in nodes.values()
                if node['tag'] == 'link' and canonical(node['attributes'])}
    observed = {link['locator']['nodeId'] for link in links}
    if declared != observed or len(observed) != len(links):
        return ()
    if (require_head or len(links) > 1) and not all(
            nodes.get(nodes[node_id].get('parentNodeId'), {}).get('tag') == 'head'
            for node_id in observed):
        return ()
    return tuple(link['resolvedUrl'] for link in links)


def exact_catalog_canonical(extraction, url, *, require_head=False):
    """Accept one exact canonical, or identical valid declarations in the head."""
    return set(_catalog_canonical_addresses(extraction, require_head=require_head)) == {url}


def multiple_catalog_canonical_tags(extraction):
    return sum(node['tag'] == 'link' and 'canonical' in (node['attributes'].get('rel') or '').casefold().split()
               for node in extraction['dom']['nodes']) > 1


def catalog_canonical_warnings(extraction, url, origin):
    """Return extra same-origin declarations when the head includes the final URL."""
    addresses = set(_catalog_canonical_addresses(extraction, require_head=True))
    if url not in addresses or len(addresses) < 2:
        return []
    try:
        if all(exact_origin(origin, address) and validate_url(address).exact_url == address
               for address in addresses):
            return sorted(addresses - {url})
    except (TransportError, TypeError, ValueError):
        return []
    return []


def visible_label_proof(extraction, url, origin, decoded_sha, *, part=None):
    """Bind one literal label to the semantic owner of the main heading."""
    if not exact_origin(origin, url) or not extraction or extraction.get('bodySha256') != decoded_sha:
        return None
    from ..gate_html5 import gate_projection
    bound_extraction = extraction
    extraction = gate_projection(extraction)
    if not extraction or not extraction.get('_gate_html5_complete'):
        return None
    nodes = {node['nodeId']: node for node in extraction['dom']['nodes']}
    if not inert_tracker_only(extraction, nodes, require_tracker=False, metadata=PAGE_METADATA | _IMAGE_METADATA):
        return None
    warnings = catalog_canonical_warnings(extraction, url, origin)
    if not (warnings or exact_catalog_canonical(extraction, url, require_head=True)):
        return None
    boundary = _main_boundary(nodes, extraction['observations'])
    if not boundary:
        return None
    heading, owner = boundary
    texts = {obs['locator']['nodeId']: obs['rawText'] for obs in extraction['observations']
             if obs.get('channel') == 'text' and isinstance(obs.get('rawText'), str)}
    title = texts.get(heading['nodeId'], ''.join(heading['directText'])).strip()
    if not title or any(item['tag'] not in _INLINE or item.get('hiddenSignals')
                        for item in list(_subtree(nodes, heading))[1:]):
        return None
    if (extraction['dom'].get('orderedInputSha256') != decoded_sha
            or any('content' not in node for node in nodes.values())):
        return None
    candidates = _literal_candidates(extraction, nodes, heading, owner, url, origin)
    if len(candidates) != 1:
        return None
    label_node, label, sku = candidates[0]
    findings = identifier_findings(bound_extraction, url, origin, sku, labels=_LABELS, owner_node_id=owner['nodeId'])
    count = findings['label_count']
    if (count != 1 or (part is not None and normalize_part_number(sku) != normalize_part_number(part))
            or _owner_has_unresolved_gap(extraction, nodes, owner, url, origin, protected=(heading, label_node))):
        return None
    declarations = findings['corroboration']
    if (not findings['complete'] or findings['context_blocked']
            or findings['structured_conflict'] or findings['has_family']):
        return None
    return {'method': METHOD, 'sku': sku, 'url': url, 'bodySha256': decoded_sha, 'label': label,
            **({'canonicalWarnings': warnings} if warnings else {}),
            'ownerNodeId': owner['nodeId'], 'labelNodeId': label_node['nodeId'], 'headingNodeId': heading['nodeId'],
            **({'declarativeProof': declarations} if declarations else {})}


def _catalog_route(work):
    locator = work.get('locator', {})
    return (work.get('stage') == 'HTML' and isinstance(work.get('origin'), str)
            and work.get('productCandidate') is True and locator.get('kind') == 'PASSPORT_ROUTE'
            and locator.get('route') == 'sitemap_catalog_index'
            and work.get('addressRef', {}).get('kind') == 'DISCOVERED_ADDRESS')


def verified_visible_rows(passports, work, rows):
    """Transport only exact row membership from the already verified SQL pin."""
    if not _catalog_route(work):
        return ()
    locator = work['locator']
    origin = work['origin']
    if not exact_origin(origin, origin + '/'):
        return ()
    installed = (passports or {}).get(urlsplit(origin).hostname, {})
    if (not installed or installed['installedRef'] != locator.get('installedRef')
            or installed['passportSha256'] != locator.get('passportSha256')):
        return ()
    passport = installed['passport']
    if passport.get('origin') != origin:
        return ()
    catalog = passport.get('catalogIndex', {})
    if catalog.get('coverage') != 'COMPLETE':
        return ()
    visible = set(catalog.get('visibleLabelParts', ())) | set(catalog.get('linkedCandidateParts', ()))
    return tuple(row['rowId'] for row in rows if row['rowId'] in work['rowIds']
                 and (key := normalize_part_number(row['partText'])) in visible
                 and digest(catalog['entries'][key]) == work['addressRef']['exactSha256'])


def current_visible_label_proof(candidate, body, extraction, part):
    """Re-prove the address against this hash-verified capture and extraction."""
    work = candidate['work']
    exact = candidate['exactUrl']
    decoded = body.get('decodedBlob') or body.get('rawBlob') or {}
    raw = body.get('rawBlob') or {}
    if (not _catalog_route(work) or candidate['originalExactUrl'] != exact
            or digest(exact) != work['addressRef']['exactSha256'] or not extraction
            or body.get('status') != 200 or body.get('bodyComplete') is not True
            or body.get('materialStatus') != 'ACQUIRED' or body.get('challengeDetected') or body.get('gaps')
            or not body.get('responseId') or not sha256(raw.get('sha256')) or not sha256(decoded.get('sha256'))):
        return None
    bound = extraction.get('captureRef', {})
    if (bound.get('captureId') != body['responseId'] or bound.get('sourceUrl') != exact
            or bound.get('sha256') != decoded['sha256'] or extraction.get('captureOriginalSha256') != raw['sha256']):
        return None
    return visible_label_proof(extraction, exact, work['origin'], decoded['sha256'], part=part)
