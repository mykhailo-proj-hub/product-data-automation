"""Read a retained official capture from server-owned archive roots only."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import os
import re

from product_mvp.adapter_contract import SourceDocument
from product_mvp.evidence.archive import ArchiveIntegrityError, SourceArchive

MAX_RETAINED_BYTES = 32 * 1024 * 1024
ARCHIVE_STORES = ('raw/merrill-runtime', 'raw/merrill', 'raw/merrill-discovery',
                  'media/merrill-runtime')


_ARCHIVE_READS = ContextVar('resolved_retained_archive_roots', default=None)


@contextmanager
def retained_archive_read_scope():
    token = _ARCHIVE_READS.set({})
    try:
        yield
    finally:
        _ARCHIVE_READS.reset(token)


def _read_archive(root, manifest):
    scope = _ARCHIVE_READS.get()
    # Only canonical POSIX roots can share resolution. Each read checks current
    # ancestors, the current leaf and fresh content, even after a prior success.
    if scope is None or os.name != 'posix':
        return SourceArchive(root).read(manifest, max_bytes=MAX_RETAINED_BYTES)
    root = root.absolute()
    archive = scope.get(root)
    if archive is None:
        archive = SourceArchive(root)
    document = archive.read(manifest, max_bytes=MAX_RETAINED_BYTES)
    if archive.root == root:
        scope[root] = archive
    return document


def resolve_retained_document(storage_root: Path, source: dict) -> SourceDocument:
    """Recheck capture identity and bytes. This never fetches or writes anything.

    ``source`` must already be selected from the current server evidence options;
    this helper verifies its retained capture, not product applicability/policy.
    ``archiveStore`` is deliberately ignored, including for server snapshots.
    """
    capture = source.get('sourceCapture') or {}
    if (not isinstance(capture, dict) or capture.get('sourceTier') != 'OFFICIAL'
            or type(capture.get('httpStatus')) is not int or capture['httpStatus'] != 200
            or capture.get('sourceUrl') != source.get('sourceUrl')
            or not re.fullmatch(r'[0-9a-f]{64}', str(source.get('sourceSha256') or ''))):
        raise ArchiveIntegrityError('Retained source identity is unavailable')
    expected_mime = str(capture.get('mimeType') or '').split(';', 1)[0].strip().lower()
    if not expected_mime:
        raise ArchiveIntegrityError('Retained source MIME is unavailable')
    for store in ARCHIVE_STORES:
        try:
            document = _read_archive(Path(storage_root) / store, capture.get('archiveManifest', ''))
        except (OSError, ValueError, TypeError, KeyError, ArchiveIntegrityError):
            continue
        if (document.sha256 == source['sourceSha256']
                and document.final_url == source['sourceUrl']
                and type(document.status_code) is int and document.status_code == 200
                and isinstance(document.content_type, str)
                and document.content_type.split(';', 1)[0].strip().lower() == expected_mime):
            return document
    raise ArchiveIntegrityError('Retained source is unavailable or changed')
