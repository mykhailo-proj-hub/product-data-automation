"""Full visible Description nodes shared by BASE and operator replay."""
import re

from .html_dom_queries import _chain, _visible


_INLINE = {'span', 'strong', 'b', 'em', 'i', 'small', 'sub', 'sup', 'u', 'mark', 'abbr', 'br'}
_MENU_ROLES = {'menubar', 'menuitem', 'menuitemcheckbox', 'menuitemradio'}
_CONTEXT = re.compile(
    r'\b(?:accessor(?:y|ies)|related|upsells?|cross\s?sells?|recommend(?:ed|ations?)|other products?|'
    r'variants?|models?|sku|replacement parts?|cart|checkout|buy|order now|price|pricing|contact|phone|'
    r'email|warnings?|cautions?|danger|disclaimers?|downloads?|documents?|printable|data\s?sheets?|'
    r'safety (?:notices?|instructions?)|request a quote|screen reader|visually hidden|sr only|'
    r'navigation|menu|breadcrumb|reviews?|hidden)\b|part\s*#|[$€£¥]|https?://|www\.|@|'
    r'\b(?:USD|EUR|GBP)\b|\+?\d[\d ().-]{7,28}\d|…|\.{3}', re.I)
_LABEL = re.compile(r'^\s*(?:(?:user|instruction|product)\s+)?manuals?\b|\b[A-Z]+[-_]\d+\b', re.I)


def _unsafe(node, root=None):
    attrs = node['attributes']
    context = ' '.join(str(attrs.get(k) or '') for k in ('id', 'class', 'role', 'itemprop', 'aria-label'))
    return (node['tag'] in {'a', 'aside', 'template', 'details', 'dialog', 'iframe'}
            or node.get('hiddenSignals') or attrs.get('role') in {'link', 'button', 'alert', 'complementary'}
            or (node is not root and ('itemscope' in attrs or 'typeof' in attrs))
            or any(k in attrs for k in ('data-sku', 'data-model', 'data-part', 'data-variant', 'inert'))
            or 'manual' in context.lower() or any(k.startswith('on') for k in attrs)
            or _CONTEXT.search(context.replace('_', ' ').replace('-', ' ')))


def intro_area(ext, root, heading, label):
    """Find a closed paragraph block immediately after the proved heading and label."""
    nodes = ext['_bridge_nodes']
    parent = nodes.get(heading['parentNodeId'])
    if (not parent or parent['tag'] not in {'div', 'article', 'section'}
            or label['parentNodeId'] != parent['nodeId']
            or root not in _chain(ext, parent['locator'])
            or ''.join(parent['directText']).strip()):
        return None
    children = [nodes[i] for i in parent['childNodeIds']]
    if (len(children) < 3 or children[:2] != [heading, label]
            or len(children) > 3 and children[3]['tag'] not in {'h2', 'h3', 'h4', 'h5', 'h6', 'section'}):
        return None

    def closed(node):
        return (node['locator']['endStatus'] == 'EXPLICIT_END_TAG' and _visible(ext, node)
                and not (node.get('cloned') or node.get('synthetic') or _unsafe(node, root)))

    if not all(closed(node) for node in (parent, heading, label)):
        return None
    area = children[2]
    while closed(area):
        if area['tag'] == 'p':
            return area
        if area['tag'] != 'div' or ''.join(area['directText']).strip():
            break
        inner = [nodes[i] for i in area['childNodeIds']]
        if inner and inner[-1]['tag'] == 'a' and re.fullmatch(r'#[\w-]+', inner[-1]['attributes'].get('href') or ''):
            inner.pop()  # A terminal in-page link delimits the prose and is not read.
        if inner and all(node['tag'] == 'p' for node in inner):
            return area
        if len(inner) != 1 or inner[0]['tag'] != 'div':
            break
        area = inner[0]
    return None


def description_observations(ext, root, *, explicit_area=None, own_model_labels=None):
    nodes = ext['_bridge_nodes']
    areas = [explicit_area] if explicit_area is not None else [n for n in nodes.values() if n['tag'] in {'div', 'section', 'article', 'p', 'ul', 'ol'}
             and any('description' in (n['attributes'].get(k) or '').lower().split()
                     for k in ('itemprop', 'class', 'id'))
             and root in _chain(ext, n['locator'])]
    if len(areas) != 1:
        return
    area, = areas

    def label(obs):
        model = (own_model_labels or {}).get(obs['locator']['nodeId'])
        text = obs['rawText']
        if model is not None:
            text = re.sub(r'(?<![\w-])' + re.escape(model) + r'(?![\w-])', '', text, count=1)
        return _LABEL.search(text)

    def unsafe(node, boundary=None):
        if own_model_labels is not None:
            roles = (node['attributes'].get('role') or '').casefold().split()
            if _MENU_ROLES.intersection(roles):
                return True
        return _unsafe(node, boundary)

    restricted = set()
    for obs in ext['observations']:
        if obs.get('textRole') in ('HEADING', 'P') and (_CONTEXT.search(obs['rawText']) or label(obs)):
            restricted.add(obs['locator']['nodeId'])
    safe = {}
    for n in reversed(ext['dom']['nodes']):
        safe[n['nodeId']] = (n['tag'] in _INLINE and not unsafe(n)
                             and all(safe.get(i, False) for i in n['childNodeIds']))
    # A paragraph can introduce an accessory list without using a heading tag.
    blocked = False
    for obs in ext['observations']:
        if obs['channel'] != 'text' or obs.get('textRole') not in ('P', 'LI', 'HEADING'):
            continue
        loc, text = obs['locator'], obs['rawText']
        chain = list(_chain(ext, loc))
        node = chain[0]
        if area not in chain:
            continue
        if obs['textRole'] == 'HEADING' or node['nodeId'] in restricted:
            blocked = node['nodeId'] in restricted
            continue
        if (blocked or loc['endStatus'] != 'EXPLICIT_END_TAG' or label(obs)
                or not text.strip() or _CONTEXT.search(text) or not _visible(ext, obs)
                or obs.get('contentRole') != 'CANDIDATE_SOURCE_CONTENT'
                or any(unsafe(n, root) for n in chain)
                or any(n['tag'] in {'p', 'li'} for n in chain[1:chain.index(root)])
                or any(h['nodeId'] in restricted for h in obs['headerLocators'])
                or not all(safe[i] for i in node['childNodeIds'])):
            continue
        yield text, {'root': dict(root['locator']), 'area': dict(area['locator']),
                     'node': dict(loc), 'tag': node['tag'], 'extractorVersion': ext['version']}
