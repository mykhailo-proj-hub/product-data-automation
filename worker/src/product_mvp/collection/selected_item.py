"""One item selected on a series page (ADR 0059).

Three declarations of the page itself must name the same item: its address, its
only canonical address and its own label. This proves the item, never the series
text around it. Class-based hiding is not evaluated, so this is not a visible label.
"""
import re
import unicodedata
from urllib.parse import parse_qsl, unquote, urlsplit

from product_mvp.adapter_contract import part_numbers_match

METHOD = 'EXACT_PART_SELECTED_ITEM_V1'
_KEYS = {'item', 'itemno', 'itemnumber', 'sku', 'part', 'partno', 'partnumber', 'pn'}
_LABEL = re.compile(r'(?:(?:item|part)\s*(?:#|no\.?|number)|sku)\s*:?', re.I)
# Wider than the accepted label: any wording that may announce a different item.
_ANY_LABEL = re.compile(
    r'(?<!\w)(?:(?:item|part|model|product|article|catalog(?:ue)?|cat\.?|order|stock|mfr\.?|manufacturer)\s*'
    r'(?:#|(?:no|number|code|id)(?!\w)\.?)|(?:item|part|model|article)\s*:|(?:sku|mpn|p/n)(?!\w))\s*[:#]?', re.I)
_NOT_NAME = re.compile(r'\bstock\b|\breplac|\bsupersed|\bcompatib|\bavailab|\bship', re.I)
_IMAGE_NAME = re.compile(r'(?P<number>[^_]+?)(?:_[A-Za-z]+)*(?:_\d+)?\.(?:jpe?g|png|gif|webp|avif|bmp)', re.I)
_SECTION = re.compile(r'\b(?:features?|overview|description)\b', re.I)
_IDENTIFIERS = {'sku', 'mpn', 'productid', 'model'}
_GROUPS = ('Product', 'ProductGroup', 'ProductModel', 'IndividualProduct', 'SomeProducts', 'ItemList', 'CollectionPage')
_OUTSIDE = {'nav', 'header', 'footer', 'aside', 'template', 'noscript', 'iframe', 'select', 'button', 'a',
            'table', 'dialog', 'details', 'script', 'style'}
# Resources and scripts the reader never opens, as in discovery.PRODUCT_DEPENDENCY_GAPS, plus the three checked below.
_GAPS = {'HTML5_REPAIR_AND_RENDERING_NOT_PERFORMED', 'BROWSER_STATE_NOT_OBSERVED', 'BROWSER_AUDIT_NOT_PERFORMED',
         'LINKED_RESOURCE_NOT_ACQUIRED_OR_READ', 'EXECUTABLE_SCRIPT_NOT_EVALUATED', 'LAZY_SRCSET_NOT_PARSED',
         'SRCSET_NOT_PARSED', 'PROPERTY_OWNER_UNKNOWN', 'LAZY_MEDIA_ATTRIBUTE_UNSUPPORTED', 'NON_HTTP_OR_UNRESOLVED_LINK',
         'FRAME_CONTENT_NOT_READ', 'TABLE_WITHOUT_SUPPORTED_ROW_CELLS', 'IMPLICIT_END_REPAIR'}
_INLINE = {'span', 'b', 'strong', 'em', 'i', 'small', 'label'}


def _text(value):
    return ' '.join(unicodedata.normalize('NFKC', value).split())


def written_number(raw):
    """The number exactly as written: compatibility folding would join a footnote digit to it (G¹ -> G1)."""
    raw = ' '.join(raw.split())
    return raw if unicodedata.normalize('NFKC', raw) == unicodedata.normalize('NFC', raw) else ''


def _chain(nodes, node):
    while node is not None:
        yield node
        node = nodes.get(node['parentNodeId'])


def _own(nodes, node):
    """Main content of the page: closed, not hidden, not another product block."""
    from .visible_part import _OTHER
    for item in _chain(nodes, node):
        attrs = item['attributes']
        context = ' '.join(str(attrs.get(k) or '') for k in ('id', 'class', 'role', 'aria-label'))
        if (item['tag'] in _OUTSIDE or item.get('hiddenSignals') or 'inert' in attrs
                or item['tag'] != '#document' and item['locator']['endStatus'] not in {'EXPLICIT_END_TAG', 'VOID_ELEMENT_END'}
                or _OTHER.search(context.replace('_', ' ').replace('-', ' '))):
            return False
    return True


def _gaps_allowed(extraction, nodes):
    """An omitted </li> is valid HTML. Every other repair or loss refuses."""
    return (all(gap.get('code') in _GAPS for gap in extraction['gaps'])
            and all(node['tag'] == 'li' for node in nodes.values()
                    if node['locator']['endStatus'] == 'IMPLICIT_END_REPAIR')
            and all(any(a['tag'] == 'noscript' for a in _chain(nodes, node))
                    for node in nodes.values() if node['tag'] == 'iframe'))


