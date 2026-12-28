"""Verify a reviewed excerpt on one retained PDF page."""

READER_VERSION = '1.28.0'
LOCATOR_KEYS = {'page', 'charRange', 'quote'}


def verify_pdf_quote(root, asset, locator, *, normalize_whitespace=True):
    import fitz
    from product_mvp.evidence.media import asset_body
    from product_mvp.evidence.pdf_read_scope import open_pdf

    page = locator.get('page')
    interval = locator.get('charRange')
    quote = locator.get('quote')
    if (fitz.VersionBind != READER_VERSION or type(page) is not int or page < 1
            or not isinstance(interval, list) or len(interval) != 2
            or any(type(offset) is not int for offset in interval)
            or not isinstance(quote, str) or not 1 <= len(quote) <= 4000):
        raise ValueError('OWNER_SPEC_PDF_LOCATOR_INVALID')
    start, end = interval
    if start < 0 or end - start != len(quote):
        raise ValueError('OWNER_SPEC_PDF_LOCATOR_INVALID')
    try:
        body = asset_body(root, {**asset, 'kind': 'pdf'})
        with open_pdf(body) as document:
            if document.needs_pass or page > len(document):
                raise ValueError('OWNER_SPEC_PDF_PAGE_UNAVAILABLE')
            text = document[page - 1].get_text()
            if normalize_whitespace:
                text = ' '.join(text.split())
    except (OSError, RuntimeError) as error:
        raise ValueError('OWNER_SPEC_PDF_UNAVAILABLE') from error
    if text[start:end] != quote:
        raise ValueError('OWNER_SPEC_PDF_QUOTE_CHANGED')
    return body, text
