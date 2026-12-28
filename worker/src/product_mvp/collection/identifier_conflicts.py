"""Shared, deny-only identifier inventory over verified transient HTML extraction."""

import re
import unicodedata
from urllib.parse import urljoin, urlsplit

from product_mvp.adapter_contract import normalize_part_number
from .http_transport import TransportError, validate_url


_LABELS = {'part number', 'part no.', 'sku', 'model no.', 'model number'}


_IDENTIFIERS = {'sku', 'mpn', 'partnumber', 'productid', 'model'}


_LISTINGS = {'ProductGroup', 'ItemList', 'CollectionPage'}


_PRODUCTS = {'Product', 'IndividualProduct', 'ProductModel', 'SomeProducts', 'ProductGroup'}


_CONFLICT_PRODUCTS = _PRODUCTS | {'ProductCollection', 'Vehicle', 'Car'}


_SCHEMA = 'https://schema.org/'


_UNRESOLVED = object()


_RELATED = {'isRelatedTo', 'isSimilarTo', 'isAccessoryOrSparePartFor'}


_BLOCKS = {'address', 'article', 'aside', 'blockquote', 'caption', 'dd', 'details', 'dialog', 'div', 'dl', 'dt',
           'fieldset', 'figcaption', 'figure', 'footer', 'form', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'header',
           'hgroup', 'li', 'main', 'menu', 'nav', 'ol', 'p', 'pre', 'section', 'summary', 'table', 'tbody',
           'td', 'tfoot', 'th', 'thead', 'tr', 'ul'}


def _is_landmark(node):
    return node['tag'] == 'main' or node['attributes'].get('role') == 'main'


def _subtree(nodes, node):
    pending = [node['nodeId']]
    while pending:
        item = nodes[pending.pop()]
        yield item
        pending.extend(item['childNodeIds'])


def exact_origin(origin, url):
    try:
        destination = urlsplit(url)
        return (origin == 'https://' + destination.netloc and validate_url(url).exact_url == url)
    except (TransportError, TypeError, ValueError):
        return False


def _normalized_text(text):
    value = unicodedata.normalize('NFKC', text)
    return ''.join(' ' if char.isspace() or unicodedata.category(char) == 'Cf' else char for char in value)




def _inside(node, owner, nodes):
    if not owner:
        return False
    while node:
        if node['nodeId'] == owner['nodeId']:
            return True
        node = nodes.get(node['parentNodeId'])
    return False


def _visible_node(node, nodes):
    while node:
        if node.get('hiddenSignals') or node['tag'] in {'template', 'noscript', 'script', 'style', 'iframe'}:
            return False
        node = nodes.get(node['parentNodeId'])
    return True


def _link_targets(extraction):
    targets = {}
    for link in extraction['linkProposals']:
        if link.get('locator', {}).get('attribute') == 'href' and isinstance(link.get('resolvedUrl'), str):
            targets.setdefault(link['locator']['nodeId'], set()).add(link['resolvedUrl'])
    return {node_id: next(iter(values)) for node_id, values in targets.items() if len(values) == 1}


def _identity_path(path):
    unreserved = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~'
    return re.sub(r'%([0-9A-Fa-f]{2})', lambda match: chr(int(match.group(1), 16))
                  if chr(int(match.group(1), 16)) in unreserved else match.group(), path).rstrip('/')


def _separate_link(node, nodes, url, origin, targets):
    if node['tag'] != 'a' or not _visible_node(node, nodes):
        return False
    target = targets.get(node['nodeId'])
    if not target:
        return False
    address, current = urlsplit(target), urlsplit(url)
    return (exact_origin(origin, target) and not address.fragment
            and address.path.rstrip('/') and _identity_path(address.path) != _identity_path(current.path)
            and all(_visible_node(item, nodes) for item in _subtree(nodes, node)))


def _ordered_area(nodes, root, url, origin, targets):
    output, ranges, size = [], [], 0
    pending = [('node', (root['nodeId'], None))]
    while pending:
        kind, value = pending.pop()
        if kind == 'text':
            text = _normalized_text(value)
            output.append(text)
            size += len(text)
            continue
        if kind == 'close':
            start, block, anchor = value
            output.append(' ')
            size += 1
            if block:
                ranges.append((start, size, block, anchor))
            continue
        node_id, anchor = value
        node = nodes[node_id]
        if node['tag'] == 'script':
            output.append(' ')
            size += 1
            continue
        start = size
        output.append(' ')
        size += 1
        if _separate_link(node, nodes, url, origin, targets):
            anchor = node['nodeId']
        pending.append(('close', (start, node['nodeId'] if node['tag'] in _BLOCKS else None, anchor)))
        for item in reversed(node['content']):
            pending.append(('text', item) if isinstance(item, str) else ('node', (item, anchor)))
    return ''.join(output), ranges