def _structured_product(extraction):
    """Structured identifiers have their own stricter routes; never compete with them."""
    values = [o.get('rawValue') for o in extraction['observations'] if o.get('rawLabel') == '@type']
    for obj in extraction['structuredObjects']:
        kind = obj.get('rawProperties', {}).get('@type')
        values.extend(kind if isinstance(kind, (list, tuple)) else [kind])
        attrs = obj.get('rawAttributes', {})
        values.extend(((attrs.get('itemtype') or '') + ' ' + (attrs.get('typeof') or '')).split())
    if any(re.split(r'[/:#]', str(value).rstrip('/'))[-1] in _GROUPS for value in values if value):
        return True
    return any(o.get('channel') not in {'dom', 'text'} and str(o.get('rawLabel') or '').casefold() in _IDENTIFIERS
               for o in extraction['observations'])


def _only_canonical(extraction, url):
    def canonical(attrs):
        return 'canonical' in (attrs.get('rel') or '').casefold().split()
    declared = {n['nodeId'] for n in extraction['dom']['nodes'] if n['tag'] == 'link' and canonical(n['attributes'])}
    links = [k for k in extraction['linkProposals'] if canonical(k.get('rawAttributes', {}))]
    return bool(links) and {k['locator'].get('nodeId') for k in links} == declared and all(k.get('resolvedUrl') == url for k in links)


def _address_item(url):
    try:
        parts = urlsplit(url)
        named = [value for key, value in parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True)
                 if re.sub(r'[-_]', '', key).casefold() in _KEYS]
    except ValueError:
        return None
    return named[0] if len(named) == 1 and not parts.fragment else None


def _subtree_text(nodes, node, limit=200):
    """Bounded text of an element, one space between its parts."""
    pieces, pending = [], [node]
    while pending and limit:
        item = pending.pop()
        limit -= 1
        pieces.extend(item['directText'])
        pending.extend(nodes[i] for i in reversed(item['childNodeIds']))
    return _text(' '.join(pieces))


def _tokens(text):
    return [token.strip('.,;:()[]"\'') for token in text.split()]


def _shape(token):
    if token.isdecimal():
        return len(token)  # A plain number is compared only with numbers of its length.
    return re.sub(r'\d+', '9', re.sub(r'[^\W\d_]+', 'A', token))


def _names_sibling(text, part):
    """A token written like the requested number but different, e.g. another length of the same cable."""
    return any(_shape(token) == _shape(part) and not part_numbers_match(token, part) for token in _tokens(text))


def _other_number(text, part):
    tokens = _tokens(text)
    return any(re.search(r'\d', t) for t in tokens) and not any(part_numbers_match(t, part) for t in tokens)


def _labels_another(nodes, node, part):
    own = _text(' '.join(node['directText']))
    for match in _ANY_LABEL.finditer(own):
        value = own[match.end():].split()
        if value and _other_number(value[0], part):
            return True
    if node['childNodeIds']:
        inline = [nodes[i] for i in node['childNodeIds'][:20] if nodes[i]['tag'] in _INLINE]
        split = _text(' '.join(t for n in inline for t in n['directText']))
        return bool((_ANY_LABEL.search(own) or _ANY_LABEL.search(split)) and _other_number(_subtree_text(nodes, node), part))
    if not _ANY_LABEL.fullmatch(own):
        return False
    for _ in range(3):  # The value may stand in the neighbouring cell, row or block.
        parent = nodes.get(node['parentNodeId'])
        if parent is None:
            return False
        siblings = parent['childNodeIds']
        place = siblings.index(node['nodeId']) + 1
        if place < len(siblings):
            return _other_number(_subtree_text(nodes, nodes[siblings[place]]), part)
        node = parent
    return False


def _selects_another(nodes, select, part):
    options = [n for i in select['childNodeIds'] for n in (nodes[i], *(nodes[k] for k in nodes[i]['childNodeIds']))
               if n['tag'] == 'option']
    named = [any(part_numbers_match(token, part) for token in _tokens(
        ' '.join(o['directText']) + ' ' + (o['attributes'].get('value') or ''))) for o in options]
    return any(named) and any('selected' in o['attributes'] and not own for o, own in zip(options, named, strict=True))


def _column_of_another(extraction, part):
    """A column headed as a number that lists other numbers."""
    for table in extraction['tables']:
        cells = table['cells']
        heads = {(c['column'], c['row']) for c in cells if _ANY_LABEL.fullmatch(_text(c['rawText']))}
        for column, row in heads:
            if any(c['column'] == column and c['row'] > row and _other_number(_text(c['rawText']), part) for c in cells):
                return True
    return False


