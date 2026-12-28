"""Negative check on an existing candidate, never a source of identity by itself."""
import re
from urllib.parse import parse_qs, unquote, urlsplit

from product_mvp.adapter_contract import ExtractionResult, ExtractionStatus, normalize_part_number, part_numbers_match
from .closed_product_scope import closed_product_root
from .gate_html5 import gate_projection
from .html_dom_queries import _chain, _visible
from .html_extract import ordered_extraction


_OTHER = re.compile(
    r'\b(?:related|accessor(?:y|ies)|replacement(?: parts?)?|spare parts?|other products?|'
    r'cross sells?|upsells?|recommend(?:ed|ations?)|breadcrumb|reviews?|hidden|sr only|screen reader)\b', re.I)
_LABEL = re.compile(r'^(?:sku|part\s*(?:#|number|no\.?)|model(?:\s*(?:#|number|no\.?))?)(?:\s*:\s*|\s+)', re.I)
_INLINE = {'span', 'strong', 'b', 'em', 'i', 'small', 'mark', 'code', 'abbr', 'u'}
_BLOCKED = {'aside', 'a', 'iframe', 'dialog', 'details', 'menu', 'script', 'style', 'template', 'noscript',
            'textarea', 'xmp', 'svg', 'math', 'object', 'option', 'select', 'datalist'}


def _excluded(node):
    attrs = node['attributes']
    context = ' '.join(str(attrs.get(k) or '') for k in ('id', 'role', 'aria-label', 'itemprop'))
    context += ' ' + ' '.join(c for c in (attrs.get('class') or '').split() if not c.startswith('product_cat-'))
    return (node['tag'] in _BLOCKED or node.get('hiddenSignals') or 'inert' in attrs
            or attrs.get('role') in {'link', 'complementary', 'button'}
            or _OTHER.search(context.replace('_', ' ').replace('-', ' ')))


def _literal(nodes, node):
    """Read a whole visible inline sequence, without joining across hidden or block children."""
    pieces, pending = [], list(reversed(node['content']))
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            pieces.append(item)
        else:
            child = nodes[item]
            if child['tag'] not in _INLINE or _excluded(child):
                return ''
            pending.extend(reversed(child['content']))
    return ''.join(pieces).strip()


def _item(node):
    attrs = node['attributes']
    return (node['tag'] == 'article' or attrs.get('role') == 'article'
            or 'product' in (attrs.get('class') or '').split()
            or 'itemscope' in attrs and (attrs.get('itemtype') or '').rstrip('/').endswith('/Product'))


_PAGE_ID = re.compile(r'(?:page|post)s?(?:[\s_-]*id)?\s*[:=#]?\s*$', re.I)


def _title(text, part):
    text = normalize_part_number(text)
    return any(not _PAGE_ID.search(text[:m.start()])
               for m in re.finditer(r'(?<![\w./-])' + re.escape(part) + r'(?![\w./-])', text))


def _owner(ext, headings, boundary, url):
    # Prefer the closed product shared with the gallery. Otherwise require a single
    # primary scope. Never walk out of its article to find a sibling's SKU.
    root = closed_product_root(dict(boundary.extraction, _bridge_nodes=boundary.nodes), boundary, url)
    nodes = ext['_bridge_nodes']
    if root:
        owners = [n for n in nodes.values() if n['locator'].get('start') == root['locator']['start']]
        return owners[0] if len(owners) == 1 else None
    if len(headings) == 1:
        return next((n for n in _chain(ext, headings[0]['locator'])
                     if _item(n) or n['tag'] in {'main', 'body'} or n['attributes'].get('role') == 'main'), None)
    if not headings:
        owners = [n for n in nodes.values() if _visible(ext, n) and
                  (_item(n) or n['tag'] == 'main' or n['attributes'].get('role') == 'main')]
        if len(owners) == 1:
            return owners[0]
        # A single product table can be the entire body, without a heading
        # or main landmark. Never borrow a label from an adjacent block.
        if not owners:
            bodies = [n for n in nodes.values() if n['tag'] == 'body']
            if len(bodies) == 1 and not any(t.strip() for t in bodies[0]['directText']):
                children = [nodes[k] for k in bodies[0]['childNodeIds']]
                if len(children) == 1 and children[0]['tag'] == 'table':
                    return children[0]
    return None


