"""Finite, strict catalog hints. No fetching, authority or product facts."""
from __future__ import annotations

from copy import deepcopy
from datetime import date
import hashlib
import json
import re
import time
from urllib.parse import urlsplit

from .contracts import bounded_json, digest, fail, sha256, strict_integer
from .http_transport import validate_url, TransportError

VERSION = 'M02_CATALOG_PAGE_V1'
MAX_BYTES = 10 * 1024 ** 2
MAX_ARTIFACT = 64 * 1024 ** 2
FIELDS = {'template', 'format', 'maxPages', 'verifiedBy', 'verifiedAt', 'note'}


def incomplete(diagnostic):
    fail('CATALOG_INCOMPLETE', 'Configured catalog is incomplete.', diagnostic=diagnostic)


def check_deadline(deadline, monotonic=time.monotonic):
    if deadline is not None and monotonic() >= deadline:
        incomplete('PARENT_DEADLINE')


def validate_descriptor(host, entry):
    try:
        if not isinstance(entry, dict) or set(entry) != FIELDS:
            raise ValueError()
        if (entry['format'] != 'SHOPIFY_PRODUCTS_JSON_V1'
                or not strict_integer(entry['maxPages'], 1, 20)
                or any(not isinstance(entry[k], str) or not entry[k].strip() or len(entry[k]) > 2048
                       for k in ('verifiedBy', 'verifiedAt', 'note'))
                or date.fromisoformat(entry['verifiedAt']).isoformat() != entry['verifiedAt']):
            raise ValueError()
        normalized = validate_url('https://' + host + '/').host
        template = entry['template']
        if not isinstance(template, str) or len(template) > 4096 or template.count('{page}') != 1:
            raise ValueError()
        sample = template.replace('{page}', '1')
        parsed = urlsplit(sample)
        checked = validate_url(sample)
        pairs = urlsplit(template).query.split('&')
        if (host != normalized or checked.host != normalized or parsed.netloc != normalized
                or parsed.path != '/products.json' or parsed.fragment
                or len(pairs) != 2 or 'page={page}' not in pairs
                or not any(re.fullmatch(r'limit=([1-9][0-9]{0,2})', pair) for pair in pairs)
                or '{' in sample or '}' in sample):
            raise ValueError()
        size = int(next(pair[6:] for pair in pairs if pair.startswith('limit=')))
        if size > 250:
            raise ValueError()
        return {'host': normalized, 'entry': deepcopy(entry), 'pageSize': size}
    except (ValueError, TypeError, KeyError, StopIteration, TransportError):
        fail('INVALID_VERIFIED_CATALOG', 'A closed human-verified official catalog template is required.')


def snapshot(domains, registry):
    if not isinstance(registry, dict):
        fail('INVALID_VERIFIED_CATALOG', 'Installed registry must be an object.')
    return {host: validate_descriptor(host, registry[host]) for host in sorted(set(domains)) if host in registry}


def validate_snapshot(feeds):
    if not isinstance(feeds, dict) or len(feeds) > 32:
        fail('INVALID_VERIFIED_CATALOG', 'Bounded protected registry snapshot required.')
    for host, descriptor in feeds.items():
        if descriptor != validate_descriptor(host, descriptor.get('entry')):
            fail('INVALID_VERIFIED_CATALOG', 'Canonical registry descriptor required.')
    return deepcopy(feeds)


def effective_cap(descriptor, limits):
    cap = limits.get('paginationPages', 5)
    if not strict_integer(cap, 1, 5):
        incomplete('PAGINATION_LIMIT')
    return min(descriptor['entry']['maxPages'], cap)


def page_url(descriptor, number):
    if not strict_integer(number, 1, descriptor['entry']['maxPages']):
        incomplete('PAGE_ORDINAL')
    return descriptor['entry']['template'].replace('{page}', str(number))


def feed_id(request, descriptor):
    return digest({'requestFingerprint': request['fingerprint'], 'descriptorSha256': digest(descriptor)})


def descriptor_for_work(request, feeds, work):
    for descriptor in validate_snapshot(feeds).values():
        if feed_id(request, descriptor) == work.get('catalogFeedId'):
            if digest(descriptor) != work.get('catalogDescriptorSha256'):
                incomplete('DESCRIPTOR_MISMATCH')
            return descriptor
    incomplete('REGISTRY_PIN_MISMATCH')


