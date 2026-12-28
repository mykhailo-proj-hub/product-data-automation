"""Typed frozen rendered evidence, with a narrow original-section resolution.

No HTML rewriting: original and browser DOM are parsed as separate artifacts.
An original source can be superseded semantically only when outside the selected
panel is unchanged and no meaningful pre-existing panel content disappeared.
"""
import re

from product_mvp.fields.accessories.html import _Node
from product_mvp.fields.accessories.source_dom import dom_for
from product_mvp.fields.accessories.render import verify_capture, DOM_MIME, CAP
from product_mvp.fields.box_qty import digest
from product_mvp.evidence.archive import SourceArchive, ArchiveIntegrityError

VERSION = 'ACCESSORIES_RENDER_HANDOFF_V1'
METHOD = VERSION + ':typed_dom'


def _parts(document, target, selector):
    dom = dom_for(document)
    panels = [n for n in dom.nodes if n.attrs.get('id') == target[1:]]
    if len(panels) != 1 or dom.malformed or len(dom.stack) != 1 or any(n.malformed for n in dom.nodes):
        raise ValueError('RENDER_STRUCTURE_UNVERIFIED')
    panel = panels[0]
    controls = [n for n in dom.nodes if n.attrs.get('role') == 'tab' and n.attrs.get('aria-controls') == target[1:]]
    if len(controls) != 1:
        raise ValueError('RENDER_CONTROL_CHANGED')
    ui_nodes = {panel.order, controls[0].order}
    if controls[0].parent.tag == 'li':
        ui_nodes.add(controls[0].parent.order)

    def attrs(node):
        values = dict(node.attrs)
        if node.order in ui_nodes:
            values.pop('hidden', None)
            if values.get('aria-hidden') in {'true', 'false'}: values.pop('aria-hidden')
            if values.get('aria-selected') in {'true', 'false'}: values.pop('aria-selected')
            if 'class' in values:
                values['class'] = ' '.join(c for c in values['class'].split()
                    if c not in {'hide', 'hidden', 'd-none', 'active', 'show', 'in'})
                if not values['class']: values.pop('class')
            if 'style' in values:
                declarations = [d.strip() for d in values['style'].split(';') if d.strip()]
                values['style'] = ';'.join(d for d in declarations if not re.fullmatch(
                    r'(?i:display\s*:\s*(?:none|block|inline|inline-block|flex|grid)|visibility\s*:\s*(?:visible|hidden))', d))
                if not values['style']: values.pop('style')
        return sorted(values.items())

    def walk(node, *, outside=False):
        if isinstance(node, str):
            text = re.sub(r'\s+', ' ', node).strip()
            return [('text', text)] if text else []
        children = [('selected-panel',)] if outside and node is panel else [
            item for child in node.children for item in walk(child, outside=outside)]
        # Browser inserts neutral html/head/body/tbody wrappers. Attribute-bearing
        # wrappers are never ignored, and source malformedness is rejected above.
        if node.tag in {'document', 'html', 'head', 'body', 'tbody'} and not node.attrs:
            return children
        return [(node.tag, attrs(node), children)]

    def empty(node):
        if isinstance(node, str): return not node.strip()
        return (node.tag in {'div', 'span', 'br'} and not set(node.attrs) - {'id', 'class'}
                and all(empty(c) for c in node.children))
    return {'outside': walk(dom.root, outside=True),
            'inside': [item for child in panel.children for item in walk(child)],
            'empty': all(empty(c) for c in panel.children)}