def _own_link(href, origin):
    candidate = urlsplit(href)
    default = 443 if origin.scheme == 'https' else 80
    if (candidate.scheme == origin.scheme and candidate.hostname == origin.hostname
            and candidate.username is None
            and (candidate.port if candidate.port is not None else default) == (origin.port or default)):
        return candidate
    return None


def _link_id(attrs, url, origin, part):
    """Only page-level metadata. Never infer an ID from arbitrary URLs in the body."""
    rel = (attrs.get('rel') or '').lower().split()
    mime = (attrs.get('type') or '').partition(';')[0].strip().lower()
    try:
        link = _own_link(url, origin)
        if not link:
            return False
        if 'shortlink' not in rel:
            if 'alternate' not in rel:
                return False
            if mime == 'application/json':
                return bool(re.fullmatch(r'/wp-json/wp/v2/(?:posts|pages|products?)/' + part + '/?', link.path))
            if (mime not in {'application/json+oembed', 'text/xml+oembed', 'application/xml+oembed'}
                    or link.path.rstrip('/') != '/wp-json/oembed/1.0/embed'):
                return False
            urls = parse_qs(link.query, keep_blank_values=True).get('url', [])
            link = _own_link(urls[0], origin) if len(urls) == 1 else None
            if not link:
                return False
        query = parse_qs(link.query, keep_blank_values=True)
        return query.get('p', []) + query.get('page_id', []) == [part]
    except ValueError:
        return False


def _page_id_collision(ext, nodes, url, part):
    # The lexical tree may omit <head>. Confirm a hit in the browser tree as well.
    for node in nodes.values():
        if (node['tag'] == 'body' and nodes.get(node['parentNodeId'], {}).get('tag') in {'html', '#document'}
                and {'postid-' + part, 'page-id-' + part} & set((node['attributes'].get('class') or '').split())):
            return True
    origin = urlsplit(url)
    for link in ext['linkProposals']:
        node = nodes.get(link.get('locator', {}).get('nodeId'))
        if not node or node['tag'] != 'link' or not link.get('resolvedUrl'):
            continue
        parent = nodes.get(node['parentNodeId'], {}).get('tag')
        if ((parent == 'head' or not ext.get('_gate_html5_ready') and parent in {'html', '#document'})
                and _link_id(node['attributes'], link['resolvedUrl'], origin, part)):
            return True
    return False


