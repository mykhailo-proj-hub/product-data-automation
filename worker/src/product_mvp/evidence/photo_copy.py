"""A retouched copy of an approved photo (ADR 0071): what may differ from the original, and where the copy is kept.

The copy is made by an AI in the chat or by code. This module trusts neither: it rebuilds the photo from the
original, applies the declared whole-picture steps itself and compares every pixel outside the declared places.
"""
import hashlib
import io
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw

from product_mvp.evidence.images import ImageProcessingError, photo_hints, photo_pixels

VERSION = 'PHOTO_COPY_V1'
MIME = 'image/png'
SHADE = (214, 214, 214)
PAPER = 235  # Lighter than this is empty paper inside a line drawing.
MAX_COPY = 32 * 1024 * 1024  # The prepared table reads a retained file up to this size.


def _box(value, size):
    if (not isinstance(value, list) or len(value) != 4 or any(type(n) is not int for n in value)
            or not (0 <= value[0] < value[2] <= size[0] and 0 <= value[1] < value[3] <= size[1])):
        raise ImageProcessingError('PHOTO_COPY_BOX_INVALID')
    return tuple(value)


def _shaded(image):
    """Fill the closed parts of a line drawing; the paper around it stays white."""
    framed = Image.new('RGB', (image.width + 2, image.height + 2), 'white')
    framed.paste(image, (1, 1))
    paper = framed.convert('L').point(lambda v: 255 if v >= PAPER else 0)
    ImageDraw.floodfill(paper, (0, 0), 0)
    inside = paper.crop((1, 1, image.width + 1, image.height + 1))
    # Multiply keeps the grey edge of every line.
    grey = ImageChops.multiply(image, Image.new('RGB', image.size, SHADE))
    return Image.composite(grey, image, inside)


def checked_changes(changes):
    if not isinstance(changes, dict) or set(changes) - {'crop', 'shade', 'grayscale', 'regions'}:
        raise ImageProcessingError('PHOTO_COPY_CHANGES_INVALID')
    if any(changes[key] is not True for key in ('shade', 'grayscale') if key in changes):
        raise ImageProcessingError('PHOTO_COPY_CHANGES_INVALID')
    regions = changes.get('regions', [])
    if not isinstance(regions, list) or len(regions) > 40 or not changes:
        raise ImageProcessingError('PHOTO_COPY_CHANGES_INVALID')
    return {key: value for key, value in changes.items() if value != []}


def starting_picture(original, mime, changes):
    """The original after the steps the program makes itself, in this order: crop, shade, greyscale."""
    image = photo_pixels(original, mime)
    if 'crop' in changes:
        image = image.crop(_box(changes['crop'], image.size))
    if changes.get('shade'):
        image = _shaded(image)
    if changes.get('grayscale'):
        image = image.convert('L').convert('RGB')
    return image


def png(image):
    out = io.BytesIO()
    image.save(out, format='PNG', compress_level=6)
    return out.getvalue()


def _differs(first, second, more_than=0):
    """A mask of the pixels which are not the same."""
    parts = ImageChops.difference(first, second).split()
    return ImageChops.lighter(ImageChops.lighter(*parts[:2]), parts[2]).point(lambda v: 255 if v > more_than else 0)


def _share(mask):
    return mask.histogram()[255] / (mask.width * mask.height)


def _paper(image):
    """The usual colour along the edge: the makers' paper is often not quite white."""
    edge = Image.new('L', image.size, 255)
    edge.paste(0, (2, 2, image.width - 2, image.height - 2))
    return tuple(max(range(256), key=band.histogram(edge).__getitem__) for band in image.split())


def _drawn(image, paper):
    """A mask of everything which is not paper."""
    return _differs(image, Image.new('RGB', image.size, paper), 12)


