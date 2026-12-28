"""Acquisition diagnostics, not product facts or PDF reading.

Only a small signature prefix is inspected in the collector. Raster decoding is
performed in a separate, resource-limited process. SVG is never rendered.
"""
from __future__ import annotations

import codecs
import json
import os
import re
import subprocess
import sys
import tempfile

from .html_extract import ACCESS_GATE_TEXT, INERT, _DOM, _Limit
from .html_model import HtmlExtractionOptions

MIB = 1024 ** 2
MATERIAL_CAPS = {'CATALOG_JSON': 10*MIB, 'ITEM_JSON': 10*MIB, 'HTML': 10*MIB, 'ROBOTS': 10*MIB, 'SITEMAP': 10*MIB,
                 'PDF': 50*MIB, 'IMAGE': 20*MIB}
IMAGE_MIMES = {'PNG': 'image/png', 'JPEG': 'image/jpeg', 'GIF': 'image/gif',
               'WEBP': 'image/webp', 'TIFF': 'image/tiff', 'BMP': 'image/bmp'}


def _text_prefix(body, limit):
    # Decode only the bounded diagnostic prefix. UTF-32 BOMs must precede
    # UTF-16 because the little-endian signatures share their first two bytes.
    prefix = body[:limit]
    for bom, encoding in ((codecs.BOM_UTF32_LE, 'utf-32'), (codecs.BOM_UTF32_BE, 'utf-32'),
                          (codecs.BOM_UTF16_LE, 'utf-16'), (codecs.BOM_UTF16_BE, 'utf-16')):
        if prefix.startswith(bom):
            return prefix.decode(encoding, errors='ignore')
    return prefix.decode('utf-8-sig', errors='replace')


def detect_type(prefix):
    """Signature only; a declared MIME cannot establish the actual format."""
    prefix = prefix[:4096]
    if prefix.startswith(b'%PDF-'):
        return 'application/pdf'
    for magic, mime in ((b'\x89PNG\r\n\x1a\n', 'image/png'), (b'\xff\xd8\xff', 'image/jpeg'),
                        (b'GIF87a', 'image/gif'), (b'GIF89a', 'image/gif'),
                        (b'II*\x00', 'image/tiff'), (b'MM\x00*', 'image/tiff'), (b'BM', 'image/bmp')):
        if prefix.startswith(magic):
            return mime
    if prefix.startswith(b'RIFF') and prefix[8:12] == b'WEBP':
        return 'image/webp'
    leading = _text_prefix(prefix, 4096).lstrip().lower().encode('utf-8')
    leading = re.sub(br'^(?:(?:<\?xml[^>]*\?>|<!--.*?-->)\s*)+', b'', leading, flags=re.S)
    if re.search(br'^(?:<!doctype\s+html\b|<(?:html|head|body|title|form|script|div|p|h[1-6]|table|dl|ul|ol|article|section|main|a|span|meta|link|style|header|footer|nav|img|input|button|noscript)(?:\s|/?>))', leading):
        return 'text/html'
    if re.search(br'<svg(?:\s|>)', leading[:1024]):
        return 'image/svg+xml'
    if re.search(br'<(?:[a-z0-9_-]+:)?(?:sitemapindex|urlset)(?:\s|>)', leading[:4096]):
        return 'application/xml'
    if leading.startswith(b'{'):
        return 'application/json'
    return 'UNKNOWN'


def actual_cap(detected):
    if detected == 'application/pdf':
        return MATERIAL_CAPS['PDF']
    if detected in IMAGE_MIMES.values():
        return MATERIAL_CAPS['IMAGE']
    # Unknown/active formats never acquire the larger PDF/image allowance.
    return MATERIAL_CAPS['HTML']


def declared_cap(declared):
    if declared in ('', 'application/octet-stream', 'binary/octet-stream'):
        return None
    return actual_cap(declared)


_GATE_TEXT = ACCESS_GATE_TEXT


def _visible_dom_text(dom, index, excluded):
    parts, stack = [], [iter(dom.nodes[index].content)]
    while stack:
        item = next(stack[-1], None)
        if item is None:
            stack.pop()
        elif isinstance(item, str):
            parts.append(item)
        elif item not in excluded:
            stack.append(iter(dom.nodes[item].content))
    return ' '.join(' '.join(parts).split())


