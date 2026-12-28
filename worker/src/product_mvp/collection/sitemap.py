"""Bounded entity-free sitemap parsing. Entries are proposals, never permits.

Compressed and expanded buffers have independent finite caps. Expat consumes
bounded chunks without constructing an XML tree, with DTD/entities disabled.
Index branches are bounded without lexical filtering; unvisited branches remain
explicit unknown coverage, even when XML parsing itself completed.
"""
from __future__ import annotations

import re
import zlib
from urllib.parse import unquote, urlsplit
from xml.parsers import expat

from product_mvp.adapter_contract import normalize_part_number

from .contracts import SLUG_POLICY, digest, strict_integer
from .discovery import discovery_limits, split_address
from .http_transport import TransportError

MIB = 1024 ** 2
# Sitemap protocol envelope; acquisition and per-row authority remain separate.
PROTOCOL_BYTE_LIMIT = 52_428_800
PROTOCOL_ENTRY_LIMIT = 50_000
_XML_CHUNK_BYTES = 4096
NS = 'http://www.sitemaps.org/schemas/sitemap/0.9'
HTTPS_NS = 'https://www.sitemaps.org/schemas/sitemap/0.9'
POLICY = 'SITEMAP_SELECTION_V2'
LEGACY_POLICY = 'SITEMAP_SELECTION_V1'
SELECTION_POLICIES = (LEGACY_POLICY, POLICY, SLUG_POLICY)
EXTENSIONS = frozenset(('http://www.google.com/schemas/sitemap-image/1.1',
    'http://www.google.com/schemas/sitemap-video/1.1',
    'http://www.google.com/schemas/sitemap-news/0.9', 'http://www.w3.org/1999/xhtml'))
NON_HTML_EXTENSIONS = ('.pdf', '.jpg', '.jpeg', '.png', '.gif', '.webp', '.svg',
    '.avif', '.ico', '.bmp', '.tif', '.tiff', '.mp4', '.webm', '.mp3', '.wav',
    '.zip', '.gz', '.tgz', '.exe', '.css', '.js', '.woff', '.woff2')


def part_path_candidate(address, part, *, policy_version=POLICY):
    """Candidate hint only; HTML exact identifier evidence remains authoritative."""
    path = unquote(urlsplit(address).path)
    if policy_version == SLUG_POLICY:
        token = normalize_part_number(part)
        return bool(token and _slug_pattern(token).search(normalize_part_number(path)))
    return bool(re.search(r'(?<!\w)' + re.escape(part) + r'(?!\w)', path, re.I))


def _slug_pattern(part):
    return re.compile(r'(?<!\w)' + re.escape(part) + r'(?!\w)')


class _Stop(Exception):
    pass


class _BytesError(Exception):
    def __init__(self, code, expanded_bytes=0):
        self.code, self.expanded_bytes = code, expanded_bytes


def _expanded_chunks(data, expanded_cap):
    """Yield bounded gzip output, rejecting incomplete or extra gzip members."""
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
    expanded_bytes = 0
    try:
        for offset in range(0, len(data), _XML_CHUNK_BYTES):
            pending = data[offset:offset + _XML_CHUNK_BYTES]
            while pending:
                block = decoder.decompress(pending, min(_XML_CHUNK_BYTES,
                    expanded_cap - expanded_bytes + 1))
                expanded_bytes += len(block)
                if expanded_bytes > expanded_cap:
                    raise _BytesError('SITEMAP_EXPANDED_BYTE_LIMIT', expanded_bytes)
                if decoder.unused_data:
                    raise _BytesError('SITEMAP_INVALID_COMPRESSION')
                pending = decoder.unconsumed_tail
                if block:
                    yield block
        if not decoder.eof:
            raise _BytesError('SITEMAP_INVALID_COMPRESSION')
    except zlib.error:
        raise _BytesError('SITEMAP_INVALID_COMPRESSION') from None


