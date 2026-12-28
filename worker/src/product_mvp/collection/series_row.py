"""One item listed as a row of the series page's only item-number table (ADR 0061).

The row proves the item and its own cells. Everything around the table stays series
text. Only a few unmistakable columns are ready; any other heading waits for review,
because a list of forbidden words can never be complete (Each, Net, G.W. ...).
"""
import re
import unicodedata
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit

from product_mvp.adapter_contract import normalize_part_number, part_numbers_match

from .html_dom_queries import _identity
from .selected_item import (_ANY_LABEL, _INLINE, _LABEL, _OUTSIDE, _chain, _gaps_allowed, _labels_another, _own,
                            _only_canonical, _structured_product, _text, series_texts, written_number)
from .visible_part import _OTHER

METHOD = 'EXACT_PART_SERIES_ROW_V1'
_READY = re.compile(r'(?:nominal |valve |pipe |thread )?size|(?:body )?material|finish|colou?r', re.I)
_PACKING = re.compile(r'\b(?:cases?|cs|cartons?|ctns?|box(?:es)?|pkgs?|pks?|crates?|packs?|packag\w*|pallets?|skids?|master|inner|outer|bags?|bundles?|'
                      r'ship\w*|qty|quantity|pcs|pieces)\b', re.I)
_MEASURE = re.compile(r'\b(?:weights?|wt|wgt|pounds|oz|mass|lbs?|kgs?|dimensions?|dims?|length|width|height|depth|volume|cube)\b', re.I)
_COMMERCE = re.compile(r'\b(?:list|msrp|price\w*|cost|discount|stock|avail\w*|lead|order\w*|upc|ean|gtin|notes?)\b', re.I)
_OTHER_ITEM = re.compile(r'\b(?:replac\w*|supersed\w*|obsolete|discontinued|compatib\w*|fits|used? with|cross|old|former\w*|alternat\w*)\b', re.I)

# Words of a section, row or page whose listed numbers are parts for something else.
_FOR_ANOTHER = re.compile(r'\b(?:kits?|spares?|repair|service parts?|optional|options?|consumables?|hardware|parts list|sold separately|'
                          r'also|similar|equivalents?|complementary|refills?|works? with|ersatzteile?|zubeh(?:ö|oe)r)\b', re.I)
_ROW_FOR = re.compile(r'\b(?:for|use|manufacturer|brand|mfr)\b', re.I)
# A note under the table which explains the last letters of the listed numbers: (D) Brass; P=Painted.
_CODE = re.compile(r'(?:\((?P<code>[A-Z]{1,3})\)|(?P<bare>[A-Z]{1,3})\s*[=:])\s*(?P<text>[A-Za-z][A-Za-z.\- ]{1,38}[A-Za-z.])')
# A series line lists properties: "Ball Valve, Full Port, 175 PSIG". A remark, an instruction or a sentence is not one.
_REMARK = re.compile(r'[.!?:;]$|\b(?:not|click|see|call|please|made|since|only|subject|note|view|select|choose|shown|images?|new)\b', re.I)
_LENGTH = re.compile(r'\d\s*/\s*\d|\d\s*(?:″|"|′|in\b|inch|mm\b|cm\b|ft\b)|\b(?:DN|NPS)\s*\d', re.I)
_NAME_LIMIT = 150
# A ready value is one value of a known form: doubtful wordings can never be listed completely either.
_SIZE = r'(?:\d+(?:[\s-]\d+/\d+|/\d+|\.\d+)?)\s*(?:″|"|in\.?|inch(?:es)?|mm|cm|ft\.?)?'
_ONE_SIZE = re.compile(rf'(?:(?:DN|NPS)\s*)?{_SIZE}(?:\s*x\s*{_SIZE})?', re.I)
_WORDS = {*'''aluminum aluminium brass bronze copper iron steel stainless carbon cast ductile forged lead free galvanized zinc nickel
    chrome chromium plated painted powder coated anodized plastic pvc cpvc abs ptfe epdm nbr nylon polyester polyethylene polypropylene
    rubber silicone ceramic glass 304 316 304l 316l black white red blue green yellow orange gray grey silver gold brown'''.split()}


def _subtree(nodes, node):
    pending = [node]
    while pending:
        item = pending.pop()
        yield item
        pending.extend(nodes[i] for i in item['childNodeIds'])


