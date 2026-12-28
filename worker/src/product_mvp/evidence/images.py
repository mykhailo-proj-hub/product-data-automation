"""Deterministic product-photo derivatives, never editing the captured original."""
import hashlib
import io
import json
from pathlib import Path
import warnings

from PIL import Image, ImageCms, ImageOps, __version__ as PILLOW_VERSION

POLICY = {'version': 'PRODUCT_IMAGE_500_V1', 'size': [500, 500], 'fit': 'contain',
          'background': '#FFFFFF', 'crop': False, 'exifOrientation': True,
          'jpegQuality': 95, 'pillowVersion': PILLOW_VERSION}
MAX_BYTES = 50 * 1024 * 1024
MAX_PIXELS = 40_000_000
FORMATS = {'.jpg': 'JPEG', '.jpeg': 'JPEG', '.png': 'PNG', '.webp': 'WEBP'}
MIME_FORMATS = {'image/jpeg': 'JPEG', 'image/png': 'PNG', 'image/webp': 'WEBP'}


class ImageProcessingError(ValueError):
    pass


def _one_tone(image):
    """The only colour of an empty picture, or None when it shows anything."""
    tones = image.getextrema()
    return tuple(low for low, _ in tones) if all(low == high for low, high in tones) else None


def _opened(body, fmt):
    """One still picture as the maker meant it to be seen: turned by EXIF, in sRGB, with its transparency."""
    with Image.open(io.BytesIO(body)) as source:
        if source.format != fmt:
            raise ImageProcessingError('IMAGE_EXTENSION_MISMATCH')
        if getattr(source, 'n_frames', 1) != 1:
            raise ImageProcessingError('ANIMATED_IMAGE_REQUIRES_REVIEW')
        if source.width * source.height > MAX_PIXELS or min(source.size) < 1:
            raise ImageProcessingError('IMAGE_PIXEL_LIMIT')
        source.load()
        original_size = list(source.size)
        oriented = ImageOps.exif_transpose(source)
        if oriented.mode.startswith('I'):
            # 16 bits of grey: a plain conversion would cut every tone above 255 to white.
            oriented = oriented.convert('I').point(lambda tone: tone * (1 / 257)).convert('L')
        alpha = oriented.convert('RGBA').getchannel('A')
        # Convert a declared profile before stripping metadata, not after.
        if source.info.get('icc_profile'):
            profile = ImageCms.ImageCmsProfile(io.BytesIO(source.info['icc_profile']))
            rgb = ImageCms.profileToProfile(oriented, profile, ImageCms.createProfile('sRGB'), outputMode='RGB')
        else:
            rgb = oriented.convert('RGB')
        rgba = rgb.convert('RGBA'); rgba.putalpha(alpha)
        return rgba, original_size


def photo_pixels(body, mime):
    """The whole photo on white at its own size: what a retouched copy is made from and compared with."""
    fmt = MIME_FORMATS.get(mime)
    if not fmt or not body or len(body) > MAX_BYTES:
        raise ImageProcessingError('IMAGE_FORMAT_REQUIRES_REVIEW')
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            rgba, _ = _opened(body, fmt)
        canvas = Image.new('RGB', rgba.size, 'white')
        canvas.paste(rgba, (0, 0), rgba.getchannel('A'))
        return canvas
    except ImageProcessingError:
        raise
    except Exception as exc:
        raise ImageProcessingError('IMAGE_DECODE_OR_COLOR_CONVERSION_FAILED') from exc


