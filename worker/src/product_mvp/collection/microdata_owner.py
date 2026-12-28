"""Pure additive literal microdata ownership; callers retain admission and hash checks.

No parser, retained-reader, issuer, persisted tag or RDFa interpretation belongs
here. The input is an already verified extraction and its existing node index.
"""
from product_mvp.adapter_contract import part_numbers_match
from urllib.parse import urlsplit

VERSION = 'MICRODATA_PRODUCT_OWNER_V1'
_CAUSAL_VERSION = 'AMERICANLUBE_HTML_CAUSAL_GAP_POLICY_V1'
_CAUSAL_HOSTS = frozenset({'www.americanlube.com', 'americanlube.com'})
_CAUSAL_REPAIRS = {'DUPLICATE_HTML_ATTRIBUTE', 'UNMATCHED_END_TAG', 'IMPLICIT_END_REPAIR'}
_PRODUCT = {'http://schema.org/Product', 'https://schema.org/Product'}
_OFFER = {'http://schema.org/Offer', 'https://schema.org/Offer'}
_IDENTIFIERS = {'sku', 'mpn', 'productID'}
_RELATED = {'isRelatedTo', 'isSimilarTo', 'hasVariant', 'isVariantOf', 'itemListElement'}
_BLOCKED = {'head', 'iframe', 'nav', 'header', 'footer', 'form', 'button', 'select',
            'template', 'noscript', 'script', 'style'}
_PATH = {'#document', 'html', 'body', 'main', 'div', 'section', 'article', 'span'}
_INLINE = {'span', 'b', 'i', 'em', 'strong', 'small', 'code', 'sub', 'sup'}
_ENDS = {'EXPLICIT_END_TAG', 'VOID_ELEMENT_END', 'SELF_CLOSING_END'}
_TABLE_CHILDREN = {'table': {'thead', 'tbody', 'tfoot', 'tr'}, 'thead': {'tr'},
    'tbody': {'tr'}, 'tfoot': {'tr'}, 'tr': {'td','th'}}
_TABLE_TAGS = set(_TABLE_CHILDREN) | {'td','th'}
_GAPS = {'HTML5_REPAIR_AND_RENDERING_NOT_PERFORMED', 'BROWSER_STATE_NOT_OBSERVED',
    'BROWSER_AUDIT_NOT_PERFORMED', 'LINKED_RESOURCE_NOT_ACQUIRED_OR_READ',
    'EXECUTABLE_SCRIPT_NOT_EVALUATED', 'LAZY_SRCSET_NOT_PARSED', 'SRCSET_NOT_PARSED',
    'PROPERTY_OWNER_UNKNOWN', 'LAZY_MEDIA_ATTRIBUTE_UNSUPPORTED', 'NON_HTTP_OR_UNRESOLVED_LINK'}


def eligible_final_url(value):
    """The trusted writer supplies only its verified exact final response URL."""
    if (not isinstance(value,str) or not value or len(value) > 16384
            or any(ord(c) <= 32 or ord(c) == 127 for c in value) or '\\' in value or '#' in value):return False
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != 'https' or not value.startswith('https://')
                or parsed.netloc.lower() not in _CAUSAL_HOSTS or parsed.hostname not in _CAUSAL_HOSTS
                or parsed.username is not None or parsed.password is not None or parsed.port is not None):return False
    except (ValueError,UnicodeError):return False
    for i,char in enumerate(value):
        if char == '%' and (i+2 >= len(value) or any(c not in '0123456789abcdefABCDEF' for c in value[i+1:i+3])):return False
    return True


def _tokens(value):
    return set(value.split()) if isinstance(value, str) else set()


def _table_cells(nodes, order, states, *, exempt=()):
    """Closed lexical table zone, checked once including non-property siblings."""
    children = _TABLE_CHILDREN
    table_tags = _TABLE_TAGS
    zones, cells = {}, set()
    for nid in order:
        if nid in exempt:continue
        node = nodes[nid]
        tag, parent = node.get('tag'), node.get('parentNodeId')
        zone = zones.get(parent)
        if tag == 'table':
            if zone is not None or not states.get(parent, (False,)*6)[5]:return None
            zone = nid
        if zone is None:
            if tag in table_tags:return None
            continue
        zones[nid] = zone
        if tag in {'caption', 'colgroup', 'form', 'select', 'script'}:return None
        if tag in table_tags:
            if ('itemscope' in node.get('attributes', {})
                    or node.get('locator', {}).get('endStatus') != 'EXPLICIT_END_TAG'):return None
            if tag != 'table' and tag not in children.get(nodes[parent].get('tag'), set()):return None
            if tag in children and (any(v.strip(' \t\n\f\r') for v in node.get('directText', ()))
                    or any(nodes[c].get('tag') not in children[tag] for c in node.get('childNodeIds', ()))):return None
            if tag == 'td':cells.add(nid)
    return cells