def build_field(capture, storage_root, source_policy):
    if not verify_capture(capture, storage_root, source_policy):
        raise ValueError('RENDER_CAPTURE_UNVERIFIED')
    raw = SourceArchive(storage_root / 'raw/merrill-runtime')
    rendered = SourceArchive(storage_root / 'raw/accessories-rendered')
    original = raw.read(capture['original']['archiveManifest'], max_bytes=CAP)
    before = rendered.read(capture['before']['archiveManifest'], max_bytes=CAP)
    after = rendered.read(capture['after']['archiveManifest'], max_bytes=CAP)
    task = capture['task']
    pieces = [_parts(doc, task['target'], task['selector']) for doc in (original, before, after)]
    if not pieces[0]['outside'] == pieces[1]['outside'] == pieces[2]['outside']:
        raise ValueError('OUTSIDE_RENDER_SECTION_CHANGED')
    if not pieces[0]['empty'] and pieces[0]['inside'] != pieces[1]['inside']:
        raise ValueError('ORIGINAL_PANEL_SEMANTICS_CHANGED')
    # A raw placeholder does not erase a constraint already observed in the
    # browser before clicking. Preserve each meaningful transition separately.
    if not pieces[1]['empty'] and pieces[1]['inside'] != pieces[2]['inside']:
        raise ValueError('PRE_ACTION_PANEL_SEMANTICS_CHANGED')
    from product_mvp.fields.accessories.capture_parser import parse_capture
    parsed = parse_capture(after.body, capture['partNumber'], after.final_url)
    original_parsed = parse_capture(original.body, capture['partNumber'], original.final_url)
    # The browser does not get to certify an empty/unsupported/partial scope.
    if parsed['status'] != 'COMPLETE' or parsed.get('captureRole') != 'PRIMARY':
        raise ValueError('RENDERED_SEMANTIC_SCOPE_INCOMPLETE')
    resolution = {'rule': VERSION, 'partNumber': capture['partNumber'], 'target': task['target'],
        'originalSourceUrl': original.final_url, 'originalSourceSha256': original.sha256,
        'originalCaptureSha256': digest(original_parsed), 'originalIssues': original_parsed['issues'],
        'renderCaptureSha256': capture['captureSha256'], 'beforeSourceSha256': before.sha256,
        'afterSourceSha256': after.sha256, 'afterCaptureSha256': digest(parsed),
        'outsideSignatureSha256': digest(pieces[0]['outside']),
        'panelPreservation': 'EMPTY_SOURCE_PANEL' if pieces[0]['empty'] else 'UNCHANGED_PANEL_CONTENT',
        'preActionPanelPreservation': 'EMPTY_BEFORE_PANEL' if pieces[1]['empty'] else 'UNCHANGED_BEFORE_CONTENT'}
    field = {'name': 'Accessories', 'value': parsed, 'sourceUrl': after.final_url,
        'sourceSha256': after.sha256, 'method': METHOD, 'claimScope': 'EXACT_VARIANT',
        'claimStatus': 'MISSING', 'reviewRequired': True,
        'excerpt': 'Browser observed Accessories; original source and typed action trace retained',
        'sourceCapture': {'sourceUrl': after.final_url, 'httpStatus': 200, 'mimeType': DOM_MIME,
            'sourceTier': 'OFFICIAL', 'artifactKind': 'RENDERED_DOM',
            'archiveManifest': capture['after']['archiveManifest'], 'renderCapture': capture}}
    return field, resolution


def verify_field(field, storage_root, source_policy):
    try:
        expected, resolution = build_field(field['sourceCapture']['renderCapture'], storage_root, source_policy)
        if any(field.get(k) != v for k, v in expected.items()):
            return None
        return resolution
    except (ValueError, KeyError, TypeError, AttributeError, OSError, ArchiveIntegrityError):
        return None


def archive_refs(fields, manifest):
    """Explicit typed roots only, for freshness and recovery (never FS scanning)."""
    refs = []
    for field in fields:
        capture = field['sourceCapture']
        from product_mvp.fields.accessories.pdf import METHOD as PDF_METHOD, STORES
        if field.get('method') == PDF_METHOD:
            if capture.get('archiveStore') not in STORES:
                raise ValueError('PDF_ARCHIVE_STORE_INVALID')
            refs.append((capture['archiveStore'], capture['archiveManifest']))
            continue
        if field.get('method') == METHOD:
            rendered = capture['renderCapture']
            refs.extend(('raw/accessories-rendered', rendered[k]['archiveManifest']) for k in ('before', 'after'))
            refs.append(('raw/merrill-runtime', rendered['original']['archiveManifest']))
            refs.extend(('raw/merrill-runtime', r['capture']['archiveManifest']) for r in rendered['requests'] if r.get('capture'))
        else:
            refs.append(('raw/merrill-runtime', capture['archiveManifest']))
    refs.extend(('raw/merrill-runtime', c['archiveManifest']) for c in manifest.get('discoveryCaptures', []))
    return list(dict.fromkeys(refs))
