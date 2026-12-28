"""Revision-bound, read-only retained source display beside an operator fact."""
from __future__ import annotations

from html.parser import HTMLParser
import json
import math
import re
from typing import Any, Callable
from urllib.parse import quote

import fitz
from fastapi import APIRouter, Depends, HTTPException, Query, Response

from product_mvp.evidence.archive import ArchiveIntegrityError
from product_mvp.evidence.retained import resolve_retained_document
from product_mvp.operator.store import OperatorStoreError

_HASH = re.compile(r'[0-9a-f]{64}\Z')
_HEADERS = {'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff',
            'Content-Security-Policy': "sandbox; default-src 'none'"}
_MAX_PAGES = 500
_MAX_PAGE_SIDE = 10000
_MAX_TEXT = 100000


class _PlainHTML(HTMLParser):
    """Extract text; active markup is never sent to the browser as HTML."""
    blocked = {'script', 'style', 'svg', 'template', 'noscript', 'iframe', 'object'}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden = []
        self.parts = []
        self.size = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.blocked:
            self.hidden.append(tag)
        elif not self.hidden and tag in {'p', 'div', 'br', 'tr', 'li', 'h1', 'h2', 'h3'}:
            self.handle_data('\n')
        elif not self.hidden and tag in {'td', 'th'}:
            self.handle_data(' | ')

    def handle_endtag(self, tag):
        if self.hidden and tag == self.hidden[-1]:
            self.hidden.pop()

    def handle_data(self, data):
        if not self.hidden and self.size < _MAX_TEXT:
            data = data[:_MAX_TEXT - self.size]
            self.parts.append(data)
            self.size += len(data)


def _html_text(body):
    parser = _PlainHTML()
    # Input is bounded by the archive byte limit; output is separately bounded.
    parser.feed(body.decode('utf-8', errors='replace'))
    return '\n'.join(' '.join(line.split()) for line in ''.join(parser.parts).splitlines() if line.strip())


def _locator(source):
    text = str(source.get('method') or '') + ' ' + str(source.get('excerpt') or '')
    result = {}
    for key in ('page', 'table', 'row', 'column'):
        values = set(re.findall(r'\b' + key + r'=(\d{1,6})(?=[;:\s]|$)', text))
        if len(values) == 1 and int(next(iter(values))) > 0:
            result[key] = int(next(iter(values)))
    return result


def _value(source):
    value = source.get('value')
    if isinstance(value, dict):
        value = value.get('value')
    return ' '.join(str(value or '').split())


def _complete_text_match(page, rect, value):
    """A search rectangle must contain whole retained words, never substrings.

    PyMuPDF's search_for intentionally also finds 125 inside 1125. Tie the
    candidate back to the page's word coordinates before calling it evidence.
    Punctuation/line wrapping that cannot be mapped completely is conservative:
    the source remains visible without a claimed highlight.
    """
    words = []
    outer = fitz.Rect(rect) + (-.25, -.25, .25, .25)
    for word in page.get_text('words'):
        bounds = fitz.Rect(word[:4])
        overlap = bounds & rect
        if overlap.width <= .25 or overlap.height <= .25:
            continue
        if not outer.contains(bounds):
            return False
        words.append(word[4])
    return ' '.join(words).casefold() == value.casefold()


def _highlight(page, source, locator, page_number):
    """Use a checked table cell, then a unique literal retained value match."""
    value = _value(source)
    # Searching an absent, huge or very short value would be misleading.
    if not 2 <= len(value) <= 2000:
        return [], 'unavailable'
    if locator.get('page') is not None and locator['page'] != page_number:
        return [], 'unavailable'
    if locator.get('page') == page_number and all(k in locator for k in ('table', 'row', 'column')):
        try:
            # Table detection on huge/complex pages is intentionally not attempted.
            if len(page.get_text('words')) <= 10000 and len(page.get_drawings()) <= 10000:
                tables = page.find_tables().tables
                table = tables[locator['table'] - 1]
                row, col = locator['row'] - 1, locator['column'] - 1
                extracted = table.extract()
                cell = table.rows[row].cells[col]
                if (cell and ' '.join(str(extracted[row][col] or '').split()) == value
                        and fitz.Rect(cell).is_valid and not fitz.Rect(cell).is_empty):
                    return [fitz.Rect(cell)], 'cell'
        except (IndexError, KeyError, ValueError, RuntimeError, AttributeError):
            pass
        # A retained table locator binds a particular row/cell. A value found
        # elsewhere on the page must not replace a failed coordinate check.
        return [], 'unavailable'
    matches = page.search_for(value, quads=False)
    if len(matches) == 1 and _complete_text_match(page, matches[0], value):
        return matches, 'text'
    return [], 'unavailable'