def closed_grammar(nodes, product_id, *, causal, order=None, states=None):
    """One physical closed Product grammar, shared by writer and literal owner."""
    def reject(reason, nid):
        return {'issue': reason, 'nodeId': nid, 'tableCells': set()}
    if not causal or causal.get('version') != _CAUSAL_VERSION or not eligible_final_url(causal.get('sourceBinding', {}).get('captureRef', {}).get('sourceUrl')):
        return reject('MICRODATA_OWNER_POLICY_REQUIRED', product_id)
    if product_id not in nodes:return reject('MICRODATA_OWNER_GRAMMAR_ROOT', product_id)
    if order is None or states is None:
        order, states, pending = [], {}, [(0, None)]
        while pending:
            nid, parent = pending.pop()
            node = nodes.get(nid)
            if node is None or nid in states or node.get('parentNodeId') != parent:
                return reject('MICRODATA_OWNER_GRAMMAR_LINEAGE', nid)
            path = states.get(parent, (False,)*5+(True,))[5] and node.get('tag') in _PATH
            states[nid] = (False, True, None, False, False, path)
            order.append(nid)
            pending.extend((c, nid) for c in reversed(node.get('childNodeIds', ())))
        if set(states) != set(nodes):return reject('MICRODATA_OWNER_GRAMMAR_LINEAGE', product_id)
    parent = nodes[product_id].get('parentNodeId')
    while parent is not None:
        if nodes[parent].get('tag') not in _PATH:return reject('MICRODATA_OWNER_GRAMMAR_PREFIX', parent)
        parent = nodes[parent].get('parentNodeId')
    descendants, identity_chain, pending = set(), set(), [product_id]
    while pending:
        nid = pending.pop()
        if nid in descendants:return reject('MICRODATA_OWNER_GRAMMAR_LINEAGE', nid)
        descendants.add(nid)
        pending.extend(nodes[nid].get('childNodeIds', ()))
        if _tokens(nodes[nid].get('attributes', {}).get('itemprop')) & _IDENTIFIERS:
            current = nid
            while current is not None and current not in identity_chain:
                identity_chain.add(current)
                current = nodes[current].get('parentNodeId')
    spans = causal.get('valueHoldSpans', ())
    exempt = set()
    for span in spans:
        contained = {nid for nid in descendants if span['start'] <= nodes[nid]['locator']['start']
            and nodes[nid]['locator']['end'] <= span['end']}
        if any('itemscope' in nodes[nid].get('attributes', {})
                or _tokens(nodes[nid].get('attributes', {}).get('itemprop')) & _IDENTIFIERS for nid in contained):
            return reject('MICRODATA_OWNER_GRAMMAR_IDENTITY_ZONE', span.get('node'))
        exempt.update(contained)
    allowed = set(('div section article main h1 h2 h3 h4 h5 h6 p ul ol li dl dt dd table thead '
        'tbody tfoot tr th td a span b strong i em small sub sup code br hr img figure figcaption picture source').split())
    headings = {'h1','h2','h3','h4','h5','h6'}
    inline = _INLINE | {'a'}
    blocks = {'div','section','article','main','p','ul','ol','li','dl','dt','dd','table',
        'thead','tbody','tfoot','tr','th','td','figure','figcaption','hr'} | headings
    contexts = {}
    for nid in order:
        if nid not in descendants:continue
        node = nodes[nid]
        tag, attrs, loc = node.get('tag'), node.get('attributes', {}), node.get('locator', {})
        inherited = contexts.get(node.get('parentNodeId'), (False,False,False,False,False,False,False))
        # p, span/formatting, a, heading, li, inline since nearest li.
        contexts[nid] = (inherited[0] or tag == 'p', inherited[1] or tag in _INLINE,
            inherited[2] or tag == 'a', inherited[3] or tag in headings,
            inherited[4] or tag == 'li', False if tag == 'li' else inherited[5] or inherited[4] and tag in inline,
            inherited[6] or bool(_tokens(attrs.get('itemprop')) & _IDENTIFIERS))
        if nid in exempt:
            outside, chain, current = [], [], node.get('parentNodeId')
            while current is not None:
                chain.append(current)
                if current not in exempt:outside.append(nodes[current].get('tag'))
                current = nodes[current].get('parentNodeId')
            crossing = (tag in blocks and any(a == 'p' or a in _INLINE for a in outside)
                or tag == 'a' and 'a' in outside or tag in headings and any(a in headings for a in outside)
                or tag in _TABLE_TAGS and any(a in _TABLE_TAGS for a in outside))
            family = {'li','ul','ol'} if tag == 'li' else {'dt','dd','dl'} if tag in {'dt','dd'} else set()
            nearest = next((a for a in chain if nodes[a].get('tag') in family),None)
            if crossing or nearest is not None and nearest not in exempt and nodes[nearest].get('tag') in {'li','dt','dd'}:
                return reject('MICRODATA_OWNER_GRAMMAR_ZONE_CROSSING', nid)
            continue
        if tag in {'script','style'}:
            if loc.get('endStatus') != 'EXPLICIT_END_TAG' or nid in identity_chain or inherited[6]:
                return reject('MICRODATA_OWNER_GRAMMAR_EXECUTABLE_IDENTITY', nid)
        elif tag not in allowed:return reject('MICRODATA_OWNER_GRAMMAR_TAG', nid)
        synthetic = (node.get('synthetic') == 'RAW_END_TAG_TEXT_BOUNDARY'
            and tag in {'br','p'} and loc.get('endStatus') == 'SYNTHETIC_TEXT_BOUNDARY'
            and not attrs and not node.get('childNodeIds') and not node.get('directText'))
        if not synthetic and loc.get('endStatus') not in {'EXPLICIT_END_TAG','VOID_ELEMENT_END'}:
            return reject('MICRODATA_OWNER_GRAMMAR_END', nid)
        if 'itemscope' in attrs and tag not in {'div','section','article','span'}:
            return reject('MICRODATA_OWNER_GRAMMAR_SCOPE_TAG', nid)
        parent_tag = nodes.get(node.get('parentNodeId'), {}).get('tag')
        if tag == 'li' and parent_tag not in {'ul','ol'} or tag in {'dt','dd'} and parent_tag != 'dl':
            return reject('MICRODATA_OWNER_GRAMMAR_LIST_PARENT', nid)
        children = [nodes[c].get('tag') for c in node.get('childNodeIds', ())]
        if tag in {'ul','ol','dl'} and any(c not in ({'li'} if tag != 'dl' else {'dt','dd'}) for c in children):
            return reject('MICRODATA_OWNER_GRAMMAR_LIST_CHILD', nid)
        if (tag in blocks and (inherited[0] or inherited[1]) or tag == 'a' and inherited[2]
                or tag in headings and inherited[3]
                or tag in {'ul','ol'} and inherited[4] and inherited[5]):
            return reject('MICRODATA_OWNER_GRAMMAR_START_REPAIR', nid)
    cells = _table_cells(nodes, order, states, exempt=exempt)
    if cells is None:return reject('MICRODATA_OWNER_TABLE_UNCERTAIN', product_id)
    return {'issue': None, 'nodeId': None, 'tableCells': cells}


