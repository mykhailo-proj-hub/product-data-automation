"""Native order-number identities, separate from compatibility/inclusion claims.

The supported split header/body layout is grounded in the captured official
cordless-tools catalogue. Cell geometry, not inferred SKU/name conventions,
binds region columns and merged order cells. No OCR repair or implicit neutral.
"""
import re

import fitz

from product_mvp.fields.accessories.relations import SAFE_PART, WILDCARD

VERSION = 'PDF_ORDER_NUMBER_CATALOG_V2'
HEADERS = {'Starter Kit', 'Charger and batteries'}
REGIONS = ['DE / CH', 'GB', 'US']
_MACHINE_NAME = re.compile(r'TruTool [A-Z]+ [0-9]+ (?:(?:with chip clipper,?|without tool|with tilting arm|'
    r'con bracetto ribaltabil,|with extension,|set \(tool [A-Z]+ [0-9]+ and [A-Z]+ [0-9]+\)) )?LiHD battery (12V|18V)')


def _machine_order_table(rows):
    """Consume the separate closed machine-order schemas, not arbitrary prior tables."""
    populated = [r for r in rows if any(v not in (None, '') for v in r)]
    if populated and populated[0] == ['Order numbers', None, None, None, None, None]:
        populated = populated[1:]
    if not populated:
        return None
    headers = {
        ('Cordless tools', None, 'Packaging: TRUMPF Box', 'DE / CH', 'GB', 'USA'): 6,
        ('Body only machines', None, 'Packaging: TRUMPF Box or Cardboard box', 'TRUMPF Box', 'Cardboard box'): 5,
    }
    width = headers.get(tuple(populated[0]))
    if not width or len(populated) < 2:
        return None
    tokens = []
    for row in populated[1:]:
        if len(row) != width or row[0] not in {'12V','18V'} or row[1] not in {
                'Shear','Slitting shear','Nibbler','Profile nibbler','Power fastener'}:
            return None
        match = _MACHINE_NAME.fullmatch(row[2] or '')
        if not match or match[1] != row[0]:
            return None
        for token in row[3:]:
            if token == '-': continue
            if not isinstance(token, str) or not SAFE_PART.fullmatch(token) or WILDCARD.search(token) or re.search(r'\s', token):
                return None
            tokens.append(token)
    return tokens


def _inside(a, b):
    return all((a[i] >= b[i]-.6 if i < 2 else a[i] <= b[i]+.6) for i in range(4))


def _position(table, row, col, page, number):
    rect = table.rows[row].cells[col]
    return {'page': page, 'table': number, 'row': row+1, 'column': col+1,
            'bbox': [round(x, 4) for x in rect] if rect else None}


def _locator(position):
    return ';'.join(f'{key}={position[key]}' for key in ('page', 'table', 'row', 'column'))


