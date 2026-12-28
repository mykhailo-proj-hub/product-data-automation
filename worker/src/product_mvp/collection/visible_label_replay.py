"""Replay retained visible-label proof for BASE identity and image planning."""

import re
from hashlib import sha256
from urllib.parse import unquote, urlsplit

from .jsonld_media import site_image_role
from .search.visible_label import (
    _is_landmark, _is_owner, _label_matches, _main_path, _ordered_text, _raster_url, visible_label_proof,
)

PRODUCT_MEDIA_METHOD = 'm02_exact_product_media_v1'
_SECONDARY_MEDIA = re.compile(
    r'\b(?:related|accessor(?:y|ies)|spares|similar|recommendations?|upsells?|cross\s+sells?'
    r'|banners?|navigation|footer|product\s+cards?)\b', re.I)
_PRODUCT_MEDIA = re.compile(r'\b(?:gallery|carousel|product\s+(?:media|images?)|(?:main|primary)\s+image)\b', re.I)


def document_visible_label_proof(document, extraction, part):
    """Re-prove a retained BASE document using the same catalog identity gate."""
    from .html_extract import ordered_extraction

    url = document.final_url
    if (document.status_code != 200 or extraction.get('captureRef', {}).get('sourceUrl') != url
            or extraction.get('bodySha256') != document.sha256):
        return None
    try:
        ordered = ordered_extraction(extraction, document.body)
        return visible_label_proof(ordered, url, 'https://' + urlsplit(url).netloc, document.sha256, part=part)
    except (KeyError, TypeError, ValueError):
        return None


def visible_owner_images(ordered, proof, *, gallery_only=False):
    """Return lexical image occurrences under the HTML5-proved owner."""
    from .gate_html5 import gate_projection

    projected = gate_projection(ordered)
    if not projected or proof['bodySha256'] != projected['bodySha256']:
        return set()
    nodes = {node['nodeId']: node for node in projected['dom']['nodes']}
    origin = 'https://' + urlsplit(proof['url']).netloc
    part = re.compile(r'(?<![^\W_])' + re.escape(proof['sku']) + r'(?![^\W_])', re.I)
    def words(text):
        return re.findall(r'[^\W_]+', text.casefold())

    title = next((words(o['rawText']) for o in projected['observations']
                  if o.get('textRole') == 'HEADING' and o['locator']['nodeId'] == proof['headingNodeId']), [])
    result, gallery = set(), set()
    for edge in projected['linkProposals']:
        loc = edge['locator']
        node = nodes.get(loc.get('nodeId'), {})
        url = edge.get('resolvedUrl')
        if not url or not node or node['tag'] != 'img' or loc.get('attribute') != 'src':
            continue
        path = _main_path(node, nodes, include_anchors=True)
        if (proof['ownerNodeId'] not in path or loc.get('start') is None
                or _raster_url(url, proof['url'], origin) != url
                or any(site_image_role(nodes[node_id]['attributes']) for node_id in path if nodes[node_id]['tag'] not in ('html', 'body'))
                or node.get('cloned') or node.get('synthetic')):
            continue
        inner = [nodes[i] for i in path[:path.index(proof['ownerNodeId'])]]
        if any(_is_owner(item) or (item['tag'] == 'a' and item['attributes'].get('href')
                and not _raster_url(item['attributes']['href'], proof['url'], origin)) or any(
                _SECONDARY_MEDIA.search(re.sub(r'[-_]+', ' ', item['attributes'].get(key) or ''))
                for key in ('class', 'id', 'aria-label', 'role')) for item in inner):
            continue
        if any(_PRODUCT_MEDIA.search(re.sub(r'[-_]+', ' ', item['attributes'].get(key) or ''))
               for item in inner for key in ('class', 'id', 'aria-label', 'aria-roledescription')):
            gallery.add((loc['start'], url))
            continue
        filename = unquote(urlsplit(url).path.rsplit('/', 1)[-1])
        stem = words(filename.rsplit('.', 1)[0])
        alt = words(node['attributes'].get('alt') or '')
        model_match = title and title == alt and any(
            len(stem[i:]) >= 2 and title[:len(stem[i:])] == stem[i:]
            and any(any(c.isdigit() for c in token) and any(c.isalpha() for c in token)
                    for token in stem[i:])
            and not any(c.isdigit() for token in stem[:i] for c in token)
            for i in range(len(stem)))
        if part.search(filename) or model_match:
            result.add((loc['start'], url))
    return gallery if gallery_only else gallery or result


def visible_owner_description(ordered, proof):
    from .gate_html5 import gate_projection
    from .visible_description import description_observations, intro_area

    projected = gate_projection(ordered)
    if not projected or projected['bodySha256'] != proof['bodySha256']:
        return
    nodes = {node['nodeId']: node for node in projected['dom']['nodes']}
    owner = nodes[proof['ownerNodeId']]
    extraction = dict(projected, _bridge_nodes=nodes)
    existing = set()
    for text, locator in _named_owner_description(extraction, owner, proof):
        existing.add(text)
        yield text, locator
    area = intro_area(extraction, owner, nodes[proof['headingNodeId']], nodes[proof['labelNodeId']])
    if area is not None:
        for text, locator in description_observations(extraction, owner, explicit_area=area):
            if text not in existing:
                yield text, locator


