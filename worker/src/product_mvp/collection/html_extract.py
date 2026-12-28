"""Bounded inert HTTP HTML extraction. No collection or product authority is granted.

Locators use decoded Unicode character offsets (not original byte offsets). The
original-byte SHA is always verified. This is a lexical HTMLParser DOM, not a
browser/HTML5 tree; repair and unavailable rendering are explicit evidence gaps.
"""
from __future__ import annotations

import codecs
import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from .html_model import HtmlExtractionOptions, freeze

LEGACY_VERSION = 'M02_HTML_EXTRACTION_V1'
LEGACY_DOM_VERSION = 'STDLIB_HTMLPARSER_LEXICAL_V1'
VERSION = 'M02_HTML_EXTRACTION_V2'
DOM_VERSION = 'STDLIB_HTMLPARSER_LEXICAL_V2'
VERSION_PAIRS = frozenset(((LEGACY_VERSION, LEGACY_DOM_VERSION), (VERSION, DOM_VERSION)))
# Closed lexical policy, informed by WHATWG rendered text collection steps 5/8/9:
# https://html.spec.whatwg.org/multipage/dom.html#the-innertext-idl-attribute
# This is not CSS/layout emulation. Inline tags never imply separators.
TEXT_BOUNDARY_TAGS = frozenset(('address', 'article', 'aside', 'blockquote', 'caption',
    'dd', 'details', 'dialog', 'div', 'dl', 'dt', 'fieldset', 'figcaption', 'figure',
    'footer', 'form', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'header', 'hgroup',
    'hr', 'li', 'main', 'menu', 'nav', 'ol', 'p', 'pre', 'section', 'summary', 'table', 'tr', 'ul'))
LITERAL_TEXT_TAGS = frozenset(('pre', 'script', 'style'))
CHANNELS = ('jsonld', 'microdata', 'rdfa', 'declarative', 'dom', 'tables',
            'text', 'document_links', 'media_links', 'navigation_links')
VOID = frozenset('area base br col embed hr img input link meta param source track wbr'.split())
INERT = frozenset(('script', 'style', 'noscript', 'template'))
BLOCKS = frozenset(('p', 'li', 'dd', 'dt', 'figcaption', 'blockquote', 'caption'))
HEADINGS = frozenset(('h1', 'h2', 'h3', 'h4', 'h5', 'h6'))
# A Python codec name is not automatically an HTML character encoding. Keep the
# supported composition explicit; transform codecs and escape interpreters must
# never reinterpret literal source text as Python escapes.
HTML_ENCODINGS = frozenset({
    'ascii', 'utf-8', 'utf-8-sig', 'utf-16', 'utf-16-le', 'utf-16-be',
    'utf-32', 'utf-32-le', 'utf-32-be', 'cp866', 'cp874',
    'koi8-r', 'koi8-u', 'shift_jis', 'cp932', 'euc_jp', 'iso2022_jp',
    'gbk', 'gb2312', 'gb18030', 'big5', 'big5hkscs', 'euc_kr', 'cp949', 'mac-roman',
    *(f'cp{number}' for number in range(1250, 1259)),
    *(f'iso8859-{number}' for number in range(1, 17) if number != 12),
})
MEDIA_ELEMENTS = frozenset(('img', 'source', 'video', 'audio'))
LAZY_MEDIA_URL_ATTRIBUTES = frozenset(('data-src', 'data-original', 'data-lazy-src',
                                      'data-original-src', 'data-lazy', 'data-url'))
LAZY_MEDIA_SRCSET_ATTRIBUTES = frozenset(('data-srcset', 'data-lazy-srcset', 'data-original-srcset'))
ACCESS_GATE_TEXT = re.compile(r'\b(?:verify (?:that )?you are (?:a )?human|checking your browser|'
                             r'security verification|access denied|(?:log[ -]?in|sign[ -]?in) required)\b|'
                             r'^(?:captcha|just a moment[.!\s]*|log[ -]?in|sign[ -]?in)$', re.I)


class _Limit(Exception):
    pass


@dataclass
class _Node:
    index: int
    tag: str
    attrs: dict
    parent: int | None
    path: str
    start: int
    start_end: int
    end: int | None = None
    end_kind: str = 'UNRESOLVED'
    children: list = field(default_factory=list)
    content: list = field(default_factory=list)
    text: str = ''
    hidden: list = field(default_factory=list)


