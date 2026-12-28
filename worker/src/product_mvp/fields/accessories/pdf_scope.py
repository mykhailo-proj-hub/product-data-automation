"""Page-local foreign-model scopes, bound to a verified native order catalogue.

This is a negative relevance proof, not a compatibility/inclusion producer.
Only explicitly named continuations are assigned to a proven preceding model
group. Unknown pages never inherit that ownership by adjacency alone.
"""
import re
import fitz
from product_mvp.fields.accessories.order_catalog import parse_page, VERSION as CATALOG_VERSION
from product_mvp.fields.box_qty import digest

VERSION = 'PDF_ORDER_BOUND_MODEL_SCOPE_V3'
MODEL = re.compile(r'TruTool ([A-Z]+ [0-9]+)(?: with (?:chip clipper|extension))?\s*/?')
DESCRIPTOR = re.compile(r'(Shear|Slitting shear|Nibbler(?: / Profile nibbler)?|Power fastener) LiHD battery (12V|18V) \(also available as body only machine\)')
FURNITURE = {'Cordless tools', 'Cutting − shears', 'Cutting − slitting shears',
             'Cutting − nibblers − profile nibblers', 'Fastening − power fastener'}
CROSS_SCOPE = re.compile(r'\b(?:all|any|every|each|both|throughout|elsewhere|except|exceptions?|'
    r'notes?|footnotes?|continued|restrictions?|limitations?|compatible|compatibility|applies|applicable|'
    r'refer|see|shared)\b|\b(?:base part|part number|part #|order no\.?|order numbers|subject to)\b|[†‡*]', re.I)


def norm(s): return ' '.join(s.split())


def running_sections(page, lines):
    return sorted({norm(l['text']) for l in lines if norm(l['text']) in FURNITURE-{'Cordless tools'}
                   and l['bbox'][3] < page.rect.height*.1})


def order_index(pdf, part, lines_for_page):
    """All matching order pages participate; no convenient approved subset."""
    parents=[]; matches=[]; members=set(); cache={}
    candidates=[p.number for p in pdf if 'Body only machines' in p.get_text()]
    if len(candidates)>8:
        return None, cache
    for number in candidates:
        page=pdf[number]; lines=lines_for_page(page)
        if len(lines)>10000 or sum(len(l['text']) for l in lines)>250000:
            return None, cache
        tables=page.find_tables().tables
        if sum(t.row_count*t.col_count for t in tables)>20000:
            return None, cache
        catalog=parse_page(page,tables,lines,optional_content=bool(pdf.get_ocgs()))
        # PyMuPDF Table objects depend on the latest find_tables character
        # state. Cache only immutable parsed data, never Table handles.
        cache[number]=catalog
        if catalog['issues'] or not catalog['scopes']:
            return None, cache
        for entry in catalog.get('precedingTables',[]):
            rows=entry['rows']; ti=entry['table']
            body=any(r and r[0]=='Body only machines' for r in rows)
            for ri,row in enumerate(rows):
                if len(row) not in (5,6) or row[0] not in {'12V','18V'}:
                    continue
                # This row was completely consumed by the catalogue grammar.
                codes=re.findall(r'\b([A-Z]+ [0-9]+)\b',row[2])
                parent={'page':number+1,'table':ti,'row':ri+1,'rowCells':row,
                        'tableBbox':entry['bbox'],'catalogueVersion':CATALOG_VERSION,
                        'pageTextSha256':digest(lines)}
                parents.append(parent)
                members.update((code,row[0]) for code in codes)
                for ci,token in enumerate(row[3:],3):
                    if token==part:
                        rect=tables[ti-1].rows[ri].cells[ci]
                        matches.append({**parent,'column':ci+1,'bbox':list(rect) if rect else None,
                            'codes':codes,'voltage':row[0],'bodyOnly':body})
    if len(matches)!=1 or not matches[0]['bodyOnly'] or not matches[0]['bbox']:
        return None,cache
    return {'version':VERSION,'partNumber':part,'target':matches[0],
            'modelMembers':[list(m) for m in sorted(members)],'parents':parents},cache