def photo_hints(image):
    """What a program can see by itself. Hints for the look, never a decision (measured in task 1176)."""
    from PIL import ImageDraw
    small = image.copy()
    small.thumbnail((500, 500))
    if min(low for low, _ in small.getextrema()) >= 250:
        return ['BLANK']
    hints = []
    grey, edge = small.convert('L'), max(2, min(small.size) // 50)
    frame = Image.new('L', small.size, 255)
    frame.paste(0, (edge, edge, max(edge, small.width - edge), max(edge, small.height - edge)))
    border = grey.histogram(frame)
    if sum(border[245:]) < .9 * sum(border):
        hints.append('BACKGROUND_NOT_WHITE')
    framed = Image.new('L', (small.width + 2, small.height + 2), 255)
    framed.paste(grey.point(lambda v: 255 if v >= 235 else 0), (1, 1))
    ImageDraw.floodfill(framed, (0, 0), 128)
    counts = framed.histogram()
    if 'BACKGROUND_NOT_WHITE' not in hints and counts[255] > .3 * (counts[0] + counts[255]):
        hints.append('MAYBE_LINE_DRAWING')
    return hints


def prepare_image(body, *, filename, expected_sha256, applicability_approved, source_mime=None):
    """Approval supplied by the calling review gate, not inferred from image bytes.

    ``filename`` names the copy. ``source_mime`` is given when the copy changes the format of the original.
    """
    if applicability_approved is not True:
        raise ImageProcessingError('IMAGE_APPLICABILITY_APPROVAL_REQUIRED')
    if not body or len(body) > MAX_BYTES:
        raise ImageProcessingError('IMAGE_BYTE_LIMIT')
    source_sha = hashlib.sha256(body).hexdigest()
    if source_sha != expected_sha256:
        raise ImageProcessingError('SOURCE_IMAGE_CHANGED')
    fmt = FORMATS.get(Path(filename).suffix.lower())
    source_fmt = fmt if source_mime is None else MIME_FORMATS.get(source_mime)
    if not fmt or not source_fmt:
        raise ImageProcessingError('IMAGE_FORMAT_REQUIRES_REVIEW')
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            rgba, original_size = _opened(body, source_fmt)
            fitted = ImageOps.contain(rgba, (500, 500), Image.Resampling.LANCZOS)
            canvas = Image.new('RGB', (500, 500), 'white')
            offset = ((500-fitted.width)//2, (500-fitted.height)//2)
            canvas.paste(fitted, offset, fitted.getchannel('A'))
            if _one_tone(canvas) == (255, 255, 255) and _one_tone(rgba.convert('RGB')) is None:
                raise ImageProcessingError('IMAGE_BECAME_BLANK')
            output = io.BytesIO()
            options = {'quality': 95, 'subsampling': 0, 'optimize': False} if fmt == 'JPEG' else {'lossless': True, 'method': 6} if fmt == 'WEBP' else {'compress_level': 6}
            canvas.save(output, format=fmt, **options)
        result = output.getvalue()
        with Image.open(io.BytesIO(result)) as check:
            check.load()
            if check.size != (500, 500) or check.format != fmt:
                raise ImageProcessingError('DERIVATIVE_VALIDATION_FAILED')
    except ImageProcessingError:
        raise
    except Exception as exc:
        raise ImageProcessingError('IMAGE_DECODE_OR_COLOR_CONVERSION_FAILED') from exc
    return result, {'policy': POLICY.copy(), 'sourceSha256': source_sha,
                    'outputSha256': hashlib.sha256(result).hexdigest(),
                    'sourceSize': original_size, 'contentSize': list(fitted.size),
                    'offset': list(offset), 'outputSize': [500, 500],
                    'filename': filename, 'format': fmt, 'byteSize': len(result),
                    'originalUnchanged': True, **({} if source_mime is None else {'sourceFormat': source_fmt})}


def main():
    """Explicitly authorized local preview; never creates a DB approval or release."""
    import argparse
    from product_mvp.evidence.archive import SourceArchive
    parser = argparse.ArgumentParser()
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--expected-sha256', required=True)
    parser.add_argument('--approval-reference', required=True)
    args = parser.parse_args()
    if not args.approval_reference.strip():
        parser.error('A non-empty human approval reference is required')
    if args.source.stat().st_size > MAX_BYTES:
        raise ImageProcessingError('IMAGE_BYTE_LIMIT')
    target = args.output_dir / args.source.name
    if target.resolve() == args.source.resolve():
        raise ImageProcessingError('ORIGINAL_OVERWRITE_FORBIDDEN')
    result, manifest = prepare_image(args.source.read_bytes(), filename=args.source.name,
        expected_sha256=args.expected_sha256, applicability_approved=True)
    manifest.update(approvalReference=args.approval_reference, mode='LOCAL_PREVIEW_NOT_DB_APPROVAL')
    archive = SourceArchive(args.output_dir)
    target = archive._inside_root(Path(args.source.name))
    archive._write_once(target, result)
    archive._write_once(archive._inside_root(Path(args.source.name+'.json')),
                        json.dumps(manifest, ensure_ascii=False, indent=2).encode())
    print(json.dumps(manifest))


if __name__ == '__main__':
    main()
