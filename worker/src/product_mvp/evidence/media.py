"""Read and validate archived media for review and export."""
from pathlib import Path
from product_mvp.adapter_contract import AssetKind
from product_mvp.evidence.validation import validate_asset_bytes
from product_mvp.fields.value_format import ExportBlocked, SHA

MAX_ASSET = 50 * 1024 * 1024


def _read_webp(body):
    """PyMuPDF does not know WEBP; the photo preparation reads it with Pillow under the same limit."""
    import io
    from PIL import Image
    from product_mvp.evidence.images import MAX_PIXELS
    with Image.open(io.BytesIO(body), formats=['WEBP']) as image:
        if image.width * image.height > MAX_PIXELS:
            raise ValueError('IMAGE_PIXEL_LIMIT')
        image.load()


def asset_body(storage_root, asset):
    sha = asset['sha256']
    if not SHA.fullmatch(sha):
        raise ExportBlocked('INVALID_MEDIA_HASH')
    # Known content-addressed collectors only; never read a path supplied in a cell.
    root = Path(storage_root).resolve()
    locations = [root / base / 'blobs' / sha[:2] / (sha + '.bin')
                 for base in ('media/merrill-runtime', 'raw/fallback')]
    found = [p for p in locations if p.is_file()]
    if not found:
        raise ExportBlocked('MEDIA_FILE_MISSING')
    path = found[0]
    if not path.resolve().is_relative_to(root) or any(p.is_symlink() for p in (path, *path.parents) if p != root.parent):
        raise ExportBlocked('MEDIA_PATH_ESCAPE')
    if path.stat().st_size > MAX_ASSET:
        raise ExportBlocked('MEDIA_SIZE_LIMIT')
    body = path.read_bytes()
    checked = validate_asset_bytes(kind=AssetKind.IMAGE if asset['kind'] == 'image' else AssetKind.DOCUMENT,
                                  filename=asset['filename'], body=body, content_type=asset['mimeType'])
    if checked.status != 'VALID' or checked.sha256 != sha or len(body) != asset['byteSize']:
        raise ExportBlocked('MEDIA_BYTES_CHANGED_OR_INVALID')
    if asset['kind'] == 'image':
        import fitz
        try:
            if checked.detected_mime_type == 'image/webp':
                _read_webp(body)
            else:
                fitz.Pixmap(body)  # Decode the whole image, not just the signature.
        except Exception:
            raise ExportBlocked('IMAGE_DECODE_FAILED') from None
    return body