def _inside(nodes, table, root):
    """Shown main content. Classes of <body> describe the site's theme, not this block."""
    context = [str(table['attributes'].get(key) or '') for key in ('id', 'class', 'role', 'aria-label', 'summary')]
    for node in _chain(nodes, nodes[table['parentNodeId']]):
        if node['tag'] in _OUTSIDE or node.get('hiddenSignals') or 'inert' in node['attributes']:
            return False
        if node is root:
            return not _OTHER.search(re.sub(r'[-_]', ' ', ' '.join(context)))
        if node['locator']['endStatus'] != 'EXPLICIT_END_TAG':
            return False
        context.extend(str(node['attributes'].get(key) or '') for key in ('id', 'class', 'role', 'aria-label'))
    return False


def _heading(nodes, node):
    return _text(' '.join(text for n in _subtree(nodes, node) for text in n['directText']))


def _one_value(heading, value, packed):
    if 'size' in heading.casefold():
        # 12 x 10 beside packing may be a box, and 12.50 without a unit a price.
        return (_ONE_SIZE.fullmatch(value) is not None and not re.fullmatch(r'\d+\.\d\d', value)
                and not (packed and re.search(r'\sx\s|\dx\d', value, re.I)))
    return all(word in _WORDS for word in re.split(r'[\s-]+', value.casefold()))


def _foreign(text):
    return bool(_OTHER.search(text) or _OTHER_ITEM.search(text) or _FOR_ANOTHER.search(text))


def _titles(nodes, node, root):
    """Everything that names the block: headings, the nearest text above, a caption and the tab that opens it."""
    yield from _headings_above(nodes, node, root)
    yield from (_heading(nodes, n) for n in _subtree(nodes, node) if n['tag'] == 'caption')
    around = list(_chain(nodes, node))
    ids = {a['attributes'].get('id') for a in around} - {None, ''}
    labelled = {i for a in around for i in (a['attributes'].get('aria-labelledby') or '').split()}
    nearest = None
    for item in nodes.values():
        attrs = item['attributes']
        if attrs.get('id') in labelled or attrs.get('aria-controls') in ids or (attrs.get('href') or '')[:1] == '#' and attrs['href'][1:] in ids:
            yield _heading(nodes, item)
        if (item['locator']['start'] < node['locator']['start'] and item['tag'] not in {'script', 'style', 'template', 'noscript'}
                and _text(' '.join(item['directText'])) and root in _chain(nodes, item)
                and (nearest is None or item['locator']['start'] > nearest['locator']['start'])):
            nearest = item
    if nearest:
        yield _text(' '.join(nearest['directText']))


def _headings_above(nodes, node, root):
    """The headings the block stands under: the nearest one and its parents by level."""
    level = 7
    for item in sorted((n for n in nodes.values() if re.fullmatch('h[1-6]', n['tag'])
                        and n['locator']['end'] <= node['locator']['start']), key=lambda n: -n['locator']['start']):
        if int(item['tag'][1]) < level and root in _chain(nodes, item):
            level = int(item['tag'][1])
            yield _heading(nodes, item)


def _written(text):
    """As on the page: compatibility folding would turn one inch mark into two."""
    return ' '.join(text.split())


def _names(cell, part):
    """Does a cell mention the item in any wording, for example with a note or in a list?"""
    raw = ''.join(' ' if unicodedata.category(char) == 'No' else char for char in cell['rawText'])  # G¹ is G with a note.
    text = normalize_part_number(_text(raw))
    return re.search(r'(?<![^\W_])(?<!-)' + re.escape(normalize_part_number(part)) + r'(?![^\W_]|-)', text) is not None


def _plain(nodes, cell):
    """One uninterrupted visible text: joined blocks, notes and links may mean something else."""
    items = list(_subtree(nodes, nodes[cell['locator']['nodeId']]))
    return (all(n['tag'] in _INLINE for n in items[1:])
            and not any(n.get('hiddenSignals') for n in items)
            and sum(bool(text.strip()) for n in items for text in n['directText']) <= 1)


def _grid(table):
    """Rows of equal width under one row of headings, or None."""
    rows = {}
    for cell in table['cells']:
        if cell['rowspan'] != 1 or cell['colspan'] != 1:
            return None
        rows.setdefault(cell['row'], {})[cell['column']] = cell
    rows = [rows[key] for key in sorted(rows)]
    if table.get('gaps') or len(rows) < 2 or len(rows[0]) < 2 or any(row.keys() != rows[0].keys() for row in rows):
        return None
    if any(c['tag'] != 'th' for c in rows[0].values()) or any(all(c['tag'] == 'th' for c in row.values()) for row in rows[1:]):
        return None
    return rows