def resolve(extraction, nodes, part, *, causal=None):
    """One O(nodes + properties) local walk, without modifying either input.

    A failed fallback is diagnostic only: callers must preserve their old result
    and reason. All allowed identifiers are collected before exact selection.
    """
    captured = selected(extraction)
    causal = captured if causal is None or causal == captured else None
    result = {'version': VERSION, 'exact': False, 'matches': (), 'productIds': (), 'issue': None}
    def reject(issue):
        return dict(result, issue=issue)
    if causal is None:return reject('MICRODATA_OWNER_POLICY_REQUIRED')
    effective = set(causal['effectiveCompleteNodeIds'])
    if (extraction.get('version') != 'M02_HTML_EXTRACTION_V2'
            or extraction.get('dom', {}).get('version') != 'STDLIB_HTMLPARSER_LEXICAL_V2'
            or extraction.get('pageSignals')
            or any(g.get('code') not in _GAPS and not nonmaterial(causal, i, g)
                for i, g in enumerate(extraction.get('gaps', ())))
            or any(n.get('tag') == 'iframe' for n in nodes.values())):
        return reject('MICRODATA_OWNER_SOURCE_UNCERTAIN')
    objects = {o['objectId']: o for o in extraction.get('structuredObjects', ())
               if o.get('channel') == 'microdata'}
    by_node = {o.get('locator', {}).get('nodeId'): o for o in objects.values()}
    if (len(by_node) != len(objects) or len(nodes) != len(extraction.get('dom', {}).get('nodes', ()))
            or nodes.get(0, {}).get('tag') != '#document'):
        return reject('MICRODATA_OWNER_LINEAGE_INVALID')
    states, order, pending = {}, [], [(0, None)]
    while pending:
        nid, parent_id = pending.pop()
        node = nodes.get(nid)
        if node is None or nid in states or node.get('parentNodeId') != parent_id:
            return reject('MICRODATA_OWNER_LINEAGE_INVALID')
        attrs, loc = node.get('attributes', {}), node.get('locator', {})
        # blocked, complete path, nearest structured owner, related, itemref,
        # supported lexical ancestor path. Compute each inherited state once.
        parent = states.get(parent_id, (False, True, None, False, False, True))
        blocked = (parent[0] or node.get('tag') in _BLOCKED or node.get('hiddenSignals')
            or 'hidden' in attrs or str(attrs.get('aria-hidden', '')).lower() == 'true'
            or attrs.get('role') in {'navigation', 'menu', 'banner', 'contentinfo'})
        complete = (parent[1] and (nid == 0 or (loc.get('endStatus') in _ENDS or nid in effective))
            and loc.get('inputSha256') == extraction.get('bodySha256')
            and loc.get('captureSha256') == extraction.get('captureOriginalSha256')
            and loc.get('domVersion') == extraction['dom']['version'])
        related = parent[3] or bool(_tokens(attrs.get('itemprop')) & _RELATED)
        states[nid] = (bool(blocked), complete, by_node.get(nid, parent[2]), related,
            parent[4] or 'itemref' in attrs, parent[5] and node.get('tag') in _PATH)
        order.append(nid)
        children = node.get('childNodeIds', ())
        if len(children) != len(set(children)):
            return reject('MICRODATA_OWNER_LINEAGE_INVALID')
        pending.extend((c, nid) for c in reversed(children))
    if set(states) != set(nodes):
        return reject('MICRODATA_OWNER_LINEAGE_INVALID')
    products = [o for o in objects.values()
        if _tokens(o.get('rawAttributes', {}).get('itemtype')) & _PRODUCT
        and not o.get('parentObjectId') and not states[o['locator']['nodeId']][0]
        and not states[o['locator']['nodeId']][3]]
    if len(products) != 1:
        return reject('MICRODATA_OWNER_PRODUCT_AMBIGUOUS')
    owner = products[0]
    grammar = closed_grammar(nodes, owner['locator']['nodeId'], causal=causal, order=order, states=states)
    if grammar['issue']:return reject(grammar['issue'])
    allowed = {owner['objectId']}
    for obj in objects.values():
        if (obj.get('parentObjectId') == owner['objectId']
                and _tokens(obj.get('rawAttributes', {}).get('itemtype')) & _OFFER
                and _tokens(obj.get('relation')) == {'offers'}):
            allowed.add(obj['objectId'])
    if any(states[objects[oid]['locator']['nodeId']][4] for oid in allowed):
        return reject('MICRODATA_OWNER_REFERENCE_UNSUPPORTED')
    text_safe = {}
    for nid in reversed(order):
        text_safe[nid] = all(nodes[c].get('tag') in _INLINE
            and 'itemscope' not in nodes[c].get('attributes', {}) and text_safe[c]
            and not states[c][0] and states[c][1] and not states[c][3] and not states[c][4]
            for c in nodes[nid].get('childNodeIds', ()))
    table_cells = grammar['tableCells']
    identifiers = []
    for obs in extraction.get('observations', ()):
        if obs.get('channel') != 'microdata' or not _tokens(obs.get('rawLabel')) & _IDENTIFIERS:
            continue
        obj = objects.get(obs.get('structuredObjectId'))
        if obj is None or obj['objectId'] not in allowed:
            continue
        nid = obs.get('locator', {}).get('nodeId')
        node = nodes.get(nid, {})
        attrs = node.get('attributes', {})
        state = states.get(nid, (True, False, None, False, True, False))
        if node.get('synthetic'):
            return reject('MICRODATA_OWNER_SYNTHETIC_IDENTITY')
        if value_hold(causal, obs.get('locator', {})):
            return reject('MICRODATA_OWNER_IDENTITY_ZONE')
        if state[0] or state[3] or 'itemscope' in attrs:
            continue
        table_literal = node.get('tag') == 'td' and nid in table_cells and _tokens(obs.get('rawLabel')) == {'productID'}
        if (not state[1] or not (states.get(node.get('parentNodeId'), (False,)*6)[5] or table_literal)
                or state[4] or state[2] is not obj or obs.get('nestedObject')
                or obs.get('ownerLocator') != obj.get('locator')
                or obs.get('locator') != dict(node.get('locator', {}), attribute='itemprop')
                or not text_safe.get(nid)):
            return reject('MICRODATA_OWNER_PROPERTY_UNCERTAIN')
        if (node.get('tag') not in _INLINE | {'div', 'p'} and not table_literal
                or any(k in attrs for k in ('content', 'value', 'datetime', 'resource', 'href', 'src'))):
            return reject('MICRODATA_OWNER_LITERAL_UNSUPPORTED')
        value = obs.get('rawValue')
        if not isinstance(value, str) or not value.strip():
            return reject('MICRODATA_OWNER_IDENTIFIER_EMPTY')
        identifiers.append(obs)
    if not identifiers:
        return reject('MICRODATA_OWNER_IDENTIFIER_MISSING')
    literal = identifiers[0]['rawValue']
    if any(not part_numbers_match(o['rawValue'], literal) for o in identifiers):
        return reject('MICRODATA_OWNER_IDENTIFIER_CONFLICT')
    if not part_numbers_match(literal, part):
        return reject('MICRODATA_OWNER_PART_MISMATCH')
    return dict(result, exact=True, matches=tuple(identifiers), productIds=(owner['objectId'],))


