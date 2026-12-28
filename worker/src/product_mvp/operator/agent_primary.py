"""Check the supplier's primary photo when its filename identifies the model."""
import re


def require_model_image(item, target, row, source):
    """The independent visual check is procedural. Bind its result to both original hashes."""
    asset = target['value']
    proof = item.get('evidence') or {}
    if (item.get('skillVersion') != '3.6' or item.get('checker') != 'AGREE'
            or item.get('reasonCode') != 'EXACT_MODEL_PRIMARY_IMAGE' or item.get('verdict') != 'APPROVE'
            or item.get('rowId') != target['rowId'] or row['rowId'] != target['rowId']
            or row['identityStatus'] != 'EXACT' or not row['partNumber']
            or row['partNumber'] != item.get('partNumber')
            or [a for a in row['assets'] if a.get('role') == 'PRIMARY_IMAGE'] != [asset]
            or not isinstance(proof, dict) or not str(proof.get('locator') or '').strip()
            or not str(proof.get('quote') or '').strip()
            or proof.get('sourceUrl') != source['sourceUrl']
            or proof.get('sourceSha256') != source['sourceSha256']
            or source['sourceSha256'] != row['sourceSha256']
            or proof.get('blobSha256') != asset['sha256']
            or proof.get('assetUrl') != asset['sourceUrl']):
        raise ValueError('MODEL_PRIMARY_EVIDENCE_REQUIRED')
    stem = str(asset['filename']).rsplit('.', 1)[0].casefold()
    model = ''.join(ch for ch in proof['quote'].casefold() if ch.isalnum())
    pattern = r'[\W_]*'.join(re.escape(ch) for ch in model)
    part = r'(?<![^\W_])' + re.escape(row['partNumber'].casefold()) + r'(?![^\W_])'
    # Either filename match still requires the exact retained original in the importer.
    if not model or not (re.match(pattern + r'(?:$|[\W_])', stem) or re.search(part, stem)):
        raise ValueError('MODEL_PRIMARY_FILENAME_MISMATCH')


def model_original(item, target, base, *, gallery_fallback=False):
    """Reuse primary lineage from the exact retained item, including successor captures."""
    from .agent_gallery import gallery_parent

    asset = target['value']
    row = next(r for r in base['rows'] if r['rowId'] == target['rowId'])
    part = row['partNumber'].casefold().replace(' ', '')
    stem = asset['filename'].rsplit('.', 1)[0].casefold().replace(' ', '')
    if part and stem.startswith(part) and item.get('reasonCode') != 'EXACT_MODEL_PRIMARY_IMAGE':
        return False
    parent = gallery_parent(base, target['rowId'])
    if not parent or item['targetKey'] != parent[2]:
        raise ValueError('MODEL_PRIMARY_PARENT_REQUIRED')
    try:
        require_model_image(item, target, row, parent[1])
    except ValueError as error:
        if gallery_fallback and str(error) == 'MODEL_PRIMARY_FILENAME_MISMATCH':
            return 'PRODUCT_MEDIA'
        raise
    model = item['evidence']['quote']
    if not any(f.get('name') in ('Name','Model #') and f.get('sourceSha256') == row['sourceSha256']
               and f.get('claimScope') == 'EXACT_VARIANT' and model in str(f.get('value') or '')
               and model in str(f.get('excerpt') or '') for f in row['fields']):
        if gallery_fallback:
            return 'PRODUCT_MEDIA'
        raise ValueError('MODEL_PRIMARY_TITLE_REQUIRED')
    return True
