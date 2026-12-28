"""PDF-native Accessories observations; no HTML fabrication or inferred facts.

Bounded explicit relationship tables and base/market matrices. Every relevant
page is accounted for, including text outside tables and non-text content.
Order-number observations retain sold-unit/packaging columns separately and do
not, by themselves, prove relationships, exclusions or complete enumeration.
"""
from hashlib import sha256
from pathlib import Path
import re

import fitz

from product_mvp.fields.accessories.grammar import MARKET_CODES, SECTION_GROUPS
from product_mvp.fields.accessories.relations import SAFE_PART, WILDCARD
from product_mvp.fields.box_qty import _allowed_url, digest
from product_mvp.evidence.archive import SourceArchive, ArchiveIntegrityError

PROFILE = 'ACCESSORIES_PDF_NATIVE_V7'
METHOD = PROFILE + ':tables'
MAX_BYTES = 32 * 1024 * 1024
STORES = frozenset({'raw/merrill-runtime', 'media/merrill-runtime'})
_GROUPS = {**SECTION_GROUPS, 'scope of delivery': 'included', 'included accessories': 'included',
           'compatibility matrix': 'accessory', 'product includes': 'included'}
_UNRELATED = {'technical data', 'technical specifications', 'dimensions', 'order numbers'}
_PART_HEADERS = {'part #', 'part no.', 'part number', 'manufacturer part #', 'order no.', 'accessory part #'}
_NAME_HEADERS = {'product name', 'description', 'designation'}
_NAME_QUALIFIER = re.compile(r'\b(?:only|except|excluding|unless|requires?|restrictions?|limitations?|'
                             r'continued|footnotes?|notes?|included)\b|\bnot\s+(?:for|compatible)\b|'
                             r'\b(?:subject to|sold separately|see\s)\b|\.\.\.|…', re.I)
_HEAD = re.compile(r'(' + '|'.join(re.escape(x) for x in sorted(set(_GROUPS) | _UNRELATED, key=len, reverse=True))
                   + r')(?: for (.+))?', re.I)


def _text(value):
    return ' '.join((value or '').split())


def _part(value):
    # Do not repair line-wrapped/OCR/spaced tokens or copy part numbers from URLs.
    return (isinstance(value, str) and value == value.strip() and not re.search(r'\s', value)
            and bool(SAFE_PART.fullmatch(value)) and not WILDCARD.search(value))


def _bbox(rect):
    return [round(float(x), 4) for x in rect]


def _inside(inner, outer):
    return all((inner[i] >= outer[i]-0.5 if i < 2 else inner[i] <= outer[i]+0.5) for i in range(4))


def _lines(page):
    return [{'text': ''.join(s['text'] for s in line['spans']), 'bbox': _bbox(line['bbox']),
             'fontSize': max(s['size'] for s in line['spans'])}
            for block in page.get_text('dict')['blocks'] if block['type'] == 0
            for line in block['lines']]


def _cell(table, row, column, page, ti):
    rect = table.rows[row].cells[column]
    return {'page': page, 'table': ti, 'row': row+1, 'column': column+1,
            'bbox': _bbox(rect) if rect else None}


def _locator(position):
    return ';'.join(f'{k}={position[k]}' for k in ('page','table','row','column'))


def _identity(part, name, position):
    return {'partNumber': part, 'column': 'manufacturer part #', 'productName': name,
            'locator': _locator(position), 'pdfPosition': position}


