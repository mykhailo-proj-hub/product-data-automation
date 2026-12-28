"""Owner-installation-only SQL/blob proof and HTML reconstruction. No writers."""
from .. import contracts as c
from ..blobs import BlobError
from ..html_extract import html_extract
from ..html_causal_policy import VERSION as CAUSAL_VERSION
from .capture_provenance import retained_capture
from .passport import build_passport
from .profile_shape import invalid
from .compact_robots import compact_passport


def rebuild(origin, captures):
    for capture in captures:
        extracted = html_extract(capture['body'], {'sha256': capture['sourceSha256'],
            'sourceUrl': capture['url']}, 'SEARCH_PROFILE_BYTE_REVIEW_V1', causal_policy=CAUSAL_VERSION)
        if extracted.get('pageSignals'):
            invalid()
    body = build_passport(origin, captures)
    form = body.get('urlForm')
    if body['state'] == 'PROPOSED' and (not form or form.get('state') != 'CONFIRMED'):
        from .static_get import prove
        body = prove(body, captures)
    if (body['state'] != 'PROPOSED' or (not form or form.get('state') != 'CONFIRMED')
            and not any(item.get('state') == 'CONFIRMED' for item in body['searchForms'])):
        c.fail('INVALID_INSTALLED_SEARCH_PASSPORT', 'Retained HTML does not prove one canonical URL form.', proofReason='NO_PROVEN_ROUTE')
    return compact_passport(body)


def require_retained_provenance(connection, project_id, registry, *, blob_store):
    try:
        for host, entry in registry['entries'].items():
            captures = [retained_capture(connection, project_id, capture, blob_store) for capture in entry['captures']]
            if rebuild('https://' + host, captures) != entry['passport']:
                invalid()
    except (KeyError, TypeError, ValueError, AttributeError, OSError, BlobError) as error:
        if isinstance(error, c.CollectionError) and error.code == 'INVALID_INSTALLED_SEARCH_PASSPORT':
            raise
        invalid()