def _in_doubt(nodes, node, root, url, part, names, row):
    """The identity stands, but something says the row may describe another thing: its values wait for a person."""
    page = [_heading(nodes, n) for n in nodes.values() if n['tag'] in {'title', 'h1'}]
    page.append(re.sub(r'[-_/]', ' ', unquote(urlsplit(url).path)))
    if any(_foreign(text) for text in (*page, *row)) or any(_ROW_FOR.search(text) for text in (*names, *row)):
        return True
    for item in nodes.values():
        own = _text(' '.join(item['directText']))
        if own and ('discontinued' in own.casefold() or 'obsolete' in own.casefold() or _names({'rawText': own}, part)):
            chain = list(_chain(nodes, item))
            if root in chain and node not in chain and not any(a['tag'] in {'script', 'style', 'template'} for a in chain):
                return True
    return False


def series_row_proof(extraction, url, part):
    """Return the item's row, or None. Any doubt or disagreement is None."""
    if (not extraction or extraction.get('captureRef', {}).get('sourceUrl') != url or extraction.get('pageSignals')
            or not _only_canonical(extraction, url)):
        return None
    nodes = {node['nodeId']: node for node in extraction['dom']['nodes']}
    if not _gaps_allowed(extraction, nodes) or _structured_product(extraction):
        return None
    if _identity(dict(extraction, _bridge_nodes=nodes), part)[0]:
        return None  # The older reader owns headings such as Part # and SKU: it would give every cell of the row as a fact.
    listed = [t for t in extraction['tables'] if any(_ANY_LABEL.fullmatch(_text(c['rawText'])) for c in t['cells'])]
    if len(listed) != 1:
        return None
    table, = listed
    node, rows = nodes[table['locator']['nodeId']], _grid(table)
    if (rows is None or node['locator']['endStatus'] != 'EXPLICIT_END_TAG' or node.get('hiddenSignals')
            or any(n['tag'] in {'s', 'del', 'strike'} or 'line-through' in (n['attributes'].get('style') or '')
                   for n in _subtree(nodes, node))):
        return None
    mains = [n for n in nodes.values() if n['tag'] == 'main' or n['attributes'].get('role') == 'main']
    root = mains[0] if len(mains) == 1 else next((n for n in _chain(nodes, node) if n['tag'] == 'body'), None)
    if len(mains) > 1 or root is None or not _inside(nodes, node, root):
        return None
    if any(_names(c, part) for t in extraction['tables'] if t is not table for c in t['cells']):
        return None  # Two tables may disagree about the same item.
    titles = list(_titles(nodes, node, root))
    if any(_foreign(text) for text in titles):
        return None
    if any(_labels_another(nodes, n, part) for n in nodes.values() if node not in (chain := list(_chain(nodes, n)))
           and not any(a['tag'] in {'script', 'style', 'template'} for a in chain)):
        return None
    heads = {column: _text(cell['rawText']) for column, cell in rows[0].items()}
    numbered = [column for column, text in heads.items() if _ANY_LABEL.fullmatch(text)]
    names = [text.casefold() for text in heads.values() if text]
    if (len(numbered) != 1 or not _LABEL.fullmatch(heads[numbered[0]]) or len(set(names)) != len(names)
            or any(_OTHER_ITEM.search(text) for text in names) or not all(_plain(nodes, c) for c in rows[0].values())):
        return None
    column, = numbered
    numbers = [written_number(row[column]['rawText']) for row in rows[1:]]
    if (not all(numbers) or len({normalize_part_number(n) for n in numbers}) != len(numbers)
            or not all(_plain(nodes, row[column]) for row in rows[1:])):
        return None
    matched = [row for row, number in zip(rows[1:], numbers, strict=True) if part_numbers_match(number, part)]
    if len(matched) != 1:
        return None
    row, = matched
    below = [cell for other in rows[1:] for cell in other.values()]
    if (any(_names(cell, part) for cell in below if cell is not row[column])  # The same number again, with a note or in a set.
            or any(_text(cell['rawText']).casefold() in names for cell in below)):  # A second row of headings.
        return None
    others = [n for n in numbers if not part_numbers_match(n, part)]
    if any(other in _text(cell['rawText']).split() for key, cell in row.items() if key != column for other in others):
        return None
    packed = any(_PACKING.search(text) for text in (*names, *titles))
    doubt = _in_doubt(nodes, node, root, url, part, names, [_text(c['rawText']) for k, c in row.items() if k != column])
    # A row that fills only the number column is a title of a group, for example of kits.
    doubt = doubt or any(not any(c['rawText'].strip() for k, c in other.items() if k != column) for other in rows[1:])
    cells = []
    for key, cell in row.items():
        value = cell['rawText'].strip()
        if key == column or not heads[key] or not value or _COMMERCE.search(heads[key]):
            continue
        if any(n['tag'] in {'sup', 'sub'} for n in _subtree(nodes, nodes[cell['locator']['nodeId']])):
            continue  # 1<sup>1</sup>/<sub>2</sub> would read as 11/2.
        if _PACKING.search(heads[key]) or packed and _MEASURE.search(heads[key]):
            continue  # Packing is not a property of the item; the weight or size of a case must never look like its own.
        cells.append({'label': rows[0][key]['rawText'].strip(), 'value': value, 'cell': cell,
                      'ready': bool(not doubt and _READY.fullmatch(_text(heads[key])) and _plain(nodes, cell)
                                    and _one_value(heads[key], value, packed))})
    themeless = {n['nodeId']: n for n in _page_without_theme(extraction)['dom']['nodes']}
    difference = None if doubt else _difference(themeless, node, root, rows[1:], heads, numbers, rows.index(row) - 1, packed)
    return {'line': None if doubt else _series_line(extraction, root['nodeId'], url, numbers), 'difference': difference,
            'method': METHOD, 'number': written_number(row[column]['rawText']), 'label': heads[column],
            'cells': cells, 'rootNodeId': root['nodeId'], 'numbers': numbers}