class _DOM(HTMLParser):
    def __init__(self, text, options, *, boundary_text=False, causal_policy=None):
        super().__init__(convert_charrefs=True)
        self.source, self.options = text, options
        self.boundary_text = boundary_text
        self.causal_policy = causal_policy
        self.synthetic = set()
        self.lines = [0] + [m.end() for m in re.finditer('\n', text)]
        self.nodes = [_Node(0, '#document', {}, None, '', 0, 0)]
        self.stack, self.counts, self.losses = [0], {}, []
        self.text_count = 0
        self.path_chars = 0

    def source_offset(self):
        line, column = self.getpos()
        return self.lines[line - 1] + column

    def handle_starttag(self, tag, attrs):
        if len(self.nodes) >= self.options.max_nodes:
            raise _Limit('DOM_NODE_LIMIT')
        if len(self.stack) >= self.options.max_depth:
            raise _Limit('DOM_DEPTH_LIMIT')
        parent = self.stack[-1]
        count_key = (parent, tag)
        ordinal = self.counts.get(count_key, 0) + 1
        self.counts[count_key] = ordinal
        path_length = len(self.nodes[parent].path) + len(tag) + len(str(ordinal)) + 3
        if path_length > self.options.max_path_chars:
            raise _Limit('DOM_PATH_LIMIT')
        if self.path_chars + path_length > self.options.max_total_path_chars:
            raise _Limit('DOM_TOTAL_PATH_LIMIT')
        self.path_chars += path_length
        attr_map = dict(attrs)
        if len(attr_map) != len(attrs):
            self.losses.append({'code': 'DUPLICATE_HTML_ATTRIBUTE', 'offset': self.source_offset(),
                                'rawStartTag': self.get_starttag_text()})
        hidden = list(self.nodes[parent].hidden)
        if 'hidden' in attr_map:
            if 'hidden-attribute' not in hidden:
                hidden.append('hidden-attribute')
        if (attr_map.get('aria-hidden') or '').lower() == 'true':
            if 'aria-hidden' not in hidden:
                hidden.append('aria-hidden')
        if re.search(r'(display\s*:\s*none|visibility\s*:\s*hidden)', attr_map.get('style') or '', re.I):
            if 'inline-css-hidden' not in hidden:
                hidden.append('inline-css-hidden')
        index = len(self.nodes)
        node = _Node(index, tag, attr_map, parent,
                     f'{self.nodes[parent].path}/{tag}[{ordinal}]', self.source_offset(),
                     self.source_offset() + len(self.get_starttag_text()), hidden=hidden)
        self.nodes.append(node)
        self.nodes[parent].children.append(index)
        self.nodes[parent].content.append(index)
        if tag not in VOID:
            self.stack.append(index)
        else:
            node.end = node.start_end
            node.end_kind = 'VOID_ELEMENT_END'

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.stack.pop()
            self.nodes[-1].end = self.nodes[-1].start_end
            self.nodes[-1].end_kind = 'SELF_CLOSING_END'

    def handle_endtag(self, tag):
        match = next((i for i in range(len(self.stack) - 1, 0, -1)
                      if self.nodes[self.stack[i]].tag == tag), None)
        end = self.source.find('>', self.source_offset())
        if match is None:
            if self.causal_policy and tag in {'br', 'p'}:
                self.handle_starttag(tag, [])
                node = self.nodes[-1]
                node.start_end = node.end = len(self.source) if end < 0 else end + 1
                node.end_kind = 'SYNTHETIC_TEXT_BOUNDARY'
                self.synthetic.add(node.index)
                if tag == 'p': self.stack.pop()
            self.losses.append({'code': 'UNMATCHED_END_TAG', 'offset': self.source_offset(), 'tag': tag})
            return
        if match != len(self.stack) - 1:
            self.losses.append({'code': 'IMPLICIT_END_REPAIR', 'offset': self.source_offset(), 'tag': tag})
        for index in self.stack[match:]:
            self.nodes[index].end = len(self.source) if end < 0 else end + 1
            self.nodes[index].end_kind = ('EXPLICIT_END_TAG' if self.nodes[index].tag == tag
                                          else 'IMPLICIT_END_REPAIR')
        del self.stack[match:]

    def handle_decl(self, decl):
        if self.causal_policy and not re.fullmatch(r'(?is)doctype\s+html(?:\s+[^<>]*)?', decl):
            self.losses.append({'code': 'CAUSAL_UNKNOWN_TOKENIZER_STATE', 'offset': self.source_offset()})

    def unknown_decl(self, data):
        if self.causal_policy:
            self.losses.append({'code': 'CAUSAL_UNKNOWN_TOKENIZER_STATE', 'offset': self.source_offset()})

    def handle_pi(self, data):
        if self.causal_policy:
            self.losses.append({'code': 'CAUSAL_UNKNOWN_TOKENIZER_STATE', 'offset': self.source_offset()})

    def handle_data(self, data):
        remaining = self.options.max_text_chars - self.text_count
        if len(data) > remaining:
            self.nodes[self.stack[-1]].content.append(data[:remaining])
            self.text_count += remaining
            raise _Limit('DOM_TEXT_LIMIT')
        self.text_count += len(data)
        self.nodes[self.stack[-1]].content.append(data)

    def finish(self):
        if len(self.stack) > 1:
            self.losses.append({'code': 'UNCLOSED_TAGS', 'paths': [self.nodes[i].path for i in self.stack[1:]]})
        # A child reference preserves actual mixed-content order, including tails.
        # Do not materialize an O(depth * text) subtree string for every ancestor.
        for node in self.nodes:
            if node.end is None:
                node.end = len(self.source)
                node.end_kind = 'INPUT_BOUNDARY_UNCLOSED' if node.index else 'INPUT_BOUNDARY'

    def text(self, index):
        # Shared material sniffing keeps the V1 path. Direct inert/script reads
        # stay literal; PRE keeps whitespace while excluding inert descendants.
        if self.boundary_text and self.nodes[index].tag not in INERT:
            return self._boundary_text(index)
        parts, stack = [], [iter(self.nodes[index].content)]
        while stack:
            item = next(stack[-1], None)
            if item is None:
                stack.pop()
            elif isinstance(item, str):
                parts.append(item)
            else:
                stack.append(iter(self.nodes[item].content))
        return ''.join(parts)

    def _boundary_text(self, index):
        parts, pending, have_text = [], False, False
        # Iterative traversal preserves mixed-content order within existing bounds.
        stack = [(iter(self.nodes[index].content), self.nodes[index].tag == 'pre', False)]
        while stack:
            content, literal, close_boundary = stack[-1]
            item = next(content, None)
            if item is None:
                stack.pop()
                pending = pending or close_boundary
            elif isinstance(item, str):
                if not item:
                    continue
                if item.strip():
                    if pending and have_text and not parts[-1].endswith('\n') and not item.startswith('\n'):
                        parts.append('\n')
                    pending, have_text = False, True
                parts.append(item)
            else:
                node = self.nodes[item]
                # An ancestor's visible lexical text must not absorb inert
                # payloads. Direct inert/script reads above remain literal.
                if node.tag in INERT:
                    continue
                boundary = not literal and (node.tag == 'br' or node.tag in TEXT_BOUNDARY_TAGS)
                pending = pending or boundary
                stack.append((iter(node.content), literal or node.tag in LITERAL_TEXT_TAGS, boundary))
        return ''.join(parts)


def _decode(body, declared):
    losses, bom, meta = [], None, None
    for prefix, encoding in ((codecs.BOM_UTF32_LE, 'utf-32'), (codecs.BOM_UTF32_BE, 'utf-32'),
                             (codecs.BOM_UTF8, 'utf-8-sig'), (codecs.BOM_UTF16_LE, 'utf-16'),
                             (codecs.BOM_UTF16_BE, 'utf-16')):
        if body.startswith(prefix):
            bom = encoding
            break
    # ASCII-compatible meta declarations only; UTF-16/32 are handled by BOM.
    head = body[:8192].decode('ascii', errors='ignore')
    for tag in re.findall(r'<meta\b[^>]*>', head, re.I):
        match = re.search(r'charset\s*=\s*[\x22\x27]?\s*([A-Za-z0-9._:-]+)', tag, re.I)
        if match:
            meta = match.group(1)
            break
    chosen = bom or declared or meta or 'utf-8'
    try:
        chosen = codecs.lookup(chosen).name
    except (LookupError, TypeError):
        losses.append({'code': 'UNKNOWN_DECLARED_ENCODING', 'value': chosen})
        chosen = 'utf-8'
    if chosen not in HTML_ENCODINGS:
        losses.append({'code': 'UNSUPPORTED_HTML_ENCODING', 'value': bom or declared or meta,
                       'canonicalName': chosen, 'fallback': 'utf-8'})
        chosen = 'utf-8'
    if bom and declared:
        try:
            if codecs.lookup(declared).name not in (chosen, chosen.removesuffix('-sig')):
                losses.append({'code': 'ENCODING_DECLARATION_CONFLICT'})
        except (LookupError, TypeError):
            losses.append({'code': 'UNKNOWN_DECLARED_ENCODING', 'value': declared})
    try:
        text = body.decode(chosen, errors='strict')
        replacements = 0
    except UnicodeDecodeError as exc:
        text = body.decode(chosen, errors='replace')
        replacements = text.count('\ufffd')
        losses.append({'code': 'DECODING_REPLACEMENTS', 'count': replacements,
                       'firstByteOffset': exc.start})
    except (LookupError, TypeError):
        chosen = 'utf-8'
        text = body.decode(chosen, errors='replace')
        replacements = text.count('\ufffd')
        losses.append({'code': 'NON_TEXT_ENCODING_REJECTED'})
    non_scalar = re.search('[\ud800-\udfff]', text)
    if non_scalar:
        count = len(re.findall('[\ud800-\udfff]', text))
        losses.append({'code': 'NON_SCALAR_UNICODE_REPAIRED', 'count': count,
                       'firstCharacterOffset': non_scalar.start()})
        text = re.sub('[\ud800-\udfff]', '\ufffd', text)
        replacements += count
    return text, {'declared': declared, 'bom': bom, 'meta': meta, 'selected': chosen,
                  'detected': None, 'detectionMethod': 'BOM_DECLARATION_OR_UTF8_DEFAULT',
                  'replacementCount': replacements, 'losses': losses}


