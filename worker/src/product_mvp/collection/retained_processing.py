"""Installation authority and existing M03 PROCESS entry point."""
from contextlib import contextmanager

from . import retained_processing_core as _core
from .production_store import ProductionCollectionStore
from .retained_processing_core import (
    DECISION, FORMAT, LIVE02, MANIFESTS, REVOCATION, VALIDITY, _capture_ref, _load,
    document_authority_lock_key, install, require_current, revoke,
)


@contextmanager
def open_capture(connection, blobs, project, authorization_ref, capture_ref, *, action):
    if action != 'PROCESS':
        _core.c.fail('RETAINED_PROCESSING_NETWORK_FORBIDDEN', 'Retained authority only authorizes local processing.', 403)
    with _core.open_capture(connection, blobs, project, authorization_ref, capture_ref,
                            action=action, store=ProductionCollectionStore('')) as stream:
        yield stream
