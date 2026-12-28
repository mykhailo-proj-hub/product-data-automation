"""Inert exact-owner image edges from the existing bounded JSON-LD model.

No JSON parsing, reference following, URL rewriting or acquisition authority.
"""
from __future__ import annotations

import re
from urllib.parse import parse_qsl, urljoin, urlsplit

from .discovery_input import overlay_link
from .media_alias import image_key

KIND = 'JSONLD_PRODUCT_IMAGE'
VERSION = 'M02_JSONLD_PRODUCT_IMAGE_V1'
PRODUCT_TYPES = frozenset(('Product', 'https://schema.org/Product', 'http://schema.org/Product'))


def image_records(extraction, *, base_url=None):
    """Return literal leaves and unsupported-shape locators in source order."""
    observations = extraction.get('observations', ())
    by_owner, children = {}, {}
    for index, obs in enumerate(observations):
        if obs.get('channel') == 'jsonld':
            by_owner.setdefault(obs.get('structuredObjectId'), []).append((index, obs))
    for obj in extraction.get('structuredObjects', ()):
        if obj.get('channel') == 'jsonld':
            children.setdefault(obj.get('parentObjectId'), []).append(obj)
    images, unsupported = [], []
    for owner in extraction.get('structuredObjects', ()):
        if owner.get('channel') != 'jsonld':
            continue
        props = owner.get('rawProperties', {})
        owner_id = owner['objectId']
        owned = by_owner.get(owner_id, ())
        types = [props.get('@type')]
        pointer = owner['locator']['propertyPointer']
        type_array = re.compile(re.escape(pointer + '/@type/') + r'[0-9]+$')
        types.extend(obs.get('rawValue') for _, obs in owned
                     if type_array.fullmatch(obs.get('locator', {}).get('propertyPointer', '')))
        sku = props.get('sku')
        if (not any(isinstance(t, str) and t in PRODUCT_TYPES for t in types)
                or not isinstance(sku, str) or 'image' not in props):
            continue
        if not any(obs.get('rawValue') == sku and obs.get('locator', {}).get('propertyPointer') == pointer + '/sku'
                   for _, obs in owned):
            continue
        image_pointer = pointer + '/image'
        immediate = re.compile(re.escape(image_pointer) + r'(?:/[0-9]+)?$')
        leaves, malformed, seen = [], False, False
        for index, obs in owned:
            loc = obs.get('locator', {})
            prop = loc.get('propertyPointer', '')
            if prop == image_pointer or prop.startswith(image_pointer + '/') and obs.get('rawLabel') == 'image':
                seen = True
                if immediate.fullmatch(prop) and isinstance(obs.get('rawValue'), str):
                    leaves.append((index, obs))
                else:
                    malformed = True
        for obj in children.get(owner_id, ()):
            if obj.get('relation') != 'image':
                continue
            seen = True
            obj_pointer = obj['locator']['propertyPointer']
            if not immediate.fullmatch(obj_pointer):
                malformed = True
                continue
            found = False
            for index, obs in by_owner.get(obj['objectId'], ()):
                prop = obs.get('locator', {}).get('propertyPointer')
                if prop in (obj_pointer + '/url', obj_pointer + '/contentUrl'):
                    if isinstance(obs.get('rawValue'), str):
                        leaves.append((index, obs))
                        found = True
                    else:
                        malformed = True
            if not found:
                malformed = True
        for _, obs in sorted(leaves, key=lambda item: item[0]):
            raw = obs['rawValue']
            if obs['locator'].get('nodeId') != owner['locator'].get('nodeId'):
                malformed = True
                continue
            try:
                split = urlsplit(raw)
                absolute = split.scheme.lower() in ('http', 'https') and bool(split.hostname)
            except ValueError:
                malformed = True
                continue
            # Default emitted edges remain literal absolute URLs. Comparison-only
            # callers may resolve relative leaves against the retained page base.
            try:
                resolved = urljoin(base_url, raw) if base_url and not split.scheme else raw
                target = urlsplit(resolved)
                resolvable = target.scheme.lower() in ('http', 'https') and bool(target.hostname)
            except ValueError:
                resolvable = False
            if (not raw or not (absolute or base_url and resolvable) or raw != raw.strip()
                    or any(ord(c) < 32 for c in raw)):
                malformed = True
                continue
            loc = {**obs['locator'], 'kind': KIND, 'ownerObjectId': owner_id,
                   'ownerPointer': pointer, 'skuPointer': pointer + '/sku', 'ownerSku': sku}
            images.append({'rawUrl': raw, 'resolvedUrl': resolved, 'locator': loc,
                           'modelContext': sku})
        if malformed or not seen:
            unsupported.append({**owner['locator'], 'propertyPointer': image_pointer,
                                'ownerObjectId': owner_id, 'ownerSku': sku})
    return images, unsupported


def is_image(link):
    return link.get('locator', {}).get('kind') == KIND


def applies(link, part, row_id=None):
    """A caller-supplied rowIds list cannot replace exact owner identity."""
    if not is_image(link):
        return True
    loc = link['locator']
    owner = loc.get('ownerPointer')
    return (isinstance(part, str) and loc.get('ownerSku') == part
            and (row_id is None or 'rowIds' not in link or row_id in link['rowIds'])
            and isinstance(owner, str) and bool(loc.get('ownerObjectId'))
            and loc.get('skuPointer') == owner + '/sku')


