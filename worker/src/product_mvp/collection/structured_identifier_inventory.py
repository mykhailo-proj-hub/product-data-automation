"""Deny-only structured identifiers from the verified, bounded gate HTML5 view.

This inventory grants no identity or corroboration. Declarative application/json
and data-* retain the existing structured detector's channel policy.
"""
import re
from collections.abc import Mapping

from product_mvp.adapter_contract import normalize_part_number
from .html_extract import HtmlExtractionOptions, _json_value, _Limit


_SCHEMA = 'https://schema.org/'
_IDENTIFIERS = {'sku', 'mpn', 'partnumber', 'productid', 'model'}
_SPACE = re.compile(r'[\t\n\f\r ]+')


def _schema_namespace(value):
    return value in ('https://schema.org', 'https://schema.org/',
                     'http://schema.org', 'http://schema.org/') if isinstance(value, str) else False


def _term(value, scope, seen=()):
    """Resolve only local schema definitions; never fetch a remote context."""
    if not isinstance(value, str) or value in seen:
        return None
    for prefix in ('https://schema.org/', 'http://schema.org/'):
        if value.startswith(prefix):
            return value[len(prefix):]
    if ':' in value:
        prefix, local = value.split(':', 1)
        return local if _schema_namespace(scope.get(prefix)) else None
    if value in scope and value != '@vocab':
        alias = scope[value]
        return _term(alias, scope, (*seen, value)) if isinstance(alias, str) else None
    return value if _schema_namespace(scope.get('@vocab')) else None


def _identifier(value, scope):
    term = _term(value, scope)
    # Keep the pre-existing closed literal keys without inventing namespace
    # aliases. A recognizable unresolved identifier is uncertainty, not absence.
    local = term if term is not None else value.rsplit(':', 1)[-1] if isinstance(value, str) else ''
    name = local.casefold()
    return (name in _IDENTIFIERS or name.startswith('gtin')), term is not None


def _approved_context(value):
    # 503 permits only the canonical built-in context and these closed local
    # maps. Alias definitions remain useful for denial, never for acceptance.
    def local_map(item):
        return (isinstance(item, dict) and bool(item) and item.keys() <= {'@vocab', '@language'}
                and ('@vocab' not in item or _schema_namespace(item['@vocab']))
                and ('@language' not in item or isinstance(item['@language'], str) and bool(item['@language'])))
    if _schema_namespace(value) or local_map(value):
        return True
    if isinstance(value, list) and value:
        return (_schema_namespace(value[0]) or local_map(value[0])) and all(local_map(item) for item in value[1:])
    return False


def _context(value, inherited):
    scope, blocked = dict(inherited), not _approved_context(value)
    for entry in value if isinstance(value, list) else [value]:
        if _schema_namespace(entry):
            scope.update({'@vocab': entry, 'schema': _SCHEMA})
        elif isinstance(entry, dict) and entry:
            for key, definition in entry.items():
                if key == '@language':
                    blocked |= not isinstance(definition, str) or not definition
                elif key.startswith('@') and key != '@vocab':
                    blocked = True
                elif isinstance(definition, str):
                    scope[key] = definition
                    if key == '@vocab' and not _schema_namespace(definition):
                        blocked = True
                elif (isinstance(definition, dict) and isinstance(definition.get('@id'), str)
                      and definition.keys() <= {'@id', '@prefix'}
                      and definition.get('@prefix', True) is True):
                    scope[key] = definition['@id']
                else:
                    scope[key] = None
                    blocked = True
        else:
            blocked = True
    return scope, blocked or isinstance(value, list) and not value


def _jsonld(root, wanted, options):
    blocked, conflict, count = False, False, 0
    pending = [(root, {'@vocab': _SCHEMA})]
    while pending:
        value, inherited = pending.pop()
        count += 1
        if count > options.max_structured_nodes:
            raise _Limit('STRUCTURED_NODE_LIMIT')
        if isinstance(value, dict):
            scope = inherited
            if '@context' in value:
                scope, uncertain = _context(value['@context'], inherited)
                blocked |= uncertain
            for key, item in value.items():
                if key == '@context':
                    continue
                identifier, resolved = _identifier(key, scope)
                if identifier:
                    blocked |= not resolved
                    conflict |= type(item) not in (str, int) or normalize_part_number(str(item)) != wanted
                # No relation/type/array exemption, including @graph/@nest/@set.
                pending.append((item, scope))
        elif isinstance(value, list):
            pending.extend((item, inherited) for item in value)
    return blocked, conflict, count


