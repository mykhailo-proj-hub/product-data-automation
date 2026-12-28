"""Versioned, literal Product property proof. No acquisition or approvals.

Only the mixed-page bridge opts in. Offsets refer to decoded Unicode characters.
The index is reusable for every requested part in one immutable extraction.
"""
import hashlib
import json
import re
from urllib.parse import urljoin, urlsplit

from product_mvp.adapter_contract import normalize_part_number, part_numbers_match

def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':'),allow_nan=False).encode()).hexdigest()

VERSION = 'EXACT_VARIANT_OBJECT_V1'
MARKER = 'EXACT_VARIANT_OBJECT_'
METHOD = 'm02_html_extract_v2:' + VERSION
TYPES = {'Product', 'https://schema.org/Product', 'http://schema.org/Product'}


def tagged(method):
    return MARKER in str(method or '')


def known(method):
    return method == METHOD


def official(url, domains):
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or '').encode('idna').decode('ascii').lower().rstrip('.')
        return (parsed.scheme in {'http', 'https'} and parsed.username is None
            and parsed.password is None and parsed.port in (None, 80, 443)
            and not any(ord(c) <= 32 for c in url)
            and bool(host) and any(host == d or host.endswith('.' + d) for d in domains))
    except (ValueError, UnicodeError, TypeError):
        return False


def self_offer_identifier(identifier, offer_url, source_url):
    """A local label on a full inline Offer, never a reference to follow.

    Compare the resolved scheme/authority/path/query exactly. The direct URL
    still undergoes the independent official-host and containment checks.
    """
    if (not isinstance(identifier,str) or not identifier
            or any(ord(char)<=32 for char in identifier)):
        return False
    try:
        resolved=urlsplit(urljoin(source_url,identifier))
        own=urlsplit(offer_url)
    except (ValueError,TypeError,UnicodeError):
        return False
    return (bool(resolved.fragment)
        and (resolved.scheme,resolved.netloc,resolved.path,resolved.query)
            == (own.scheme,own.netloc,own.path,own.query))


def _offer_identifier_key(identifier,source_url):
    """Comparison-only full identifier; never load an identified object."""
    if not isinstance(identifier,str) or not identifier or any(ord(char)<=32 for char in identifier):return None
    try:parts=urlsplit(urljoin(source_url,identifier))
    except (ValueError,TypeError,UnicodeError):return None
    if parts.scheme not in {'http','https'} or not parts.netloc or not parts.fragment:return None
    return tuple(parts)


def literal_tree(source, options):
    """Strict bounded JSON plus exact lexical spans, never serialized quotes."""
    # Ordinary decoding is independent from the existing extractor projection.
    def pairs(items):
        result = {}
        for name, value in items:
            if name in result:
                raise ValueError('DUPLICATE_JSON_KEY')
            result[name] = value
        return result
    def constant(value):
        raise ValueError('NONFINITE_JSON_NUMBER')
    decoder = json.JSONDecoder(object_pairs_hook=pairs, parse_constant=constant)
    spans, values, position, count = {}, {}, 0, 0
    max_depth = options.get('max_structured_depth', 64)
    max_nodes = options.get('max_structured_nodes', 20_000)
    if len(source) > options.get('max_structured_chars', 1_000_000):
        raise ValueError('STRUCTURED_TEXT_LIMIT')
    def whitespace():
        nonlocal position
        while position < len(source) and source[position] in ' \t\r\n':
            position += 1
    def visit(pointer, depth):
        nonlocal position, count
        count += 1
        if depth > max_depth or count > max_nodes:
            raise ValueError('STRUCTURED_LIMIT')
        whitespace()
        start = position
        char = source[position] if position < len(source) else ''
        if char == '{':
            position += 1
            value = {}
            whitespace()
            if position < len(source) and source[position] == '}':
                position += 1
            else:
                while True:
                    whitespace()
                    name, position = decoder.raw_decode(source, position)
                    if not isinstance(name, str) or re.search('[\ud800-\udfff]',name) or name in value:
                        raise ValueError('DUPLICATE_OR_INVALID_JSON_KEY')
                    whitespace()
                    if position >= len(source) or source[position] != ':':
                        raise ValueError('INVALID_JSON')
                    position += 1
                    child = pointer + '/' + name.replace('~', '~0').replace('/', '~1')
                    value[name] = visit(child, depth + 1)
                    whitespace()
                    char = source[position] if position < len(source) else ''
                    position += 1
                    if char == '}': break
                    if char != ',': raise ValueError('INVALID_JSON')
        elif char == '[':
            position += 1
            value = []
            whitespace()
            if position < len(source) and source[position] == ']':
                position += 1
            else:
                while True:
                    value.append(visit(pointer + '/' + str(len(value)), depth + 1))
                    whitespace()
                    char = source[position] if position < len(source) else ''
                    position += 1
                    if char == ']': break
                    if char != ',': raise ValueError('INVALID_JSON')
        else:
            value, position = decoder.raw_decode(source, position)
            if isinstance(value, (dict, list)):
                raise ValueError('INVALID_JSON')
        if isinstance(value, str) and re.search('[\ud800-\udfff]', value):
            raise ValueError('JSON_UNPAIRED_SURROGATE')
        spans[pointer] = (start, position)
        values[pointer] = value
        return value
    visit('', 0)
    whitespace()
    if position != len(source): raise ValueError('INVALID_JSON')
    return values, spans


