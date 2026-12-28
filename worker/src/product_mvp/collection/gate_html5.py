"""Bounded, transient HTML5 gate tree; persisted lexical extraction is untouched."""
import hashlib
from bisect import bisect_right
import re
import unicodedata
from urllib.parse import urljoin

from .html_model import HtmlExtractionOptions, FrozenDict, freeze

VERSION = 'HTML5LIB_1_1_GATE_INERT_V1'
HTML = 'http://www.w3.org/1999/xhtml'


class GateHtml5View(FrozenDict):
    """JSON-compatible transient data; a JSON roundtrip loses this trusted type."""

    def __init__(self, input_sha256, source_url, nodes, raw_sources, projected, diagnostics, complete):
        dict.__init__(self, input_sha256=input_sha256, source_url=source_url, nodes=nodes,
                      raw_sources=raw_sources, projected=projected, diagnostics=diagnostics, complete=complete)

    input_sha256 = property(lambda self: self['input_sha256'])
    source_url = property(lambda self: self['source_url'])
    nodes = property(lambda self: self['nodes'])
    raw_sources = property(lambda self: self['raw_sources'])
    projected = property(lambda self: self['projected'])
    diagnostics = property(lambda self: self['diagnostics'])
    complete = property(lambda self: self['complete'])


def _controls(value):
    return any(unicodedata.category(char) in {'Cc', 'Cf'} and char not in '\t\n\r' for char in value)