def parse_page(page, tables, lines, *, optional_content=False):
    headers = [(i,t,t.extract()) for i,t in enumerate(tables) if t.extract()
               and t.extract()[0][0] in HEADERS]
    if not headers:
        return {'version': VERSION, 'identities': [], 'scopes': [], 'issues': []}
    result = {'version': VERSION, 'identities': [], 'scopes': [], 'issues': [], 'unparsedTables': [],
              'preambleAccounting': [], 'precedingTables': []}
    order_headings = [line for line in lines if line['text'].strip().casefold() == 'order numbers'
                      and not any(_inside(line['bbox'], t.bbox) for t in tables)]
    if len(order_headings) != 1 or order_headings[0]['bbox'][3] >= headers[0][1].bbox[1]:
        result['issues'].append('ORDER_CATALOG_HEADING_UNVERIFIED')
        return result
    # A qualifier can precede "Order numbers". Only source-profile page furniture
    # is excluded there; position before a title is not proof of irrelevance.
    for line in lines:
        if line['bbox'][3] <= order_headings[0]['bbox'][1]:
            neutral = line['text'].strip() in {str(page.number+1), 'Cordless tools'}
            result['preambleAccounting'].append({**line, 'state':'EXCLUDED' if neutral else 'UNRESOLVED',
                'rule':'KNOWN_PAGE_FURNITURE' if neutral else 'ORDER_PREAMBLE_UNPARSED'})
            if not neutral:
                result['issues'].append('ORDER_CATALOG_PREAMBLE_UNPARSED')
    if any(t.bbox[1] < order_headings[0]['bbox'][1] for t in tables):
        result['issues'].append('ORDER_CATALOG_PREAMBLE_TABLE_UNPARSED')
    owned = {j for i,_,_ in headers for j in (i,i+1)}
    preceding_orders = []
    for i,t in enumerate(tables):
        if i in owned:
            continue
        raw = t.extract()
        orders = _machine_order_table(raw) if t.bbox[3] <= headers[0][1].bbox[1] else None
        if orders is not None:
            preceding_orders.extend(orders)
            result['precedingTables'].append({'page':page.number+1,'table':i+1,
                'bbox':list(t.bbox),'rows':raw,'state':'EXCLUDED',
                'rule':'CLOSED_MACHINE_ORDERS_NOT_POWER_EQUIPMENT'})
        else:
            result['unparsedTables'].append({'page':page.number+1,'table':i+1,
                'bbox':list(t.bbox),'rows':raw,'state':'UNRESOLVED'})
    if result['unparsedTables']:
        result['issues'].append('ORDER_CATALOG_UNPARSED_TABLE')
    bounds = page.rect
    traces = [t for t in page.get_texttrace() if fitz.Rect(t['bbox']).intersects(bounds)]
    if optional_content or any(t['type'] == 3 or t.get('opacity', 1) < .99
            or (t.get('colorspace') in (1, 3) and all(v > .98 for v in t.get('color', ()))) for t in traces):
        result['issues'].append('ORDER_CATALOG_HIDDEN_OR_LAYERED_TEXT')
    if page.first_annot is not None or page.first_widget is not None:
        result['issues'].append('ORDER_CATALOG_ANNOTATION_UNPARSED')
    if any(fitz.Rect(link['from']).intersects(bounds) for link in page.get_links()):
        result['issues'].append('ORDER_CATALOG_LINK_UNPARSED')
    if any(b['type'] == 1 and fitz.Rect(b['bbox']).intersects(bounds) for b in page.get_text('dict')['blocks']):
        result['issues'].append('ORDER_CATALOG_IMAGE_UNPARSED')
    for drawing in page.get_drawings():
        covers = []
        if drawing.get('fill') is not None and (drawing.get('fill_opacity') or 0) > 0:
            covers.append(drawing['rect'])
        if (drawing.get('stroke_opacity') or 0) > 0:
            for item in drawing['items']:
                if item[0] == 'l':
                    a,b = item[1:3]; pad = max(.2, (drawing.get('width') or 0)/2)
                    covers.append(fitz.Rect(min(a.x,b.x)-pad,min(a.y,b.y)-pad,max(a.x,b.x)+pad,max(a.y,b.y)+pad))
        if any(drawing['seqno'] > t['seqno'] and any(fitz.Rect(t['bbox']).intersects(c) for c in covers) for t in traces):
            result['issues'].append('ORDER_CATALOG_TEXT_VISUALLY_ALTERED')
    for line in lines:
        if line['bbox'][3] <= order_headings[0]['bbox'][1]:
            continue  # Accounted above, not silently dropped.
        if not fitz.Rect(line['bbox']).intersects(bounds) or any(_inside(line['bbox'], t.bbox) for t in tables):
            continue
        if line['text'].strip() not in {'Order numbers', 'Here you find your order numbers', str(page.number+1)}:
            result['issues'].append('ORDER_CATALOG_UNPARSED_CONTEXT')
    for i, header, raw in headers:
        scope = {'page': page.number+1, 'headerTable': i+1, 'headerCells': raw,
                 'status': 'UNRESOLVED', 'identities': [], 'issues': []}
        result['scopes'].append(scope)
        if (len(raw) != 1 or len(raw[0]) != 5 or raw[0][1] != 'Packaging: Cardboard box'
                or raw[0][2:] != REGIONS or i+1 >= len(tables)):
            scope['issues'].append('ORDER_HEADER_UNSUPPORTED'); continue
        body = tables[i+1]; rows = body.extract()
        hr = header.rows[0].cells
        if (any(c is None for c in hr) or not 0 <= body.bbox[1]-header.bbox[3] <= 12
                or abs(body.bbox[0]-header.bbox[0]) > .6 or abs(body.bbox[2]-header.bbox[2]) > .6):
            scope['issues'].append('ORDER_HEADER_BODY_ALIGNMENT_UNVERIFIED'); continue
        scope['bodyTable'] = i+2
        for ri, row in enumerate(rows):
            cells = body.rows[ri].cells
            name_cols = 2 if raw[0][0] == 'Starter Kit' else 1
            if len(row) != name_cols+3 or cells[0] is None:
                scope['issues'].append('ORDER_ROW_SHAPE_UNSUPPORTED'); continue
            name = row[0]
            if (not isinstance(name, str) or not name.strip() or name != name.strip()
                    or '\n' in name or re.search(r'[*†‡]|\b(?:only|except|see|note|unknown)\b', name, re.I)):
                scope['issues'].append('ORDER_NAME_UNVERIFIED'); continue
            name_end = hr[0][2] if name_cols == 2 else hr[1][2]
            if abs(cells[0][0]-hr[0][0]) > .6 or abs(cells[0][2]-name_end) > .6:
                scope['issues'].append('ORDER_NAME_COLUMN_MISALIGNED'); continue
            if name_cols == 2 and (cells[1] is None or not row[1]
                    or abs(cells[1][0]-hr[1][0]) > .6 or abs(cells[1][2]-hr[1][2]) > .6):
                scope['issues'].append('ORDER_KIT_DESCRIPTION_UNVERIFIED'); continue
            covered = set()
            row_identities, regional_orders = [], []
            for ci in range(name_cols, len(row)):
                token, rect = row[ci], cells[ci]
                if rect is None:
                    if token not in (None, ''): scope['issues'].append('ORDER_ORPHAN_TOKEN')
                    continue
                regions = [j for j in range(2,5) if hr[j][0] >= rect[0]-.6 and hr[j][2] <= rect[2]+.6]
                if (not regions or abs(rect[0]-hr[regions[0]][0]) > .6
                        or abs(rect[2]-hr[regions[-1]][2]) > .6 or covered.intersection(regions)):
                    scope['issues'].append('ORDER_REGION_CELL_UNVERIFIED'); continue
                covered.update(regions)
                if token == '-':
                    regional_orders.extend({'marketLabel':raw[0][j], 'partNumber':None,
                        'state':'NOT_OFFERED', 'position':_position(body,ri,ci,page.number+1,i+2)} for j in regions)
                    continue
                if (not isinstance(token, str) or re.search(r'\s',token) or not SAFE_PART.fullmatch(token)
                        or WILDCARD.search(token)):
                    scope['issues'].append('ORDER_NUMBER_UNVERIFIED'); continue
                pos = _position(body,ri,ci,page.number+1,i+2)
                regional_orders.extend({'marketLabel':raw[0][j], 'partNumber':token,
                    'state':'ORDER_NUMBER', 'position':pos} for j in regions)
                row_identities.append({'partNumber':token, 'column':'order number', 'productName':name,
                    'locator':_locator(pos), 'pdfPosition':pos,
                    'namePosition':_position(body,ri,0,page.number+1,i+2),
                    'orderCatalog':{'version':VERSION, 'section':raw[0][0],
                        'headerPositions':[_position(header,0,j,page.number+1,i+1) for j in (0,1,*regions)],
                        'marketLabels':[raw[0][j] for j in regions], 'packaging':'Cardboard box',
                        'description':row[1] if name_cols == 2 else None,
                        'descriptionPosition':_position(body,ri,1,page.number+1,i+2) if name_cols == 2 else None,
                        'relationshipProven':False, 'inclusionProven':False}})
            if covered != {2,3,4}:
                scope['issues'].append('ORDER_REGION_COVERAGE_UNVERIFIED')
            row_proof = {'rule':'CLOSED_NAMED_ORDER_ROW_V1', 'scope':'ORDER_CHOICE_FOR_NAMED_MARKETS',
                'productName':name, 'section':raw[0][0],
                'page':page.number+1, 'table':i+2, 'row':ri+1,
                'headerPositions':[_position(header,0,j,page.number+1,i+1) for j in range(5)],
                'columns':regional_orders}
            for identity in row_identities:
                identity['orderCatalog']['regionRow'] = row_proof
            scope['identities'].extend(row_identities)
        if scope['issues']:
            result['issues'].append('ORDER_CATALOG_SCOPE_UNVERIFIED')
        else:
            scope['status'] = 'VERIFIED_IDENTITY_ONLY'
    if any(s['issues'] for s in result['scopes']):
        result['issues'].append('ORDER_CATALOG_SCOPE_UNVERIFIED')
    if set(preceding_orders) & {p['partNumber'] for s in result['scopes'] for p in s['identities']}:
        result['issues'].append('ORDER_CATALOG_MACHINE_POWER_IDENTITY_CONFLICT')
    result['issues'] = sorted(set(result['issues']))
    if not result['issues']:
        result['identities'] = [p for s in result['scopes'] for p in s['identities']]
    return result