def visible_owner_description_sentence(ordered, proof, whole_nodes):
    """Propose one first sentence from the verified literal-item intro only."""
    from .gate_html5 import gate_projection
    from .html_dom_queries import _visible
    from .visible_description import description_observations, intro_area

    projected = gate_projection(ordered)
    if not projected or projected['bodySha256'] != proof['bodySha256']:
        return None
    nodes = {n['nodeId']: n for n in projected['dom']['nodes']}
    owner, heading, label = (nodes[proof[k]] for k in ('ownerNodeId', 'headingNodeId', 'labelNodeId'))
    extraction = dict(projected, _bridge_nodes=nodes)
    area = intro_area(extraction, owner, heading, label)
    if area is None:
        return None
    observations = projected['observations']
    heading_texts = [o['rawText'] for o in observations if o.get('textRole') == 'HEADING'
                     and o['locator']['nodeId'] == heading['nodeId']]
    if len(heading_texts) != 1:
        return None
    heading_text, = heading_texts
    paragraphs = [o for o in observations if o.get('textRole') in {'P', 'LI'} and _visible(extraction, o)]
    candidates = []
    for paragraph in paragraphs:
        if paragraph['textRole'] != 'P':
            continue
        text = paragraph['rawText']
        opening = re.match(r'([A-Z]+-\d+) (?:is|are) ', text)
        # Stop at the first punctuation. An ambiguous boundary, question or
        # exclamation cannot be skipped to reach a later declarative sentence.
        end = re.match(r'([^.?!]+\.)\s+(?=[A-Z])', text)
        if not opening or not end or text in whole_nodes:
            continue
        model, quote = opening[1], end[1]
        # A number explicitly labelled as a course is outside the product
        # claim. Keep every unlabelled number and model token ambiguous.
        remainder = re.sub(r'\bcourse\s+\d+(?=\s|[.,;)]|$)', '', text[end.end(1):], flags=re.I)
        other_heading = re.sub(r'(?<![\w-])' + re.escape(model) + r'(?![\w-])', '', heading_text, count=1)
        other_text = ' '.join((other_heading, quote[opening.end(1):], remainder))
        if (re.findall(r'(?<![\w-])[A-Z]+-\d+(?![\w-])', heading_text) != [model]
                or sum(o['rawText'].count(quote) for o in paragraphs) != 1
                or any(quote in re.split(r'(?<=[.!?])\s+', existing) for existing in whole_nodes)
                or re.search(r'\b(?:\d{4,}[A-Z]*\b|part\s*#)', quote + remainder, re.I)
                # Guard marker: task 1068. Check the typographic hyphen without rewriting the quote.
                or re.search(r'\b(?i:[a-z]+[-_\u2010\u2011]?\d+[a-z]*)\b|\b[A-Z]+ \d{2,}[A-Z]*\b', other_text)
                or re.search(r'(?:^|(?<=\.))\s*(?:correction|erratum|exception)\s*:', remainder, re.I)
                or re.search(r'\bhome\s*[>›»]\s*\S', quote, re.I)
                or re.search(r'\b(?:best|most innovative|unmatched|unrivalled|world[- ]class|industry[- ]leading|'
                             r'market[- ]leading|revolutionary|number one)\b', quote, re.I)):
            continue
        loc = paragraph['locator']
        sliced = {**paragraph, 'rawText': quote}
        sample = dict(extraction, observations=[sliced if o is paragraph else o for o in observations])
        # Guard marker: task 1055. Only the two proved occurrences of the own
        # model are exempt from the lexical label check; all other guards run.
        for value, coordinates in description_observations(sample, owner, explicit_area=area,
                own_model_labels={heading['nodeId']: model, loc['nodeId']: model}):
            if value == quote and coordinates['node'] == loc:
                candidates.append((quote, {**coordinates, 'heading': dict(heading['locator']), 'model': model,
                    'sentenceOffsets': [0, end.end(1)], 'sentenceOffsetUnit': 'DOM_OBSERVATION_UNICODE_CHARACTER',
                    'paragraphTextSha256': sha256(text.encode()).hexdigest()}))
    return candidates[0] if len(candidates) == 1 else None


def _named_owner_description(extraction, owner, proof):
    from .visible_description import description_observations

    nodes = extraction['_bridge_nodes']
    yield from description_observations(extraction, owner)

    # A page may put the Description accordion beside its main heading card.
    # Bind the panel and its visible title in the same proved main landmark.
    root = next((nodes[i] for i in _main_path(owner, nodes) if _is_landmark(nodes[i])), None)
    if not root:
        return
    by_id = {}
    for node in nodes.values():
        if value := node['attributes'].get('id'):
            by_id.setdefault(value, []).append(node)
    panels = []
    origin = 'https://' + urlsplit(proof['url']).netloc
    for button in nodes.values():
        if button['tag'] != 'button' or root['nodeId'] not in _main_path(button, nodes):
            continue
        attrs = button['attributes']
        controls, label = attrs.get('aria-controls'), attrs.get('id')
        if not (controls and label and len(by_id.get(label, ())) == len(by_id.get(controls, ())) == 1):
            continue
        if _ordered_text(nodes, button, proof['url'], origin).strip().casefold() != 'description':
            continue
        panel, = by_id[controls]
        path = _main_path(panel, nodes)
        parent = nodes.get(button['parentNodeId'], {})
        if (panel['attributes'].get('role') == 'region'
                and panel['attributes'].get('aria-labelledby') == label
                and panel['locator']['endStatus'] == 'EXPLICIT_END_TAG'
                and panel['parentNodeId'] in (button['parentNodeId'], parent.get('parentNodeId'))
                and root['nodeId'] in path and owner['nodeId'] not in path
                and owner['parentNodeId'] in path):
            panels.append(panel)
    if len(panels) == 1:
        panel, = panels
        if not any(_label_matches(obs.get('rawText', ''))
                   for obs in extraction['observations'] if obs.get('channel') == 'text'
                   and panel['nodeId'] in _main_path(nodes[obs['locator']['nodeId']], nodes)):
            yield from description_observations(extraction, root, explicit_area=panel)
