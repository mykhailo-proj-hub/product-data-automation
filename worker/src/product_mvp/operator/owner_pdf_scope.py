"""Replay narrowly scoped retained PDF evidence for owner Description V2."""
from hashlib import sha256
import re
from urllib.parse import urljoin

from product_mvp.collection.html_extract import HtmlExtractionOptions, _DOM, _decode
from product_mvp.evidence.archive import ArchiveIntegrityError
from product_mvp.evidence.retained import resolve_retained_document

DOCUMENT_TEXT = 'DOCUMENT_TEXT'
SECTION = 'SECTION'
DOCUMENT_VISUAL = 'DOCUMENT_VISUAL'
ERROR = 'OWNER_DESCRIPTION_V2_PDF_SCOPE_CHANGED'
_RULES = {
    DOCUMENT_TEXT: {'anchor'},
    SECTION: {'anchor', 'endAnchor'},
    DOCUMENT_VISUAL: {'page', 'renderSha256', 'region'},
}
_HEADING = re.compile(r'(?m)^[ \t]*\d+(?:\.\d+)*\.?[ \t]+\S[^\r\n]*')
_RENDER_DPI = 105


def scope_verdict(proof, part):
    scope = proof['scope']
    if 'rule' not in scope:
        return 'EXACT_PART'
    rule = scope['rule']
    if rule not in _RULES:
        raise ValueError(ERROR)
    verdict = {'rule': rule, 'exactPart': part, 'singleSubject': rule != SECTION,
               'visualLabel': rule == DOCUMENT_VISUAL}
    if rule == SECTION:
        verdict['continuousSection'] = True
    else:
        verdict.update(titleOrCover=True, otherSellableVariant=False)
    return verdict


def _attached(row, root, asset, attachment):
    if (not isinstance(attachment, dict) or set(attachment) != {'pageUrl', 'pageSha256', 'href'}
            or not all(isinstance(v, str) and v for v in attachment.values())
            or row.get('sourceSha256') != attachment['pageSha256']
            or urljoin(attachment['pageUrl'], attachment['href']) != asset.get('sourceUrl')):
        raise ValueError(ERROR)
    fields = [field for field in row.get('fields', ()) if field.get('name') == 'Manuf Link'
              and field.get('value') == field.get('sourceUrl') == attachment['pageUrl']
              and field.get('sourceSha256') == attachment['pageSha256']]
    if len(fields) != 1:
        raise ValueError(ERROR)
    try:
        page = resolve_retained_document(root, fields[0])
        if (page.sha256 != attachment['pageSha256'] or page.final_url != attachment['pageUrl']
                or page.content_type.split(';', 1)[0].strip().lower() not in {'text/html', 'application/xhtml+xml'}):
            raise ValueError(ERROR)
        encoding = re.search(r'(?:^|;)\s*charset\s*=\s*([^;\s]+)', page.content_type, re.I)
        decoded, gaps = _decode(page.body, encoding[1].strip('"\'') if encoding else None)
        if gaps['losses']:
            raise ValueError(ERROR)
        dom = _DOM(decoded, HtmlExtractionOptions.from_value(None), boundary_text=True)
        dom.feed(decoded)
        dom.close()
        dom.finish()
    except (ArchiveIntegrityError, OSError, TypeError, ValueError, RecursionError) as exc:
        raise ValueError(ERROR) from exc
    identities = [node for node in dom.nodes if node.attrs.get('itemprop') == 'productID' and not node.hidden]
    if len(identities) != 1 or dom.text(identities[0].index).strip() != row['partNumber']:
        raise ValueError(ERROR)
    matches = 0
    for node in dom.nodes:
        if node.tag != 'a' or node.attrs.get('href') != attachment['href'] or node.hidden:
            continue
        parent = node.parent
        in_documents = False
        while parent is not None:
            ancestor = dom.nodes[parent]
            if ancestor.hidden or ancestor.tag in {'nav', 'header', 'footer', 'aside', 'template'}:
                break
            in_documents |= ('item-documents' in ancestor.attrs.get('class', '').split()
                             or ancestor.attrs.get('id') == 'tab-documents')
            parent = ancestor.parent
        else:
            matches += int(in_documents)
    if matches != 1:
        raise ValueError(ERROR)


def _page(document, index):
    if type(index) is not int or not 1 <= index <= len(document):
        raise ValueError(ERROR)
    return document[index-1]


def _anchor(document, anchor):
    if (not isinstance(anchor, dict) or set(anchor) != {'page', 'charRange', 'quote'}
            or not isinstance(anchor['charRange'], list) or len(anchor['charRange']) != 2
            or any(type(offset) is not int for offset in anchor['charRange'])
            or not isinstance(anchor['quote'], str) or not 1 <= len(anchor['quote']) <= 4000):
        raise ValueError(ERROR)
    text = _page(document, anchor['page']).get_text()
    start, end = anchor['charRange']
    if not 0 <= start < end <= len(text) or text[start:end] != anchor['quote']:
        raise ValueError(ERROR)
    return (anchor['page'], start), (anchor['page'], end)


def _visual(document, scope):
    page = _page(document, scope['page'])
    region = scope['region']
    if (not isinstance(region, list) or len(region) != 4 or any(type(p) is not int for p in region)
            or page.rect.width * page.rect.height * (_RENDER_DPI / 72) ** 2 > 12_000_000):
        raise ValueError(ERROR)
    image = page.get_pixmap(dpi=_RENDER_DPI, alpha=False)
    x0, y0, x1, y1 = region
    if (not 0 <= x0 < x1 <= image.width or not 0 <= y0 < y1 <= image.height
            or sha256(image.tobytes('png')).hexdigest() != scope['renderSha256']):
        raise ValueError(ERROR)


def verify_scope(row, root, asset, body, proof):
    from product_mvp.evidence.pdf_read_scope import open_pdf

    scope = proof['scope']
    rule = scope.get('rule')
    if rule not in _RULES or set(scope) != {'rule', 'attachment'} | _RULES[rule]:
        raise ValueError(ERROR)
    _attached(row, root, asset, scope['attachment'])
    with open_pdf(body) as document:
        if rule == DOCUMENT_VISUAL:
            _visual(document, scope)
            return
        anchor = scope['anchor']
        start, anchor_end = _anchor(document, anchor)
        part = re.escape(row['partNumber'])
        if not re.search(rf'(?<![\w-]){part}(?![\w-])', anchor['quote']):
            raise ValueError(ERROR)
        if rule == DOCUMENT_TEXT:
            text = _page(document, start[0]).get_text()
            line_start = text.rfind('\n', 0, start[1]) + 1
            line_end = text.find('\n', anchor_end[1])
            line_end = len(text) if line_end < 0 else line_end
            if (text[line_start:start[1]].strip() or text[anchor_end[1]:line_end].strip()
                    or re.search(rf'(?<![\w-]){part}\s+SERIES\b', anchor['quote'], re.I)):
                raise ValueError(ERROR)
            return
        boundary = scope['endAnchor']
        end, _ = _anchor(document, boundary)
        claim_start, claim_end = ((proof['page'], offset) for offset in proof['charRange'])
        if not anchor_end <= claim_start < claim_end <= end or not start < end:
            raise ValueError(ERROR)
        headings = [(page, m.start(), m.group()) for page in range(start[0], end[0] + 1)
                    for m in _HEADING.finditer(_page(document, page).get_text())
                    if start <= (page, m.start()) <= end]
        if headings != [(*start, anchor['quote']), (*end, boundary['quote'])]:
            raise ValueError(ERROR)