def _ordered_text(nodes, root, url, origin, *, exclude_links=False):
    return _ordered_area(nodes, root, url, origin, {})[0]


def _area_labels(nodes, root, url, origin, targets):
    return [item['match'] for item in _label_occurrences(nodes, root, url, origin, targets, _LABELS)
            if not item['excluded']]


def _scan_roots(nodes):
    roots = [node for node in nodes.values() if _is_landmark(node)]
    return roots or [node for node in nodes.values() if node['tag'] == 'body']


def _schema_namespace(value):
    return isinstance(value, str) and value in {'http://schema.org', 'https://schema.org',
                                                 'http://schema.org/', 'https://schema.org/'}


def _schema_term(value, scope):
    if not isinstance(value, str):
        return None
    for prefix in ('https://schema.org/', 'http://schema.org/'):
        if value.startswith(prefix):
            return value[len(prefix):]
    if ':' in value:
        prefix, local = value.split(':', 1)
        return local if _schema_namespace(scope.get(prefix)) else None
    alias = scope.get(value)
    if alias and alias != value:
        return _schema_term(alias, {key: item for key, item in scope.items() if key != value})
    return value if _schema_namespace(scope.get('@vocab')) else None


def _schema_scopes(objects, observed, nodes):
    scopes, children = {}, {}
    for obj in objects.values():
        children.setdefault(obj.get('parentObjectId'), []).append(obj)
    for obj in objects.values():
        parent = scopes.get(obj.get('parentObjectId'))
        scope = dict(parent if parent is not None else {'@vocab': _SCHEMA,
                     **({'schema': _SCHEMA} if obj['channel'] == 'rdfa' else {})})
        chain, node = [], nodes.get(obj['locator']['nodeId'])
        while node:
            chain.append(node)
            node = nodes.get(node['parentNodeId'])
        for node in reversed(chain):
            attrs = node['attributes']
            if 'vocab' in attrs:
                scope['@vocab'] = attrs['vocab']
            for prefix, target in re.findall(r'([^\s:]+):\s+([^\s]+)', attrs.get('prefix') or ''):
                scope[prefix] = target
        props = obj.get('rawProperties', {})
        if '@context' in props:
            context = props['@context']
            if context is None:
                scope = {_UNRESOLVED: True}
            elif isinstance(context, str):
                scope = {**scope, '@vocab': context, 'schema': _SCHEMA} if _schema_namespace(context) else {_UNRESOLVED: True}
            elif isinstance(context, dict):
                # Scalars and local maps in a context array compose in source order.
                entries = [(obs['locator'].get('propertyPointer', ''), obs.get('rawValue'), None)
                           for obs in observed.get(obj['objectId'], ()) if obs.get('rawLabel') == '@context']
                entries.extend((child['locator'].get('propertyPointer', ''), None, child)
                               for child in children.get(obj['objectId'], ()) if child.get('relation') == '@context')
                def context_order(entry):
                    token = entry[0].rsplit('/', 1)[-1]
                    return int(token) if token.isdecimal() else -1
                context_path = context.get('propertyPointer')
                for pointer, value, child in sorted(entries, key=context_order):
                    suffix = pointer[len(context_path):] if isinstance(context_path, str) and pointer.startswith(context_path) else None
                    if suffix is None or suffix and re.fullmatch(r'/[0-9]+', suffix) is None:
                        scope[_UNRESOLVED] = True
                        continue
                    if child is None:
                        if value is None:
                            scope = {_UNRESOLVED: True}
                        elif _schema_namespace(value):
                            scope.update({'@vocab': value, 'schema': _SCHEMA})
                        else:
                            # Unknown remote contexts are never fetched or assumed schema.org.
                            scope = {_UNRESOLVED: True}
                        continue
                    for key, value in child.get('rawProperties', {}).items():
                        if key.startswith('@') and key not in {'@vocab', '@language'}:
                            scope[_UNRESOLVED] = True
                            continue
                        if isinstance(value, str) or value is None:
                            scope[key] = value
                            if key == '@vocab' and not _schema_namespace(value):
                                scope[_UNRESOLVED] = True
                        elif isinstance(value, dict):
                            definition = next((item for item in children.get(child['objectId'], ())
                                if item.get('relation') == key), None)
                            fields = definition.get('rawProperties', {}) if definition else {}
                            if (isinstance(fields.get('@id'), str) and fields.keys() <= {'@id', '@prefix'}
                                    and fields.get('@prefix', True) is True):
                                scope[key] = fields['@id']
                            else:
                                scope[_UNRESOLVED] = True
                        else:
                            scope[_UNRESOLVED] = True
            else:
                scope[_UNRESOLVED] = True
        scopes[obj['objectId']] = scope
    return scopes