class VariantObjectIndex:
    """Literal main-document owners indexed once, with no field inheritance."""
    def __init__(self, extraction, document, boundary):
        from .html_extract import _decode
        from .html_dom_queries import _visible, _chain, _products
        # Only capture geometry/completeness is read from boundary below.
        # Part-specific identity/value state stays with each caller's row.
        self.extraction, self.document = extraction, document
        self.error, self.products, self.by_part = None, [], {}
        self.dom_global, self.dom_scoped, self.dom_properties = set(), {}, {}
        self.objects = {(o['locator'].get('nodeId'), o['locator'].get('propertyPointer')): o
            for o in extraction.get('structuredObjects', ()) if o.get('channel') == 'jsonld'}
        self.objects_by_id = {o['objectId']: o for o in self.objects.values()}
        self._image_index = None
        self.offer_identifiers = {}
        if len(self.objects) != sum(o.get('channel') == 'jsonld' for o in extraction.get('structuredObjects',())):
            self.error = 'VARIANT_OBJECT_POINTER_INVALID'
            return
        self.observations = {}
        for obs in extraction.get('observations', ()):
            if obs.get('channel') == 'jsonld':
                loc = obs.get('locator', {})
                self.observations.setdefault((loc.get('nodeId'), loc.get('propertyPointer')), []).append(obs)
        if (extraction.get('version') != 'M02_HTML_EXTRACTION_V2'
                or document.sha256 != extraction.get('bodySha256')
                or document.final_url != boundary.source_url
                or boundary.disconnected or boundary.invalid_children):
            self.error = 'VARIANT_OBJECT_DOM_LINEAGE_INVALID'
            return
        self.text, encoding = _decode(document.body, extraction.get('captureRef', {}).get('declaredEncoding'))
        if digest(encoding) != digest(extraction.get('encoding')):
            self.error = 'VARIANT_OBJECT_ENCODING_INVALID'
            return
        # The existing main-only FRAME exemption is retained; damaged JSON and
        # DOM are never waived simply because one matching object survived.
        # Closed main-document dependency policy. FRAME is unavailable content,
        # never an identity source. Unknown gaps remain a failure.
        allowed = {'HTML5_REPAIR_AND_RENDERING_NOT_PERFORMED', 'BROWSER_STATE_NOT_OBSERVED',
            'BROWSER_AUDIT_NOT_PERFORMED', 'LINKED_RESOURCE_NOT_ACQUIRED_OR_READ',
            'EXECUTABLE_SCRIPT_NOT_EVALUATED', 'LAZY_SRCSET_NOT_PARSED', 'SRCSET_NOT_PARSED',
            'PROPERTY_OWNER_UNKNOWN', 'LAZY_MEDIA_ATTRIBUTE_UNSUPPORTED',
            'NON_HTTP_OR_UNRESOLVED_LINK', 'FRAME_CONTENT_NOT_READ'}
        if any(g.get('code') not in allowed for g in extraction.get('gaps', ())):
            self.error = 'VARIANT_OBJECT_EXTRACTION_INCOMPLETE'
            return
        indexed = dict(extraction, _bridge_nodes=boundary.nodes)
        dom_products=_products(indexed)
        dom_products.update(obj['objectId'] for obj in extraction.get('structuredObjects',())
            if obj.get('channel')=='rdfa' and _visible(indexed,obj)
            and any(kind in {'Product','schema:Product','https://schema.org/Product','http://schema.org/Product'}
                for kind in str(obj.get('rawAttributes',{}).get('typeof','')).split()))
        def property_name(label):
            label=str(label or '').strip().casefold().rstrip(':')
            for prefix in ('schema:','https://schema.org/','http://schema.org/'):
                if label.startswith(prefix):return label[len(prefix):]
            return label
        owner_parts={}
        for obs in extraction.get('observations',()):
            owner=obs.get('structuredObjectId')
            if (obs.get('channel') not in {'microdata','rdfa'} or owner not in dom_products
                    or not _visible(indexed,obs) or any(n.get('tag')=='iframe' for n in _chain(indexed,obs.get('locator',{})))):continue
            if property_name(obs.get('rawLabel')) in {'sku','mpn'} and isinstance(obs.get('rawValue'),str):
                owner_parts.setdefault(owner,set()).add(normalize_part_number(obs['rawValue']))
        for obs in extraction.get('observations', ()):
            if obs.get('channel') not in {'dom','microdata','rdfa'} or not _visible(indexed, obs): continue
            if any(n.get('tag')=='iframe' for n in _chain(indexed,obs.get('locator',{}))):continue
            label, raw = property_name(obs.get('rawLabel')), obs.get('rawValue')
            if not isinstance(raw, str): continue
            contexts = {normalize_part_number(n['attributes'][k])
                for n in _chain(indexed,obs.get('locator',{})) for k in ('data-sku','data-part','data-model')
                if isinstance(n.get('attributes',{}).get(k), str)}
            contexts.update(owner_parts.get(obs.get('structuredObjectId'),()))
            if not contexts and obs.get('channel')!='dom' and obs.get('structuredObjectId') not in dom_products:continue
            if label in {'sku','mpn','part #','part number','model','model number'}:
                if contexts:
                    for context in contexts: self.dom_scoped.setdefault(context,set()).add(normalize_part_number(raw))
                else: self.dom_global.add(normalize_part_number(raw))
            if label in {'name','description'}:
                for context in contexts: self.dom_properties.setdefault(context,{}).setdefault(label,set()).add(raw)
        for table in extraction.get('tables', ()):
            if not _visible(indexed,table): continue
            rows = {}
            for cell in table.get('cells', ()): rows.setdefault(cell['row'],[]).append(cell)
            for cells in rows.values():
                cells.sort(key=lambda c:c['column'])
                if (len(cells)==2 and cells[0]['rawText'].strip().casefold().rstrip(':')
                        in {'sku','mpn','part #','part number','model','model number'}):
                    self.dom_global.add(normalize_part_number(cells[1]['rawText']))
        for node in boundary.nodes.values():
            if node.get('tag') != 'script' or node.get('attributes', {}).get('type', '').lower() != 'application/ld+json':
                continue
            if not _visible(indexed, node) or any(n.get('tag') == 'iframe' for n in _chain(indexed, node['locator'])):
                continue
            loc = node['locator']
            start, end = loc.get('startTagEnd'), loc.get('end')
            if (not boundary.states.get(node['nodeId'], (False,))[0]
                    or type(start) is not int or type(end) is not int or not 0 <= start < end <= len(self.text)):
                self.error = 'VARIANT_OBJECT_SCRIPT_INCOMPLETE'
                return
            span = self.text[start:end]
            closing = re.search(r'</script\s*>\Z', span, re.I)
            if closing is None:
                self.error = 'VARIANT_OBJECT_SCRIPT_INCOMPLETE'
                return
            raw = span[:closing.start()]
            try:
                values, spans = literal_tree(raw, extraction.get('options', {}))
                for pointer, value in values.items():
                    if not isinstance(value, dict): continue
                    kind = value.get('@type')
                    types = kind if isinstance(kind, list) else [kind]
                    if not any(isinstance(t, str) and t in TYPES for t in types): continue
                    obj = self.objects.get((node['nodeId'], pointer))
                    projection = {k: {'propertyPointer': pointer + '/' + k.replace('~','~0').replace('/','~1')}
                        if isinstance(v, (dict, list)) else v for k, v in value.items()}
                    # Existing numeric projection is lexical. No numeric Product
                    # property is used here, but reject a mismatch, never guess.
                    if (obj is None or digest(projection) != digest(obj.get('rawProperties'))
                            or obj.get('locator') != dict(node['locator'],propertyPointer=pointer)):
                        self.error = 'VARIANT_OBJECT_POINTER_INVALID'
                        return
                    record = {'object': obj, 'value': value, 'values': values, 'spans': spans,
                        'raw': raw, 'start': start, 'node': node, 'pointer': pointer}
                    offer=value.get('offers')
                    offer_key=(_offer_identifier_key(offer.get('@id'),document.final_url)
                        if isinstance(offer,dict) and isinstance(offer.get('url'),str)
                        and isinstance(offer.get('@type'),str)
                        and offer['@type'] in {'Offer','https://schema.org/Offer','http://schema.org/Offer'} else None)
                    record['offerIdentifierKey']=offer_key
                    if offer_key is not None:
                        self.offer_identifiers.setdefault(offer_key,set()).add((node['nodeId'],pointer+'/offers'))
                    self.products.append(record)
                    identities = [value[k] for k in ('sku', 'mpn') if isinstance(value.get(k), str)]
                    for identity in {normalize_part_number(v) for v in identities}:
                        self.by_part.setdefault(identity, []).append(record)
            except (ValueError, TypeError, IndexError, RecursionError):
                self.error = 'VARIANT_OBJECT_JSON_INVALID'
                return

    def select(self, part):
        selected = self.by_part.get(normalize_part_number(part), ())
        if len(selected) > 1: return None, 'DUPLICATE_EXACT_VARIANT_OBJECT'
        if not selected: return None, self.error
        if self.error: return None, self.error
        record = selected[0]
        offer_key=record['offerIdentifierKey']
        if offer_key is not None and len(self.offer_identifiers.get(offer_key,()))>1:
            return None,'DUPLICATE_VARIANT_OFFER_IDENTIFIER'
        value = record['value']
        identities = [value[k] for k in ('sku', 'mpn') if k in value]
        if any(not isinstance(v, str) or not part_numbers_match(v, part) for v in identities):
            return None, 'CONTRADICTORY_VARIANT_OBJECT_IDENTITY'
        normalized = normalize_part_number(part)
        if (self.dom_global - {normalized} or self.dom_scoped.get(normalized,set()) - {normalized}):
            return None, 'EXACT_DOM_IDENTITY_CONFLICT'
        for prop, observed in self.dom_properties.get(normalized,{}).items():
            if prop in value and observed != {value[prop]}:
                return None, 'EXACT_DOM_PROPERTY_CONFLICT'
        return record, None

    def property_proof(self, record, part, pointer, lineage, *, offer_edge=None):
        values, spans = record['values'], record['spans']
        value = values[pointer]
        if not isinstance(value, str) or not value.strip():
            raise ValueError('VARIANT_OBJECT_SCALAR_REQUIRED')
        loc = record['node']['locator']
        obs = self.observations.get((loc['nodeId'], pointer), ())
        if len(obs) != 1 or obs[0].get('rawValue') != value:
            raise ValueError('VARIANT_OBJECT_PROPERTY_POINTER_INVALID')
        owner = record['object']
        actual_owner = self.objects_by_id.get(obs[0].get('structuredObjectId'))
        parent = pointer.rsplit('/',1)[0]
        while parent not in record['values'] or not isinstance(record['values'][parent],dict):
            if not parent: break
            parent = parent.rsplit('/',1)[0]
        if (actual_owner is None or actual_owner.get('locator') != dict(loc,propertyPointer=parent)
                or obs[0].get('locator') != dict(loc,propertyPointer=pointer)
                or obs[0].get('structuredObjectId') != actual_owner['objectId']):
            raise ValueError('VARIANT_OBJECT_PROPERTY_OWNER_INVALID')
        start, end = spans[pointer]
        quote = record['raw'][start:end]
        identity_key = next(k for k in ('sku', 'mpn') if isinstance(record['value'].get(k), str))
        identity_pointer = record['pointer'] + '/' + identity_key
        a, b = spans[identity_pointer]
        return {**lineage, 'version': VERSION, 'partNumber': part, 'sourceUrl': self.document.final_url,
            'sourceSha256': self.document.sha256, 'bodySha256': self.extraction['bodySha256'],
            'captureOriginalSha256': self.extraction['captureOriginalSha256'], 'encoding': self.extraction['encoding'],
            'domVersion': self.extraction['dom']['version'], 'nodeLocator': loc,
            'ownerObjectId': owner['objectId'], 'ownerPointer': record['pointer'],
            'identityPointer': identity_pointer, 'identityQuote': record['raw'][a:b],
            'propertyPointer': pointer, 'propertyOwnerObjectId': actual_owner['objectId'],
            'value': value, 'quote': quote, 'quoteSha256': hashlib.sha256(quote.encode()).hexdigest(),
            'offsetUnit': 'DECODED_UNICODE_CHARACTER', 'start': record['start'] + start,
            'end': record['start'] + end, 'offerEdge': offer_edge}

    def properties(self, record, part, lineage, domains):
        """Only owned editorial properties and the approved direct Offer URL."""
        result = {}
        for prop in ('name', 'description'):
            pointer = record['pointer'] + '/' + prop
            if isinstance(record['value'].get(prop), str) and record['value'][prop].strip():
                result[prop] = self.property_proof(record, part, pointer, lineage)
        offer = record['value'].get('offers')
        if offer is not None:
            if (not isinstance(offer, dict) or not isinstance(offer.get('@type'),str) or offer.get('@type') not in {'Offer','https://schema.org/Offer','http://schema.org/Offer'}
                    or not isinstance(offer.get('url'), str)):
                raise ValueError('AMBIGUOUS_VARIANT_OFFER')
            if '@id' in offer and not self_offer_identifier(offer['@id'],offer['url'],self.document.final_url):
                raise ValueError('UNSUPPORTED_VARIANT_OFFER_IDENTIFIER')
            for identity_key in ('sku','mpn'):
                if identity_key in offer and (not isinstance(offer[identity_key],str)
                        or not part_numbers_match(offer[identity_key],part)):
                    raise ValueError('CONTRADICTORY_VARIANT_OFFER_IDENTITY')
            if 'itemOffered' in offer:
                item=offer['itemOffered']
                if (not isinstance(item,dict) or set(item)-{'@type','sku','mpn'}
                        or not isinstance(item.get('@type','Product'),str) or item.get('@type','Product') not in TYPES
                        or not any(key in item for key in ('sku','mpn'))):
                    raise ValueError('UNSUPPORTED_VARIANT_OFFER_ITEM_IDENTITY')
                if any(not isinstance(item[key],str) or not part_numbers_match(item[key],part)
                        for key in ('sku','mpn') if key in item):
                    raise ValueError('CONTRADICTORY_VARIANT_OFFER_ITEM_IDENTITY')
            pointer = record['pointer'] + '/offers'
            child = self.objects.get((record['node']['nodeId'], pointer))
            if (not child or child.get('parentObjectId') != record['object']['objectId'] or child.get('relation') != 'offers'):
                raise ValueError('VARIANT_OFFER_CONTAINMENT_INVALID')
            if not official(offer['url'], domains):
                raise ValueError('VARIANT_OFFER_OFFICIAL_URL_REQUIRED')
            result['url'] = self.property_proof(record, part, pointer + '/url', lineage,
                offer_edge={'ownerPointer':record['pointer'], 'offerPointer':pointer,
                    'ownerObjectId':record['object']['objectId'], 'offerObjectId':child['objectId'], 'relation':'offers'})
        return result

    def images(self, record, part, lineage, domains):
        from .jsonld_media import image_records, image_owner_index, owner_allows
        if self._image_index is None:
            images, _ = image_records(self.extraction, base_url=self.document.final_url)
            by_owner = {}
            for image in images: by_owner.setdefault(image['locator']['ownerObjectId'],[]).append(image)
            self._image_index = by_owner,image_owner_index(images)
        by_owner,owners = self._image_index
        result = []
        for image in by_owner.get(record['object']['objectId'],()):
            loc = image['locator']
            if loc.get('ownerObjectId') != record['object']['objectId']:
                continue
            raw = image['rawUrl']
            # Retain W1 identity/ownership and exact address, with no rebase.
            if (not official(raw, domains) or not owner_allows(raw, loc['ownerSku'], owners)
                    or loc['ownerSku'] != part):
                continue
            result.append(self.property_proof(record, part, loc['propertyPointer'], lineage))
        return result


class _VariantIndexScope:
    """One capture in one caller-owned operation; never stored in the payload."""
    def __init__(self, extraction, document):
        self.extraction, self.document = extraction, document
        self.index = None


def index_for(extraction, document, boundary, *, variant_scope=None):
    # Strong identity ownership prevents reuse for another capture, even when
    # equal by value. Foreign inputs do not read or replace the owner's index.
    if (variant_scope is None or variant_scope.extraction is not extraction
            or variant_scope.document is not document):
        return VariantObjectIndex(extraction, document, boundary)
    if variant_scope.index is None:
        # Assign only after construction; an exception cannot become a hit.
        variant_scope.index = VariantObjectIndex(extraction, document, boundary)
    return variant_scope.index