def _page_without_theme(extraction):
    """Classes of <html> and <body> describe the site's theme (has-breadcrumbs), not a block of the page."""
    nodes = [dict(n, attributes={}) if n['tag'] in {'html', 'body'} else n for n in extraction['dom']['nodes']]
    return dict(extraction, dom=dict(extraction['dom'], nodes=nodes))


def row_series_texts(extraction, proof):
    """Series texts for review, without the table's own flattened copy."""
    texts = [] if proof['line'] is None else [('series line', proof['line'])]
    texts += [(source, text) for source, text in series_texts(_page_without_theme(extraction), proof)
              if text != proof['line'] and not any(number in text.split() for number in proof['numbers'])]
    return texts


def _one_text(nodes, block):
    """The whole of a paragraph when it is one uninterrupted text: joined pieces may change their order or meaning."""
    items = list(_subtree(nodes, block))
    texts = [text for n in items for text in n['directText'] if text.strip()]
    if block['tag'] != 'p' or len(texts) != 1 or any(n['tag'] not in _INLINE or n.get('hiddenSignals') for n in items[1:]):
        return None
    return _written(texts[0])


def _series_line(extraction, root_id, url, numbers):
    """The one text directly under the heading that repeats the page's own address: what the series is."""
    from .visible_description import _CONTEXT
    nodes = {n['nodeId']: n for n in _page_without_theme(extraction)['dom']['nodes']}
    root, plain = nodes[root_id], lambda text: re.sub(r'[\W_]', '', text).casefold()
    slug = plain(unquote(urlsplit(url).path).rstrip('/').rsplit('/', 1)[-1])
    shown = sorted((n for n in nodes.values() if n['tag'] not in {'script', 'style', 'template', 'noscript'}
                    and _text(' '.join(n['directText'])) and root in _chain(nodes, n)), key=lambda n: n['locator']['start'])
    lines = set()
    for heading, below in zip(shown, shown[1:]):
        if re.fullmatch('h[1-6]', heading['tag']) and slug and plain(_heading(nodes, heading)) == slug and _own(nodes, heading):
            # Whatever stands next, a table or a link too: a text further down may be about something else.
            block = next(n for n in _chain(nodes, below) if n['tag'] not in _INLINE)
            lines.add(_one_text(nodes, block) if _own(nodes, block) else None)
    if len(lines) != 1 or None in lines:
        return None
    line, = lines
    if (not 10 <= len(line) <= 140 or ', ' not in line or _REMARK.search(line) or _foreign(line) or _CONTEXT.search(line)
            or any(_names({'rawText': line}, number) for number in numbers)):
        return None
    return line