def _property_name(value, scope):
    term = _schema_term(value, scope)
    # Untyped scalar declarations retain the closed literal keys from 496.
    return (term if term is not None else value if isinstance(value, str) and ':' not in value else '').casefold()


def _object_types(obj, observations, scope):
    raw = obj.get('rawProperties', {}).get('@type')
    values = list(raw if isinstance(raw, (tuple, list)) else [raw])
    values.extend(obs.get('rawValue') for obs in observations if obs.get('rawLabel') == '@type')
    attrs = obj.get('rawAttributes', {})
    values.extend((attrs.get('itemtype') or attrs.get('typeof') or '').split())
    return {term for value in values if (term := _schema_term(value, scope)) is not None}


def _array_object(obj, objects):
    while obj:
        pointer = obj['locator'].get('propertyPointer', '')
        token = pointer.rsplit('/', 1)[-1]
        if token.isdecimal() and obj.get('relation') != token:
            return True
        obj = objects.get(obj.get('parentObjectId'))
    return False


def _relation_terms(obj, scope):
    raw = obj.get('relation')
    values = raw.split() if isinstance(raw, str) and obj['channel'] in {'microdata', 'rdfa'} else [raw]
    return {_schema_term(value, scope) for value in values} - {None}


def _related_object(obj, objects, observed, owner, sku, url, scopes, kinds):
    while obj and obj.get('parentObjectId'):
        parent = objects.get(obj['parentObjectId'])
        if not parent:
            return False
        scope = scopes[parent['objectId']]
        if (_relation_terms(obj, scope).intersection(_RELATED)
                and kinds[parent['objectId']].intersection(_PRODUCTS - {'ProductGroup'})):
            props = parent.get('rawProperties', {})
            itemid = parent.get('rawAttributes', {}).get('itemid')
            address_values = [value for key, value in props.items() if key == '@id' or _property_name(key, scope) == 'url']
            address_values.extend(obs.get('rawValue') for obs in observed.get(parent['objectId'], ())
                                  if _property_name(obs.get('rawLabel') or '', scope) in {'url', '@id'})
            if itemid is not None:
                address_values.append(itemid)
            if any(not isinstance(value, str) or not value for value in address_values):
                return False
            addresses = [urljoin(url, value).partition('#')[0] for value in address_values]
            identifiers = [(key, value) for key, value in props.items() if _property_name(key, scope) in _IDENTIFIERS]
            identifiers.extend((obs['rawLabel'], obs.get('rawValue'))
                               for obs in observed.get(parent['objectId'], ())
                               if _property_name(obs.get('rawLabel') or '', scope) in _IDENTIFIERS)
            if any(type(value) not in (str, int) or normalize_part_number(str(value)) != normalize_part_number(sku)
                   for _, value in identifiers):
                return False
            if addresses and any(address != url for address in addresses):
                return False
            if url in addresses or parent['locator']['nodeId'] == owner.get('nodeId'):
                return True
        obj = parent
    return False


def _allowed_context(value):
    def local_map(item):
        return (isinstance(item, dict) and bool(item) and item.keys() <= {'@vocab', '@language'}
                and ('@vocab' not in item or _schema_namespace(item['@vocab']))
                and ('@language' not in item or isinstance(item['@language'], str) and bool(item['@language'])))
    if _schema_namespace(value) or local_map(value):
        return True
    if isinstance(value, list) and value:
        return (_schema_namespace(value[0]) or local_map(value[0])) and all(local_map(item) for item in value[1:])
    return False


