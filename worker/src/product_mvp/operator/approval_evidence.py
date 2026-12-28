"""Retained inputs selected by the server's approval proof."""
from product_mvp.evidence.media import asset_body
from product_mvp.evidence.retained import resolve_retained_document


SOURCE_METHODS = frozenset({
    'FINAL_SOURCE', 'FINAL_SOURCE_AL', 'FINAL_TEXT', 'FINAL_AI_TEXT', 'FINAL_MEDIA',
    'FINAL_PHYSICAL', 'FINAL_SPECIFICATION', 'FINAL_OWNER_PDF_DESCRIPTION',
    'FINAL_AL30_RETAINED_MEDIA', 'FINAL_DELEGATED_WEIGHT', 'FINAL_CORRECTION', 'AUTOMATIC_FIELD',
})
NON_SOURCE_METHODS = frozenset({
    'FINAL_BRAND', 'FINAL_TAXONOMY', 'FINAL_ESTIMATE', 'FINAL_OWNER_DEFAULT_UOM',
    'FINAL_OWNER_MISSING_PHOTO', 'FINAL_MISSING_PHOTO', 'FINAL_EMPTY',
    'EMPTY_NO_ACCEPTED_SOURCE', 'VALUE_NOT_CONFIRMED', 'OPTIONAL_NO_DATA', 'FINAL_NAME_ONLY_DESCRIPTION',
})


def identity_source(connection, report, row):
    if not report.get('adapterRunId'):
        source = row['identityCapture']
        if source.get('sourceSha256') != row.get('sourceSha256'):
            raise ValueError('Identity capture SHA changed')
        return source
    record = connection.execute("""
        SELECT s.source_url, s.content_sha256,
               jsonb_build_object('sourceUrl', s.source_url, 'httpStatus', s.http_status,
                   'mimeType', s.mime_type, 'sourceTier', s.source_tier,
                   'archiveManifest', s.metadata->>'archiveManifest')
        FROM candidate_identity_decisions d
        JOIN adapter_row_runs rr ON rr.id=d.adapter_row_run_id
        JOIN source_snapshots s ON s.id=d.source_snapshot_id
        WHERE rr.id=%s AND rr.adapter_run_id=%s AND d.decision='APPROVED'
        ORDER BY d.id DESC LIMIT 1
        """, (int(row['rowId'].removeprefix('runtime-row-')), report['adapterRunId'])).fetchone()
    if not record or record[1] != row.get('sourceSha256'):
        raise ValueError('Identity capture missing or changed')
    return dict(sourceUrl=record[0], sourceSha256=record[1], sourceCapture=record[2])


def read_asset(root, asset):
    mime = asset['mimeType']
    if not isinstance(mime, str):
        raise ValueError('Retained asset MIME is missing')
    mime = mime.split(';', 1)[0].strip().lower()
    asset_body(root, {**asset, 'kind': 'image' if mime.startswith('image/') else 'document',
                      'mimeType': mime})


def physical_inputs(row, proof, label):
    from product_mvp.fields.measurements.physical import build_reviewed_measurements

    result = build_reviewed_measurements(row, proof['sources'], identity_approved=True)
    if result['bundleSha256'] != proof['physicalBundleSha256']:
        raise ValueError('Physical input bundle changed')
    if label == 'Weight':
        decision = result['weightDecision']
        observed = result['proofs'].get('weight')
        if observed and 'reconciliation' not in decision:
            # The preview uses its preferred direct observation before the
            # weight fallback decision can supply a value.
            preferred = min(observed, key=lambda candidate: (candidate['weightBasis'] != 'EXPLICIT_NET',
                            len(candidate['quantity']['value']), candidate['evidenceId']))
            ids = {preferred['evidenceId']}
        else:
            ids = set(decision['inputEvidenceIds'])
    else:
        ids = {claims[0]['evidenceId'] for axis, claims in result['proofs'].items()
               if axis != 'weight'}
        for key in ('inputEvidenceIds', 'shapeEvidenceIds', 'typeEvidenceIds'):
            ids.update((result['derivation'] or {}).get(key, ()))
    bundle = result['bundle']
    available = (*bundle['sources'], *bundle['assets'], *(bundle.get('unitOfMeasure') or {}).get('sources', ()))
    inputs = [source for source in available if source.get('evidenceId') in ids]
    if not ids or {source['evidenceId'] for source in inputs} != ids:
        raise ValueError('Physical input is unavailable')
    return inputs