def image_owner_index(images):
    """Comparison-only index; exact request URLs and source locators stay intact."""
    exact, paths = {}, {}
    for image in images:
        loc = image.get('locator', {})
        sku = loc.get('ownerSku')
        if not is_image(image) or not applies(image, sku):
            continue
        raw = image.get('resolvedUrl', '')
        try:
            split = urlsplit(raw)
            if split.scheme not in ('http', 'https') or not split.hostname:
                continue
        except ValueError:
            continue
        exact.setdefault(raw.split('#', 1)[0], set()).add(sku)
        key = image_key(raw)
        paths.setdefault(key[:3], {}).setdefault(key[3], set()).add(sku)
    return exact, paths



def owner_allows(url, part, index):
    """Generic media cannot bypass a known foreign/ambiguous JSON-LD owner."""
    exact, paths = index
    literal = url.split('#', 1)[0]
    if literal in exact:
        return exact[literal] == {part}
    try:
        key = image_key(url)
        known = paths.get(key[:3])
    except ValueError:
        return False
    if known is None:
        return True
    # A known path with different meaningful query controls is ambiguous.
    return known.get(key[3]) == {part}


def ownership_base(extraction, source_url=None):
    source = source_url or extraction.get('captureRef', {}).get('sourceUrl') or ''
    href = next((node.get('attributes', {}).get('href')
                 for node in extraction.get('dom', {}).get('nodes', ())
                 if node.get('tag') == 'base' and node.get('attributes', {}).get('href')), '')
    return urljoin(source, href) if href else source


def site_image_role(attrs):
    rel = (attrs.get('rel') or '').casefold().split()
    if {'icon', 'apple-touch-icon', 'apple-touch-icon-precomposed', 'mask-icon'}.intersection(rel):
        return True
    context = ' '.join(attrs.get(key) or '' for key in ('role', 'itemprop', 'class', 'id', 'alt', 'aria-label'))
    return bool(re.search(r'(?<![\w])logo(?![\w])', context, re.I))


def scope_links(links, rows, allowed_rows, *, extraction=None, visible_images=None):
    """Filter owners before URL dedup; preserve DOM associations of other rows.

    Only URLs with an applicable structured edge acquire new deduplication.
    Full retained extraction enables the current generic-owner fence. Legacy
    callers without extraction retain their historical DOM row associations.
    """
    selected = {row['rowId']: row['partText'] for row in rows if row['rowId'] in allowed_rows}
    owners = image_owner_index(image_records(extraction, base_url=ownership_base(extraction))[0]
                               if extraction is not None else [])
    from .html_dom_queries import _chain
    dom = {'_bridge_nodes': {node['nodeId']: node
                            for node in (extraction or {}).get('dom', {}).get('nodes', ())}}
    visible_images = visible_images or {}
    visible_urls = {rid: {url.split('#', 1)[0] for _, url in occurrences}
                    for rid, occurrences in visible_images.items()}
    # ADR 0052 / task 1042: retain the first exact-owner media occurrence.
    primary = {rid: min(occurrences)[1].split('#', 1)[0]
               for rid, occurrences in visible_images.items() if occurrences}

    def scoped(link, fresh, bound, url):
        values = {'rowIds': fresh} if list(fresh) != list(bound) else {}
        primary_rows = [rid for rid in fresh if primary.get(rid) == url]
        if primary_rows:
            values['visiblePrimaryImageRows'] = primary_rows
        return overlay_link(link, values) if values else link
    structured, ordinary, claimed = [], [], set()
    for link in links:
        if not is_image(link):
            ordinary.append(link)
            continue
        bound = [rid for rid in link.get('rowIds', allowed_rows)
                 if rid in selected and applies(link, selected[rid])]
        url = link.get('resolvedUrl', '').split('#', 1)[0]
        fresh = [rid for rid in bound if (rid, url) not in claimed
                 and (rid not in visible_urls or url in visible_urls[rid])]
        if fresh:
            structured.append(scoped(link, fresh, (), url))
            claimed.update((rid, url) for rid in fresh)
    result = structured[:]
    for link in ordinary:
        media = link.get('materialClass') == 'IMAGE' or link.get('kind') == 'media_links'
        if not media:
            result.append(link)
            continue
        if (site_image_role(link.get('rawAttributes', {}))
                or any(site_image_role(node['attributes']) for node in _chain(dom, link.get('locator', {}))
                       if node.get('tag') not in ('html', 'body'))):  # Their classes describe the site, e.g. wp-custom-logo.
            continue
        url = link.get('resolvedUrl', '').split('#', 1)[0]
        bound = link.get('rowIds', allowed_rows)
        occurrence = (link.get('locator', {}).get('start'), link.get('resolvedUrl'))
        fresh = [rid for rid in bound if rid in selected
                 and owner_allows(link.get('resolvedUrl', ''), selected[rid], owners)
                 and (rid not in visible_images or occurrence in visible_images[rid])
                 and (rid, url) not in claimed]
        if fresh:
            result.append(scoped(link, fresh, bound, url))
    return result