def foreign_page(page,lines,tables,index):
    if not index:
        return None
    descriptors=[(l,DESCRIPTOR.fullmatch(norm(l['text']))) for l in lines]
    descriptors=[(l,m) for l,m in descriptors if m]
    if len(descriptors)!=1:
        return None
    descriptor,match=descriptors[0]
    if not 8<=descriptor['fontSize']<=16 or descriptor['bbox'][1]>page.rect.height*.25:
        return None
    titles=[l for l in lines if l['fontSize']>=18]
    if not 1<=len(titles)<=3:
        return None
    titles.sort(key=lambda l:(l['bbox'][1],l['bbox'][0]))
    codes=[]
    bottom=descriptor['bbox'][3]
    for title in titles:
        names=re.split(r'\s*[,/]\s*(?=TruTool )',norm(title['text']))
        parsed=[MODEL.fullmatch(name) for name in names]
        if (any(not m for m in parsed) or title['bbox'][1]<descriptor['bbox'][1]
                or title['bbox'][1]>bottom+20
                or abs(title['bbox'][0]-descriptor['bbox'][0])>5
                or any([m[1],match[2]] not in index['modelMembers'] for m in parsed if m)):
            return None
        codes.extend(m[1] for m in parsed);bottom=title['bbox'][3]
    if len(codes)>3:
        return None
    if set(codes)&set(index['target']['codes']):
        return None  # Same model variants/kit forms are not foreign by default.
    if any(l['bbox'][1]<bottom and l not in titles and l!=descriptor and norm(l['text'])
           not in FURNITURE|{str(page.number+1)} for l in lines):
        return None
    if any(fitz.Rect(t.bbox).intersects(fitz.Rect(0,0,page.rect.width,bottom)) for t in tables):
        return None
    target=index['partNumber']
    combined=norm(' '.join(l['text'] for l in lines))
    if any(re.search(r'\b'+re.escape(code)+r'\b',combined) for code in index['target']['codes']):
        return None
    for mention in re.finditer(r'\bTruTool\b',combined,re.I):
        named=re.match(r'TruTool ([A-Z]+ [0-9]+)\b',combined[mention.start():])
        if not named or named[1] not in codes:
            return None  # Cross-model/truncated mentions are not page-owned.
    local_statements=[]
    if any('with extension' in norm(l['text']) for l in titles):
        for block in page.get_text('dict')['blocks']:
            if block['type']!=0:continue
            parts=[''.join(s['text'] for s in l['spans']) for l in block['lines']]
            if norm(' '.join(parts))=='Compatible: extension can be easily fitted.':
                local_statements.append({'text':norm(' '.join(parts)),'bbox':list(block['bbox']),
                                         'lines':parts,'rule':'LOCAL_EXTENSION_FEATURE_ONLY'})
    for line in lines:
        s=norm(line['text'])
        if re.search(r'(?<![A-Za-z0-9_-])'+re.escape(target)+r'(?![A-Za-z0-9_-])',s):
            return None
        if any(re.search(r'\b'+re.escape(code)+r'\b',s) for code in index['target']['codes']):
            return None
        local=any(line['text'] in p['lines'] and all(
            (line['bbox'][i]>=p['bbox'][i]-.001 if i<2 else line['bbox'][i]<=p['bbox'][i]+.001)
            for i in range(4)) for p in local_statements)
        if line not in titles and line!=descriptor and not local and CROSS_SCOPE.search(s):
            return None
    if not visible_unmodified(page, [descriptor,*titles], descriptor['bbox'][1]):
        return None
    return {'version':VERSION,'page':page.number+1,'bbox':list(page.rect),
            'rule':'ORDER_BOUND_FOREIGN_MODEL_PAGE','scopeEffect':'PAGE_ONLY_KEEP_CONTINUATION_UNRESOLVED',
            'descriptor':descriptor,'titles':titles,'modelCodes':codes,'voltage':match[2],
            'orderIndexSha256':digest(index),'targetOrder':index['target'], 'localStatements':local_statements,
            'runningSections':running_sections(page,lines)}


def visible_unmodified(page, protected, image_floor=None):
    """Shared visual gate; continuation proofs do not bypass heading integrity."""
    traces=page.get_texttrace()
    if any(t['type']==3 or t.get('opacity',1)<.99 or (t.get('colorspace') in (1,3)
           and all(v>.98 for v in t.get('color',()))) for t in traces):
        return False
    if page.first_annot is not None or page.first_widget is not None or page.get_links():
        return False
    if any(b['type']==1 and not (fitz.Rect(b['bbox']) & page.rect).is_empty
           and ((image_floor is not None and b['bbox'][1]<image_floor) or
                any(fitz.Rect(b['bbox']).intersects(fitz.Rect(h['bbox'])) for h in protected))
           for b in page.get_text('dict')['blocks']):
        return False
    for drawing in page.get_drawings():
        covers=[]
        if drawing.get('fill') is not None and (drawing.get('fill_opacity') or 0)>0:
            covers.append(drawing['rect'])
        if (drawing.get('stroke_opacity') or 0)>0:
            for item in drawing['items']:
                if item[0]=='l':
                    a,b=item[1:3];pad=max(.2,(drawing.get('width') or 0)/2)
                    covers.append(fitz.Rect(min(a.x,b.x)-pad,min(a.y,b.y)-pad,max(a.x,b.x)+pad,max(a.y,b.y)+pad))
        if any(drawing['seqno']>t['seqno'] and any(fitz.Rect(t['bbox']).intersects(r) for r in covers) for t in traces):
            return False
    return True


