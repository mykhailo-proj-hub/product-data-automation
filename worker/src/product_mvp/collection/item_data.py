"""Specifications a site loads for one selected item (ADR 0060).

The site answers only a POST, whose address is the same for every item. Here the
item stays part of the address (``?Product=..&Item=..``), so each item keeps its
own work, grant, robots check and capture. Only this module turns such an
address into the wire request, and only as an installed site description says: no
caller can send another body or another address. Only specifications are read.
"""
from copy import deepcopy
from datetime import date
import hashlib
import json
import re
from urllib.parse import parse_qsl, quote, urlsplit

from product_mvp.adapter_contract import part_numbers_match

MATERIAL = 'ITEM_JSON'
KEY = 'verifiedItemData'  # Installed, human-reviewed site descriptions by exact host.
VERSION = 'M02_ITEM_DATA_V1'
METHOD = 'm02_item_data_v1'
CONTENT_TYPE = 'application/json; charset=utf-8'
MAX_BYTES = 1024 ** 2
_PRODUCT = re.compile(r'[1-9][0-9]{0,9}')
_ITEM = re.compile(r'[A-Za-z0-9][A-Za-z0-9./_-]{0,63}')
_REJECTED = re.compile(r'[$€£]|<[^>]*>')
_PACKAGING = re.compile(r'ship|pack|carton|pallet|freight', re.I)
_NAME = re.compile(r'[A-Za-z][A-Za-z0-9_-]{0,63}')
_FACT = re.compile(METHOD + r':((?:/[A-Za-z0-9_-]+)+);item=((?:/[A-Za-z0-9_-]+)+)(?:; review=[A-Z_]+)?')
_PATH = re.compile(r'(?:/[A-Za-z0-9_-]{1,64}){1,8}')
_POINTER = re.compile(r'(?:/(?:[A-Za-z][A-Za-z0-9_-]{0,63}|\*)){2,8}')
_HOST = re.compile(r'(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,63}')
_SITE = {'host', 'pagePrefix', 'path', 'product', 'item', 'specifications', 'entry', 'namedBy', 'verifiedBy', 'verifiedAt', 'note'}
_KEYS = {'format', 'addressSha256', 'bodySha256', 'site', 'productId', 'itemNumber', 'namedBy', 'specifications',
         'linkProposals', 'gaps', 'remainingUnknown'}


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def method_for(material_class):
    return 'POST' if material_class == MATERIAL else 'GET'


def _fields(value, keys):
    return isinstance(value, dict) and set(value) == keys and all(
        isinstance(name, str) and _NAME.fullmatch(name) for name in value.values())


def validate_site(site):
    """A closed description: where the page names the item and where the answer does."""
    try:
        valid = (isinstance(site, dict) and set(site) == _SITE and _HOST.fullmatch(site['host'])
            and _PATH.fullmatch(site['path']) and _PATH.fullmatch(site['pagePrefix'].rstrip('/')) and site['pagePrefix'].endswith('/')
            and _fields(site['product'], {'elementId', 'attribute', 'field'}) and _fields(site['item'], {'elementId', 'attribute', 'field'})
            and site['product']['field'] != site['item']['field']
            and _fields(site['entry'], {'section', 'parameter', 'value'}) and len(set(site['entry'].values())) == 3
            and _POINTER.fullmatch(site['specifications']) and '*' not in site['specifications']
            and isinstance(site['namedBy'], list) and 0 < len(site['namedBy']) <= 8 and len(set(site['namedBy'])) == len(site['namedBy'])
            and all(_POINTER.fullmatch(pointer) and not pointer.endswith('*') for pointer in site['namedBy'])
            and all(isinstance(site[key], str) and site[key].strip() and len(site[key]) <= 2048 for key in ('verifiedBy', 'note'))
            and date.fromisoformat(site['verifiedAt']).isoformat() == site['verifiedAt'])
    except (TypeError, ValueError, AttributeError):
        valid = False
    if not valid:
        raise ValueError('INVALID_VERIFIED_ITEM_DATA')
    return deepcopy(site)


def validate_registry(registry):
    if (not isinstance(registry, dict) or not 0 < len(registry) <= 32
            or any(validate_site(site)['host'] != host for host, site in registry.items())):
        raise ValueError('INVALID_VERIFIED_ITEM_DATA')
    return deepcopy(registry)