def parse_document(document, part_number):
    from product_mvp.fields.accessories.capture_contracts import VERSION
    result = {'version': VERSION, 'partNumber': part_number, 'profile': PROFILE,
              'captureRole': 'UNKNOWN', 'status': 'INCOMPLETE', 'issues': [], 'records': [],
              'identities': [], 'inclusions': [], 'ownerships': [], 'orderMappings': [], 'orderCatalogs': [],
              'pdfObservations': {'pages': [], 'accounting': [], 'tables': [], 'technicalRegions': [], 'performanceCharts': [],
                                  'modelScopeIndex': None, 'foreignModelPages': []}}
    issues = result['issues']
    observations = result['pdfObservations']

    def issue(reason):
        issues.append(reason)

    def account(page, text, bbox, state, rule):
        observations['accounting'].append({'page': page, 'text': text, 'bbox': _bbox(bbox),
                                          'state': state, 'rule': rule})

    if (document.status_code != 200 or document.content_type != 'application/pdf'
            or not document.body.startswith(b'%PDF-') or len(document.body) > MAX_BYTES
            or sha256(document.body).hexdigest() != document.sha256 or not _part(part_number)):
        issue('INVALID_PDF_SOURCE_OR_PART'); return result
    try:
        with fitz.open(stream=document.body, filetype='pdf') as pdf:
            if pdf.needs_pass or not 1 <= len(pdf) <= 128:
                issue('PDF_ENCRYPTED_OR_PAGE_LIMIT'); return result
            if pdf.get_ocgs():
                issue('PDF_OPTIONAL_CONTENT_UNSUPPORTED')
            from product_mvp.fields.accessories.pdf_scope import order_index, foreign_page, foreign_continuation
            model_index, order_cache = order_index(pdf, part_number, _lines)
            observations['modelScopeIndex'] = model_index
            total_cells = 0
            carried_section = None
            previous_foreign = None
            for page in pdf:
                pn = page.number+1
                cached = order_cache.get(page.number)
                lines = _lines(page)
                if len(lines) > 10000 or sum(len(line['text']) for line in lines) > 250000:
                    issue('PDF_PAGE_TEXT_LIMIT'); return result
                tables = page.find_tables().tables
                from product_mvp.fields.accessories.pdf_technical import regions as technical_regions
                technical = technical_regions(page, lines, tables)
                foreign = foreign_page(page, lines, tables, model_index)
                if not foreign:
                    foreign = foreign_continuation(page, lines, tables, model_index, previous_foreign, technical)
                previous_foreign = foreign
                if foreign:
                    observations['foreignModelPages'].append(foreign)
                    for block in page.get_text('dict')['blocks']:
                        if block['type'] == 1:
                            account(pn, '', block['bbox'], 'EXCLUDED', 'IMAGE_OWNED_BY_FOREIGN_MODEL_PAGE')
                observations['technicalRegions'].extend(technical)
                from product_mvp.fields.accessories.pdf_charts import regions as chart_regions
                charts=chart_regions(page,lines,tables)
                observations['performanceCharts'].extend(charts)
                from product_mvp.fields.accessories.order_catalog import parse_page as parse_order_catalog
                catalog = cached if cached else parse_order_catalog(page, tables, lines, optional_content=bool(pdf.get_ocgs()))
                if catalog['scopes'] or catalog['issues']:
                    result['orderCatalogs'].append(catalog)
                    result['identities'].extend(catalog['identities'])
                    issues.extend(catalog['issues'])
                observations['pages'].append({'page': pn, 'bbox': _bbox(page.rect),
                                              'textSha256': digest(lines), 'tableCount': len(tables)})
                # Only headings outside tables establish scope. A label inside
                # a cell cannot terminate a section and hide its remaining rows.
                headings = []
                for line in lines:
                    if any(_inside(line['bbox'], region['bbox']) for region in technical):
                        continue  # Local closed table, never an open-ended boundary.
                    match = _HEAD.fullmatch(_text(line['text']))
                    if match and not any(_inside(line['bbox'], t.bbox) for t in tables):
                        headings.append({**line, 'name': match[1].casefold(), 'base': match[2] or ''})
                headings.sort(key=lambda h: (h['bbox'][1], h['bbox'][0]))
                structural = []
                active = carried_section
                for heading in headings:
                    if (active and active['name'] in _GROUPS and (not _part(active['base']) or active['base'] == part_number)
                            and heading['fontSize'] < active['fontSize']-0.1):
                        if not foreign:
                            issue('PDF_UNSUPPORTED_SECTION_BOUNDARY')
                        continue
                    structural.append(heading)
                    active = heading
                headings = structural

                def section(y):
                    return next((h for h in reversed(headings) if h['bbox'][3] <= y+0.5), carried_section)

                def relevant(h):
                    return bool(h and h['name'] in _GROUPS and (not _part(h['base']) or h['base'] == part_number))

                if not foreign and any(h['name'] in _GROUPS and h['base'] and not _part(h['base']) for h in headings):
                    issue('PDF_HEADING_SCOPE_UNVERIFIED')

                relevant_page = not foreign and (relevant(carried_section) or any(relevant(h) for h in headings))
                if relevant_page:
                    if any(abs(a['bbox'][1]-b['bbox'][1]) < 12 for a,b in zip(headings,headings[1:])):
                        issue('PDF_MULTICOLUMN_SCOPE_UNSUPPORTED')
                    traces = page.get_texttrace()
                    if any(t['type'] == 3 or t.get('opacity',1) < 0.99
                           or (t.get('colorspace') in (1,3) and all(v > 0.98 for v in t.get('color',())))
                           for t in traces):
                        issue('PDF_HIDDEN_OR_OCR_TEXT')
                    if page.first_annot is not None or page.first_widget is not None:
                        issue('PDF_ANNOTATION_REVIEW')
                    intervals = [(h['bbox'][1], headings[i+1]['bbox'][1] if i+1 < len(headings) else page.rect.y1)
                                 for i,h in enumerate(headings) if relevant(h)]
                    if relevant(carried_section):
                        intervals.append((0,headings[0]['bbox'][1] if headings else page.rect.y1))
                    def intersects_scope(bbox):
                        return any(bbox[3] > start and bbox[1] < end for start,end in intervals)
                    for link in page.get_links():
                        if intersects_scope(link['from']):
                            issue('PDF_UNPARSED_RELEVANT_LINK')
                            account(pn,link.get('uri',''),link['from'],'UNRESOLVED','LINK_NOT_PARSED')
                    for drawing in page.get_drawings():
                        covers=[]
                        if drawing.get('fill') is not None and (drawing.get('fill_opacity') or 0) > 0:
                            covers.append(drawing['rect'])
                        if (drawing.get('stroke_opacity') or 0) > 0:
                            for item in drawing['items']:
                                if item[0] == 'l':
                                    a,b=item[1:3]
                                    pad=max(0.2,(drawing.get('width') or 0)/2)
                                    covers.append(fitz.Rect(min(a.x,b.x)-pad,min(a.y,b.y)-pad,
                                                           max(a.x,b.x)+pad,max(a.y,b.y)+pad))
                        if any(intersects_scope(t['bbox']) and drawing['seqno'] > t['seqno']
                               and any(fitz.Rect(t['bbox']).intersects(rect) for rect in covers) for t in traces):
                            issue('PDF_TEXT_VISUALLY_ALTERED')
                    for block in page.get_text('dict')['blocks']:
                        if block['type'] == 1 and intersects_scope(block['bbox']):
                            issue('PDF_UNPARSED_RELEVANT_IMAGE')
                            account(pn, '', block['bbox'], 'UNRESOLVED', 'IMAGE_NOT_SEMANTIC_PROOF')
                for ti, table in enumerate(tables, 1):
                    raw = table.extract()
                    total_cells += sum(len(r) for r in raw)
                    if total_cells > 20000:
                        issue('PDF_CELL_LIMIT'); return result
                    h = section(table.bbox[1])
                    obs = {'page': pn, 'table': ti, 'bbox': _bbox(table.bbox), 'rows': raw,
                           'heading': h, 'state': 'EXCLUDED', 'rule': 'NO_RELEVANT_RELATION_SCOPE'}
                    observations['tables'].append(obs)
                    region = next((r for r in technical if _inside(table.bbox, r['bbox'])), None)
                    if region:
                        obs.update(rule='CLOSED_TECHNICAL_DATA_ONLY', technicalProof=region)
                        continue
                    chart=next((r for r in charts if _inside(table.bbox,r['bbox'])),None)
                    if chart:
                        obs.update(rule='CLOSED_PERFORMANCE_CHART_ONLY', chartProof=chart)
                        continue
                    if foreign:
                        obs.update(rule=foreign['rule'], modelScopeProof=foreign)
                        continue
                    # Source-grounded J132 order-number profile; this only
                    # emits raw identity/mapping observations, not applicability.
                    if raw and raw[0] == ['Body only machines', None,
                            'Packaging: TRUMPF Box or Cardboard box', 'TRUMPF Box', 'Cardboard box']:
                        _orders(table, raw, pn, ti, part_number, result, obs)
                    if h and h['name'] in _GROUPS and h['base'] and h['base'] != part_number and raw:
                        labels = [_text(c).casefold() for c in raw[0]]
                        base_cols = [i for i,c in enumerate(labels) if c == 'base part #']
                        if any(i < len(row) and row[i] == part_number for i in base_cols for row in raw[1:]):
                            issue('CONFLICTING_EXACT_ROW_CONDITIONS')
                            obs.update(state='UNRESOLVED',rule='EXACT_HEADING_ROW_SCOPE_CONFLICT')
                    if not relevant(h):
                        continue
                    obs.update(state='UNRESOLVED', rule='UNSUPPORTED_RELATION_TABLE')
                    result['captureRole'] = 'PRIMARY'
                    if not raw or len(raw) < 2 or any(len(r) != len(raw[0]) for r in raw):
                        issue('PDF_TABLE_SHAPE_UNSUPPORTED'); continue
                    headers = [_text(c).casefold() for c in raw[0]]
                    if len(set(headers)) != len(headers) or any(not c for c in headers):
                        issue('PDF_DUPLICATE_OR_MERGED_HEADER'); continue
                    part_cols = [i for i, c in enumerate(headers) if c in _PART_HEADERS]
                    name_cols = [i for i, c in enumerate(headers) if c in _NAME_HEADERS]
                    if len(part_cols) != 1 or len(name_cols) != 1:
                        issue('PDF_EXPLICIT_PART_AND_NAME_REQUIRED'); continue
                    pi, ni = part_cols[0], name_cols[0]
                    matrix = h['name'] == 'compatibility matrix'
                    base_columns = {}
                    if matrix:
                        for i, label in enumerate(raw[0]):
                            m = re.fullmatch(r'(.+) \(([A-Z]{2})\)', _text(label))
                            if m and _part(m[1]) and m[2] in MARKET_CODES:
                                base_columns[m[1]] = (i, m[2])
                    allowed = _PART_HEADERS | _NAME_HEADERS | {'base part #', 'included', 'base market', 'candidate market', 'market scope'}
                    allowed |= {headers[i] for i, _ in base_columns.values()}
                    included_columns = {i: _text(label)[14:] for i, label in enumerate(raw[0])
                                        if _text(label).startswith('Included with ') and _part(_text(label)[14:])}
                    allowed |= {headers[i] for i in included_columns}
                    if set(headers) - allowed:
                        issue('PDF_UNKNOWN_COLUMN'); continue
                    if matrix and (part_number not in base_columns or len(base_columns) != sum(
                            bool(re.fullmatch(r'.+ \([A-Z]{2}\)', _text(c))) for c in raw[0])):
                        issue('PDF_MATRIX_BASE_COLUMN_UNVERIFIED'); continue
                    if not matrix and not h['base'] and 'base part #' not in headers:
                        issue('PDF_EXACT_BASE_BINDING_REQUIRED'); continue
                    consumed = True
                    for ri, row in enumerate(raw[1:], 1):
                        if row == raw[0]:
                            continue  # Physically repeated header, never a product.
                        data = dict(zip(headers, row, strict=True))
                        if h['base'] and data.get('base part #') and data['base part #'] != h['base']:
                            consumed = False; issue('CONFLICTING_EXACT_ROW_CONDITIONS'); continue
                        base = data.get('base part #') or h['base']
                        if not matrix and base != part_number:
                            if _part(base):
                                continue
                            consumed = False; issue('PDF_ROW_BASE_UNVERIFIED'); continue
                        candidate, name = row[pi], _text(row[ni])
                        if _NAME_QUALIFIER.search(name):
                            consumed = False; issue('PDF_NAME_CONTAINS_UNPARSED_QUALIFIER'); continue
                        if not _part(candidate) or not name or name == candidate or any(c in name for c in ('*','†','‡')):
                            consumed = False; issue('PDF_ROW_IDENTITY_UNVERIFIED'); continue
                        position = _cell(table, ri, pi, pn, ti)
                        name_position = _cell(table, ri, ni, pn, ti)
                        if position['bbox'] is None or name_position['bbox'] is None:
                            consumed = False; issue('PDF_MERGED_IDENTITY_CELL'); continue
                        inc = _text(data.get('included')).casefold()
                        inc_values = [_text(row[i]).casefold() for i,b in included_columns.items() if b == part_number]
                        if matrix and inc and not inc_values and h['base'] != part_number:
                            consumed = False; issue('PDF_MATRIX_INCLUSION_SCOPE_UNVERIFIED'); continue
                        if any(_text(row[i]).casefold() not in {'','yes','no','included','not included','sold separately','unknown'}
                               for i in included_columns):
                            consumed = False; issue('PDF_INCLUSION_UNPARSED'); continue
                        if inc_values:
                            if inc and any(v != inc for v in inc_values) or len(set(inc_values)) != 1:
                                issue('CONFLICTING_EXACT_ROW_CONDITIONS')
                            inc = inc_values[0]
                        if h['name'] in {'scope of delivery', 'product includes', 'included accessories'}:
                            if inc and inc not in {'yes','included'}:
                                issue('CONFLICTING_EXACT_ROW_CONDITIONS')
                            inc = 'yes'
                        if inc not in {'','yes','no','included','not included','sold separately','unknown'}:
                            consumed = False; issue('PDF_INCLUSION_UNPARSED'); continue
                        bm = _text(data.get('base market'))
                        conditions = []
                        if matrix:
                            if any(_text(row[i]).casefold() not in {'yes','no','compatible','not compatible'}
                                   for i,_ in base_columns.values()):
                                consumed = False; issue('PDF_MATRIX_CELL_UNPARSED'); continue
                            mi, matrix_market = base_columns[part_number]
                            if bm and bm != matrix_market:
                                issue('CONFLICTING_EXACT_ROW_CONDITIONS')
                            bm = matrix_market
                            compatibility = _text(row[mi]).casefold()
                            if compatibility not in {'yes','no','compatible','not compatible'}:
                                consumed = False; issue('PDF_MATRIX_CELL_UNPARSED'); continue
                            conditions.append({'kind':'COMPATIBILITY','base':part_number,
                                'compatible':compatibility in {'yes','compatible'},
                                'locator':_locator(_cell(table,ri,mi,pn,ti))})
                        cm = _text(data.get('candidate market'))
                        ms = _text(data.get('market scope'))
                        if (bm and bm not in MARKET_CODES or cm and cm not in MARKET_CODES | {'neutral','all markets'}
                                or ms not in {'','NEUTRAL','SPECIFIC'}):
                            consumed = False; issue('PDF_MARKET_UNPARSED'); continue
                        if ms == 'NEUTRAL' and cm and cm not in {'neutral','all markets'}:
                            issue('CONFLICTING_EXACT_ROW_CONDITIONS')
                        locator = f'page={pn};table={ti};row={ri+1}'
                        result['identities'].append(_identity(candidate, name, position))
                        result['records'].append({'base':part_number,'candidate':candidate,
                            'relation':_GROUPS[h['name']],'included':inc or 'unknown',
                            'hasInclusionEvidence':bool(inc),'baseMarket':bm,'candidateMarket':cm,'marketScope':ms,
                            'productType':'','locator':locator,'quote':' | '.join(_text(c) for c in row),
                            'heading':h['name'],'identityProofs':[],'scope':'EXACT_VARIANT',
                            'direction':'ACCESSORY_FOR_BASE','sourceRole':'COMPATIBILITY_MATRIX',
                            'conditions':conditions, 'pdfPosition':position,
                            'namePosition':name_position,'headerCells':raw[0]})
                    if consumed:
                        obs.update(state='PARSED',rule='EXPLICIT_MATRIX' if matrix else 'EXPLICIT_RELATION_TABLE')
                # No early exit: each line in every relevant scope must be
                # supported, explicitly excluded, or retained as unresolved.
                for line in lines:
                    if foreign:
                        account(pn,line['text'],line['bbox'],'EXCLUDED',foreign['rule'])
                        continue
                    if any(_inside(line['bbox'], r['bbox']) for r in technical):
                        account(pn,line['text'],line['bbox'],'EXCLUDED','CLOSED_TECHNICAL_DATA_ONLY')
                        continue
                    if any(_inside(line['bbox'],r['bbox']) for r in charts):
                        account(pn,line['text'],line['bbox'],'EXCLUDED','CLOSED_PERFORMANCE_CHART_ONLY')
                        continue
                    if any(_inside(line['bbox'], t.bbox) for t in tables):
                        continue  # Table ledger above owns it, including failures.
                    if any(all(line[k] == h[k] for k in ('text','bbox','fontSize')) for h in headings):
                        account(pn,line['text'],line['bbox'],'PARSED','SECTION_HEADING'); continue
                    h = section(line['bbox'][1])
                    if relevant(h) or (relevant_page and h is None):
                        if re.fullmatch(r'(?:Page )?'+str(pn)+r'(?: of '+str(len(pdf))+r')?',_text(line['text'])):
                            account(pn,line['text'],line['bbox'],'EXCLUDED','PAGE_NUMBER'); continue
                        issue('PDF_UNCONSUMED_RELEVANT_TEXT')
                        account(pn,line['text'],line['bbox'],'UNRESOLVED','TEXT_OR_FOOTNOTE_NOT_PARSED')
                    else:
                        account(pn,line['text'],line['bbox'],'EXCLUDED','OUTSIDE_RELEVANT_SECTION')
                if headings:
                    carried_section = headings[-1]
                if foreign:
                    # A foreign page never proves ownership of a following
                    # unheaded page. Keep its possible continuation unresolved.
                    carried_section = {'name':'included accessories','base':'',
                        'fontSize':9.0,'bbox':[0,0,0,0],'text':'UNBOUND_CONTINUATION',
                        'modelScopeParent':digest(foreign)}
    except (fitz.FileDataError, RuntimeError, ValueError, TypeError, IndexError):
        issue('PDF_PARSE_FAILED')
    if len({(m['modelLabel'],m['voltage'],m['productType'],m['soldUnit'],m['packaging'])
            for m in result['orderMappings']}) > 1:
        issue('CONFLICTING_EXACT_ROW_CONDITIONS')
    if result['captureRole'] == 'UNKNOWN':
        if result['identities']:
            result['captureRole'] = 'SUPPORT'
        else:
            issue('NO_SUPPORTED_PDF_RELATION_OR_IDENTITY')
    if result['captureRole'] == 'PRIMARY' and not result['records']:
        issue('PDF_EMPTY_RELATION_NOT_PROVEN')
    result['issues'] = sorted(set(issues))
    result['status'] = 'INCOMPLETE' if issues else 'COMPLETE'
    return result


