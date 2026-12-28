"""Pure retained HTML DOM queries shared by bridge and boundaries."""
import re
from collections import defaultdict

from product_mvp.adapter_contract import normalize_part_number, part_numbers_match
from product_mvp.fields.measurements.labels import normalize_label
from product_mvp.fields.measurements.policy import parse_quantity, canonical_unit, RATIOS

def _chain(extraction, locator):
    nodes = extraction['_bridge_nodes']
    node = nodes.get(locator.get('nodeId'))
    seen = set()
    while node and node['nodeId'] not in seen:
        yield node
        seen.add(node['nodeId'])
        node = nodes.get(node.get('parentNodeId'))


def _visible(extraction, item):
    for node in _chain(extraction, item.get('locator', {})):
        attrs = node.get('attributes', {})
        if (node.get('tag') in ('nav', 'header', 'footer', 'form', 'button', 'select', 'template', 'noscript')
                or node.get('hiddenSignals') or 'hidden' in attrs or attrs.get('aria-hidden') == 'true'
                or attrs.get('role') in ('navigation', 'menu', 'banner', 'contentinfo')):
            return False
    return item.get('contentRole') != 'UI_SOURCE_CONTENT' and not item.get('hiddenSignals')


def _products(extraction):
    result = set()
    product_arrays = {o.get('structuredObjectId') for o in extraction['observations']
        if o.get('rawLabel') == '@type' and o.get('rawValue') == 'Product'}
    for obj in extraction['structuredObjects']:
        props = obj.get('rawProperties', {})
        kind = props.get('@type', '')
        attrs = obj.get('rawAttributes', {})
        if (kind == 'Product' or obj['objectId'] in product_arrays
                or str(attrs.get('itemtype', '')).rstrip('/').endswith('/Product')):
            if _visible(extraction, obj):
                result.add(obj['objectId'])
    return result


def _identity(extraction, part):
    products = _products(extraction)
    observed, product_ids = [], set()
    for obs in extraction['observations']:
        if (obs.get('structuredObjectId') in products and obs.get('rawLabel') in ('sku', 'mpn', 'model')
                and isinstance(obs.get('rawValue'), str) and _visible(extraction, obs)):
            observed.append(obs)
            if part_numbers_match(obs['rawValue'], part):
                product_ids.add(obs['structuredObjectId'])
    exact = [o for o in observed if part_numbers_match(o['rawValue'], part)]
    # Explicit labeled page identity is allowed; arbitrary prose substring hits are not.
    for obs in extraction['observations']:
        if (obs.get('channel') == 'dom'
                and normalize_label(obs.get('rawLabel') or '') in ('part #', 'part number', 'sku', 'model', 'model number')
                and isinstance(obs.get('rawValue'), str) and part_numbers_match(obs['rawValue'], part)
                and _visible(extraction, obs)):
            exact.append(obs)
    for table in extraction['tables']:
        if _visible(extraction, table) and not table.get('gaps'):
            for cell in table['cells']:
                if part_numbers_match(cell['rawText'], part):
                    # A variant column or an explicitly labeled Part # row only.
                    row = [c for c in table['cells'] if c['row'] == cell['row']]
                    first = min(table['cells'], key=lambda c: (c['row'], c['column']))
                    row_identity = (cell['column'] == 0 and normalize_label(first['rawText']) in ('part #', 'part number', 'sku', 'model'))
                    if row_identity or cell['tag'] == 'th' or any(normalize_label(c['rawText']) in ('part #', 'part number', 'sku', 'model') for c in row):
                        exact.append({'rawValue': cell['rawText'], 'rawText': cell['rawText'], 'locator': cell['locator']})
    return exact, product_ids, len({normalize_part_number(o['rawValue']) for o in observed}) > 1


TABLE_NOT_USED = 'TABLE_WITHOUT_PRODUCT_NOT_USED'
_PRODUCT_TABLE_LABEL = re.compile(
    r"(?<![a-z])(?:part|p/n|pn|sku|mpn|models?|items?|catalog(?:ue)?|cat|orders?|ordering|products?|articles?|art|"
    r"ref|reference|stock|code|types?|variants?|versions?|series|sizes?)(?![a-z])", re.I)