def _item_text(document, source):
    from product_mvp.collection.item_data import METHOD, evidence_text
    if not str(source.get('method') or '').startswith(METHOD + ':'):
        return None
    try:
        return evidence_text(document.body, source['method'])
    except (ValueError, KeyError, IndexError, TypeError):
        return None


def _pdf_page(document, source, requested_page):
    pdf = None
    try:
        pdf = fitz.open(stream=document.body, filetype='pdf')
        if pdf.needs_pass or not 1 <= pdf.page_count <= _MAX_PAGES:
            pdf.close()
            raise HTTPException(415, 'This retained PDF cannot be previewed safely')
        locator = _locator(source)
        number = requested_page if requested_page is not None else locator.get('page', 1)
        if not 1 <= number <= pdf.page_count:
            pdf.close()
            raise HTTPException(422, 'Page is outside this retained PDF')
        page = pdf[number - 1]
        rect = page.rect
        if (not all(math.isfinite(v) for v in (rect.width, rect.height))
                or min(rect.width, rect.height) <= 0 or max(rect.width, rect.height) > _MAX_PAGE_SIDE):
            pdf.close()
            raise HTTPException(415, 'This PDF page is too large to preview safely')
        highlights, status = _highlight(page, source, locator, number)
        return pdf, page, number, highlights, status, locator
    except HTTPException:
        raise
    except (ValueError, RuntimeError, fitz.FileDataError):
        if pdf is not None:
            pdf.close()
        raise HTTPException(415, 'This retained PDF cannot be previewed') from None