def read_reference(root, source, row):
    capture = source.get('sourceCapture')
    if capture is not None:
        resolve_retained_document(root, source)
        return
    if all(source.get(k) is not None for k in ('sha256', 'mimeType', 'filename', 'byteSize')):
        read_asset(root, source)
        return
    url = source.get('sourceUrl') or source.get('url')
    sha = source.get('sourceSha256') or source.get('sha256')
    if not url or not sha:
        raise ValueError('Retained reference is missing')
    if 'captureRef' in source:
        resolve_retained_document(root, dict(sourceUrl=url, sourceSha256=sha, sourceCapture=dict(
            sourceTier='OFFICIAL', httpStatus=200, sourceUrl=url,
            mimeType=source['captureMediaType'], archiveManifest=source['captureRef'])))
        return
    pins = {}
    for field in row.get('fields', ()):
        capture = field.get('sourceCapture') or {}
        if (field.get('sourceUrl'), field.get('sourceSha256')) == (url, sha) and capture.get('archiveManifest'):
            pins[('capture', capture['archiveManifest'])] = field
    for asset in row.get('assets', ()):
        if (asset.get('sourceUrl'), asset.get('sha256')) == (url, sha):
            pins[('asset', asset.get('mimeType'), asset.get('filename'), asset.get('byteSize'))] = asset
    if len(pins) != 1:
        raise ValueError('Retained reference is missing or ambiguous on the current row')
    read_reference(root, next(iter(pins.values())), {})


def explicit_references(value):
    """Walk server-owned proof material that explicitly pins retained inputs."""
    if isinstance(value, dict):
        if (value.get('sourceCapture') is not None or 'captureRef' in value
                or (value.get('sourceUrl') or value.get('url')) and (value.get('sourceSha256') or value.get('sha256'))):
            yield value
        else:
            for key, item in value.items():
                if key in {'sources', 'estimateRetainedSources'}:
                    if not isinstance(item, (tuple, list)):
                        raise ValueError('Malformed retained reference list')
                    yield from item
                elif key not in {'sourceBinding', 'contextSha256', 'draftTransformation'}:
                    yield from explicit_references(item)
    elif isinstance(value, (tuple, list)):
        for item in value:
            yield from explicit_references(item)


def read_accessories(root, row, source_policy):
    from product_mvp.fields.accessories.resolver import verify_captures

    verified = row.get('accessoriesVerifiedCaptures')
    if not verified or verify_captures(row, source_policy, root) != verified:
        raise ValueError('Accessories retained captures changed')


def read_final(root, row, field, *, identity=None, source_policy=None):
    proof = field['finalProof']
    method = proof['method']
    if method == 'FINAL_ACCESSORIES':
        read_accessories(root, row, source_policy)
        return
    if method not in SOURCE_METHODS | NON_SOURCE_METHODS:
        raise ValueError('Unknown approval proof route')
    if method == 'AUTOMATIC_FIELD' and proof.get('emptyReason') == 'ABSENT_IN_COMPLETED_EXACT_CAPTURE':
        if identity is None:
            raise ValueError('Empty automatic proof requires exact identity')
        read_reference(root, identity(), row)
        return
    if method in NON_SOURCE_METHODS:
        references = list(explicit_references(proof))
    elif proof.get('physicalMeasurement'):
        references = physical_inputs(row, proof, field['name'])
    else:
        references = proof.get('sources') or ()
    if (not isinstance(references, (tuple, list)) or not all(isinstance(ref, dict) for ref in references)
            or method in SOURCE_METHODS and not references):
        raise ValueError('Source-backed approval requires a retained reference')
    # Multiple semantic inputs can come from the same retained object.
    from product_mvp.operator.source_binding import digest
    seen = set()
    for source in references:
        key = digest([source.get('sourceCapture'), source.get('sourceUrl') or source.get('url'),
                      source.get('sourceSha256') or source.get('sha256'), source.get('captureRef'),
                      source.get('captureMediaType'), source.get('mimeType'), source.get('filename'),
                      source.get('byteSize')])
        if key not in seen:
            read_reference(root, source, row)
            seen.add(key)