def page_link(request, descriptor, number, rows):
    identity = feed_id(request, descriptor)
    return {'resolvedUrl': page_url(descriptor, number), 'materialClass': 'CATALOG_JSON',
        'route': 'CATALOG', 'productDiscoveryStage': 'CATALOG', 'productCandidate': False,
        'rowIds': list(rows), 'paginationPage': number, 'listingRef': {'catalogFeedId': identity},
        'locator': {'kind': 'CATALOG_PAGE', 'feedId': identity, 'pageNumber': number},
        'catalogFeedId': identity, 'catalogDescriptorSha256': digest(descriptor), 'catalogPage': number}


def _variant_id(value):
    text = str(value) if type(value) is int else value
    if not isinstance(text, str) or not re.fullmatch(r'[1-9][0-9]{0,31}', text):
        incomplete('VARIANT_ID')
    return text


def _handle(value):
    if not isinstance(value, str) or len(value) > 255 or not re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*', value):
        incomplete('HANDLE')
    return value


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            incomplete('DUPLICATE_JSON_KEY')
        result[key] = value
    return result


def parse_catalog_page(payload, *, page_url: str, feed_descriptor, page_number, source_context,
                       byte_limit=MAX_BYTES):
    descriptor = validate_descriptor(feed_descriptor['host'], feed_descriptor['entry'])
    if descriptor != feed_descriptor or page_url != globals()['page_url'](descriptor, page_number):
        incomplete('PAGE_ADDRESS')
    if (not isinstance(payload, bytes) or not strict_integer(byte_limit, 1, MAX_BYTES)
            or len(payload) > byte_limit or not isinstance(source_context, dict) or not source_context):
        incomplete('BODY_OR_CONTEXT_LIMIT')
    try:
        data = json.loads(payload.decode('utf-8'), object_pairs_hook=_unique,
                          parse_constant=lambda _: incomplete('NONFINITE_JSON'))
    except (UnicodeError, ValueError, RecursionError) as error:
        if getattr(error, 'code', None):
            raise
        incomplete('INVALID_JSON')
    if not isinstance(data, dict) or not isinstance(data.get('products'), list):
        incomplete('PRODUCTS_REQUIRED')
    products = data['products']
    if len(products) > descriptor['pageSize']:
        incomplete('PRODUCT_COUNT')
    records, handles, identities = [], [], set()
    for p, product in enumerate(products):
        if not isinstance(product, dict) or not isinstance(product.get('variants'), list):
            incomplete('PRODUCT_KEYS')
        handle = _handle(product.get('handle'))
        if handle in handles:
            incomplete('OVERLAPPING_HANDLE')
        handles.append(handle)
        for v, variant in enumerate(product['variants']):
            if not isinstance(variant, dict) or not isinstance(variant.get('sku'), str):
                incomplete('VARIANT_KEYS')
            identity = _variant_id(variant.get('id'))
            if (handle, identity) in identities:
                incomplete('OVERLAPPING_VARIANT')
            identities.add((handle, identity))
            records.append({'handle': handle, 'variantId': identity, 'sku': variant['sku'],
                'locator': {'productOrdinal': p, 'variantOrdinal': v, 'pointer': f'/products/{p}/variants/{v}/sku'}})
    result = {'format': VERSION, 'descriptor': descriptor, 'descriptorSha256': digest(descriptor),
        'pageNumber': page_number, 'pageAddressSha256': hashlib.sha256(page_url.encode()).hexdigest(),
        'bodySha256': hashlib.sha256(payload).hexdigest(), 'productCount': len(products),
        'handles': handles, 'records': records, 'terminal': len(products) < descriptor['pageSize'],
        'sourceContext': deepcopy(source_context), 'observations': [], 'linkProposals': [], 'gaps': [],
        'discoveryComplete': False, 'use': 'DISCOVERY_HINTS_ONLY'}
    try:
        return bounded_json(result, maximum=MAX_ARTIFACT)
    except ValueError:
        incomplete('ARTIFACT_LIMIT')


