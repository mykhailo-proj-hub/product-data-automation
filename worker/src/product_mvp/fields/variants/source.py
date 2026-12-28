"""Frozen Merrill source verification shared by HTML and PDF variant producers."""
from __future__ import annotations

import hashlib
from datetime import datetime
from urllib.parse import urlsplit

from product_mvp.adapter_contract import SourceDocument


def verify_document(document):
    if not isinstance(document, SourceDocument):
        raise ValueError('SourceDocument required')
    if document.sha256 != hashlib.sha256(document.body).hexdigest():
        raise ValueError('Frozen source hash mismatch')
    for url in (document.requested_url, document.final_url):
        parsed = urlsplit(url)
        if (parsed.scheme != 'https' or parsed.hostname not in {'merrillmfg.com', 'www.merrillmfg.com'}
                or parsed.username or parsed.password or parsed.port not in (None, 443)):
            raise ValueError('Merrill profile requires allowlisted official HTTPS sources')
    if document.status_code != 200 or not document.fetched_at:
        raise ValueError('Successful dated source capture required')
    captured = datetime.fromisoformat(document.fetched_at)
    if captured.tzinfo is None or captured.utcoffset() is None:
        raise ValueError('Source capture timestamp requires a timezone')