def _raw_context_shapes(extraction, nodes, objects):
    """Retain container shape that flattened observations cannot represent."""
    context_nodes = {obj['locator']['nodeId'] for obj in objects.values()
                     if '@context' in obj.get('rawProperties', {})}
    if not context_nodes:
        return True
    from .html_extract import HtmlExtractionOptions, _json_value, _Limit
    try:
        options = HtmlExtractionOptions.from_value(extraction['options'])
        parsed_chars = 0
        for node_id in context_nodes:
            node = nodes[node_id]
            payloads = []
            if (node['tag'] == 'script' and (node['attributes'].get('type') or '').split(';', 1)[0].strip().casefold()
                    in {'application/json', 'application/ld+json'}):
                payloads.append(''.join(node['directText']))
            payloads.extend(value for key, value in node['attributes'].items()
                            if key.startswith('data-') and isinstance(value, str) and value.lstrip().startswith(('{', '[')))
            if not payloads:
                return False
            for raw in payloads:
                parsed_chars += len(raw)
                if parsed_chars > options.max_structured_chars:
                    return False
                pending = [_json_value(raw, options)]
                while pending:
                    value = pending.pop()
                    if isinstance(value, dict):
                        if '@context' in value and not _allowed_context(value['@context']):
                            return False
                        pending.extend(value.values())
                    elif isinstance(value, list):
                        pending.extend(value)
    except (_Limit, ValueError, TypeError, KeyError, RecursionError):
        return False
    return True


def _word_pattern(labels):
    words = sorted({' '.join(_normalized_text(value).casefold().split()) for value in labels}, key=len, reverse=True)
    alternatives = [re.escape(value).replace(r'\ ', r'\s+')
                    + (r'(?!\w)' if value[-1].isalnum() or value[-1] == '_' else '') for value in words]
    return re.compile(r'(?<!\w)(' + '|'.join(alternatives) + ')', re.I)


def _following_anchor_text(nodes, anchor_id, url, origin):
    """Only the continuation in the anchor's surrounding block can supply a value."""
    current, pieces = nodes[anchor_id], []
    while current['parentNodeId'] is not None:
        parent = nodes[current['parentNodeId']]
        content = parent['content']
        position = content.index(current['nodeId'])
        for item in content[position + 1:]:
            if isinstance(item, str):
                pieces.append(_normalized_text(item))
            elif nodes[item]['tag'] in _BLOCKS:
                return ''.join(pieces), parent
            else:
                pieces.append(_ordered_text(nodes, nodes[item], url, origin))
        if parent['tag'] in _BLOCKS:
            return ''.join(pieces), parent
        current = parent
    return '', current


def _label_occurrences(nodes, root, url, origin, targets, labels):
    text, ranges = _ordered_area(nodes, root, url, origin, targets)
    for match in _word_pattern(labels).finditer(text):
        containers = [(end - start, start, end, block, anchor) for start, end, block, anchor in ranges
                      if start <= match.start() and match.end() <= end]
        block = min(containers) if containers else None
        crosses = any(start < match.end() and match.start() < end
                      and not (start <= match.start() and match.end() <= end)
                      for start, end, _, _ in ranges)
        excluded = bool(block and block[4] is not None and not crosses)
        tail = text[match.end():block[2]].lstrip(' .:') if block and not crosses else ''
        value_node = None
        if excluded and not tail.strip():
            following, value_node = _following_anchor_text(nodes, block[4], url, origin)
            if following.strip():
                excluded = False
                tail = following.lstrip(' .:')
        token = re.match(r'[^\s:]+', tail)
        node = nodes[block[3]] if block else root
        comparison = []
        if (token and match.group(1).casefold() == 'model' and re.fullmatch(r'[0-9]+\.', token.group())
                and re.match(r'\s+Order\s+[0-9]+\s+for\s+[0-9]+(?:\.[0-9]+)?\s+V(?=$|[\s,;.])',
                             tail[token.end():], re.I)):
            comparison = [token.group()[:-1]]
        yield {'match': match, 'label': match.group(1), 'root_node_id': root['nodeId'],
               'block_node_id': block[3] if block else None, 'anchor_node_id': block[4] if block else None,
               'locator': node['locator'], 'excluded': excluded,
               'value_tokens': [token.group()] if token and not excluded else [],
               'value_locators': [(value_node or node)['locator']] if token and not excluded else [],
               'comparison_tokens': comparison if not excluded else [],
               'comparison_basis': 'NUMERIC_MODEL_ORDERING_SENTENCE' if comparison and not excluded else None}


def _aria_members(nodes, root, roles):
    """Read one ARIA table boundary in verified DOM child order."""
    pending = list(reversed(root['childNodeIds']))
    while pending:
        node = nodes[pending.pop()]
        role = node['attributes'].get('role')
        if role in {'table', 'grid'}:
            continue
        if role in roles:
            yield node
            continue
        if role != 'row':
            pending.extend(reversed(node['childNodeIds']))