def _json_value(raw, options):
    if len(raw) > options.max_structured_chars:
        raise _Limit('STRUCTURED_TEXT_LIMIT')
    # Enforce depth before json.loads can allocate a deeply recursive object.
    depth, quoted, escaped = 0, False, False
    for char in raw:
        if quoted:
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in '[{':
            depth += 1
            if depth > options.max_structured_depth:
                raise _Limit('STRUCTURED_DEPTH_LIMIT')
        elif char in ']}':
            depth -= 1
    count = 0

    def pairs(items):
        nonlocal count
        result = {}
        for key, value in items:
            count += 1
            if count > options.max_structured_nodes:
                raise _Limit('STRUCTURED_NODE_LIMIT')
            if key in result:
                raise ValueError('DUPLICATE_JSON_KEY')
            result[key] = value
        return result

    def constant(value):
        raise ValueError('NONFINITE_JSON_NUMBER')

    value = json.loads(raw, object_pairs_hook=pairs, parse_constant=constant,
                       parse_int=str, parse_float=str)
    stack, count = [value], 0
    while stack:
        item = stack.pop()
        count += 1
        if count > options.max_structured_nodes:
            raise _Limit('STRUCTURED_NODE_LIMIT')
        if isinstance(item, dict):
            if any(re.search('[\ud800-\udfff]', key) for key in item):
                raise ValueError('JSON_UNPAIRED_SURROGATE')
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, str) and re.search('[\ud800-\udfff]', item):
            raise ValueError('JSON_UNPAIRED_SURROGATE')
    return value