def create_operator_evidence_preview_router(settings_provider: Callable,
                                           store_provider: Callable[[], Any], *, security) -> APIRouter:
    router = APIRouter(dependencies=[Depends(security.require_read)])

    def resolve(run_id, evidence_ref, revision):
        if not _HASH.fullmatch(evidence_ref):
            raise HTTPException(404, 'Evidence not found')
        try:
            report = store_provider().read_run(run_id)
        except OperatorStoreError:
            raise HTTPException(404, 'Run not found') from None
        except Exception:
            raise HTTPException(503, 'Review database unavailable') from None
        if report.get('reviewRevision') != revision:
            raise HTTPException(409, 'Evidence changed; reload the review')
        found = []
        options = report.get('correctionEvidenceOptions', {})
        for row in report.get('rows', []):
            for source in options.get(row.get('rowId'), []):
                if source.get('ref') == evidence_ref:
                    found.append((row['rowId'], source))
        if len(found) != 1:
            raise HTTPException(404, 'Evidence not found')
        row_id, source = found[0]
        try:
            document = resolve_retained_document(settings_provider().storage_root, source)
        except (ArchiveIntegrityError, OSError, KeyError, TypeError, ValueError):
            raise HTTPException(409, 'Archived source unavailable or changed; preview blocked') from None
        return row_id, source, document

    @router.get('/v1/operator/runs/{run_id}/evidence/{evidence_ref}', include_in_schema=False)
    def metadata(run_id: str, evidence_ref: str, revision: str = Query(pattern=r'^[0-9a-f]{64}$'),
                 page: int | None = Query(default=None, ge=1, le=_MAX_PAGES)):
        row_id, source, document = resolve(run_id, evidence_ref, revision)
        mime = document.content_type.split(';', 1)[0].strip().lower()
        locator, number, count, status = _locator(source), None, None, 'unavailable'
        if mime == 'application/pdf':
            pdf, _, number, _, status, locator = _pdf_page(document, source, page)
            count = pdf.page_count
            pdf.close()
        elif page is not None:
            raise HTTPException(422, 'Page selection requires a PDF')
        labels = {'page': 'Сторінка', 'table': 'таблиця', 'row': 'рядок', 'column': 'стовпець'}
        human = ', '.join(f'{labels[k]} {v}' for k, v in locator.items()) or 'Збережений уривок джерела'
        base = f'/v1/operator/runs/{quote(run_id, safe="")}/evidence/{evidence_ref}'
        query = f'?revision={revision}' + (f'&page={number}' if number is not None else '')
        return Response(content=json.dumps({
            'evidenceRef': evidence_ref, 'rowId': row_id, 'sourceUrl': document.final_url,
            'sourceSha256': document.sha256, 'mimeType': mime,
            'excerpt': str(source.get('excerpt') or '')[:_MAX_TEXT], 'humanLocator': human,
            'page': number, 'totalPages': count, 'highlightStatus': status,
            'previewSupported': mime in {'application/pdf', 'text/html', 'text/plain'} or _item_text(document, source) is not None,
            'previewUrl': base + '/preview' + query,
            'fileUrl': base + '/file?revision=' + revision if mime == 'application/pdf' else None,
        }, ensure_ascii=False), media_type='application/json', headers=_HEADERS)

    @router.get('/v1/operator/runs/{run_id}/evidence/{evidence_ref}/preview', include_in_schema=False)
    def preview(run_id: str, evidence_ref: str, revision: str = Query(pattern=r'^[0-9a-f]{64}$'),
                page: int | None = Query(default=None, ge=1, le=_MAX_PAGES)):
        _, source, document = resolve(run_id, evidence_ref, revision)
        mime = document.content_type.split(';', 1)[0].strip().lower()
        if mime == 'application/pdf':
            pdf, selected, number, highlights, status, _ = _pdf_page(document, source, page)
            try:
                for rect in highlights:
                    annotation = selected.add_rect_annot(rect)
                    annotation.set_colors(stroke=(1, .6, 0), fill=(1, .9, 0))
                    annotation.set_opacity(.28)
                    annotation.update()
                scale = min(2, 1600 / selected.rect.width, 2200 / selected.rect.height)
                body = selected.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False).tobytes('png')
                return Response(body, media_type='image/png', headers={**_HEADERS,
                    'X-Evidence-Page': str(number), 'X-Evidence-Total-Pages': str(pdf.page_count),
                    'X-Evidence-Highlight': status})
            finally:
                pdf.close()
        if page is not None:
            raise HTTPException(422, 'Page selection requires a PDF')
        if mime in {'text/html', 'text/plain'}:
            text = _html_text(document.body) if mime == 'text/html' else document.body.decode('utf-8', errors='replace')[:_MAX_TEXT]
            return Response(text, media_type='text/plain', headers={**_HEADERS, 'X-Evidence-Highlight': 'unavailable'})
        if (text := _item_text(document, source)) is not None:
            return Response(text[:_MAX_TEXT], media_type='text/plain', headers={**_HEADERS, 'X-Evidence-Highlight': 'unavailable'})
        raise HTTPException(415, 'This retained source type has no safe preview')

    @router.get('/v1/operator/runs/{run_id}/evidence/{evidence_ref}/file', include_in_schema=False)
    def file(run_id: str, evidence_ref: str, revision: str = Query(pattern=r'^[0-9a-f]{64}$')):
        _, _, document = resolve(run_id, evidence_ref, revision)
        if document.content_type.split(';', 1)[0].strip().lower() != 'application/pdf' or not document.body.startswith(b'%PDF-'):
            raise HTTPException(415, 'Only retained PDF originals can be downloaded')
        return Response(document.body, media_type='application/pdf', headers={**_HEADERS,
            'Content-Disposition': f'attachment; filename="source-{document.sha256[:12]}.pdf"'})

    return router