def _suffix_note(nodes, table, root, heads, numbers):
    """What the last letters of every listed number mean, by the first text under the table, or nothing."""
    after = [n for n in nodes.values() if n['locator']['start'] >= table['locator']['end'] and _text(' '.join(n['directText']))
             and n['tag'] not in {'script', 'style', 'template', 'noscript'}]
    first = min(after, key=lambda n: n['locator']['start'], default=None)
    block = first and next((n for n in _chain(nodes, first) if n['tag'] not in _INLINE), None)
    around = {n['nodeId'] for n in _chain(nodes, table)}
    # The table and its note stand in one block of the page, smaller than the page itself.
    note = block and _one_text(nodes, block)
    if (not note or not _own(nodes, block)
            or next(n['nodeId'] for n in _chain(nodes, block) if n['nodeId'] in around) in {n['nodeId'] for n in _chain(nodes, root)}):
        return None
    entries = [_CODE.fullmatch(part.strip()) for part in note.split(';')]
    if (len(entries) < 2 or not all(entries) or _foreign(note)
            or any(pattern.search(note) for pattern in (_MEASURE, _PACKING, _COMMERCE))):
        return None
    meaning = {e['code'] or e['bare']: e['text'].strip() for e in entries}
    if meaning.keys() & {text.upper() for text in heads.values()}:
        return None  # A=Overall length explains a column, not a number.
    if len(meaning) != len(entries) or len({text.casefold() for text in meaning.values()}) != len(entries):
        return None
    tails = [re.search(r'\d([A-Z]+)$', number) for number in numbers]
    if not all(tail and tail[1] in meaning for tail in tails):
        return None  # The note must explain every listed number, or it may be about something else.
    return {'text': note, 'words': [meaning[tail[1]] for tail in tails]}


def note_letters(note):
    """The letters of a number and the words the maker's own note gives them: {'P': 'Painted'}."""
    entries = [_CODE.fullmatch(part.strip()) for part in note.split(';')]
    return {e['code'] or e['bare']: e['text'].strip() for e in entries} if all(entries) else {}


def _same(value):
    """One value however it is written: 1/2″, 1/2" and 1/2 in. are equal."""
    return re.sub(r'\s*(?:″|′′|"|in\.?|inch(?:es)?)$', '"', _text(value).casefold())


def _difference(nodes, table, root, rows, heads, numbers, index, packed):
    """What separates this row from every other row of the series, or None when the page does not say."""
    columns = [key for key in sorted(heads) if _READY.fullmatch(_text(heads[key]))
               and len({_same(row[key]['rawText']) for row in rows}) > 1]
    if any(not _plain(nodes, row[key]) or not _one_value(heads[key], row[key]['rawText'].strip(), packed) for row in rows for key in columns):
        return None  # One unclear value of the column, and no row is surely different by it.
    note = _suffix_note(nodes, table, root, heads, numbers)
    if note and any('size' not in heads[key].casefold() for key in columns):
        return None  # Material or finish both in a column and in the note: they may repeat or contradict each other.
    values = [[_written(row[key]['rawText']) for key in columns] + ([note['words'][i]] if note else [])
              for i, row in enumerate(rows)]
    same = [tuple(_same(v) for v in value) for value in values]
    if not values[index] or same.count(same[index]) != 1:
        return None
    return {'values': values[index], 'series': sorted({v for value in values for v in value}),
            'sized': any('size' in heads[key].casefold() for key in columns), 'cells': [(heads[key], _written(rows[index][key]['rawText'])) for key in columns],
            'note': note and {'text': note['text'], 'word': note['words'][index]}}


def suggested_name(proof):
    """The series line with what makes this item different. Never without the difference (owner, 26.12)."""
    line, difference = proof['line'], proof['difference']
    if line is None or difference is None:
        return None
    if difference['sized'] and _LENGTH.search(line) or any(re.search(r'(?<!\w)' + re.escape(_text(value)) + r'(?!\w)', _text(line), re.I) for value in difference['series']):
        return None  # "1/2″ to 4″ valve": the line already speaks of a value which is different for each item.
    name = ', '.join([line, *difference['values']])
    return name if len(name) <= _NAME_LIMIT else None


def mark_page_files(links, page_url, decisions):
    """Under a small limit the series' own photo and sheet go before menu files. Order only, per accepted row."""
    from .jsonld_media import overlay_link
    rows = [row_id for row_id, decision in decisions.items() if decision['decision'] == 'ACCEPTED' and decision['reason'] == METHOD]
    return [overlay_link(link, {'namedAsPageRows': rows}) if rows and link.get('resolvedUrl') and named_as_page(link['resolvedUrl'], page_url)
            else link for link in links]


def named_as_page(asset_url, page_url):
    """A file named exactly like the page's own address: the series photo or sheet, not a neighbour's."""
    slug = unquote(urlsplit(page_url).path).rstrip('/').rsplit('/', 1)[-1].casefold()
    return len(slug) > 3 and PurePosixPath(unquote(urlsplit(asset_url).path)).stem.casefold() == slug