def html_extract(body: bytes, capture_ref: Mapping, composition_ref: Mapping | str,
                 options: HtmlExtractionOptions | Mapping | None = None, *, causal_policy=None):
    """Return an immutable extraction of exact retained bytes; never fetch or eval.

    capture_ref.sha256 is required and checked. sourceUrl/finalUrl/url and
    declaredEncoding are optional acquisition metadata. Relative links without an
    absolute source URL remain unresolved. All offsets are decoded characters.
    """
    from .html_causal_policy import VERSION as CAUSAL_VERSION, assess, eligible_final_url
    if causal_policy is not None and causal_policy != CAUSAL_VERSION:
        raise ValueError('UNSUPPORTED_HTML_CAUSAL_POLICY')
    options = HtmlExtractionOptions.from_value(options)
    if not isinstance(body, bytes) or not isinstance(capture_ref, Mapping):
        raise ValueError('Expected retained bytes and a capture reference.')
    body_hash = hashlib.sha256(body).hexdigest()
    if capture_ref.get('sha256') != body_hash:
        raise ValueError('CAPTURE_HASH_MISMATCH')
    original_hash = capture_ref.get('captureOriginalSha256', body_hash)
    if not isinstance(original_hash, str) or re.fullmatch('[0-9a-f]{64}', original_hash) is None:
        raise ValueError('INVALID_ORIGINAL_CAPTURE_HASH_REFERENCE')
    # References must be plain bounded JSON, not arbitrary runtime objects.
    for ref in (capture_ref, composition_ref):
        if not isinstance(ref, (Mapping, str)):
            raise ValueError('Expected a versioned composition/capture reference.')
        if len(json.dumps(ref, allow_nan=False, ensure_ascii=False).encode('utf-8')) > 64_000:
            raise ValueError('REFERENCE_LIMIT')
    if not composition_ref:
        raise ValueError('COMPOSITION_REFERENCE_REQUIRED')
    if causal_policy is not None and not eligible_final_url(capture_ref.get('sourceUrl')):
        causal_policy = None
    channels = {key: {'state': 'EMPTY_IN_SCOPE', 'scope': 'RETAINED_HTTP_HTML',
                      'observationIds': [], 'gaps': []} for key in CHANNELS}
    gaps, observations, objects, relationships, tables, links = [], [], [], [], [], []
    gap_keys, channel_gap_keys = set(), {key: set() for key in CHANNELS}

    def gap(code, channel=None, **detail):
        record = {'code': code, **detail}
        key = json.dumps(record, sort_keys=True, ensure_ascii=False)
        if key not in gap_keys:
            gaps.append(record)
            gap_keys.add(key)
        if channel and key not in channel_gap_keys[channel]:
            channels[channel]['gaps'].append(record)
            channel_gap_keys[channel].add(key)

    bounded = body[:options.max_bytes]
    if len(body) > len(bounded):
        gap('HTML_BYTE_LIMIT', retainedBytes=len(body), parsedBytes=len(bounded))
    declared = capture_ref.get('declaredEncoding')
    text, encoding = _decode(bounded, declared)
    for loss in encoding['losses']:
        gap(loss['code'], **{k: v for k, v in loss.items() if k != 'code'})
    media_type = capture_ref.get('mediaType') or capture_ref.get('contentType')
    unsupported_body = (bounded.lstrip().startswith((b'%PDF-', b'\x89PNG', b'GIF8', b'\xff\xd8'))
                        or (isinstance(media_type, str) and media_type.split(';', 1)[0].strip().lower()
                            not in ('text/html', 'application/xhtml+xml', 'text/plain', '')))
    if unsupported_body:
        gap('NON_HTML_BODY_UNSUPPORTED')
    dom = _DOM('' if unsupported_body else text, options, boundary_text=True,
        **({'causal_policy': causal_policy} if causal_policy is not None else {}))
    try:
        dom.feed('' if unsupported_body else text)
        dom.close()
    except _Limit as exc:
        gap(str(exc))
    except (ValueError, AssertionError, RecursionError) as exc:
        gap('HTML_PARSE_FAILURE', errorType=type(exc).__name__)
    dom.finish()
    # HTMLParser repairs numeric references outside raw-text script/style nodes.
    # Bound retained examples even if a source repeats millions of invalid refs.
    raw_ranges = sorted((n.start, n.end) for n in dom.nodes if n.tag in ('script', 'style'))
    range_index, reference_loss_count, reference_loss_examples = 0, 0, []
    for match in re.finditer(r'&#(?:([xX])([0-9a-fA-F]+)|([0-9]+));?', dom.source):
        while range_index < len(raw_ranges) and raw_ranges[range_index][1] <= match.start():
            range_index += 1
        if range_index < len(raw_ranges) and raw_ranges[range_index][0] <= match.start():
            continue
        digits = match.group(2) or match.group(3)
        codepoint = int(digits, 16 if match.group(1) else 10) if len(digits) <= 8 else 0x110000
        if codepoint == 0 or 0xD800 <= codepoint <= 0xDFFF or codepoint > 0x10FFFF:
            reference_loss_count += 1
            if len(reference_loss_examples) < 32:
                reference_loss_examples.append({'start': match.start(), 'end': match.end()})
    if reference_loss_count:
        gap('INVALID_UNICODE_CHARACTER_REFERENCE_REPAIRED', count=reference_loss_count,
            examples=reference_loss_examples, remainingLocationsOmitted=max(0, reference_loss_count - 32))
    for loss in dom.losses:
        gap(loss['code'], **{k: v for k, v in loss.items() if k != 'code'})
    gap('HTML5_REPAIR_AND_RENDERING_NOT_PERFORMED')
    source_url = capture_ref.get('sourceUrl') or capture_ref.get('finalUrl') or capture_ref.get('url')
    source_url = source_url if isinstance(source_url, str) else None

    def locator(node, **detail):
        return {'captureSha256': original_hash, 'inputSha256': body_hash,
                'inputRepresentation': 'CAPTURE_BYTES' if original_hash == body_hash else 'DECODED_DERIVATIVE',
                'domVersion': DOM_VERSION,
                'path': node.path, 'nodeId': node.index,
                'offsetUnit': 'DECODED_UNICODE_CHARACTER',
                'start': node.start, 'startTagEnd': node.start_end, 'end': node.end,
                'endStatus': node.end_kind, **detail}

    page_signals = []

    def page_signal(kind, code, node, evidence):
        page_signals.append({'kind': kind, 'code': code, 'locator': locator(node),
                             'rawEvidence': evidence[:2048] if isinstance(evidence, str) else evidence,
                             'rawEvidenceExcerpted': isinstance(evidence, str) and len(evidence) > 2048,
                             'status': 'SOURCE_SIGNAL_ONLY'})

    # Share the acquisition gate's short-heading vocabulary. Source signals
    # must not turn an inert bootstrap or nested account menu into a challenge.
    inert_signal_nodes, head_signal_nodes = set(), set()
    for node in dom.nodes[1:]:
        if node.tag == 'head' or node.parent in head_signal_nodes:
            head_signal_nodes.add(node.index)
        if node.tag in INERT or node.hidden or node.parent in inert_signal_nodes:
            inert_signal_nodes.add(node.index)
            continue
        if node.tag == 'input' and (node.attrs.get('type') or '').lower() == 'password':
            page_signal('LOGIN', 'PASSWORD_INPUT_PRESENT', node, node.attrs)
        if node.tag in HEADINGS | {'title'}:
            title = ' '.join(' '.join(item for item in node.content if isinstance(item, str)).split())
            if len(title) <= 240 and (ACCESS_GATE_TEXT.search(title) or re.fullmatch(r'authentication\s+required', title, re.I)) and re.search(r'log[ -]?in|sign[ -]?in|authentication', title, re.I):
                page_signal('LOGIN', 'LOGIN_HEADING_PRESENT', node, title)
            if re.search(r'\b(captcha|verify\s+(?:you\s+are\s+)?human|checking\s+your\s+browser|security\s+check)\b', title, re.I):
                page_signal('CHALLENGE', 'CHALLENGE_HEADING_PRESENT', node, title)
            if re.search(r'\b(access\s+denied|forbidden|page\s+not\s+found|service\s+unavailable|internal\s+server\s+error|error\s+(?:40[134]|50[0234]))\b', title, re.I):
                page_signal('ERROR', 'ERROR_HEADING_PRESENT', node, title)
        marker = ' '.join((node.attrs.get('id') or '', node.attrs.get('class') or ''))
        if node.index not in head_signal_nodes and re.search(r'(?:^|[\s_-])(?:captcha|recaptcha|hcaptcha|cf-chl)(?:$|[\s_-])', marker, re.I):
            page_signal('CHALLENGE', 'CHALLENGE_MARKUP_PRESENT', node, marker)
    response_status = capture_ref.get('responseStatus', capture_ref.get('status'))
    if type(response_status) is int and response_status >= 400:
        page_signal('ERROR', 'HTTP_ERROR_STATUS', dom.nodes[0], response_status)
    if page_signals:
        gap('SOURCE_PAGE_REVIEW_REQUIRED', signalKinds=sorted({s['kind'] for s in page_signals}))

    def ancestors(node):
        while node.parent is not None:
            node = dom.nodes[node.parent]
            yield node

    def context(node):
        chain = [node, *ancestors(node)]
        owner = next((n for n in chain if 'itemscope' in n.attrs or 'typeof' in n.attrs
                      or any(k in n.attrs for k in ('data-model', 'data-sku', 'data-part'))), None)
        heading_refs = []
        # Scope headings are direct children of the nearest structural ancestors.
        # They are context signals, not asserted model identities.
        for scope in chain:
            headings = [dom.nodes[i] for i in scope.children
                        if dom.nodes[i].tag in HEADINGS and dom.nodes[i].start <= node.start]
            if headings:
                heading_refs = [locator(n) for n in headings[-1:]]
                break
        ui = next((n for n in chain if n.tag in ('nav', 'header', 'footer', 'form', 'button', 'input', 'select')
                   or n.attrs.get('role') in ('navigation', 'menu', 'banner', 'contentinfo')), None)
        return {'ownerLocator': locator(owner) if owner else None,
                'modelContext': {'status': 'SOURCE_SIGNALS_ONLY',
                                 'containerLocator': locator(owner) if owner else None,
                                 'attributes': {k: v for k, v in owner.attrs.items()
                                                if k in ('itemid', 'itemtype', 'typeof', 'about',
                                                         'data-model', 'data-sku', 'data-part')} if owner else {},
                                 'headingLocators': heading_refs},
                'headerLocators': heading_refs, 'noteLocators': [],
                'visibility': 'UNKNOWN', 'hiddenSignals': node.hidden,
                'contentRole': 'UI_SOURCE_CONTENT' if ui else 'CANDIDATE_SOURCE_CONTENT'}

    observation_chars = 0

    def observe(channel, node, raw, *, label=None, unit=None, loc=None, **extra):
        nonlocal observation_chars
        if len(observations) >= options.max_observations:
            gap('OBSERVATION_LIMIT', channel)
            return None
        size = sum(len(v) for v in (raw, label, unit) if isinstance(v, str))
        if observation_chars + size > options.max_observation_text_chars:
            gap('OBSERVATION_TEXT_LIMIT', channel)
            return None
        observation_chars += size
        identity = f'o{len(observations) + 1}'
        observation = {'observationId': identity, 'channel': channel,
                       'method': f'{VERSION}:{channel}', 'rawText': raw,
                       'rawValue': raw, 'rawLabel': label, 'rawUnit': unit,
                       'unitStatus': 'EXPLICIT' if unit is not None else 'UNKNOWN',
                       'locator': loc or locator(node), 'structuralStatus': 'SOURCE_STRUCTURE',
                       **context(node), **extra}
        observations.append(observation)
        channels[channel]['observationIds'].append(identity)
        return identity

    def descendants(node):
        stack = list(reversed(node.children))
        while stack:
            child = dom.nodes[stack.pop()]
            yield child
            stack.extend(reversed(child.children))

    def raw_value(node):
        for attr in ('content', 'value', 'datetime', 'resource', 'href', 'src'):
            if attr in node.attrs:
                return node.attrs[attr]
        return dom.text(node.index)

    structured_chars = 0
    structured_nodes = 0
    structured_path_chars = 0

    def json_objects(node, channel, raw):
        nonlocal structured_chars, structured_nodes, structured_path_chars
        structured_chars += len(raw)
        if structured_chars > options.max_structured_chars:
            gap('STRUCTURED_TEXT_LIMIT', channel, locator=locator(node))
            return
        try:
            value = _json_value(raw, options)
        except (_Limit, ValueError, RecursionError) as exc:
            reason = str(exc) if isinstance(exc, _Limit) or str(exc) in (
                'DUPLICATE_JSON_KEY', 'NONFINITE_JSON_NUMBER', 'JSON_UNPAIRED_SURROGATE') else 'INVALID_JSON'
            gap(reason, channel, locator=locator(node))
            return
        stack = [(value, '', None, None, None)]
        while stack:
            value, pointer, owner_id, relation, parent_value = stack.pop()
            structured_nodes += 1
            if structured_nodes > options.max_structured_nodes:
                gap('STRUCTURED_NODE_LIMIT', channel, locator=locator(node))
                return
            if isinstance(value, dict):
                pointers = {}
                for key in value:
                    # Check before copying a potentially enormous ancestor key
                    # into every descendant JSON pointer.
                    escaped_length = len(key) + key.count('~') + key.count('/')
                    length = len(pointer) + 1 + escaped_length
                    if length > options.max_path_chars or structured_path_chars + length > options.max_total_path_chars:
                        gap('STRUCTURED_PATH_LIMIT', channel, locator=locator(node, propertyPointer=pointer))
                        return
                    structured_path_chars += length
                    pointers[key] = pointer + '/' + key.replace('~', '~0').replace('/', '~1')
                object_id = f's{len(objects) + 1}'
                objects.append({'objectId': object_id, 'channel': channel,
                                'locator': locator(node, propertyPointer=pointer),
                                'rawProperties': {k: v if not isinstance(v, (dict, list)) else
                                    {'propertyPointer': pointers[k]}
                                    for k, v in value.items()}, 'parentObjectId': owner_id,
                                'relation': relation})
                if owner_id:
                    relationships.append({'fromObjectId': owner_id, 'toObjectId': object_id,
                                          'rawRelation': relation, 'status': 'SOURCE_DECLARED'})
                for key, item in reversed(list(value.items())):
                    child_pointer = pointers[key]
                    stack.append((item, child_pointer, object_id, key, value))
            elif isinstance(value, list):
                for i in range(len(value) - 1, -1, -1):
                    length = len(pointer) + 1 + len(str(i))
                    if length > options.max_path_chars or structured_path_chars + length > options.max_total_path_chars:
                        gap('STRUCTURED_PATH_LIMIT', channel, locator=locator(node, propertyPointer=pointer))
                        return
                    structured_path_chars += length
                    stack.append((value[i], pointer + '/' + str(i), owner_id, relation, value))
            else:
                unit_key = next((k for k in ('unitText', 'unitCode') if isinstance(parent_value, dict)
                                 and relation == 'value' and isinstance(parent_value.get(k), str)), None)
                observe(channel, node, value, label=relation,
                        unit=parent_value[unit_key] if unit_key else None,
                        loc=locator(node, propertyPointer=pointer), structuredObjectId=owner_id,
                        unitLocator=locator(node, propertyPointer=pointer.rsplit('/', 1)[0] + '/' + unit_key)
                            if unit_key else None)

    metadata_ids = {}
    for node in dom.nodes[1:]:
        for channel, owner_attr, relation_attr in (('microdata', 'itemscope', 'itemprop'),
                                                  ('rdfa', 'typeof', 'rel')):
            if owner_attr not in node.attrs:
                continue
            object_id = f's{len(objects) + 1}'
            metadata_ids[channel, node.index] = object_id
            parent = next((p for p in ancestors(node) if owner_attr in p.attrs), None)
            parent_id = metadata_ids.get((channel, parent.index)) if parent else None
            objects.append({'objectId': object_id, 'channel': channel, 'locator': locator(node),
                            'rawAttributes': node.attrs, 'parentObjectId': parent_id,
                            'relation': node.attrs.get(relation_attr) or node.attrs.get('property')})
            if parent_id:
                relationships.append({'fromObjectId': parent_id, 'toObjectId': object_id,
                                      'rawRelation': node.attrs.get(relation_attr) or node.attrs.get('property'),
                                      'status': 'SOURCE_DECLARED'})

    # Independent metadata channels. Scripts and JSON attributes are data only.
    for node in dom.nodes[1:]:
        attrs = node.attrs
        if node.tag == 'script':
            mime = (attrs.get('type') or '').split(';', 1)[0].strip().lower()
            if mime in ('application/ld+json', 'application/json'):
                json_objects(node, 'jsonld' if mime == 'application/ld+json' else 'declarative', dom.text(node.index))
            elif dom.text(node.index).strip() or attrs.get('src'):
                gap('EXECUTABLE_SCRIPT_NOT_EVALUATED', 'declarative', locator=locator(node))
        for name, value in attrs.items():
            if name.startswith('data-') and isinstance(value, str) and value.lstrip().startswith(('{', '[')):
                json_objects(node, 'declarative', value)
        if node.tag == 'meta' and (attrs.get('name') or attrs.get('property')):
            observe('declarative', node, attrs.get('content'), label=attrs.get('name') or attrs.get('property'),
                    loc=locator(node, attribute='content'))
        for channel, owner_attr, property_attr in (('microdata', 'itemscope', 'itemprop'),
                                                    ('rdfa', 'typeof', 'property')):
            if property_attr in attrs:
                owner = next((p for p in ancestors(node) if owner_attr in p.attrs), None)
                if owner is None and owner_attr not in attrs:
                    gap('PROPERTY_OWNER_UNKNOWN', channel, locator=locator(node))
                observe(channel, node, raw_value(node), label=attrs[property_attr],
                        loc=locator(node, attribute=property_attr),
                        ownerLocator=locator(owner) if owner else locator(node),
                        structuredObjectId=metadata_ids.get((channel, owner.index)) if owner else
                            metadata_ids.get((channel, node.index)),
                        nestedObject='itemscope' in attrs or 'typeof' in attrs)
            if channel == 'microdata' and attrs.get('itemref'):
                gap('MICRODATA_ITEMREF_NOT_RESOLVED', channel, locator=locator(node))

    # Text, list, definition lists, explicit labels and structural sibling pairs.
    id_nodes = {}
    for node in dom.nodes[1:]:
        if node.attrs.get('id'):
            id_nodes.setdefault(node.attrs['id'], node)
    for node in dom.nodes[1:]:
        if node.tag in INERT or any(p.tag in INERT for p in ancestors(node)):
            continue
        text_value = None
        if node.tag in BLOCKS or node.tag in HEADINGS:
            text_value = dom.text(node.index)
            if text_value.strip():
                observe('text', node, text_value, textRole='HEADING' if node.tag in HEADINGS else node.tag.upper())
        if node.tag == 'dt':
            siblings = dom.nodes[node.parent].children
            position = siblings.index(node.index)
            for sibling_id in siblings[position + 1:]:
                sibling = dom.nodes[sibling_id]
                if sibling.tag == 'dt':
                    break
                if sibling.tag == 'dd':
                    observe('dom', sibling, dom.text(sibling_id), label=text_value,
                            labelLocator=locator(node), pairMethod='DEFINITION_LIST')
        if node.tag == 'label' and node.attrs.get('for'):
            target = id_nodes.get(node.attrs['for'])
            if target:
                observe('dom', target, raw_value(target), label=dom.text(node.index),
                        labelLocator=locator(node), pairMethod='LABEL_FOR')
        # Preserve custom-tag pairs without requiring site-specific class names.
        children = [dom.nodes[i] for i in node.children]
        if (len(children) == 2 and node.tag not in ('html', 'head', 'body', 'table', 'tr')
                and not any(c.tag in INERT or c.tag in HEADINGS for c in children)
                and all(c.tag not in ('dl', 'dt', 'dd', 'table', 'ul', 'ol') for c in children)):
            label, value = children
            label_text, value_text = dom.text(label.index), dom.text(value.index)
            if label_text.strip() and value_text.strip() and len(label_text) <= 256:
                observe('dom', value, value_text, label=label_text,
                        labelLocator=locator(label), pairMethod='TWO_CHILD_STRUCTURAL_CANDIDATE',
                        structuralStatus='CANDIDATE_PAIR_UNVERIFIED')
        elif (node.tag not in VOID | INERT | BLOCKS | HEADINGS | {'html', 'head', 'body', 'table', 'tr', 'td', 'th'}
              and not node.children):
            leaf_text = dom.text(node.index)
            if leaf_text.strip():
                observe('dom', node, leaf_text, structuralStatus='TEXT_FRAGMENT_UNASSOCIATED')
    root_text = ''.join(v for v in dom.nodes[0].content if isinstance(v, str))
    if root_text.strip():
        observe('text', dom.nodes[0], root_text, structuralStatus='TEXT_FRAGMENT_UNASSOCIATED')
        gap('UNSTRUCTURED_DOCUMENT_TEXT', 'text', locator=locator(dom.nodes[0]))

    # Table cells retain raw row/column/spans and a readable occupancy grid.
    used_cells, used_slots = 0, 0
    for table in (n for n in dom.nodes[1:] if n.tag == 'table'):
        table_id = f't{len(tables) + 1}'
        rows = [n for n in descendants(table) if n.tag == 'tr'
                and next((p.index for p in ancestors(n) if p.tag == 'table'), None) == table.index]
        cells, grid, defects = [], {}, []
        caption_nodes = [n for n in descendants(table) if n.tag == 'caption']
        notes = [n for n in descendants(table) if n.tag == 'tfoot']
        for ri, row in enumerate(rows):
            if ri >= options.max_table_rows:
                defects.append('TABLE_ROW_LIMIT')
                break
            column = 0
            row_cells = [dom.nodes[i] for i in row.children if dom.nodes[i].tag in ('th', 'td')]
            for node in row_cells:
                if any(child.tag == 'table' for child in descendants(node)):
                    defects.append('NESTED_TABLE_IN_CELL')
                while (ri, column) in grid:
                    column += 1
                if used_cells >= options.max_table_cells or column >= options.max_table_columns:
                    defects.append('TABLE_CELL_OR_COLUMN_LIMIT')
                    break
                used_cells += 1
                spans = {}
                for name in ('rowspan', 'colspan'):
                    raw = node.attrs.get(name, '1')
                    try:
                        parsed = int(raw)
                        if not 1 <= parsed <= (options.max_table_rows if name == 'rowspan' else options.max_table_columns):
                            raise ValueError()
                    except (ValueError, TypeError):
                        defects.append('UNSUPPORTED_OR_INVALID_TABLE_SPAN')
                        parsed = 1
                    spans[name] = parsed
                if ri + spans['rowspan'] > options.max_table_rows or column + spans['colspan'] > options.max_table_columns:
                    defects.append('TABLE_SPAN_LIMIT')
                    break
                used_slots += spans['rowspan'] * spans['colspan']
                if used_slots > options.max_table_grid_slots:
                    defects.append('TABLE_GRID_SLOT_LIMIT')
                    break
                cell_id = f'{table_id}:c{len(cells) + 1}'
                cell = {'cellId': cell_id, 'row': ri, 'column': column,
                        'rowspan': spans['rowspan'], 'colspan': spans['colspan'],
                        'rawRowspan': node.attrs.get('rowspan'), 'rawColspan': node.attrs.get('colspan'),
                        'tag': node.tag, 'rawText': dom.text(node.index), 'rawAttributes': node.attrs,
                        'locator': locator(node), 'headerCellIds': [], 'noteLocators': [locator(n) for n in notes]}
                cells.append(cell)
                for r in range(ri, ri + spans['rowspan']):
                    for c in range(column, column + spans['colspan']):
                        if (r, c) in grid:
                            defects.append('TABLE_SPAN_OVERLAP')
                        else:
                            grid[r, c] = cell_id
                column += spans['colspan']
        if any(r >= len(rows) for r, c in grid):
            defects.append('TABLE_SPAN_BEYOND_SOURCE_ROWS')
        explicit_headers = {c['rawAttributes'].get('id'): c['cellId'] for c in cells
                            if c['tag'] == 'th' and c['rawAttributes'].get('id')}
        header_cells = {c['cellId']: c for c in cells if c['tag'] == 'th'}
        for cell in cells:
            explicit = (cell['rawAttributes'].get('headers') or '').split()
            if explicit:
                cell['headerCellIds'] = [explicit_headers[h] for h in explicit if h in explicit_headers]
                if any(h not in explicit_headers for h in explicit):
                    defects.append('TABLE_HEADER_REFERENCE_UNRESOLVED')
            else:
                candidates = {grid.get((r, cell['column'])) for r in range(cell['row'] + 1)}
                candidates.update(grid.get((cell['row'], c)) for c in range(cell['column'] + 1))
                cell['headerCellIds'] = sorted((key for key in candidates if key in header_cells
                    and key != cell['cellId']), key=lambda key: (header_cells[key]['row'], header_cells[key]['column']))
            cell['headerAssociation'] = 'EXPLICIT' if explicit else 'STRUCTURAL_CANDIDATE'
            node = dom.nodes[cell['locator']['nodeId']]
            observe('tables', node, cell['rawText'], tableId=table_id, cellId=cell['cellId'],
                    row=cell['row'], column=cell['column'], rowspan=cell['rowspan'], colspan=cell['colspan'],
                    headerCellIds=cell['headerCellIds'], noteLocators=cell['noteLocators'])
        height = max((r for r, c in grid), default=-1) + 1
        width = max((c for r, c in grid), default=-1) + 1
        readable = [[grid.get((r, c)) for c in range(width)] for r in range(height)]
        if any(value is None for row in readable for value in row):
            defects.append('TABLE_RAGGED_GRID')
        tables.append({'tableId': table_id, 'locator': locator(table), 'cells': cells, 'grid': readable,
                       'captionLocators': [locator(n) for n in caption_nodes],
                       'noteLocators': [locator(n) for n in notes],
                       'structuralStatus': 'PARTIAL' if defects else 'SOURCE_STRUCTURE',
                       'gaps': sorted(set(defects))})
        for defect in sorted(set(defects)):
            gap(defect, 'tables', locator=locator(table))
        if not cells:
            gap('TABLE_WITHOUT_SUPPORTED_ROW_CELLS', 'tables', locator=locator(table))

    base_node = next((n for n in dom.nodes[1:] if n.tag == 'base' and n.attrs.get('href')), None)
    base_url = urljoin(source_url or '', base_node.attrs['href']) if base_node else source_url
    # Reserve the same bounded link slots before DOM thumbnails can exhaust them.
    # These are capture-scoped inert edges; row ownership is checked downstream.
    from .jsonld_media import image_records, VERSION as JSONLD_MEDIA_VERSION
    structured_images, _ = image_records({
        'structuredObjects': objects, 'observations': observations})
    for image in structured_images:
        if len(links) >= options.max_links:
            gap('LINK_LIMIT', 'media_links')
            break
        node = dom.nodes[image['locator']['nodeId']]
        record = {**context(node), **image, 'proposalId': f'l{len(links) + 1}', 'kind': 'media_links',
                  'materialClass': 'IMAGE', 'rawLabel': '', 'rawAttributes': {},
                  'baseLocator': None, 'resolutionSourceUrl': source_url,
                  'syntacticallyHttp': True, 'dispatchAuthorized': False,
                  'sourceRole': 'UNDETERMINED', 'acquisitionState': 'NOT_ACQUIRED'}
        links.append(record)
        gap('LINKED_RESOURCE_NOT_ACQUIRED_OR_READ', 'media_links', proposalId=record['proposalId'])
    for node in dom.nodes[1:]:
        candidates = []
        if node.tag in ('a', 'link', 'area') and node.attrs.get('href'):
            candidates.append(('href', node.attrs['href']))
        if node.tag in ('img', 'source', 'video', 'audio', 'iframe', 'embed') and node.attrs.get('src'):
            candidates.append(('src', node.attrs['src']))
        if node.tag == 'object' and node.attrs.get('data'):
            candidates.append(('data', node.attrs['data']))
        if node.attrs.get('poster'):
            candidates.append(('poster', node.attrs['poster']))
        if node.tag in MEDIA_ELEMENTS:
            for attribute in sorted(LAZY_MEDIA_URL_ATTRIBUTES & node.attrs.keys()):
                raw = node.attrs[attribute]
                if (not isinstance(raw, str) or not raw.strip()
                        or raw.lower().strip() in ('true', 'false')
                        or raw.lstrip().startswith(('{', '[', '${', 'url('))):
                    gap('LAZY_MEDIA_ATTRIBUTE_UNSUPPORTED', 'media_links', locator=locator(node, attribute=attribute))
                else:
                    candidates.append((attribute, raw))
            for attribute in sorted(LAZY_MEDIA_SRCSET_ATTRIBUTES & node.attrs.keys()):
                gap('LAZY_SRCSET_NOT_PARSED', 'media_links', locator=locator(node, attribute=attribute))
            for attribute in sorted(node.attrs):
                if (attribute.startswith('data-') and re.search(r'(?:src|srcset|image|lazy)', attribute)
                        and attribute not in LAZY_MEDIA_URL_ATTRIBUTES | LAZY_MEDIA_SRCSET_ATTRIBUTES):
                    gap('LAZY_MEDIA_ATTRIBUTE_UNSUPPORTED', 'media_links', locator=locator(node, attribute=attribute))
            if ((node.attrs.get('loading') or '').lower() == 'lazy' and not candidates
                    and not LAZY_MEDIA_SRCSET_ATTRIBUTES & node.attrs.keys()):
                gap('LAZY_MEDIA_SOURCE_NOT_PRESENT', 'media_links', locator=locator(node))
        if node.attrs.get('srcset'):
            # Data URLs/commas and full srcset grammar require a dedicated parser.
            gap('SRCSET_NOT_PARSED', 'media_links', locator=locator(node, attribute='srcset'))
        for attribute, raw in candidates:
            if len(links) >= options.max_links:
                gap('LINK_LIMIT', 'navigation_links')
                break
            try:
                resolved = urljoin(base_url or '', raw)
                split = urlsplit(resolved)
                fetchable = split.scheme.lower() in ('http', 'https') and bool(split.hostname)
                extension = split.path.lower()
            except ValueError:
                resolved, fetchable, extension = None, False, ''
            document = (extension.endswith(('.pdf', '.doc', '.docx', '.xls', '.xlsx', '.odt'))
                        or (node.attrs.get('type') or '').lower() == 'application/pdf'
                        or 'download' in node.attrs)
            media = node.tag in ('img', 'source', 'video', 'audio') or attribute == 'poster' or extension.endswith(
                ('.jpg', '.jpeg', '.png', '.webp', '.gif', '.svg', '.avif', '.mp4', '.webm'))
            channel = 'document_links' if document else 'media_links' if media else 'navigation_links'
            record = {'proposalId': f'l{len(links) + 1}', 'kind': channel,
                      'rawUrl': raw, 'resolvedUrl': resolved, 'locator': locator(node, attribute=attribute),
                      'rawLabel': dom.text(node.index), 'rawAttributes': node.attrs,
                      'baseLocator': locator(base_node, attribute='href') if base_node else None,
                      'resolutionSourceUrl': source_url, 'syntacticallyHttp': fetchable,
                      'dispatchAuthorized': False, 'sourceRole': 'UNDETERMINED',
                      'acquisitionState': 'NOT_ACQUIRED', **context(node)}
            links.append(record)
            observe(channel, node, raw, loc=record['locator'], proposalId=record['proposalId'])
            if not fetchable:
                gap('NON_HTTP_OR_UNRESOLVED_LINK', channel, locator=record['locator'])
            if document or media:
                gap('LINKED_RESOURCE_NOT_ACQUIRED_OR_READ', channel, proposalId=record['proposalId'])
            if node.tag == 'iframe':
                gap('FRAME_CONTENT_NOT_READ', 'navigation_links', locator=locator(node))
    if any(n.tag in ('script', 'template', 'iframe') for n in dom.nodes[1:]):
        gap('BROWSER_STATE_NOT_OBSERVED')
    gap('BROWSER_AUDIT_NOT_PERFORMED')
    global_partial = any(g['code'] in {'HTML_BYTE_LIMIT', 'DOM_NODE_LIMIT', 'DOM_DEPTH_LIMIT', 'DOM_TEXT_LIMIT',
        'DOM_PATH_LIMIT', 'DOM_TOTAL_PATH_LIMIT',
        'HTML_PARSE_FAILURE', 'DECODING_REPLACEMENTS', 'UNKNOWN_DECLARED_ENCODING', 'NON_TEXT_ENCODING_REJECTED',
        'UNSUPPORTED_HTML_ENCODING', 'NON_SCALAR_UNICODE_REPAIRED', 'INVALID_UNICODE_CHARACTER_REFERENCE_REPAIRED',
        'DUPLICATE_HTML_ATTRIBUTE', 'IMPLICIT_END_REPAIR', 'UNMATCHED_END_TAG', 'UNCLOSED_TAGS'} for g in gaps)
    for name, channel in channels.items():
        channel['structuredObjectIds'] = [obj['objectId'] for obj in objects if obj['channel'] == name]
        channel['tableIds'] = [table['tableId'] for table in tables] if name == 'tables' else []
        channel['linkProposalIds'] = [link['proposalId'] for link in links if link['kind'] == name]
        channel['state'] = ('UNSUPPORTED' if unsupported_body else
                            'PARTIAL' if channel['gaps'] or global_partial else
                            'RESULT' if channel['observationIds'] or channel['structuredObjectIds'] or channel['tableIds']
                            or channel['linkProposalIds'] else 'EMPTY_IN_SCOPE')
        channel['remainingDependencies'] = [g['code'] for g in channel['gaps']]
    node_records = [{'nodeId': n.index, 'tag': n.tag, 'attributes': n.attrs, 'parentNodeId': n.parent,
                     'childNodeIds': n.children, 'locator': locator(n),
                     'visibility': 'UNKNOWN', 'hiddenSignals': n.hidden,
                     'directText': [v for v in n.content if isinstance(v, str)],
                     **({'synthetic': 'RAW_END_TAG_TEXT_BOUNDARY'} if n.index in dom.synthetic else {})} for n in dom.nodes]
    result = {'version': VERSION, 'jsonldMediaVersion': JSONLD_MEDIA_VERSION,
              'captureRef': dict(capture_ref), 'compositionRef': composition_ref,
              'bodySha256': body_hash, 'captureOriginalSha256': original_hash,
              'originalHashVerification': 'SAME_VERIFIED_INPUT' if original_hash == body_hash else 'CALLER_REQUIRED',
              'encoding': encoding, 'options': asdict(options),
              'dom': {'version': DOM_VERSION, 'nodes': node_records,
                      'treeSemantics': 'LEXICAL_NOT_HTML5_BROWSER_DOM'},
              'channels': channels, 'observations': observations, 'structuredObjects': objects,
              'relationships': relationships, 'tables': tables, 'linkProposals': links, 'gaps': gaps,
              'pageSignals': page_signals, 'productPageStatus': 'NOT_ASSERTED',
              'pageDependencies': ['SOURCE_PAGE_REVIEW'] if page_signals else [],
              'capabilities': {'httpHtml': True, 'browser': False, 'pdf': False, 'ocr': False,
                               'mediaAcquisition': False, 'ai': False},
              'applicabilityStatus': 'NOT_EVALUATED', 'approvalStatus': 'NOT_EVALUATED'}
    if causal_policy is not None:
        result['causalPolicy'] = causal_policy
        result['htmlCausalPolicy'] = assess(dom, result, objects)
    # Count serialized chunks before freezing. This never constructs the complete
    # JSON string, and the DOM path budget is enforced before building each path.
    # A clipped artifact cannot retain dangling observation/object/cell references.
    size = 0
    for chunk in json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(',', ':')).iterencode(result):
        size += len(chunk.encode('utf-8'))
        if size > options.max_output_bytes:
            omitted = {name: len(result[name]) for name in
                       ('observations', 'structuredObjects', 'relationships', 'tables', 'linkProposals')}
            omitted['domNodes'] = len(node_records)
            gap_counts = {}
            for item in gaps:
                gap_counts[item['code']] = gap_counts.get(item['code'], 0) + 1
            limit_gap = {'code': 'EXTRACTION_OUTPUT_LIMIT', 'maximumBytes': options.max_output_bytes,
                         'observedSerializedBytesAtStop': size, 'omittedCounts': omitted}
            result.update({'observations': [], 'structuredObjects': [], 'relationships': [], 'tables': [],
                           'linkProposals': [], 'gaps': [limit_gap],
                           'omittedGapCounts': gap_counts,
                           'dom': {'version': DOM_VERSION, 'nodes': [],
                                   'treeSemantics': 'LEXICAL_NOT_HTML5_BROWSER_DOM',
                                   'omittedBecause': 'EXTRACTION_OUTPUT_LIMIT'},
                           'pageSignals': [{'kind': s['kind'], 'code': s['code'],
                                            'status': 'OMITTED_WITH_OUTPUT_LIMIT'} for s in page_signals[:100]],
                           'channels': {name: {'state': 'PARTIAL', 'scope': 'RETAINED_HTTP_HTML',
                               'observationIds': [], 'structuredObjectIds': [], 'tableIds': [],
                               'linkProposalIds': [], 'gaps': [limit_gap],
                               'remainingDependencies': ['EXTRACTION_OUTPUT_LIMIT']} for name in CHANNELS}})
            if causal_policy is not None:
                result['htmlCausalPolicy'].update(identitySafe=False, reasons=['CAUSAL_SOURCE_INCOMPLETE'],
                    effectiveCompleteNodeIds=[], valueHoldSpans=[], gapDecisions=[], guards=[], productNodeId=None)
            break
    return freeze(result)



