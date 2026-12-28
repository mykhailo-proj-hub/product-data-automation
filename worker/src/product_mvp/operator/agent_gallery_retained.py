"""Replay a gallery original from its current bridge package. No HTTP client."""
from pathlib import Path

from product_mvp.adapter_contract import AssetKind, ExtractionStatus
from product_mvp.collection.blobs import BlobStore
from product_mvp.collection.bridge_media import RetainedCaptureClient
from product_mvp.collection.extraction_bridge import package_to_extraction
from product_mvp.collection.media_lineage import consumed_media_parent
from product_mvp.collection.visible_label_replay import PRODUCT_MEDIA_METHOD
from product_mvp.evidence.images import MAX_BYTES
from product_mvp.evidence.media import asset_body
from product_mvp.operator.agent_gallery import gallery_parent
from product_mvp.operator.photo_look import placed
from product_mvp.runtime.bridge_run import _load_bridge_input, _selected_primary_capture


def _page(bridge_input, row, source, blobs, domains):
    request, snapshot, package, source_package = bridge_input
    bridge = row['bridge']
    rid = bridge['rowId']  # M01 row, distinct from the runtime selector
    rows = [r for r in request['rows'] if r['rowId'] == rid]
    if (not package or len(rows) != 1 or rows[0]['partText'] != row['partNumber']
            or rows[0]['sourceRow'] != row['sourceRow']
            or bridge['preparedTaskRef'] != package['content']['preparedTaskRef']
            or bridge['inputBindingsRef']['sha256'] != package['content']['inputBindingsRef']['sha256']
            or bridge['packageRef'] != {k: package[k] for k in ('packageId', 'revision', 'fingerprint')}):
        raise ValueError('GALLERY_PACKAGE_NOT_CURRENT')
    # The row belongs to the successor. Discovery and media still belong to its sealed parent.
    package = source_package
    state = snapshot['plans'][-1]['productDiscovery'][rid]
    primary = _selected_primary_capture(snapshot, package, rid, state.get('selected') or {})
    if state.get('outcome') != 'FOUND' or not primary:
        raise ValueError('GALLERY_SELECTED_CAPTURE_REQUIRED')
    args = dict(row_id=rid, primary_capture=primary, official_domains=domains, blob_store=blobs,
                access_domain=primary['accessDomain'])
    page = package_to_extraction(package, requested_part_number=row['partNumber'], **args)
    if (not page.identity or not page.identity.exact or 'HOLD:' in page.reason
            or page.status not in (ExtractionStatus.EXACT, ExtractionStatus.REVIEW)
            or not page.source_document or page.source_document.sha256 != source['sourceSha256']
            or page.source_document.final_url != source['sourceUrl']):
        raise ValueError('GALLERY_EXACT_SOURCE_REQUIRED')
    return RetainedCaptureClient(package=package, snapshot=snapshot, candidates=page.assets,
                                 max_asset_bytes=MAX_BYTES, **args)


def _original_candidate(candidates, asset):
    originals = [candidate for candidate in candidates if candidate.kind is AssetKind.IMAGE
                 and candidate.url == asset['sourceUrl']]
    if len(originals) != 1:
        raise ValueError('GALLERY_ORIGINAL_NOT_UNIQUE')
    return originals[0]


def require_originals(store, connection, base, keys, *, replay=None, product_media=()):
    """Only selected asset keys. Reuse one admitted read and one extraction per row."""
    root = getattr(store.settings, 'collection_storage_root', None)
    if not root or not Path(root).is_dir():
        raise ValueError('GALLERY_STORAGE_REQUIRED')
    if replay is not None and replay.base != (
            base['projectId'], base['runId'], base['adapterRunId'], base['reviewRevision']):
        raise ValueError('GALLERY_REVIEW_BINDING_CHANGED')
    blobs = BlobStore(root)
    domains = tuple(d for t in base['sourcePolicy']['tiers'] if t['enabled'] and t['tier'] == 'OFFICIAL'
                    for d in t['domains'])
    pages = {}
    current = None
    for key in keys:
        target = base['reviewTargets'][key]
        rid, asset = target['rowId'], target['value']
        if rid not in pages:
            row, source, _, _ = gallery_parent(base, rid)
            if replay is not None and replay.package_ref != row['bridge']['packageRef']:
                raise ValueError('GALLERY_REVIEW_BINDING_CHANGED')
            if current is None:
                task = row['bridge']['preparedTaskRef']['taskId']
                from product_mvp.operator.retained_project import gallery_source
                retained = gallery_source(connection, store.settings, base, blobs) if replay is None else None
                if retained is None:
                    _, request, snapshot, package = _load_bridge_input(
                        connection, base['projectId'], task, blobs, retained_read=replay)
                    current = request, snapshot, package, package
                else:
                    request, blobs = retained
                    package, snapshot = blobs.source
                    current = request, snapshot, blobs.successor, package
            pages[rid] = _page(current, row, source, blobs, domains)
        page = pages[rid]
        original = asset_body(store.reports.root.parent, {**asset, 'kind': 'image'})
        candidate = _original_candidate(page.candidates, asset)
        reason = getattr(candidate, 'review_reason', None)
        stored = asset.get('reviewReason')
        if (placed(reason) or placed(stored)) and reason != stored:  # It is what both passes looked for.
            raise ValueError('PHOTO_PLACE_CHANGED')
        # A photo offered by its place on the page has its own proof: this page and the look of both passes (ADR 0069).
        if key in product_media and not placed(reason) and (candidate.provenance.method != PRODUCT_MEDIA_METHOD or reason):
            raise ValueError('PRIMARY_PRODUCT_MEDIA_REQUIRED')
        work = page.matching_work(candidate)
        if len(work) != 1 or not consumed_media_parent(package=page.package, snapshot=page.snapshot,
                row_id=page.row_id, primary=page.primary, item=work[0], kind='IMAGE', url=candidate.url):
            raise ValueError('GALLERY_MEDIA_LINEAGE_REQUIRED')
        document = page.get(candidate.url, expected_mime_types=('image/*',))
        if document.final_url != asset['sourceUrl'] or document.body != original:
            raise ValueError('GALLERY_ORIGINAL_CHANGED')