def selected_item_proof(extraction, url, part):
    """Return the label and its nodes, or None. Any doubt or disagreement is None."""
    from .visible_description import _CONTEXT
    if not extraction or extraction.get('captureRef', {}).get('sourceUrl') != url or extraction.get('pageSignals'):
        return None
    item = _address_item(url)
    if item is None or not part_numbers_match(item, part) or not _only_canonical(extraction, url):
        return None
    nodes = {node['nodeId']: node for node in extraction['dom']['nodes']}
    if not _gaps_allowed(extraction, nodes) or _structured_product(extraction) or _column_of_another(extraction, part):
        return None
    mains = [n for n in nodes.values() if n['tag'] == 'main' or n['attributes'].get('role') == 'main']
    headings = [n for n in nodes.values() if n['tag'] == 'h1' and _own(nodes, n)]
    if len(mains) > 1 or len(headings) != 1:
        return None
    heading, = headings
    root = mains[0] if mains else next((n for n in _chain(nodes, heading) if n['tag'] == 'body'), None)
    if root is None or root not in _chain(nodes, heading):
        return None

    titles = [n for n in nodes.values() if n['tag'] == 'title' and nodes[n['parentNodeId']]['tag'] == 'head']
    if any(_names_sibling(_subtree_text(nodes, n), part) for n in (heading, *titles)):
        return None

    label = None
    for node in nodes.values():
        if any(a['tag'] in {'script', 'style', 'template'} for a in _chain(nodes, node)):
            continue
        if node['tag'] == 'select' and _selects_another(nodes, node, part):
            return None
        # Every labelled number counts, wherever it stands: one other number refuses.
        if _labels_another(nodes, node, part):
            return None
        if node['childNodeIds'] or not _LABEL.fullmatch(_text(''.join(node['directText']))) or not _own(nodes, node):
            continue
        if node['tag'] in _INLINE and root in _chain(nodes, node) and node['locator']['start'] > heading['locator']['end']:
            if label is not None:
                return None
            label = node
    if label is None:
        return None
    parent = nodes[label['parentNodeId']]
    siblings = parent['childNodeIds']
    after = [nodes[i] for i in siblings[siblings.index(label['nodeId']) + 1:]]
    if not after or _text(''.join(parent['directText'])):
        return None
    value, rest = after[0], after[1:]
    number = written_number(''.join(value['directText']))
    if (value['childNodeIds'] or value['tag'] not in _INLINE or not _own(nodes, value)
            or not part_numbers_match(number, part)
            or rest and rest[0]['locator']['start'] == value['locator']['end']):  # The number may continue there.
        return None
    names = [n for n in rest if ''.join(n['directText']).strip() or n['childNodeIds']]
    name = None
    if len(names) == 1 and names[0]['tag'] in _INLINE and not names[0]['childNodeIds'] and _own(nodes, names[0]):
        text = ''.join(names[0]['directText']).strip()
        if (len(text.split()) > 1 and text[0].isalnum() and not _NOT_NAME.search(text)
                and not _CONTEXT.search(text) and not _names_sibling(text, part)):
            name = text
    return {'method': METHOD, 'number': number, 'label': _text(''.join(label['directText'])).rstrip(': '),
            'name': name, 'rootNodeId': root['nodeId'], 'labelNodeId': label['nodeId'], 'valueNodeId': value['nodeId']}


def series_texts(extraction, proof):
    """Texts of the whole series, for review only."""
    from .visible_description import _CONTEXT
    nodes = {node['nodeId']: node for node in extraction['dom']['nodes']}
    result = [(o['rawLabel'], o['rawValue']) for o in extraction['observations']
              if o.get('channel') == 'declarative' and isinstance(o.get('rawValue'), str) and o['rawValue'].strip()
              and str(o.get('rawLabel') or '').casefold() in {'description', 'og:description'}]
    root = nodes[proof['rootNodeId']]
    texts = [(nodes[o['locator']['nodeId']], o['rawText']) for o in extraction['observations']
             if o.get('textRole') in {'P', 'LI'} and o['rawText'].strip()]
    texts = [(n, t) for n, t in texts if root in _chain(nodes, n) and _own(nodes, n) and not _CONTEXT.search(t)]
    inside = {}
    for node, text in texts:
        for area in _chain(nodes, node):
            if area is root:
                break
            inside.setdefault(area['nodeId'], []).append((node['tag'], text))
    for heading in nodes.values():
        if (heading['tag'] not in {'h2', 'h3', 'h4', 'h5', 'h6'} or not _own(nodes, heading)
                or not _SECTION.search(_text(''.join(heading['directText'])))):
            continue
        area = next((a for a in list(_chain(nodes, heading))[1:] if a is root or a['nodeId'] in inside), root)
        result.extend(inside.get(area['nodeId'], ()))
    return list(dict.fromkeys(result))


def item_images(extraction, proof):
    """Images named by the exact number, then only words and one ordinal."""
    nodes = {node['nodeId']: node for node in extraction['dom']['nodes']}
    root, result = nodes[proof['rootNodeId']], []
    for link in extraction['linkProposals']:
        node = nodes.get(link['locator'].get('nodeId'))
        url = link.get('resolvedUrl')
        if not node or node['tag'] != 'img' or not url or root not in _chain(nodes, node) or not _own(nodes, node):
            continue
        filename = unquote(urlsplit(url).path.rsplit('/', 1)[-1])
        match = _IMAGE_NAME.fullmatch(filename)
        if match and part_numbers_match(match['number'], proof['number']):
            result.append(url)
    return list(dict.fromkeys(result))