def ordered_extraction(extraction, body):
    """Transient proof-only mixed content; default persisted extraction is unchanged."""
    if not isinstance(body, bytes) or hashlib.sha256(body).hexdigest() != extraction.get('bodySha256'):
        raise ValueError('ORDERED_CAPTURE_HASH_MISMATCH')
    options = HtmlExtractionOptions.from_value(extraction.get('options'))
    if len(body) > options.max_bytes:
        raise ValueError('ORDERED_CAPTURE_INCOMPLETE')
    text, encoding = _decode(body, extraction.get('captureRef', {}).get('declaredEncoding'))
    if freeze(encoding) != freeze(extraction.get('encoding')) or encoding.get('losses'):
        raise ValueError('ORDERED_ENCODING_MISMATCH')
    causal = extraction.get('causalPolicy')
    dom = _DOM(text, options, boundary_text=True,
               **({'causal_policy': causal} if causal is not None else {}))
    try:
        dom.feed(text)
        dom.close()
        dom.finish()
    except (_Limit, ValueError, AssertionError, RecursionError) as error:
        raise ValueError('ORDERED_DOM_INCOMPLETE') from error
    records = extraction['dom']['nodes']
    if len(records) != len(dom.nodes):
        raise ValueError('ORDERED_DOM_MISMATCH')
    enriched = []
    for record, node in zip(records, dom.nodes):
        loc = record['locator']
        if (record['nodeId'] != node.index or record['tag'] != node.tag or record['attributes'] != node.attrs
                or record['parentNodeId'] != node.parent or list(record['childNodeIds']) != node.children
                or list(record['directText']) != [v for v in node.content if isinstance(v, str)]
                or list(record['hiddenSignals']) != node.hidden
                or (loc['start'], loc['startTagEnd'], loc['end'], loc['endStatus'])
                != (node.start, node.start_end, node.end, node.end_kind)):
            raise ValueError('ORDERED_DOM_MISMATCH')
        enriched.append({**record, 'content': list(node.content)})
    from .gate_html5 import build_gate_html5_view
    try:
        view = build_gate_html5_view(extraction, body, effective_byte_limit=options.max_bytes,
                                     decoded_text=text, encoding=encoding, options=options)
    except Exception:
        view = None  # A failed gate parser cannot authorize visible identity.
    from .html_model import FrozenDict
    ordered = freeze({**extraction, 'dom': {**extraction['dom'], 'nodes': enriched,
                                           'orderedInputSha256': extraction['bodySha256']}})
    return FrozenDict({**ordered, '_gate_html5_view': view})