def parse_sitemap(data, *, sitemap_url, part_terms=(), visited=(),
                  navigation_depth=0, limits=None, compressed=False,
                  compressed_cap=None, expanded_cap=None,
                  entry_cap=None, proposal_cap=30, policy_version=POLICY):
    """Parse bytes into restricted proposals and scoped/unknown remainders.

    The coordinator supplies only robots-declared or configured sitemap URLs,
    verifies their provenance, and performs access/network checks per proposal.
    Visited addresses use exact URL hashes; query/tenant distinctions survive.
    No recursive fetch or decompression service is called here.
    """
    ceilings = discovery_limits(limits or {})
    if policy_version not in SELECTION_POLICIES:
        raise ValueError('unsupported sitemap selection policy')
    modern = policy_version != LEGACY_POLICY
    slug_prefilter = policy_version == SLUG_POLICY
    # Retained V1 extractions must replay with their original default envelope.
    byte_default = PROTOCOL_BYTE_LIMIT if modern else 10 * MIB
    compressed_cap = byte_default if compressed_cap is None else compressed_cap
    expanded_cap = byte_default if expanded_cap is None else expanded_cap
    entry_cap = (PROTOCOL_ENTRY_LIMIT if modern else 5000) if entry_cap is None else entry_cap
    for value, maximum in ((compressed_cap, PROTOCOL_BYTE_LIMIT), (expanded_cap, PROTOCOL_BYTE_LIMIT),
                           (entry_cap, PROTOCOL_ENTRY_LIMIT), (proposal_cap, 30)):
        if not strict_integer(value, 1, maximum):
            raise ValueError('sitemap limits must be positive and within ceilings')
    if not strict_integer(navigation_depth) or type(compressed) is not bool:
        raise ValueError('invalid sitemap depth or compression indicator')
    if not isinstance(data, bytes) or not isinstance(part_terms, (list, tuple)):
        raise ValueError('sitemap requires bytes and explicit part terms')
    if len(part_terms) > 2000 or any(not isinstance(t, str) or not t or len(t) > 2048 for t in part_terms):
        raise ValueError('part terms exceed the bounded envelope')
    exact, anchor = split_address(sitemap_url)
    if anchor is not None:
        raise ValueError('sitemap acquisition address cannot contain an anchor')
    if not isinstance(visited, (list, tuple, set, frozenset)) or len(visited) > 50000:
        raise ValueError('visited set exceeds the bounded envelope')
    current = digest(exact)
    seen = set(visited)
    proposals, rejected, gaps = [], [], []
    result = {'format': 'M02_SITEMAP_PROPOSALS_V1', 'sitemapAddressSha256': current,
              'documentKind': None, 'proposals': proposals, 'rejectedEntries': rejected,
              'gaps': gaps, 'visited': sorted(seen | {current}), 'examinedEntries': 0,
              'expandedBytes': 0, 'compressedBytes': len(data),
              'parseComplete': False, 'discoveryComplete': False,
              'remainder': {'unknown': True, 'unselectedEntries': 0, 'unexaminedEntries': None}}
    if modern:
        result.update(selectionPolicyVersion=policy_version, rootNamespace=None,
            namespaceCompatibility=None, extensionTelemetry={'knownSubtrees': 0,
                'unknownSubtrees': 0, 'skippedElements': 0, 'namespaces': {},
                'otherNamespaceElements': 0}, nonHtmlEntries=0)
    if slug_prefilter:
        result['remainder']['absencePower'] = 'NONE'
    if current in seen:
        gaps.append({'code': 'SITEMAP_CYCLE'})
        return result
    if navigation_depth > ceilings['navigationDepth']:
        gaps.append({'code': 'NAVIGATION_DEPTH_LIMIT'})
        return result
    if len(data) > compressed_cap:
        gaps.append({'code': 'SITEMAP_COMPRESSED_BYTE_LIMIT'})
        return result
    if compressed:
        try:
            # Validate the complete compressed envelope before parsing any XML.
            # A second bounded pass preserves CRC/trailing-data rejection even
            # when the XML parser intentionally stops at an entry cap.
            result['expandedBytes'] = sum(len(block) for block in _expanded_chunks(data, expanded_cap))
        except _BytesError as error:
            gaps.append({'code': error.code})
            result['expandedBytes'] = error.expanded_bytes
            return result
        chunks = _expanded_chunks(data, expanded_cap)
    else:
        if len(data) > expanded_cap:
            gaps.append({'code': 'SITEMAP_EXPANDED_BYTE_LIMIT'})
            return result
        result['expandedBytes'] = len(data)
        chunks = (data[offset:offset + _XML_CHUNK_BYTES]
                  for offset in range(0, len(data), _XML_CHUNK_BYTES))
    parser = expat.ParserCreate(namespace_separator='|')
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    stack, text = [], []
    state = {'loc': None, 'chars': 0, 'entry': 0, 'root': None, 'namespace': None, 'skip': None}
    term_rows = {}
    if modern:
        for i, term in enumerate(part_terms):
            if slug_prefilter:
                term = normalize_part_number(term)
            if term or not slug_prefilter:
                term_rows.setdefault(term, []).append(i)
    term_counts = dict.fromkeys(term_rows, 0)
    slug_patterns = {term: _slug_pattern(term) for term in term_rows} if slug_prefilter else {}
    sitemap_address = urlsplit(exact)

    def stop(code):
        gaps.append({'code': code})
        raise _Stop()

    def name(value):
        if '|' in value:
            namespace, local = value.rsplit('|', 1)
            if namespace != NS:
                stop('SITEMAP_UNSUPPORTED_NAMESPACE')
            return local
        return value

    def expanded_name(value):
        return value.rsplit('|', 1) if '|' in value else ('', value)

    def primary_path():
        entry = 'sitemap' if state['root'] == 'sitemapindex' else 'url'
        return stack == [state['root'], entry, 'loc']

    def forbidden(*_):
        stop('SITEMAP_DTD_OR_ENTITY_FORBIDDEN')

    def start(raw, attrs):
        namespace, tag = expanded_name(raw) if modern else (None, name(raw))
        stack.append(tag)
        if len(stack) > 32 or len(attrs) > 64 or sum(len(k) + len(v) for k, v in attrs.items()) > 16384:
            stop('SITEMAP_XML_STRUCTURE_LIMIT')
        if modern and state['skip'] is None and len(stack) > 3 and stack[:3] == [state['root'],
                'sitemap' if state['root'] == 'sitemapindex' else 'url', 'loc']:
            stop('SITEMAP_INVALID_XML')
        if len(stack) == 1:
            if modern:
                result['rootNamespace'] = namespace
                if namespace not in (NS, HTTPS_NS):
                    stop('SITEMAP_UNSUPPORTED_NAMESPACE')
                state['namespace'] = namespace
                if namespace == HTTPS_NS:
                    result['namespaceCompatibility'] = {'code': 'EXPLICIT_HTTPS_NAMESPACE_ALIAS',
                        'originalNamespace': namespace, 'policyVersion': POLICY}
            if tag not in ('sitemapindex', 'urlset'):
                stop('SITEMAP_UNSUPPORTED_ROOT')
            state['root'] = tag
            result['documentKind'] = 'INDEX' if tag == 'sitemapindex' else 'URLSET'
        if modern and len(stack) > 1:
            telemetry = result['extensionTelemetry']
            if state['skip'] is None and namespace != state['namespace']:
                # Skip the entire foreign subtree: nested sitemap-looking locs
                # never enter the primary-location state machine.
                state['skip'] = len(stack)
                key = 'knownSubtrees' if namespace in EXTENSIONS else 'unknownSubtrees'
                telemetry[key] += 1
            if state['skip'] is not None:
                telemetry['skippedElements'] += 1
                buckets = telemetry['namespaces']
                if namespace in buckets or len(buckets) < 32:
                    buckets[namespace] = buckets.get(namespace, 0) + 1
                else:
                    telemetry['otherNamespaceElements'] += 1
                return
        if len(stack) == 2 and tag == ('sitemap' if state['root'] == 'sitemapindex' else 'url'):
            state.update(loc=None, chars=0)
            text.clear()
        if (primary_path() if modern else len(stack) == 3 and tag == 'loc'):
            if state['loc'] is not None:
                stop('SITEMAP_DUPLICATE_LOCATION')
            state['chars'] = 0
            text.clear()

    def chars(value):
        if (primary_path() and state['skip'] is None if modern else len(stack) == 3 and stack[-1] == 'loc'):
            state['chars'] += len(value)
            if state['chars'] > 16384:
                stop('SITEMAP_LOCATION_LIMIT')
            text.append(value)

    def end(raw):
        tag = expanded_name(raw)[1] if modern else name(raw)
        if modern and state['skip'] is not None:
            if len(stack) == state['skip']:
                state['skip'] = None
            stack.pop()
            return
        if (primary_path() if modern else len(stack) == 3 and tag == 'loc'):
            state['loc'] = ''.join(text).strip()
        entry_tag = 'sitemap' if state['root'] == 'sitemapindex' else 'url'
        if len(stack) == 2 and tag == entry_tag:
            state['entry'] += 1
            if state['entry'] > entry_cap:
                stop('SITEMAP_ENTRY_LIMIT')
            result['examinedEntries'] += 1
            locator = {'entryOrdinal': state['entry'], 'xmlPath': '/' + state['root'] + '/' + entry_tag + '/loc'}
            try:
                address, entry_anchor = split_address(state['loc'])
                if entry_anchor is not None:
                    raise ValueError('sitemap location anchor')
            except (TransportError, ValueError, TypeError):
                rejected.append({'locator': locator, 'code': 'SITEMAP_INVALID_LOCATION'})
                stack.pop()
                return
            hashed = digest(address)
            path_hint = unquote(urlsplit(address).path)
            if modern and state['root'] == 'urlset' and path_hint.lower().endswith(NON_HTML_EXTENSIONS):
                result['nonHtmlEntries'] += 1
                stack.pop()
                return
            eligible_terms = []
            exhausted_match = False
            if modern and state['root'] == 'urlset':
                # Identical row Parts share a path match and counter. Exhausted
                # groups only need one boolean deficit, never per-entry arrays.
                if slug_prefilter:
                    item = urlsplit(address)
                    path = normalize_part_number(path_hint)
                    matches = [term for term, token in slug_patterns.items() if token.search(path)] if (
                        item.scheme, item.netloc) == (sitemap_address.scheme, sitemap_address.netloc) else []
                else:
                    matches = [term for term in term_rows if part_path_candidate(address, term)]
                eligible_terms = [term for term in matches if term_counts[term] < proposal_cap]
                exhausted_match = len(eligible_terms) != len(matches)
                explicit = bool(eligible_terms) or exhausted_match
            else:
                explicit = not modern and any(part_path_candidate(address, term) for term in part_terms)
            relevant_branch = not modern and state['root'] == 'sitemapindex' and bool(
                re.search(r'(?:^|[/_.-])(products?|catalog(?:ue)?|downloads?|documents?)(?:[/_.-]|$)', path_hint, re.I))
            code = None
            if hashed in seen or hashed == current:
                code = 'SITEMAP_CYCLE'
            elif not explicit and not (modern and state['root'] == 'sitemapindex') and not relevant_branch:
                code = 'SITEMAP_BRANCH_UNEXAMINED' if state['root'] == 'sitemapindex' else 'SITEMAP_RELEVANCE_NOT_ESTABLISHED'
            elif navigation_depth + 1 > ceilings['navigationDepth']:
                code = 'NAVIGATION_DEPTH_LIMIT'
            elif (modern and state['root'] == 'urlset' and not eligible_terms
                    or (not modern or state['root'] == 'sitemapindex') and len(proposals) >= proposal_cap):
                code = 'SITEMAP_PROPOSAL_LIMIT'
            if code:
                rejection = {'locator': locator, 'addressSha256': hashed, 'code': code}
                if modern:
                    rejection['disposition'] = ('UNEXAMINED_LIMIT' if code in
                        ('SITEMAP_PROPOSAL_LIMIT', 'NAVIGATION_DEPTH_LIMIT') else 'REJECTED_WITH_REASON')
                rejected.append(rejection)
            else:
                if slug_prefilter:
                    locator['sitemapSelectionPolicyVersion'] = policy_version
                proposals.append({'proposalId': digest({'sitemap': current, 'locator': locator, 'address': hashed}),
                    'resolvedUrl': address, 'addressRef': {'kind': 'DISCOVERED_ADDRESS', 'exactSha256': hashed},
                    'materialClass': 'SITEMAP' if state['root'] == 'sitemapindex' else 'HTML',
                    'kind': 'sitemap_links', 'route': 'SITEMAP', 'locator': locator,
                    'navigationDepth': navigation_depth + 1, 'relevantMaterial': True,
                    'reason': 'EXPLICIT_PART_PATH_HINT' if explicit else ('INDEX_BRANCH' if modern else 'RELEVANT_INDEX_PATH_HINT'),
                    'disposition': 'PROPOSED_ONLY'})
                if modern and state['root'] == 'urlset':
                    proposals[-1]['partTermIndexes'] = sorted(i for term in eligible_terms for i in term_rows[term])
                    if exhausted_match:
                        rejected.append({'locator': locator, 'addressSha256': hashed,
                            'code': 'SITEMAP_PROPOSAL_LIMIT', 'disposition': 'UNEXAMINED_LIMIT'})
                    for term in eligible_terms:
                        term_counts[term] += 1
                # Duplicate entries are not another proposal; independent child
                # results add their own exact hash to the persistent visited set.
                seen.add(hashed)
        stack.pop()

    parser.StartElementHandler, parser.EndElementHandler = start, end
    parser.CharacterDataHandler = chars
    parser.StartDoctypeDeclHandler = forbidden
    parser.EntityDeclHandler = forbidden
    parser.ExternalEntityRefHandler = forbidden
    try:
        for block in chunks:
            parser.Parse(block, False)
        parser.Parse(b'', True)
        result['parseComplete'] = True
    except _Stop:
        pass
    except expat.ExpatError:
        gaps.append({'code': 'SITEMAP_INVALID_XML'})
    if not result['parseComplete']:
        # V3 needs a complete parse. Historical entry-cap artifacts retain the
        # same proposals from the safely parsed prefix for exact replay.
        if slug_prefilter or not any(g['code'] == 'SITEMAP_ENTRY_LIMIT' for g in gaps):
            proposals.clear()
    result['remainder']['unselectedEntries'] = len(rejected)
    if modern:
        unknown = result['extensionTelemetry']['unknownSubtrees']
        result['remainder']['unknownExtensionSubtrees'] = unknown
        result['remainder']['incomplete'] = bool(unknown or gaps or rejected)
        if unknown:
            gaps.append({'code': 'SITEMAP_RELEVANCE_NOT_ESTABLISHED', 'scope': 'UNKNOWN_EXTENSION_SUBTREES'})
    result['remainder']['unknown'] = bool(slug_prefilter or gaps or rejected or result['documentKind'] == 'INDEX')
    result['remainder']['unexaminedEntries'] = 0 if result['parseComplete'] else None
    return result