def _html_access_gate(body):
    """Recognize an interstitial, not incidental script names or account widgets.

    Reuse the inert bounded lexical DOM and its hidden-element diagnostics.
    A parse limit leaves access uncertain rather than inventing a denial.
    """
    text = _text_prefix(body, 65536)
    dom = _DOM(text, HtmlExtractionOptions(max_nodes=4096, max_depth=64,
        max_text_chars=65536, max_total_path_chars=262144))
    try:
        dom.feed(text)
        dom.close()
        dom.finish()
    except (_Limit, ValueError, RecursionError):
        return False
    inert, widget, headings = set(), set(), []
    password = False
    for node in dom.nodes[1:]:
        if node.hidden or node.tag in INERT or node.parent in inert:
            inert.add(node.index)
            continue
        if node.tag == 'title' or (node.tag == 'h1' and node.parent not in widget):
            headings.append(node.index)
        if (node.tag in ('head', 'header', 'nav', 'footer', 'aside', 'form', 'dialog')
                or node.attrs.get('role') in ('dialog', 'navigation') or node.parent in widget):
            widget.add(node.index)
        if node.tag == 'input' and (node.attrs.get('type') or '').lower() == 'password':
            password = True
    # Fragment/plain-body interstitials need no heading. Normal content outside
    # a login form keeps a public page readable even when that form is visible.
    visible = _visible_dom_text(dom, 0, inert | widget)
    return bool(any(_GATE_TEXT.search(_visible_dom_text(dom, index, inert)) for index in headings)
                or _GATE_TEXT.match(visible) or (password and not visible))


_DECODER = r'''
import io, json, resource, sys, warnings
resource.setrlimit(resource.RLIMIT_AS, (384*1024**2, 384*1024**2))
resource.setrlimit(resource.RLIMIT_CPU, (3, 3))
resource.setrlimit(resource.RLIMIT_FSIZE, (4096, 4096))
resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))
try:
    from PIL import Image, ImageFile
except ImportError:
    print(json.dumps({'status':'UNAVAILABLE','code':'IMAGE_DECODER_UNAVAILABLE'})); sys.exit(0)
Image.MAX_IMAGE_PIXELS = 16000000
ImageFile.LOAD_TRUNCATED_IMAGES = False
warnings.simplefilter('error', Image.DecompressionBombWarning)
raw = sys.stdin.buffer.read(20*1024**2+1)
try:
    if len(raw)>20*1024**2: raise ValueError('limit')
    with Image.open(io.BytesIO(raw), formats=['PNG','JPEG','GIF','WEBP','TIFF','BMP']) as im:
        fmt, size = im.format, im.size
        frames = getattr(im, 'n_frames', 1)
        if not 0 < size[0]*size[1] <= 16000000 or frames > 32: raise OverflowError()
        im.verify()
    total = 0
    with Image.open(io.BytesIO(raw), formats=['PNG','JPEG','GIF','WEBP','TIFF','BMP']) as im:
        for frame in range(frames):
            im.seek(frame)
            total += im.width*im.height
            if total > 16000000: raise OverflowError()
            im.load()
    print(json.dumps({'status':'VERIFIED','format':fmt,'width':size[0],'height':size[1],
                      'frames':frames,'decodedPixels':total}))
except (Image.DecompressionBombWarning, Image.DecompressionBombError, OverflowError, MemoryError):
    print(json.dumps({'status':'LIMITED','code':'IMAGE_DECODE_RESOURCE_LIMIT'}))
except Exception:
    print(json.dumps({'status':'CORRUPT','code':'IMAGE_CORRUPT_OR_TRUNCATED'}))
'''


def inspect_image(body, *, timeout_seconds=5):
    """Hard isolation is required; no in-process fallback on other platforms."""
    if not isinstance(body, bytes) or len(body) > MATERIAL_CAPS['IMAGE']:
        return {'status': 'LIMITED', 'code': 'IMAGE_DECODE_INPUT_LIMIT'}
    if os.name != 'posix':
        return {'status': 'UNAVAILABLE', 'code': 'IMAGE_DECODER_ISOLATION_UNAVAILABLE'}
    if timeout_seconds <= 0:
        return {'status': 'LIMITED', 'code': 'IMAGE_DECODER_DEADLINE_EXCEEDED'}
    try:
        # A regular file makes RLIMIT_FSIZE an enforced output ceiling; a PIPE
        # plus communicate() could accumulate unbounded child output in parent
        # memory. No new session/process group escapes the HTTP supervisor.
        with tempfile.TemporaryFile() as output:
            result = subprocess.run([sys.executable, '-I', '-c', _DECODER], input=body,
                                    stdout=output, stderr=subprocess.DEVNULL,
                                    timeout=min(5, timeout_seconds), check=False, close_fds=True)
            output.seek(0)
            retained = output.read(4097)
        if result.returncode or len(retained) > 4096:
            return {'status': 'LIMITED', 'code': 'IMAGE_DECODER_PROCESS_FAILED'}
        metadata = json.loads(retained)
        if not isinstance(metadata, dict) or metadata.get('status') not in ('VERIFIED', 'UNAVAILABLE', 'LIMITED', 'CORRUPT'):
            raise ValueError('Invalid decoder result')
        if metadata['status'] == 'VERIFIED':
            if (metadata.get('format') not in IMAGE_MIMES or any(type(metadata.get(k)) is not int or metadata[k] < 1
                for k in ('width', 'height', 'frames', 'decodedPixels')) or metadata['frames'] > 32
                or metadata['width']*metadata['height'] > 16000000 or metadata['decodedPixels'] > 16000000):
                raise ValueError('Invalid decoder metadata')
        return metadata
    except subprocess.TimeoutExpired:
        return {'status': 'LIMITED', 'code': 'IMAGE_DECODER_TIMEOUT'}
    except (OSError, ValueError):
        return {'status': 'UNAVAILABLE', 'code': 'IMAGE_DECODER_UNAVAILABLE'}