def make_copy(original, mime, changes, edited=None):
    """The verified copy as PNG and the share of its pixels which really changed.

    ``edited`` is the picture returned by the chat; without it the program's own steps are the whole work.
    """
    changes = checked_changes(changes)
    cropped = starting_picture(original, mime, {key: value for key, value in changes.items() if key == 'crop'})
    if min(cropped.size) < 64:
        raise ImageProcessingError('PHOTO_COPY_TOO_SMALL')
    if changes.get('shade') and 'MAYBE_LINE_DRAWING' not in photo_hints(photo_pixels(original, mime)):
        raise ImageProcessingError('PHOTO_COPY_SHADES_ONLY_A_LINE_DRAWING')
    start = starting_picture(original, mime, changes)
    boxes = [_box(region, start.size) for region in changes.get('regions', [])]
    places = Image.new('L', start.size, 0)
    for x0, y0, x1, y1 in boxes:
        places.paste(255, (x0, y0, x1, y1))
    if _share(places) > .5:
        raise ImageProcessingError('PHOTO_COPY_REDRAWS_THE_PHOTO')
    if edited is None:
        if boxes:
            raise ImageProcessingError('PHOTO_COPY_FILE_REQUIRED')
        result = start
    else:
        result = photo_pixels(edited, MIME)
        if result.size != start.size:
            raise ImageProcessingError('PHOTO_COPY_SIZE_CHANGED')
        if ImageChops.subtract(_differs(result, start), places).getbbox():
            raise ImageProcessingError('PHOTO_COPY_CHANGED_OUTSIDE_ITS_PLACES')
        # A small product in a large frame must not be drawn anew. What became paper was removed, not drawn.
        paper = _paper(start)
        before, after = _drawn(start, paper), _drawn(result, paper)
        product = before.histogram()[255]
        painted = ImageChops.darker(_differs(result, start, 8), after).histogram()[255]
        if product and (painted > .5 * product or after.histogram()[255] < .1 * product):
            raise ImageProcessingError('PHOTO_COPY_REDRAWS_THE_PHOTO')
    changed = _differs(result, cropped)
    if cropped.size == photo_pixels(original, mime).size and not changed.getbbox():
        raise ImageProcessingError('PHOTO_COPY_CHANGES_NOTHING')
    body = png(result)
    if len(body) > MAX_COPY:
        raise ImageProcessingError('PHOTO_COPY_TOO_LARGE')
    return body, round(_share(changed), 4)


def _archive(storage_root):
    from product_mvp.evidence.archive import SourceArchive
    return SourceArchive(Path(storage_root) / 'media' / 'photo-copies')


def store_copy(storage_root, body, original_sha):
    """Keep the copy as every retained picture is kept, with a manifest.

    The prepared table (ADR 0066) proves each file under media/ by its manifest: one bare file there would switch it
    off for every project of the installation.
    """
    from product_mvp.adapter_contract import SourceDocument
    sha, name = hashlib.sha256(body).hexdigest(), 'urn:sha256:' + original_sha
    _archive(storage_root).archive(SourceDocument(requested_url=name, final_url=name, status_code=0, content_type=MIME,
                                                  body=body, fetched_at='', sha256=sha, method=VERSION))
    return sha


def copy_body(storage_root, sha):
    from product_mvp.evidence.archive import ArchiveIntegrityError
    from product_mvp.fields.value_format import SHA, ExportBlocked
    if not isinstance(sha, str) or not SHA.fullmatch(sha):
        raise ExportBlocked('PHOTO_COPY_MISSING_OR_CHANGED')
    try:
        path = _archive(storage_root)._inside_root(Path('blobs') / sha[:2] / (sha + '.bin'), reading=True)
        if path.is_symlink() or path.stat().st_size > MAX_COPY:
            raise ExportBlocked('PHOTO_COPY_MISSING_OR_CHANGED')
        body = path.read_bytes()
    except (OSError, ArchiveIntegrityError):
        raise ExportBlocked('PHOTO_COPY_MISSING_OR_CHANGED') from None
    if hashlib.sha256(body).hexdigest() != sha:
        raise ExportBlocked('PHOTO_COPY_MISSING_OR_CHANGED')
    return body