def _associated_values(extraction, nodes, roots, url, origin, targets, labels):
    def within(node):
        return node is not None and any(_inside(node, root, nodes) for root in roots)
    def label_text(text):
        return ' '.join(_normalized_text(text).strip().rstrip(':.').casefold().split()) in {
            ' '.join(value.rstrip('.').casefold().split()) for value in labels}
    def values(label, node, text):
        if not within(label) or not within(node):
            return ()
        block = label
        while block and block['tag'] not in _BLOCKS:
            block = nodes.get(block['parentNodeId'])
        ancestor = nodes.get(block['parentNodeId']) if block else None
        while ancestor:
            if _separate_link(ancestor, nodes, url, origin, targets):
                return ()
            ancestor = nodes.get(ancestor['parentNodeId'])
        return ({'value': token, 'locator': node['locator']} for token in re.findall(r'[^\s,;]+', _normalized_text(text)))
    for table in extraction['tables']:
        if not within(nodes.get(table['locator']['nodeId'])):
            continue
        cells = {cell['cellId']: cell for cell in table['cells']}
        rows = {}
        for cell in cells.values():
            rows.setdefault(cell['row'], []).append(cell)
            for header in cell['headerCellIds']:
                if header in cells and label_text(cells[header]['rawText']):
                    yield from values(nodes[cells[header]['locator']['nodeId']], nodes[cell['locator']['nodeId']], cell['rawText'])
        for row in rows.values():
            row.sort(key=lambda cell: cell['column'])
            if row and label_text(row[0]['rawText']):
                for cell in row[1:]:
                    yield from values(nodes[row[0]['locator']['nodeId']], nodes[cell['locator']['nodeId']], cell['rawText'])
    for obs in extraction['observations']:
        if (obs.get('channel') == 'dom' and obs.get('pairMethod') in {'DEFINITION_LIST', 'LABEL_FOR'}
                and label_text(obs.get('rawLabel') or '')):
            label = nodes.get((obs.get('labelLocator') or obs['locator'])['nodeId'])
            yield from values(label, nodes.get(obs['locator']['nodeId']), str(obs.get('rawValue') or ''))
    for table in nodes.values():
        if table['attributes'].get('role') not in {'table', 'grid'} or not within(table):
            continue
        rows = [list(_aria_members(nodes, row, {'columnheader', 'rowheader', 'cell', 'gridcell'}))
                for row in _aria_members(nodes, table, {'row'})]
        headers = {}
        for row in rows:
            for index, cell in enumerate(row):
                text = _ordered_text(nodes, cell, url, origin)
                if cell['attributes'].get('role') == 'columnheader' and label_text(text):
                    headers[index] = cell
                elif index in headers:
                    yield from values(headers[index], cell, text)
            if row and label_text(_ordered_text(nodes, row[0], url, origin)):
                for cell in row[1:]:
                    yield from values(row[0], cell, _ordered_text(nodes, cell, url, origin))


def _offer_product(obj, objects, scopes, kinds):
    while obj and obj.get('parentObjectId'):
        parent = objects.get(obj['parentObjectId'])
        if not parent or 'offers' not in _relation_terms(obj, scopes[parent['objectId']]):
            return None
        if kinds[parent['objectId']].intersection(_CONFLICT_PRODUCTS):
            return parent
        if 'AggregateOffer' not in kinds[parent['objectId']]:
            return None
        obj = parent
    return None