def validate_page(page, *, deadline_monotonic=None, monotonic=time.monotonic):
    try:
        descriptor = validate_descriptor(page['descriptor']['host'], page['descriptor']['entry'])
        if (page['format'] != VERSION or descriptor != page['descriptor']
                or page['descriptorSha256'] != digest(descriptor)
                or page['pageAddressSha256'] != hashlib.sha256(page_url(descriptor, page['pageNumber']).encode()).hexdigest()
                or not sha256(page['bodySha256']) or not strict_integer(page['productCount'], 0, descriptor['pageSize'])
                or type(page['terminal']) is not bool or page['terminal'] != (page['productCount'] < descriptor['pageSize'])
                or not isinstance(page['handles'], list) or len(page['handles']) != page['productCount']
                or len(set(page['handles'])) != len(page['handles'])
                or page['observations'] != [] or page['linkProposals'] != [] or page['gaps'] != []
                or page['discoveryComplete'] is not False or page['use'] != 'DISCOVERY_HINTS_ONLY'
                or not isinstance(page['sourceContext'], dict) or not page['sourceContext']
                or not isinstance(page['records'], list)):
            incomplete('PAGE_CLOSURE')
        for handle in page['handles']:
            _handle(handle)
        identities, ordinals = set(), {}
        for index, record in enumerate(page['records']):
            if index % 128 == 0:
                check_deadline(deadline_monotonic, monotonic)
            locator = record['locator']
            p, v = locator['productOrdinal'], locator['variantOrdinal']
            identity = (_handle(record['handle']), _variant_id(record['variantId']))
            if (set(record) != {'handle','variantId','sku','locator'} or not isinstance(record['sku'], str)
                    or not strict_integer(p, 0, page['productCount'] - 1) or not strict_integer(v)
                    or set(locator) != {'productOrdinal','variantOrdinal','pointer'}
                    or record['handle'] != page['handles'][p]
                    or locator['pointer'] != f'/products/{p}/variants/{v}/sku'
                    or v != ordinals.get(p, 0) or identity in identities):
                incomplete('RECORD_CLOSURE')
            ordinals[p] = v + 1
            identities.add(identity)
        return page
    except (KeyError, TypeError, IndexError):
        incomplete('PAGE_CLOSURE')


def validate_feed(pages, *, descriptor, cap, rows, deadline_monotonic=None, monotonic=time.monotonic):
    """Only complete finite feeds release bounded row match summaries."""
    from product_mvp.adapter_contract import part_numbers_match
    if not strict_integer(cap, 1, min(5, descriptor['entry']['maxPages'])):
        incomplete('PAGE_CAP')
    bodies, handles, identities = set(), set(), set()
    matches = {row['rowId']: [] for row in rows}
    complete = False
    iterator, number, operations = iter(pages), 0, 0
    while True:
        check_deadline(deadline_monotonic, monotonic)
        try:
            page = next(iterator)
        except StopIteration:
            break
        number += 1
        check_deadline(deadline_monotonic, monotonic)
        if number > cap:
            incomplete('PAGE_CAP')
        validate_page(page, deadline_monotonic=deadline_monotonic, monotonic=monotonic)
        if complete or page['pageNumber'] != number or page['descriptor'] != descriptor:
            incomplete('PAGE_CHAIN')
        if page['productCount'] and page['bodySha256'] in bodies:
            incomplete('REPEATED_BODY')
        bodies.add(page['bodySha256'])
        if handles.intersection(page['handles']):
            incomplete('OVERLAPPING_HANDLE')
        handles.update(page['handles'])
        for record in page['records']:
            check_deadline(deadline_monotonic, monotonic)
            identity = (descriptor['host'], record['handle'], record['variantId'])
            if identity in identities:
                incomplete('OVERLAPPING_VARIANT')
            identities.add(identity)
            for row in rows:
                if operations % 128 == 0:
                    check_deadline(deadline_monotonic, monotonic)
                operations += 1
                selected = matches[row['rowId']]
                if record['sku'] and part_numbers_match(record['sku'], row['partText']) and len(selected) < 2:
                    url = 'https://' + descriptor['host'] + '/products/' + record['handle'] + '?variant=' + record['variantId']
                    validate_url(url)
                    selected.append({'identitySha256': digest(identity), 'url': url,
                        'pageNumber': number, 'locator': deepcopy(record['locator'])})
        complete = page['terminal']
    if not complete and number >= cap:
        incomplete('FULL_PAGE_AT_CAP')
    check_deadline(deadline_monotonic, monotonic)
    return {'complete': complete, 'nextPage': None if complete else number + 1,
            'matchesByRow': matches if complete else {}, 'pageCount': number}