def build_gate_html5_view(extraction, body, *, effective_byte_limit, decoded_text, encoding, options):
    import html5lib
    from html5lib.constants import tokenTypes
    from html5lib.treebuilders import getTreeBuilder

    options = HtmlExtractionOptions.from_value(options)
    if freeze(extraction['options']) != freeze(options.__dict__):
        raise ValueError('HTML5_OPTIONS_BINDING')
    if (not isinstance(body, bytes) or type(effective_byte_limit) is not int
            or not 0 < effective_byte_limit <= options.max_bytes or len(body) > effective_byte_limit
            or hashlib.sha256(body).hexdigest() != extraction['bodySha256']):
        raise ValueError('HTML5_INPUT_BINDING')
    text = decoded_text
    if freeze(encoding) != freeze(extraction['encoding']) or encoding.get('losses'):
        raise ValueError('HTML5_ENCODING_BINDING')
    if html5lib.__version__ != '1.1':
        raise ValueError('HTML5_PARSER_VERSION')
    normalized = text.replace('\r\n', '\n').replace('\r', '\n')
    crlf = [match.start() + 1 - index for index, match in enumerate(re.finditer('\r\n', text))]
    lines = [0] + [match.end() for match in re.finditer('\n', normalized)]
    legacy = {node['nodeId']: node for node in extraction['dom']['nodes']}
    ends = {}
    for node in legacy.values():
        ends.setdefault(node['locator'].get('startTagEnd'), []).append(node)
    diagnostics, raw_controls, tokens = [], [], []
    allocations = [0]
    base = getTreeBuilder('etree')

    class Element(base.elementClass):
        def __init__(self, *args, **kwargs):
            allocations[0] += 1
            if allocations[0] > options.max_nodes:
                raise ValueError('HTML5_NODE_LIMIT')
            super().__init__(*args, **kwargs)
            self.gate_origin = None
            self.gate_clone = False

        def cloneNode(self):
            clone = super().cloneNode()
            clone.gate_origin, clone.gate_clone = self.gate_origin, True
            return clone

    class Tree(base):
        elementClass = Element

        def createElement(self, token):
            node = super().createElement(token)
            node.gate_origin = token.get('_gate_origin')
            return node

        def insertElementNormal(self, token):
            if len(self.openElements) >= options.max_depth:
                raise ValueError('HTML5_DEPTH_LIMIT')
            node = super().insertElementNormal(token)
            node.gate_origin = token.get('_gate_origin')
            return node

    class TokenStream:
        def __init__(self, wrapped, parser):
            object.__setattr__(self, 'wrapped', wrapped)
            object.__setattr__(self, 'parser', parser)

        def __getattr__(self, name):
            return getattr(self.wrapped, name)

        def __setattr__(self, name, value):
            setattr(self.wrapped, name, value)

        def __iter__(self):
            previous = 0
            for token in self.wrapped:
                if len(tokens) >= options.max_nodes + options.max_observations:
                    raise ValueError('HTML5_TOKEN_LIMIT')
                line, col = self.wrapped.stream.position()
                position = min(len(normalized), lines[min(line - 1, len(lines) - 1)] + col)
                end = position + bisect_right(crlf, position)
                scope = {node.name for node in self.parser.tree.openElements}
                if token.get('name') == 'main':
                    scope.add('main')
                if _controls(text[previous:end]):
                    raw_controls.append(('main' in scope, 'body' in scope, previous, end))
                if token['type'] != tokenTypes['ParseError']:
                    previous = end
                origin = None
                if token['type'] == tokenTypes['StartTag']:
                    matches = [node for node in ends.get(end, ()) if node['tag'].casefold() == token['name'].casefold()]
                    origin = {'token': len(tokens), 'end': end,
                              'legacy': matches[0]['nodeId'] if len(matches) == 1 else None}
                token['_gate_origin'] = origin
                tokens.append(token['type'])
                yield token

    class Parser(html5lib.HTMLParser):
        def mainLoop(self):
            self.tokenizer = TokenStream(self.tokenizer, self)
            return super().mainLoop()

        def parseError(self, errorcode='unknown', datavars=None):
            if len(self.errors) >= options.max_observations:
                raise ValueError('HTML5_ERROR_LIMIT')
            return super().parseError(errorcode, datavars)

    parser = Parser(tree=Tree, namespaceHTMLElements=True)
    parser.parse(text, scripting=False)
    records, wrappers, crosswalk = [], [], {}
    pending = [(parser.tree.document, None, 0)]
    total_path = total_text = 0
    while pending:
        element, parent, depth = pending.pop()
        if depth > options.max_depth or len(records) >= options.max_nodes:
            raise ValueError('HTML5_TREE_LIMIT')
        if element is not parser.tree.document and (not isinstance(element._element.tag, str)
                or element._element.tag.startswith('<')):
            continue
        node_id = len(records)
        tag = '#document' if parent is None else element.name
        attrs = {}
        for key, value in element.attributes.items():
            if key.startswith('{http://www.w3.org/2000/xmlns/}'):
                key = 'xmlns:' + key.split('}', 1)[1]
            elif key.startswith('{http://www.w3.org/XML/1998/namespace}'):
                key = 'xml:' + key.split('}', 1)[1]
            attrs[key] = value
        origin = getattr(element, 'gate_origin', None)
        old = legacy.get(origin['legacy']) if origin and origin['legacy'] is not None else None
        path = '' if parent is None else records[parent]['locator']['path'] + '/' + tag + '[' + str(node_id) + ']'
        total_path += len(path)
        if len(path) > options.max_path_chars or total_path > options.max_total_path_chars:
            raise ValueError('HTML5_PATH_LIMIT')
        locator = {'nodeId': node_id, 'domVersion': VERSION, 'inputSha256': extraction['bodySha256'],
                   'inputRepresentation': 'CAPTURE_BYTES', 'path': path,
                   'sourceToken': origin['token'] if origin else None}
        if old:
            locator.update({key: value for key, value in old['locator'].items() if key not in {'nodeId', 'domVersion', 'path'}})
            crosswalk.setdefault(old['nodeId'], []).append(node_id)
        if parent is None:
            crosswalk[0] = [0]
        hidden = list(records[parent]['hiddenSignals']) if parent is not None else []
        if 'hidden' in attrs:
            hidden.append('hidden-attribute')
        if attrs.get('aria-hidden', '').lower() == 'true':
            hidden.append('aria-hidden')
        if re.search(r'display\s*:\s*none|visibility\s*:\s*hidden', attrs.get('style', ''), re.I):
            hidden.append('inline-css-hidden')
        records.append({'nodeId': node_id, 'tag': tag, 'namespace': getattr(element, 'namespace', None),
                        'attributes': attrs, 'parentNodeId': parent, 'childNodeIds': [], 'content': [],
                        'directText': [], 'text': '', 'hiddenSignals': hidden, 'locator': locator,
                        'synthetic': origin is None, 'cloned': getattr(element, 'gate_clone', False)})
        wrappers.append(element)
        if parent is not None:
            records[parent]['childNodeIds'].append(node_id)
        for child in reversed(element.childNodes):
            pending.append((child, node_id, depth + 1))
    ids = {id(element): index for index, element in enumerate(wrappers)}
    for node, element in zip(records, wrappers):
        content = [element._element.text] if element._element.text else []
        for child in element.childNodes:
            if id(child) in ids:
                content.append(ids[id(child)])
            if child._element.tail:
                content.append(child._element.tail)
        node['content'] = content
        node['directText'] = [item for item in content if isinstance(item, str)]
        total_text += sum(map(len, node['directText']))
    if total_text > options.max_text_chars:
        raise ValueError('HTML5_TEXT_LIMIT')
    subtree_chars = 0
    for node in reversed(records):
        node['text'] = ''.join(item if isinstance(item, str) else records[item]['text'] for item in node['content'])
        subtree_chars += len(node['text'])
        if subtree_chars > options.max_output_bytes:
            raise ValueError('HTML5_OUTPUT_LIMIT')
    roots = [node for node in records if node['tag'] == 'main' or node['attributes'].get('role') == 'main']
    roots = roots or [node for node in records if node['tag'] == 'body']
    main_scope = any(node['tag'] == 'main' or node['attributes'].get('role') == 'main' for node in roots)
    for in_main, in_body, start, end in raw_controls:
        if in_main if main_scope else in_body:
            diagnostics.append({'code': 'HTML5_RAW_CONTROL', 'start': start, 'end': end})
    root_ids = {node['nodeId'] for node in roots}
    for node in records:
        ancestor = node
        while ancestor and ancestor['nodeId'] not in root_ids:
            ancestor = records[ancestor['parentNodeId']] if ancestor['parentNodeId'] is not None else None
        if ancestor and (_controls(''.join(node['directText'])) or any(_controls(value) for value in node['attributes'].values())):
            diagnostics.append({'code': 'HTML5_DOM_CONTROL', 'nodeId': node['nodeId']})
    raw_sources = []
    for node in records:
        attrs = node['attributes']
        mime = attrs.get('type', '').split(';', 1)[0].strip().casefold()
        if node['tag'] == 'script' and mime in {'application/json', 'application/ld+json'}:
            raw_sources.append({'channel': 'jsonld' if mime == 'application/ld+json' else 'declarative',
                                'raw_text': node['text'], 'html5node_id': node['nodeId'], 'locator': node['locator'],
                                'mime_type': mime, 'attribute': None})
        for key, value in attrs.items():
            if key.startswith('data-') and value.lstrip().startswith(('{', '[')):
                raw_sources.append({'channel': 'declarative', 'raw_text': value, 'html5node_id': node['nodeId'],
                                    'locator': node['locator'], 'mime_type': None, 'attribute': key})
    def remap(value):
        if isinstance(value, dict):
            result = {key: remap(item) for key, item in value.items()}
            if 'nodeId' in value and 'tag' not in value:
                mapped = crosswalk.get(value['nodeId'], ())
                result['nodeId'] = mapped[0] if len(mapped) == 1 else None
                if len(mapped) != 1:
                    result['html5Unmapped'] = True
            return result
        if isinstance(value, (list, tuple)):
            return [remap(item) for item in value]
        return value
    projected = remap({key: value for key, value in extraction.items() if key != '_gate_html5_view'})
    projected['dom'] = {'version': VERSION, 'nodes': records, 'orderedInputSha256': extraction['bodySha256']}
    source_url = extraction['captureRef']['sourceUrl']
    base_node = next((node for node in records if node['tag'] == 'base' and node['attributes'].get('href')), None)
    base_url = urljoin(source_url, base_node['attributes']['href']) if base_node else source_url
    mapped_links = {(link['locator'].get('nodeId'), link['locator'].get('attribute')): link for link in projected['linkProposals']}
    links = []
    for node in records:
        for attr in ('href', 'src', 'srcset'):
            if attr not in node['attributes']:
                continue
            prior = mapped_links.get((node['nodeId'], attr))
            link = dict(prior) if prior else {'proposalId': 'html5-' + str(node['nodeId']) + '-' + attr,
                    'kind': 'document_links' if attr == 'href' else 'media_links'}
            raw_url = node['attributes'][attr]
            unsafe_url = raw_url != raw_url.strip() or any(unicodedata.category(char) in {'Cc', 'Cf'} for char in raw_url)
            link.update(rawUrl=raw_url, resolvedUrl=None if unsafe_url else urljoin(base_url, raw_url),
                        rawAttributes=node['attributes'], locator={**node['locator'], 'attribute': attr})
            links.append(link)
    projected['linkProposals'] = links
    for gap in projected['gaps']:
        if gap.get('locator', {}).get('html5Unmapped'):
            diagnostics.append({'code': 'HTML5_GAP_MAPPING_UNRESOLVED', 'gap': gap.get('code')})
    projected['_gate_html5_ready'] = True
    projected['_gate_html5_complete'] = not diagnostics
    return GateHtml5View(extraction['bodySha256'], source_url, tuple(freeze(node) for node in records),
                         tuple(freeze(item) for item in raw_sources), freeze(projected),
                         tuple(freeze(item) for item in diagnostics), not diagnostics)


def get_gate_view(extraction):
    view = extraction.get('_gate_html5_view') if extraction else None
    if (not isinstance(view, GateHtml5View) or view.input_sha256 != extraction.get('bodySha256')
            or view.source_url != extraction.get('captureRef', {}).get('sourceUrl')):
        return None
    for key in ('captureRef', 'captureOriginalSha256', 'encoding', 'options', 'compositionRef', 'causalPolicy'):
        if freeze(view.projected.get(key)) != freeze(extraction.get(key)):
            return None
    return view


def gate_projection(extraction):
    view = get_gate_view(extraction)
    return view.projected if view else None
