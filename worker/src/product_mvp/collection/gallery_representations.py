"""Producer proof for a full-size item image and a linked thumbnail."""
from urllib.parse import urljoin, urlsplit

from product_mvp.adapter_contract import part_numbers_match

from .closed_product_scope import closed_product_root, image_anchor
from .contracts import digest
from .html_boundaries import BoundaryIndex
from .jsonld_media import image_owner_index, image_records, owner_allows, ownership_base

ANNOTATION = 'galleryRepresentationByRow'


def annotate_originals(verified, *, document, extraction, request, work, source_sha256):
    """Annotate native links from the current selected capture before quota."""
    if (document.sha256 != extraction.get('bodySha256')
            or source_sha256 != extraction.get('captureOriginalSha256')
            or extraction.get('captureRef', {}).get('captureId') != verified['parentRef'].get('captureId')):
        return verified
    base = ownership_base(extraction, document.final_url)
    origin = urlsplit(document.final_url)
    images, _ = image_records(extraction, base_url=base)
    owners = image_owner_index(images)
    nodes = {n['nodeId']: n for n in extraction['dom']['nodes']}
    indexed = dict(extraction, _bridge_nodes=nodes)
    native = {(edge.get('resolvedUrl'), digest(edge['locator'])) for edge in extraction['linkProposals']}
    result = {**verified, 'linkProposals': [{key: val for key, val in edge.items() if key != ANNOTATION}
                                         for edge in verified['linkProposals']]}
    for row in request['rows']:
        rid, part = row['rowId'], row['partText']
        if (rid not in work['rowIds']
                or verified.get('productDecisions', {}).get(rid, {}).get('decision') != 'ACCEPTED'):
            continue
        boundary = BoundaryIndex(extraction, part, source_url=document.final_url)
        root = closed_product_root(indexed, boundary, base)
        if root is None:
            continue
        from .html_dom_queries import _chain
        root_id = root['nodeId']
        pairs, originals = {}, set()
        for img in nodes.values():
            matched = image_anchor(indexed, img, base)
            if matched is None:
                continue
            anchor, full = matched
            chain = list(_chain(indexed, anchor['locator']))
            if (not any(n['nodeId'] == root_id for n in chain)
                    or any(not part_numbers_match(value, part) for node in chain
                           for key in ('data-sku', 'data-part', 'data-model')
                           if (value := node.get('attributes', {}).get(key)))
                    or not boundary.states[anchor['nodeId']][0]):
                continue
            attrs = img['attributes']
            src = attrs.get('src')
            if not src or not owner_allows(full, part, owners):
                continue
            thumb = urljoin(base, src)
            if any((target.scheme, target.netloc) != (origin.scheme, origin.netloc)
                   for target in map(urlsplit, (full, thumb))):
                continue
            originals.add(full)
            proof = {'original': full, 'anchor': anchor['locator'], 'thumbnail': img['locator'],
                     'sourceSha256': source_sha256, 'parentRef': verified['parentRef']}
            pairs.setdefault(thumb, {}).setdefault(full, proof)
            pairs.setdefault(full, {}).setdefault(full, proof)
        for edge in result['linkProposals']:
            url, loc = edge.get('resolvedUrl'), edge['locator']
            options = pairs.get(url, {})
            if (not options or rid not in edge.get('rowIds', work['rowIds'])
                    or (url, digest(loc)) not in native or not owner_allows(url, part, owners)):
                continue
            proof = options.get(url) if url in originals else next(iter(options.values())) if len(options) == 1 else None
            if proof and (url in originals or loc['nodeId'] == proof['thumbnail']['nodeId']):
                edge.setdefault(ANNOTATION, {})[rid] = proof
    return result