def _structured_findings(extraction, nodes, owner, sku, url):
    report = {'context_blocked': False, 'structured_conflict': False, 'has_product_identifier': False,
              'has_family': False, 'product_count': 0, 'corroboration': []}
    objects = {obj['objectId']: obj for obj in extraction['structuredObjects']}
    if not _raw_context_shapes(extraction, nodes, objects):
        return {**report, 'context_blocked': True}
    observed = {}
    for obs in extraction['observations']:
        observed.setdefault(obs.get('structuredObjectId'), []).append(obs)
    scopes = _schema_scopes(objects, observed, nodes)
    if any(scope.get(_UNRESOLVED) for scope in scopes.values()):
        return {**report, 'context_blocked': True}
    kinds = {obj['objectId']: _object_types(obj, observed.get(obj['objectId'], ()), scopes[obj['objectId']])
             for obj in objects.values()}
    for obj in objects.values():
        context_parent = obj
        while context_parent and context_parent.get('relation') != '@context':
            context_parent = objects.get(context_parent.get('parentObjectId'))
        if context_parent:
            continue
        observations = observed.get(obj['objectId'], ())
        scope, types = scopes[obj['objectId']], kinds[obj['objectId']]
        typed = bool(types.intersection(_CONFLICT_PRODUCTS | {'ItemList'}))
        offer = (not types or bool(types.intersection({'Offer', 'AggregateOffer'}))) and _offer_product(obj, objects, scopes, kinds)
        if (typed or offer) and _related_object(obj, objects, observed, owner, sku, url, scopes, kinds):
            continue
        report['has_family'] |= bool(types.intersection(_LISTINGS))
        report['product_count'] += bool(types.intersection(_CONFLICT_PRODUCTS - {'ProductGroup'}))
        channel = obj['channel']
        if channel in {'declarative', 'jsonld'}:
            if not typed and not offer and _array_object(obj, objects):
                continue
            identifiers = [(key, value, {**obj['locator'],
                            'propertyPointer': obj['locator']['propertyPointer'] + '/' + key})
                           for key, value in obj.get('rawProperties', {}).items()
                           if _property_name(key, scope) in _IDENTIFIERS
                           and (typed or offer or type(value) in (str, int))]
        elif channel in {'microdata', 'rdfa'} and (typed or offer or _inside(nodes.get(obj['locator']['nodeId']), owner, nodes)):
            identifiers = [(key, obs.get('rawValue'), obs['locator']) for obs in observations
                           for key in (obs.get('rawLabel') or '').split() if _property_name(key, scope) in _IDENTIFIERS]
        else:
            continue
        report['has_product_identifier'] |= bool(identifiers and (typed or offer))
        for key, value, loc in identifiers:
            if type(value) not in (str, int) or normalize_part_number(str(value)) != normalize_part_number(sku):
                report['structured_conflict'] = True
            else:
                report['corroboration'].append({'key': key, 'nodeId': loc['nodeId'], 'locator': loc,
                    **({'propertyPointer': loc['propertyPointer']} if 'propertyPointer' in loc else {})})
    return report


def _lexical_conflict(occurrences, associated, part):
    wanted = normalize_part_number(part)
    for item in occurrences:
        literal = item['value_tokens']
        if all(normalize_part_number(value) == wanted for value in literal):
            continue
        # C-only bare Model ordering prose supplies a sentence boundary. Keep
        # exact literal matches first, including a genuinely queried final dot.
        comparison = item.get('comparison_tokens')
        if comparison and all(normalize_part_number(value) == wanted for value in comparison):
            continue
        return True
    return any(normalize_part_number(item['value']) != wanted for item in associated)


def identifier_findings(extraction, url, origin, part, *, labels, owner_node_id=None):
    """Inventory conflicts; callers separately decide promotion or display denial.

    ``complete`` covers ordered-input/root scanning. Context and conflict flags
    remain independent, and deny-only consumers must check each required flag.
    """
    report = {'complete': False, 'context_blocked': False, 'label_count': 0, 'label_occurrences': [],
              'lexical_conflict': False, 'structured_conflict': False, 'has_product_identifier': False,
              'has_family': False, 'product_count': 0, 'corroboration': []}
    if not extraction or not exact_origin(origin, url):
        return report
    from .gate_html5 import get_gate_view
    view = get_gate_view(extraction)
    if not view or not view.complete:
        return report
    extraction = view.projected
    nodes = {node['nodeId']: node for node in extraction['dom']['nodes']}
    if (extraction['dom'].get('orderedInputSha256') != extraction.get('bodySha256')
            or any('content' not in node for node in nodes.values())):
        return report
    roots = _scan_roots(nodes)
    if len(roots) != 1 or not _visible_node(roots[0], nodes):
        return report
    targets = _link_targets(extraction)
    occurrences = [item for root in roots for item in _label_occurrences(nodes, root, url, origin, targets, labels)]
    associated = list(_associated_values(extraction, nodes, roots, url, origin, targets, labels))
    report.update(complete=True, label_count=sum(not item['excluded'] for item in occurrences),
                  label_occurrences=[{key: value for key, value in item.items() if key != 'match'} for item in occurrences],
                  lexical_conflict=_lexical_conflict(occurrences, associated, part),
                  associated_values=associated)
    report.update(_structured_findings(extraction, nodes, nodes.get(owner_node_id, {}), part, url))
    from .structured_identifier_inventory import structured_identifier_inventory
    deny = structured_identifier_inventory(extraction, nodes, view.raw_sources, part)
    report['structured_conflict'] |= deny['structured_conflict']
    report['context_blocked'] |= deny['context_blocked']
    return report