def inspect_material(body, intended, declared, *, decoder_timeout_seconds=5):
    detected = detect_type(body[:4096])
    gaps = []
    result = {'detectedType': detected, 'materialStatus': 'UNSUPPORTED',
              'readComplete': False, 'gaps': gaps}
    expected = ({'text/html'} if intended == 'HTML' else {'application/pdf'} if intended == 'PDF'
                else set(IMAGE_MIMES.values()) if intended == 'IMAGE'
                else {'application/xml'} if intended == 'SITEMAP'
                else {'application/json'} if intended in {'CATALOG_JSON', 'ITEM_JSON'} else {'UNKNOWN'})
    if detected == 'text/html' and _html_access_gate(body):
        gaps.append({'code': 'HTML_CHALLENGE_OR_LOGIN', 'scope': 'MATERIAL'})
        result['materialStatus'] = 'CHALLENGE'
        return result
    if detected not in expected:
        gaps.append({'code': 'MATERIAL_TYPE_MISMATCH', 'scope': 'MATERIAL'})
        result['materialStatus'] = 'TYPE_MISMATCH'
        if detected == 'image/svg+xml':
            gaps.append({'code': 'SVG_RENDERING_UNSUPPORTED', 'scope': 'MATERIAL'})
        return result
    accepted_mimes = {'', 'application/octet-stream', 'binary/octet-stream', detected}
    if intended in {'CATALOG_JSON', 'ITEM_JSON'}:
        accepted_mimes = {'application/json'}
    if intended == 'SITEMAP':
        accepted_mimes.update(('text/xml', 'application/xml'))
    if intended == 'HTML':
        accepted_mimes.add('application/xhtml+xml')
    if intended == 'ROBOTS':
        accepted_mimes.add('text/plain')
        try:
            body.decode('utf-8-sig')
        except UnicodeError:
            gaps.append({'code': 'ROBOTS_INVALID_TEXT', 'scope': 'MATERIAL'})
            return result
    if declared not in accepted_mimes:
        gaps.append({'code': 'DECLARED_MIME_MISMATCH', 'scope': 'MATERIAL'})
        result['materialStatus'] = 'TYPE_MISMATCH'
        return result
    if intended == 'PDF':
        # Not a structural PDF validator: the document worker must open it in
        # its own sandbox and account pages/encryption/repair before reading.
        if not re.search(br'%%EOF\s*\Z', body[-1024:]):
            gaps.append({'code': 'PDF_TRUNCATED_OR_INVALID_ENVELOPE', 'scope': 'MATERIAL'})
            result['materialStatus'] = 'INVALID_ENVELOPE'
        else:
            result['materialStatus'] = 'ACQUIRED_READER_PENDING'
            gaps.append({'code': 'PDF_STRUCTURE_AND_READING_PENDING', 'scope': 'DOCUMENT_READER'})
    elif intended == 'IMAGE':
        metadata = inspect_image(body, timeout_seconds=decoder_timeout_seconds)
        result['imageMetadata'] = metadata
        if metadata['status'] == 'VERIFIED' and IMAGE_MIMES.get(metadata.get('format')) == detected:
            result['materialStatus'] = 'ACQUIRED_METADATA_VERIFIED_READER_PENDING'
            gaps.append({'code': 'IMAGE_CONTENT_READING_PENDING', 'scope': 'IMAGE_READER'})
        else:
            result['materialStatus'] = 'DECODE_' + metadata['status']
            gaps.append({'code': metadata.get('code', 'IMAGE_DECODER_FORMAT_MISMATCH'), 'scope': 'IMAGE_DECODER'})
    else:
        result['materialStatus'] = 'ACQUIRED'
    return result