def item_address(site, product_id, item):
    if (not isinstance(product_id, str) or not _PRODUCT.fullmatch(product_id)
            or not isinstance(item, str) or not _ITEM.fullmatch(item)):
        raise ValueError('ITEM_DATA_ADDRESS_UNSUPPORTED')
    return (f"https://{site['host']}{site['path']}?{site['product']['field']}={product_id}"
            f"&{site['item']['field']}={quote(item, safe='')}")


def site_for(registry, url):
    """The installed description for this exact host."""
    try:
        host = urlsplit(url).netloc
    except (ValueError, TypeError, AttributeError):
        host = None
    if not isinstance(registry, dict) or not host or host not in registry:
        raise ValueError('ITEM_DATA_SITE_NOT_INSTALLED')
    site = validate_site(registry[host])
    if site['host'] != host:
        raise ValueError('ITEM_DATA_SITE_NOT_INSTALLED')
    return site


def _parts(url, site):
    """Only an address that item_address itself would write is accepted."""
    site = validate_site(site)
    try:
        parsed = urlsplit(url)
        pairs = dict(parse_qsl(parsed.query, strict_parsing=True))
        product_id, item = pairs[site['product']['field']], pairs[site['item']['field']]
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ValueError('ITEM_DATA_ADDRESS_UNSUPPORTED') from None
    if item_address(site, product_id, item) != url:
        raise ValueError('ITEM_DATA_ADDRESS_UNSUPPORTED')
    return parsed.path, product_id, item


def wire_request(url, site):
    """Path and exact bytes, product first, as the site's own page sends them."""
    path, product_id, item = _parts(url, site)
    return path, json.dumps({site['product']['field']: product_id, site['item']['field']: item},
                            separators=(',', ':')).encode('ascii')


def body_ref(url, site):
    """What the capture and the dispatch record about the sent body."""
    _, body = wire_request(url, site)
    return {'kind': 'ITEM_REQUEST_V1', 'contentType': CONTENT_TYPE, 'sha256': hashlib.sha256(body).hexdigest(),
            'siteSha256': _digest(site)}


def valid_body_ref(value):
    return (isinstance(value, dict) and set(value) == {'kind', 'contentType', 'sha256', 'siteSha256'}
            and value['kind'] == 'ITEM_REQUEST_V1' and value['contentType'] == CONTENT_TYPE
            and all(isinstance(value[key], str) and re.fullmatch('[0-9a-f]{64}', value[key]) for key in ('sha256', 'siteSha256')))


def item_link(extraction, url, part, row_id, registry):
    """The page names its product and the item its own script asks for, or None."""
    try:
        site = site_for(registry, url)
        parsed = urlsplit(url)
        if parsed.scheme != 'https' or not parsed.path.startswith(site['pagePrefix']):
            return None
        found = []
        for source in (site['product'], site['item']):
            node, = (n for n in extraction['dom']['nodes'] if n['attributes'].get('id') == source['elementId'])
            found.append((node['nodeId'], node['attributes'].get(source['attribute'])))
        (product_node, product_id), (item_node, item) = found
        if not item or not part_numbers_match(item, part):
            return None
        address = item_address(site, product_id, item)
    except ValueError:
        return None
    return {'resolvedUrl': address, 'materialClass': MATERIAL, 'route': 'ITEM_DATA', 'rowIds': [row_id],
            'requiredDependency': True,
            'locator': {'kind': 'ITEM_DATA', 'productNodeId': product_node, 'itemNodeId': item_node}}


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('ITEM_DATA_DUPLICATE_KEY')
        result[key] = value
    return result


def _resolve(data, pointer):
    """Every place a pointer names; ``*`` is each entry of a list. A missing list is empty."""
    places = [('', data)]
    for step in pointer.split('/')[1:]:
        if step == '*':
            places = [(f'{at}/{index}', entry) for at, value in places for index, entry in enumerate(value or [])]
        else:
            places = [(f'{at}/{step}', value.get(step)) for at, value in places]
    return places


