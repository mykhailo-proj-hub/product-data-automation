"""Prove a closed single-product scope without a site profile."""
import re
from urllib.parse import urljoin

from .html_dom_queries import _chain, _visible
from .jsonld_media import image_records


def image_anchor(extraction, image, base):
    """Read an explicit full-size link and its contained thumbnail."""
    attrs = image.get('attributes', {})
    full = attrs.get('data-large_image')
    if image.get('tag') != 'img' or not isinstance(full, str) or not full or not _visible(extraction, image):
        return None
    anchor = next((node for node in _chain(extraction, image['locator']) if node.get('tag') == 'a'), None)
    href = anchor.get('attributes', {}).get('href') if anchor else None
    if not href or urljoin(base, href) != urljoin(base, full):
        return None
    return anchor, urljoin(base, href)


def closed_product_root(extraction, boundary, base):
    """Join one exact structured product to its visible title and original image."""
    if boundary.mixed_products or not boundary.matches or len(boundary.product_ids) != 1:
        return None
    owner, = boundary.product_ids
    observations = extraction['observations']
    titles = {item['rawValue'].strip() for item in observations
              if item.get('structuredObjectId') == owner and item.get('rawLabel') == 'name'
              and isinstance(item.get('rawValue'), str) and item['rawValue'].strip()}
    if len(titles) != 1:
        return None
    headings = {item['locator']['nodeId'] for item in observations
                if item.get('textRole') == 'HEADING' and item.get('rawValue') in titles
                and boundary.nodes.get(item['locator']['nodeId'], {}).get('tag') == 'h1'
                and _visible(extraction, item)}
    images, unsupported = image_records(extraction, base_url=base)
    owned = {item['resolvedUrl'] for item in images if item['locator']['ownerObjectId'] == owner}
    if len(headings) != 1 or not owned or any(item['ownerObjectId'] == owner for item in unsupported):
        return None
    anchors = set()
    for node in boundary.nodes.values():
        match = image_anchor(extraction, node, base)
        if match and match[1] in owned:
            anchors.add(match[0]['nodeId'])
    if not anchors:
        return None
    heading, = headings
    chains = [list(_chain(extraction, boundary.nodes[node_id]['locator'])) for node_id in (heading, *anchors)]
    shared = set.intersection(*({node['nodeId'] for node in chain} for chain in chains))
    root = next((node for node in chains[0] if node['nodeId'] in shared), None)
    if (root is None or root['tag'] in {'#document', 'html', 'head', 'body'}
            or root['locator']['endStatus'] != 'EXPLICIT_END_TAG'
            or not boundary.states[root['nodeId']][0] or not _visible(extraction, root)):
        return None
    return root


def disjoint_end_repair(extraction, boundary, base, source_body):
    """Return only an isolated repair outside the proved product and its dependencies."""
    repairs = [gap for gap in extraction['gaps'] if gap['code'] == 'IMPLICIT_END_REPAIR']
    if len(repairs) != 1 or extraction.get('bodySha256') != extraction.get('captureOriginalSha256'):
        return None
    repair, = repairs
    offset = repair.get('offset')
    if type(offset) is not int:
        return None
    try:
        source = source_body.decode('utf-8')
    except UnicodeDecodeError:
        return None
    close = re.match(r'</([a-zA-Z][a-zA-Z0-9:-]*)\s*>', source[offset:]) if 0 <= offset < len(source) else None
    if close is None or close[1].lower() != repair.get('tag'):
        return None
    end = offset + close.end()
    root = closed_product_root(extraction, boundary, base)
    if root is None or root['locator']['end'] > offset:
        return None
    popped = [node for node in boundary.nodes.values() if node['locator']['endStatus'] == 'IMPLICIT_END_REPAIR']
    if not popped or any(node['locator']['end'] != end for node in popped):
        return None
    start = min(node['locator']['start'] for node in popped)
    if start < root['locator']['end']:
        return None
    ending = {node['nodeId'] for node in boundary.nodes.values() if node['locator']['end'] == end}
    protected = [root['locator'], *(item['locator'] for item in boundary.matches)]
    # Protect the inputs of identity, text facts, tables and material selection.
    # Other text observations (such as an ordinary paragraph) are never used
    # as facts by this bridge.
    protected.extend(item['locator'] for item in extraction['observations'] if _visible(extraction, item)
        and (item.get('structuredObjectId') in boundary.product_ids
             or item.get('rawLabel') in {'image', 'url', 'contentUrl', 'og:image'}
             or item.get('channel') == 'declarative' and item.get('rawLabel') in {'description', 'og:description'}
             or item.get('textRole') == 'HEADING' and boundary.nodes.get(
                 item['locator']['nodeId'], {}).get('tag') == 'h1'))
    protected.extend(item['locator'] for stream in ('tables', 'structuredObjects')
        for item in extraction[stream] if _visible(extraction, item))
    protected.extend(item['locator'] for item in extraction['linkProposals']
        if item.get('kind') in {'document_links', 'media_links'} and _visible(extraction, item)
        or 'canonical' in str(item.get('rawAttributes', {}).get('rel', '')).lower().split())
    protected.extend(node['locator'] for node in boundary.nodes.values() if node['tag'] == 'base')
    checked = set()
    for locator in protected:
        node_id = locator.get('nodeId')
        if node_id in checked:
            continue
        checked.add(node_id)
        chain = list(_chain(extraction, locator))
        if not chain or chain[-1]['tag'] != '#document':
            return None
        span = chain[0]['locator']
        if (span['start'] < end and start < span['end']
                or any(node['nodeId'] in ending or node['nodeId'] in boundary.disconnected
                       or node['nodeId'] in boundary.invalid_children
                       or node['locator']['endStatus'] not in {'INPUT_BOUNDARY', 'EXPLICIT_END_TAG',
                           'VOID_ELEMENT_END', 'SELF_CLOSING_END'} for node in chain)):
            return None
    return {'code': repair['code'], 'offset': offset, 'tag': close[1].lower(),
            'root': root['locator'], 'popped': [node['locator'] for node in popped]}

