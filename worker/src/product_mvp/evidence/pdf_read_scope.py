"""Reuse parsing only for byte-identical PDFs in the current read operation."""
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from hashlib import sha256

import fitz


_PDF_MEMO = ContextVar('retained_pdf_read_memo', default=None)
_MAX_MEMO_BYTES = 64 * 1024 * 1024
_MAX_MEMO_DOCUMENTS = 32


class _ReadMemo:
    def __init__(self, resources):
        self.resources = resources
        self.hashes = {}
        self.parsed = {}
        self.body_bytes = 0


@contextmanager
def pdf_read_scope():
    if _PDF_MEMO.get() is not None:
        yield
        return
    with ExitStack() as resources:
        token = _PDF_MEMO.set(_ReadMemo(resources))
        try:
            yield
        finally:
            _PDF_MEMO.reset(token)


def pdf_sha256(body):
    memo = _PDF_MEMO.get()
    if memo is None:
        return sha256(body).hexdigest()
    # bytes keys require full byte equality. A claimed SHA is never a memo key.
    known = memo.hashes.get(body)
    if known is not None:
        return known
    digest = sha256(body).hexdigest()
    if (len(memo.hashes) < _MAX_MEMO_DOCUMENTS
            and memo.body_bytes + len(body) <= _MAX_MEMO_BYTES):
        memo.hashes[body] = digest
        memo.body_bytes += len(body)
    return digest


def parsed_pdf_value(body, version, compute, *, uncached=None):
    fallback = compute if uncached is None else uncached
    memo = _PDF_MEMO.get()
    if memo is None:
        return fallback()
    digest = pdf_sha256(body)
    if body not in memo.hashes:
        return fallback()
    key = (body, digest, fitz.VersionBind, version)
    if key not in memo.parsed:
        memo.parsed[key] = compute()
    return memo.parsed[key]


@contextmanager
def open_pdf(body):
    memo = _PDF_MEMO.get()
    if memo is not None:
        pdf_sha256(body)
        if body in memo.hashes:
            yield parsed_pdf_value(body, 'MUPDF_OPEN_V1', lambda: memo.resources.enter_context(
                fitz.open(stream=body, filetype='pdf')))
            return
    with fitz.open(stream=body, filetype='pdf') as document:
        yield document