def _tokens(value):
    return _SPACE.split(value.strip('\t\n\f\r ')) if isinstance(value, str) and value else []


def _dom_scopes(nodes):
    """Inherited RDFa namespaces, including literal xmlns declarations."""
    scopes, active = {}, set()
    def resolve(node_id):
        if node_id in scopes:
            return scopes[node_id]
        if node_id in active:
            raise ValueError('CYCLIC_GATE_DOM')
        active.add(node_id)
        node = nodes[node_id]
        parent = node['parentNodeId']
        scope = dict(resolve(parent) if parent is not None else {'@vocab': _SCHEMA, 'schema': _SCHEMA})
        attrs = node['attributes']
        if 'vocab' in attrs:
            scope['@vocab'] = attrs['vocab']
        for key, value in attrs.items():
            if key.startswith('xmlns:'):
                scope[key[6:]] = value
        tokens = _tokens(attrs.get('prefix'))
        for index in range(0, len(tokens), 2):
            prefix = tokens[index]
            if index + 1 < len(tokens) and prefix.endswith(':'):
                scope[prefix[:-1]] = tokens[index + 1]
            else:
                # Malformed mappings cannot silently define schema prefixes.
                scope[prefix.rstrip(':')] = None
        active.remove(node_id)
        scopes[node_id] = scope
        return scope
    for node_id in nodes:
        resolve(node_id)
    return scopes


def _dom_value(node, channel):
    attrs, tag = node['attributes'], node['tag']
    if channel == 'microdata':
        if 'itemscope' in attrs:
            return None  # An item object is not a scalar SKU, even if its text matches.
        if tag == 'meta':
            return attrs.get('content')
        if tag in {'audio', 'embed', 'iframe', 'img', 'source', 'track', 'video'}:
            return attrs.get('src')
        if tag in {'a', 'area', 'link'}:
            return attrs.get('href')
        if tag == 'object':
            return attrs.get('data')
        if tag in {'data', 'meter'}:
            return attrs.get('value')
        if tag == 'time' and 'datetime' in attrs:
            return attrs['datetime']
    else:
        for key in ('content', 'resource', 'href', 'src', 'datetime'):
            if key in attrs:
                return attrs[key]
    return node['text']


def structured_identifier_inventory(extraction, nodes, raw_sources, part):
    """Return two refusal flags; callers retain all existing positive policy.

    Inputs must come from build_gate_html5_view, whose caller checks body/hash,
    decoding/options and selective source binding. Nothing is persisted here.
    """
    report = {'structured_conflict': False, 'context_blocked': False}
    try:
        options = HtmlExtractionOptions.from_value(extraction['options'])
        wanted = normalize_part_number(part)
        parsed_chars = parsed_nodes = 0
        for source in raw_sources:
            if source['channel'] != 'jsonld':
                continue
            raw = source['raw_text']
            parsed_chars += len(raw)
            if parsed_chars > options.max_structured_chars:
                raise _Limit('STRUCTURED_TEXT_LIMIT')
            blocked, conflict, count = _jsonld(_json_value(raw, options), wanted, options)
            parsed_nodes += count
            if parsed_nodes > options.max_structured_nodes:
                raise _Limit('STRUCTURED_NODE_LIMIT')
            report['context_blocked'] |= blocked
            report['structured_conflict'] |= conflict
        if len(nodes) > options.max_nodes:
            raise _Limit('DOM_NODE_LIMIT')
        scopes = _dom_scopes(nodes)
        for node_id, node in nodes.items():
            attrs = node['attributes']
            if not isinstance(attrs, Mapping):
                raise ValueError('INVALID_GATE_ATTRIBUTES')
            for attribute, channel in (('itemprop', 'microdata'), ('property', 'rdfa')):
                scope = {'@vocab': _SCHEMA} if channel == 'microdata' else scopes[node_id]
                for token in _tokens(attrs.get(attribute)):
                    identifier, resolved = _identifier(token, scope)
                    if not identifier:
                        continue
                    report['context_blocked'] |= not resolved
                    value = _dom_value(node, channel)
                    report['structured_conflict'] |= (type(value) not in (str, int)
                        or normalize_part_number(str(value)) != wanted)
    except (_Limit, ValueError, TypeError, KeyError, RecursionError, AttributeError):
        report['context_blocked'] = True
    return report