def _orders(table, rows, pn, ti, part, result, observation):
    matches = []
    for ri,row in enumerate(rows[1:],1):
        if all(not _text(v) for v in row):
            continue
        if (len(row) != 5 or not all(_text(row[i]) for i in range(3))
                or any(v not in (None,'','-') and not _part(v) for v in row[3:])):
            result['issues'].append('PDF_ORDER_TABLE_UNPARSED'); return
        for ci in (3,4):
            if row[ci] == part:
                matches.append((ri,ci,row))
    if len(matches) > 1:
        result['issues'].append('CONFLICTING_EXACT_ROW_CONDITIONS'); return
    for ri,ci,row in matches:
        pos = _cell(table,ri,ci,pn,ti)
        result['identities'].append(_identity(part,_text(row[2]),pos))
        result['orderMappings'].append({'partNumber':part,'modelLabel':_text(row[2]),
            'soldUnit':'Body only machines','packaging':rows[0][ci], 'voltage':row[0],
            'productType':row[1],'pdfPosition':pos,'headerCells':rows[0], 'rowCells':row,
            'applicabilityToOtherPages':'UNVERIFIED'})
    observation.update(state='PARSED',rule='BODY_ONLY_ORDER_NUMBER_OBSERVATIONS')


def build_field(document, part_number, storage_root, *, store='raw/merrill-runtime'):
    if store not in STORES:
        raise ValueError('PDF_ARCHIVE_STORE_INVALID')
    payload = parse_document(document, part_number)
    saved = SourceArchive(Path(storage_root)/store).archive(document)
    return {'name':'Accessories','value':payload,'sourceUrl':document.final_url,
            'sourceSha256':document.sha256,'method':METHOD,'claimScope':'EXACT_VARIANT',
            'claimStatus':'MISSING','reviewRequired':True,'excerpt':'PDF-native observations; no automatic approval',
            'sourceCapture':{'sourceUrl':document.final_url,'httpStatus':document.status_code,
                'mimeType':document.content_type,'sourceTier':'OFFICIAL','artifactKind':'PDF',
                'archiveStore':store,'archiveManifest':saved.manifest_path}}


def verify_field(field, part_number, storage_root, source_policy):
    try:
        cap=field['sourceCapture']
        if (field['method'] != METHOD or cap['artifactKind'] != 'PDF' or cap['archiveStore'] not in STORES
                or cap['sourceTier'] != 'OFFICIAL' or cap['mimeType'] != 'application/pdf' or cap['httpStatus'] != 200):
            return False
        doc=SourceArchive(Path(storage_root)/cap['archiveStore']).read(cap['archiveManifest'],max_bytes=MAX_BYTES)
        if (doc.status_code != 200 or doc.content_type != 'application/pdf'
                or doc.method != 'http_get' or not _allowed_url(doc.requested_url,source_policy)
                or not _allowed_url(doc.final_url,source_policy) or doc.final_url != field['sourceUrl']
                or cap['sourceUrl'] != doc.final_url or doc.sha256 != field['sourceSha256']):
            return False
        return parse_document(doc,part_number) == field['value']
    except (KeyError,TypeError,ValueError,OSError,ArchiveIntegrityError):
        return False