def _confirmed(index, document):
    part = normalize_part_number(index.part)
    path = [unquote(segment) for segment in urlsplit(document.final_url).path.split('/') if segment]
    if (path and part_numbers_match(path[-1], part)
            and (len(path) == 1 or not _PAGE_ID.fullmatch(path[-2]))):
        return True
    ext = gate_projection(ordered_extraction(index.extraction, document.body))
    if ext is None:
        return False
    nodes = {n['nodeId']: n for n in ext['dom']['nodes']}
    if not _page_id_collision(ext, nodes, document.final_url, part):
        return True  # e.g. a lexical link actually belongs to the body
    ext = dict(ext, _bridge_nodes=nodes)
    closed = {(n['tag'], n['locator'].get('start')) for k, n in index.nodes.items()
              if index.states[k][0] and n['locator'].get('start') is not None}

    def visible(n):
        return (not n.get('cloned') and (n['tag'], n['locator'].get('start')) in closed
                and _visible(ext, n) and not any(_excluded(a) for a in _chain(ext, n['locator'])))

    titles = [n for n in nodes.values() if n['tag'] == 'title'
              and nodes.get(n['parentNodeId'], {}).get('tag') == 'head']
    if len(titles) == 1 and visible(titles[0]) and _title(_literal(nodes, titles[0]), part):
        return True
    headings = [n for n in nodes.values() if n['tag'] == 'h1' and visible(n)]
    owner = _owner(ext, headings, index, document.final_url)
    if not owner or (owner['tag'] != 'body' and not visible(owner)):
        return False
    first_columns = {}
    restricted = False
    for node in nodes.values():
        tag = node['tag']
        if tag not in {'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'caption', 'p', 'span', 'div', 'li', 'tr', 'dd'}:
            continue
        chain = list(_chain(ext, node['locator']))
        nearest = next((n for n in chain if n is owner or _item(n)), None)
        if nearest is not owner or not visible(node):
            continue
        if tag.startswith('h') or tag == 'caption':
            restricted = restricted or bool(_OTHER.search(node['text']))
            if tag == 'h1' and len(headings) == 1 and not restricted and _title(_literal(nodes, node), part):
                return True
            continue
        if restricted:
            continue
        if tag == 'tr':
            cells = [nodes[i] for i in node['childNodeIds']]
            table = next((a for a in chain if a['tag'] == 'table'), None)
            if not table or not cells or any(c['tag'] not in {'th', 'td'} or not visible(c)
                    or any(c['attributes'].get(k, '1') != '1' for k in ('rowspan', 'colspan')) for c in cells):
                continue
            # Preserve the bridge's visible first-column identifier in a headed table.
            header = first_columns.setdefault(table['nodeId'], _literal(nodes, cells[0])
                                              if all(c['tag'] == 'th' for c in cells) else '')
            if _LABEL.fullmatch(header + ' ') and cells[0]['tag'] == 'td':
                text = header + ' ' + _literal(nodes, cells[0])
            elif len(cells) == 2:
                text = ' '.join(_literal(nodes, c) for c in cells)
            else:
                continue
        elif tag == 'dd':
            siblings = nodes[node['parentNodeId']]['childNodeIds']
            pos = siblings.index(node['nodeId'])
            label = nodes[siblings[pos - 1]] if pos else None
            if not label or label['tag'] != 'dt' or not visible(label):
                continue
            text = _literal(nodes, label) + ' ' + _literal(nodes, node)
        else:
            # A label embedded in 'Use with <span>SKU: ...</span>' is a reference.
            if tag == 'span' and (chain[1]['tag'] in _INLINE | {'p', 'li', 'td', 'th'}
                                  or any(s.strip() for s in chain[1]['directText'])
                                  or any(k < node['nodeId'] and nodes[k]['tag'] in _INLINE and nodes[k]['text'].strip()
                                         for k in chain[1]['childNodeIds'])):
                continue
            text = _literal(nodes, node)
        match = _LABEL.match(text)
        if match and part_numbers_match(text[match.end():], part):
            return True
    return False


def require_visible(result, index, document):
    if result.identity is None or not result.identity.exact:
        return result
    part = normalize_part_number(index.part)
    if not re.fullmatch(r'[1-9][0-9]*', part):
        return result
    # Unstructured table and labelled DOM matches retain their own identity rules.
    if index.matches and not index.product_ids and not any(m.get('channel') == 'meta' for m in index.matches):
        return result
    if not _page_id_collision(index.extraction, index.nodes, document.final_url, part):
        return result
    try:
        if _confirmed(index, document):
            return result
    except (KeyError, TypeError, ValueError, RecursionError):
        pass
    reason = 'HOLD:VISIBLE_PART_REQUIRED'
    if result.status != ExtractionStatus.EXACT and result.reason.startswith('HOLD:'):
        reason = result.reason + ';' + reason
    return ExtractionResult(ExtractionStatus.REVIEW, index.part, document.final_url, None,
                            (), (), reason, document)