def foreign_continuation(page, lines, tables, index, parent, technical):
    """One explicitly named continuation, never inheritance by adjacency alone.

    Either complete technical-table model headers, with no other body text,
    or top-aligned product captions must name the entire preceding owner group.
    Unknown preambles, cross-scope qualifiers and model mentions stay unresolved.
    """
    if (not index or not parent or parent.get('rule')!='ORDER_BOUND_FOREIGN_MODEL_PAGE'
            or parent['page']!=page.number or parent['orderIndexSha256']!=digest(index)):
        return None
    sections=running_sections(page,lines)
    if len(sections)!=1 or sections!=parent.get('runningSections'):
        return None
    furniture=[l for l in lines if norm(l['text']) in FURNITURE|{str(page.number+1)}
               and l['bbox'][3]<page.rect.height*.1]
    body=[l for l in lines if l not in furniture]
    if not body:
        return None
    codes=[];anchors=[];basis=None
    # A photo/technical continuation has no unclassified prose outside the
    # fully consumed table, and must explicitly repeat model AND voltage.
    technical_lines=[l for region in technical for l in region['lines']]
    if 1<=len(technical)<=4 and body==[l for l in lines if l in technical_lines]:
        for model in (model for region in technical for model in region['models']):
            parsed=re.fullmatch(r'(TruTool .+) LiHD (12V|18V)',model)
            named=MODEL.fullmatch(parsed[1]) if parsed else None
            if not named or parsed[2]!=parent['voltage']:
                return None
            codes.append(named[1])
        anchors=technical_lines
        basis={'kind':'CLOSED_TECHNICAL_MODELS','technicalProofs':technical}
    else:
        caption=re.compile(r'(?:Shear|Slitting shear|Nibbler|Profile nibbler|Power fastener) (TruTool .+)')
        descriptor=DESCRIPTOR.fullmatch(norm(parent['descriptor']['text']))
        allowed_types={v.casefold() for v in descriptor[1].split(' / ')} if descriptor else set()
        if any(l['fontSize']>=18 for l in body):
            return None  # A new large heading cannot inherit caption ownership.
        for line in body:
            match=caption.fullmatch(norm(line['text']))
            if not match:
                continue
            names=re.split(r'\s*\+\s*',match[1])
            parsed=[MODEL.fullmatch(name) for name in names]
            product_type=norm(line['text']).split(' TruTool ',1)[0].casefold()
            if (any(not p for p in parsed) or product_type not in allowed_types or not 8<=line['fontSize']<=16
                    or line['bbox'][3]>page.rect.height*.2):
                return None
            codes.extend(p[1] for p in parsed);anchors.append(line)
        if not 1<=len(anchors)<=3 or max(a['bbox'][1] for a in anchors)-min(a['bbox'][1] for a in anchors)>2:
            return None
        bottom=max(a['bbox'][3] for a in anchors)
        if any(l not in anchors and l['bbox'][1]<bottom for l in body):
            return None
        if any(fitz.Rect(t.bbox).intersects(fitz.Rect(0,0,page.rect.width,bottom)) for t in tables):
            return None
        basis={'kind':'EXPLICIT_MODEL_CAPTIONS','captions':anchors}
    if (set(codes)!=set(parent['modelCodes']) or set(codes)&set(index['target']['codes'])
            or any([code,parent['voltage']] not in index['modelMembers'] for code in codes)):
        return None
    combined=norm(' '.join(l['text'] for l in lines))
    if re.search(r'(?<![A-Za-z0-9_-])'+re.escape(index['partNumber'])+r'(?![A-Za-z0-9_-])',combined):
        return None
    if any(re.search(r'\b'+re.escape(code)+r'\b',combined) for code in index['target']['codes']):
        return None
    for mention in re.finditer(r'\bTruTool\b',combined,re.I):
        named=re.match(r'TruTool ([A-Z]+ [0-9]+)\b',combined[mention.start():])
        if not named or named[1] not in codes:
            return None
    if CROSS_SCOPE.search(combined):
        return None
    if not visible_unmodified(page, anchors):
        return None
    return {'version':VERSION,'page':page.number+1,'bbox':list(page.rect),
            'rule':'ORDER_BOUND_FOREIGN_MODEL_CONTINUATION','scopeEffect':'PAGE_ONLY_KEEP_CONTINUATION_UNRESOLVED',
            'modelCodes':codes,'voltage':parent['voltage'],'orderIndexSha256':digest(index),
            'targetOrder':index['target'],'runningSections':sections,'basis':basis,
            'parentPageProof':parent,'parentPageProofSha256':digest(parent)}