def _lists_products(table, part):
    """Does a table name products in its heads? Short heads only; unknown wording is handled by the caller."""
    first_row, first_column = min(c['row'] for c in table['cells']), min(c['column'] for c in table['cells'])
    return any(part_numbers_match(c['rawText'], part) or (
        (c['row'] == first_row or c['column'] == first_column) and len(c['rawText'].split()) <= 4
        and _PRODUCT_TABLE_LABEL.search(c['rawText'])) for c in table['cells'])


def _table_pairs(extraction, part):
    pairs, issues = [], []
    for table in extraction['tables']:
        if not _visible(extraction, table):
            continue
        contexts = [n.get('attributes', {}).get(key) for n in _chain(extraction, table['locator'])
            for key in ('data-sku', 'data-part', 'data-model') if n.get('attributes', {}).get(key)]
        if any(not part_numbers_match(value, part) for value in contexts):
            issues.append('HOLD:MIXED_VARIANT_CONTAINER')
            continue
        if table.get('gaps') or any(c['rowspan'] != 1 or c['colspan'] != 1 for c in table['cells']):
            issues.append('HOLD:TRUNCATED_OR_AMBIGUOUS_TABLE' if table.get('gaps') or _lists_products(table, part)
                          else TABLE_NOT_USED)
            continue
        rows = defaultdict(list)
        for cell in table['cells']:
            rows[cell['row']].append(cell)
        for row in rows.values():
            row.sort(key=lambda c: c['column'])
        ordered = list(rows.values())
        if not ordered:
            continue
        width = len(ordered[0])
        selected = [c['column'] for c in ordered[0][1:] if part_numbers_match(c['rawText'], part)]
        if (normalize_label(ordered[0][0]['rawText']) in ('part #', 'part number', 'sku', 'model')
                and all(c['tag'] == 'th' for c in ordered[0])):
            matches = [row for row in ordered[1:] if part_numbers_match(row[0]['rawText'], part)]
            if len(matches) != 1:
                issues.append('HOLD:MIXED_VARIANT_TABLE')
            else:
                headers = {c['column']: c['rawText'] for c in ordered[0]}
                for value in matches[0][1:]:
                    pairs.append((headers[value['column']], value['rawText'], value))
            continue
        if width > 2:
            if len(selected) != 1:
                issues.append('HOLD:MIXED_VARIANT_TABLE' if _lists_products(table, part) else TABLE_NOT_USED)
                continue
            for row in ordered[1:]:
                value = next((c for c in row if c['column'] == selected[0]), None)
                if value:
                    pairs.append((row[0]['rawText'], value['rawText'], value))
            continue
        for row in ordered:
            if len(row) == 2 and not all(c['tag'] == 'th' for c in row):
                pairs.append((row[0]['rawText'], row[1]['rawText'], row[1]))
    return pairs, issues


def _dimension_tuple(label, value):
    # Shared policy parses every component. Axis order must itself be explicit;
    # the word Dimensions plus three numbers is insufficient evidence of L/W/H.
    match = re.search(r'\(\s*(length|width|height|l|w|h)\s*[x×]\s*(length|width|height|l|w|h)\s*[x×]\s*(length|width|height|l|w|h)\s*\)', label, re.I)
    if not match or not re.match(r'^(?:overall |product )?dimensions\b', label, re.I):
        return []
    axes = {'l': 'Length', 'length': 'Length', 'w': 'Width', 'width': 'Width', 'h': 'Height', 'height': 'Height'}
    names = [axes[v.casefold()] for v in match.groups()]
    components = re.split(r'\s*[x×]\s*', value)
    if len(set(names)) != 3 or len(components) != 3:
        return []
    trailing = re.search(r'([a-zA-Z]+\.?|[\"\'″”′’])\s*$', components[-1])
    unit = trailing[1] if trailing else None
    try:
        if unit is None or RATIOS[canonical_unit(unit)][0] != 'in':
            return []
    except ValueError:
        return []
    result = []
    for name, raw in zip(names, components, strict=True):
        candidate = raw if parse_quantity('', raw) else raw + ' ' + unit
        parsed = parse_quantity('', candidate)
        if not parsed or parsed['unit'] != 'in':
            return []
        result.append((name, candidate))
    return result