def parse_item(body, *, url, site):
    """Return the item's specifications; any doubt about the item is an error."""
    _, product_id, item = _parts(url, site)
    if not isinstance(body, bytes) or not 0 < len(body) <= MAX_BYTES:
        raise ValueError('ITEM_DATA_SIZE')
    try:
        data = json.loads(body.decode('utf-8-sig'), object_pairs_hook=_unique)
        named = [place for pointer in site['namedBy'] for place in _resolve(data, pointer)]
        (_, entries), = _resolve(data, site['specifications'])
    except (KeyError, TypeError, AttributeError, RecursionError):
        raise ValueError('ITEM_DATA_SHAPE') from None
    if not named or any(not isinstance(sku, str) or not part_numbers_match(sku, item) for _, sku in named):
        raise ValueError('ITEM_DATA_ITEM_NOT_CONFIRMED')
    if not isinstance(entries, list) or not entries or len(entries) > 500:
        raise ValueError('ITEM_DATA_SHAPE')
    specifications, gaps = [], []
    for index, entry in enumerate(entries):
        pointer = f"{site['specifications']}/{index}"
        if not isinstance(entry, dict):
            raise ValueError('ITEM_DATA_SHAPE')
        section, name, value = (entry.get(site['entry'][key]) for key in ('section', 'parameter', 'value'))
        texts = [' '.join(text.split()) if isinstance(text, str) else None for text in (section, name, value)]
        if (texts[1] is None or texts[2] is None or not texts[1] or not texts[2]
                or len(name) > 500 or len(value) > 8000 or any(text and _REJECTED.search(text) for text in texts)):
            gaps.append({'code': 'ITEM_DATA_VALUE_REJECTED', 'scope': 'EXTRACTION', 'pointer': pointer})
            continue
        if _PACKAGING.search(texts[0] or ''):
            # The section would be lost beside the value, and a box is not the product.
            gaps.append({'code': 'ITEM_DATA_PACKAGING_SECTION', 'scope': 'EXTRACTION', 'pointer': pointer})
            continue
        specifications.append({'pointer': pointer, 'section': texts[0] or '', 'parameter': texts[1],
                               'value': texts[2], 'excerpt': ' · '.join(text for text in (item, texts[0], f'{texts[1]}: {texts[2]}') if text)})
    return {'format': VERSION, 'addressSha256': hashlib.sha256(url.encode()).hexdigest(),
            'bodySha256': hashlib.sha256(body).hexdigest(), 'site': deepcopy(site), 'productId': product_id, 'itemNumber': item,
            'namedBy': [pointer for pointer, _ in named], 'specifications': specifications,
            'linkProposals': [], 'gaps': gaps, 'remainingUnknown': True}


def fact_method(pointer, named_by):
    """Where the bytes hold the fact and where they name the item."""
    return f'{METHOD}:{pointer};item={named_by}'


def _places(body, method):
    match = _FACT.fullmatch(method or '')
    if not match:
        raise ValueError('ITEM_DATA_METHOD')
    data, found = json.loads(body.decode('utf-8-sig'), object_pairs_hook=_unique), []
    for pointer in match.groups():
        place = data
        for step in pointer.split('/')[1:]:
            place = place[int(step)] if isinstance(place, list) else place[step]
        found.append(place)
    return found


def confirms_fact(body, method, value, part):
    """Check a stored fact against retained bytes alone: same place, same value, same item."""
    if not isinstance(value, dict) or set(value) != {'parameter', 'value'}:
        return False
    try:
        entry, item = _places(body, method)
        texts = {' '.join(text.split()) for text in entry.values() if isinstance(text, str)}
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError):
        return False
    return isinstance(item, str) and part_numbers_match(item, part) and {value['parameter'], value['value']} <= texts


def evidence_text(body, method):
    """What the operator needs to see of the answer: its item and this one entry, never the rest."""
    entry, item = _places(body, method)
    return json.dumps({'item': item, 'entry': entry}, ensure_ascii=False, indent=2)


def validate_item(value, request_body):
    """Shape of a retained extraction; the bridge also parses the bytes again."""
    if (set(value) != _KEYS | {'captureId', 'captureOriginalSha256', 'compositionRef'} or value['format'] != VERSION
            or _digest(validate_site(value['site'])) != request_body['siteSha256']
            or value['linkProposals'] != [] or value['remainingUnknown'] is not True or not value['namedBy']
            or not isinstance(value['gaps'], list) or not isinstance(value['specifications'], list)
            or any(set(entry) != {'pointer', 'section', 'parameter', 'value', 'excerpt'}
                   or any(not isinstance(text, str) for text in entry.values()) for entry in value['specifications'])):
        raise ValueError('ITEM_DATA_EXTRACTION_INVALID')
    return value