def binding(source):
    return {key: source.get(key) for key in ('version', 'bodySha256',
        'captureOriginalSha256', 'captureRef', 'compositionRef', 'encoding')}


def selected(extraction):
    """Read an already verified writer decision with its exact root binding."""
    decision = extraction.get('htmlCausalPolicy')
    if (extraction.get('causalPolicy') != _CAUSAL_VERSION or not isinstance(decision, dict)
            or decision.get('version') != _CAUSAL_VERSION or decision.get('sourceBinding') != binding(extraction)
            or decision.get('identitySafe') is not True
            or not eligible_final_url(extraction.get('captureRef', {}).get('sourceUrl'))): return None
    products = [o for o in extraction.get('structuredObjects', ()) if o.get('channel') == 'microdata'
        and set((o.get('rawAttributes', {}).get('itemtype') or '').split()) & {'http://schema.org/Product','https://schema.org/Product'}]
    if len(products) != 1 or products[0].get('locator', {}).get('nodeId') != decision.get('productNodeId'): return None
    if (len(decision.get('gapDecisions', ())) > 64
            or sum(g.get('code') in _CAUSAL_REPAIRS for g in extraction.get('gaps', ())) > 64):return None
    return dict(decision, _gapByOrdinal={d['gapIndex']:d for d in decision.get('gapDecisions', ())})


def nonmaterial(decision, ordinal, gap):
    if not decision or decision.get('identitySafe') is not True:return False
    index = decision.get('_gapByOrdinal')
    if index is None:index = {d['gapIndex']:d for d in decision.get('gapDecisions', ())}
    item = index.get(ordinal)
    return bool(item and item.get('code') == gap.get('code') and item.get('offset') == gap.get('offset')
        and item.get('decision') == 'NONMATERIAL')


def value_hold(decision, locator):
    if decision:
        return next((span['reason'] for span in decision['valueHoldSpans']
            if locator.get('start', -1) < span['end'] and locator.get('end', -1) > span['start']), None)
    return None
