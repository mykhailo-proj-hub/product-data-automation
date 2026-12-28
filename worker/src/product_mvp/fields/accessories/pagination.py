"""Typed finite HTML pagination. Raw pages remain separate, never rewritten.

A named, visible Accessories pager with an explicit Page n of total marker is
supported. This is not a browser renderer or a JSON endpoint adapter.
"""
import re
from urllib.parse import urldefrag, urljoin, urlsplit

from product_mvp.fields.accessories.html import _DOM, _Node, _sound
from product_mvp.fields.box_qty import _allowed_url, digest

VERSION = 'ACCESSORIES_HTML_PAGINATION_V1'
OBLIGATION = 'ACCESSORIES_PAGINATION_CHAIN_REQUIRED'


class _PageDOM(_DOM):
    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        if len({key for key, _ in attrs}) != len(attrs):
            self.nodes[-1].malformed = True


def observe(body, source_url):
    """Return a fully consumed pager, or an explicit unsupported observation."""
    dom = _PageDOM()
    try:
        dom.feed(body.decode('utf-8-sig', errors='strict'))
        dom.close()
    except (ValueError, UnicodeError):
        return None
    def preceding_heading(node):
        siblings = node.parent.children[:node.parent.children.index(node)]
        headings = [n for n in siblings if isinstance(n, _Node) and n.tag in {'h1', 'h2', 'h3', 'h4', 'h5', 'h6'}]
        return headings[-1] if headings else None

    pagers = [n for n in dom.nodes if n.attrs.get('aria-label', '').casefold() == 'accessories pagination']
    # A clearly unrelated sibling section is not an Accessories obligation.
    # Missing context still abstains as unresolved; it is not a positive scope.
    pagers = [n for n in pagers if preceding_heading(n) is None
              or preceding_heading(n).text().casefold() in {'accessories', 'compatible accessories'}]
    if not pagers:
        return None
    invalid = {'version': VERSION, 'status': 'UNRESOLVED', 'reason': 'UNSUPPORTED_ACCESSORIES_PAGER'}
    if len(pagers) != 1:
        return invalid
    node = pagers[0]
    nodes = [node, *node.descendants()]
    if (dom.malformed or len(dom.stack) != 1 or not all(_sound(n) for n in nodes)
            or node.tag not in {'nav', 'div'}
            or (node.tag == 'div' and node.attrs.get('role') != 'navigation')
            or set(node.attrs) - {'aria-label', 'role', 'class', 'id'}
            or node.attrs.get('role', 'navigation') != 'navigation'):
        return invalid
    heading = preceding_heading(node)
    if heading is None:
        return invalid
    if not all(_sound(n) for n in [heading, *heading.descendants()]):
        return invalid
    children = [n for n in node.children if isinstance(n, _Node)]
    if any(isinstance(n, str) and n.strip() for n in node.children):
        return invalid
    markers = [n for n in children if n.tag == 'span']
    links = [n for n in children if n.tag == 'a']
    if len(markers) != 1 or len(children) != len(links) + 1:
        return invalid
    if any(list(n.descendants()) or set(n.attrs) - ({'href', 'rel', 'class', 'id'} if n.tag == 'a' else {'class', 'id'})
           for n in children):
        return invalid
    match = re.fullmatch(r'Page ([1-9][0-9]{0,3}) of ([1-9][0-9]{0,3})', markers[0].text(), re.I)
    if not match:
        return invalid
    page, total = map(int, match.groups())
    if page > total:
        return invalid
    by_role = {}
    for link in links:
        role = link.attrs.get('rel')
        if (role not in {'next', 'prev'} or role in by_role or not link.attrs.get('href')
                or link.text().casefold() not in ({'next', 'next page'} if role == 'next' else {'previous', 'previous page'})):
            return invalid
        url = urldefrag(urljoin(source_url, link.attrs['href']))[0]
        if not url.startswith('https://') or urlsplit(url).netloc != urlsplit(source_url).netloc or url == source_url:
            return invalid
        by_role[role] = {'url': url, 'locator': link.locator(), 'rawHref': link.attrs['href'], 'quote': link.text()}
    if ('next' in by_role) != (page < total) or (page == 1 and 'prev' in by_role):
        return invalid
    return {'version': VERSION, 'status': 'PARSED', 'page': page, 'total': total,
            'next': by_role.get('next'), 'previous': by_role.get('prev'),
            'locator': node.locator(), 'headingLocator': heading.locator(), 'heading': heading.text().casefold(),
            'markerLocator': markers[0].locator(), 'markerQuote': markers[0].text(),
            'fragment': {'profile': VERSION, 'locator': node.locator(), 'startNode': node.order,
                         'endNode': max(n.order for n in nodes), 'kind': 'PAGINATION', 'state': 'PARSED',
                         'reason': 'EXPLICIT_FINITE_PAGE_MARKER'}}


def next_hint(observation, field):
    if not observation or observation.get('status') != 'PARSED' or not observation.get('next'):
        return None
    return {**observation['next'], 'candidateParts': [], 'reason': 'ACCESSORIES_PAGINATION',
            'sourceUrl': field['sourceUrl'], 'sourceSha256': field['sourceSha256'],
            'page': observation['page'], 'total': observation['total'], 'profile': VERSION}


def resolutions(captures, part_number, source_policy):
    """Recompute linked full chains from verified pages; no persisted boolean."""
    # DB primary and collection may both refer to the same immutable bytes.
    # Collapse only identical observations, never competing URL revisions.
    unique = {(f['sourceUrl'], f['sourceSha256'], digest(c)): (f, c, c['pagination'])
              for f, c in captures if c.get('pagination')}
    pages = list(unique.values())
    by_url = {}
    for f, c, p in pages:
        by_url.setdefault(f['sourceUrl'], []).append((f, c, p))
    resolved = {}
    for first in pages:
        if first[2].get('page') != 1:
            continue
        chain, visited, current = [], set(), first
        total, heading = first[2].get('total'), first[2].get('heading')
        while current:
            f, c, p = current
            url = f['sourceUrl']
            if (p.get('version') != VERSION or p.get('status') != 'PARSED'
                    or p.get('total') != total or p.get('heading') != heading
                    or p.get('page') != len(chain) + 1 or url in visited
                    or len(by_url[url]) != 1 or not _allowed_url(url, source_policy)
                    or c.get('partNumber') != part_number or c.get('captureRole') != 'PRIMARY'
                    or not c.get('records') or any(r.get('base') != part_number for r in c['records'])
                    or (p.get('previous') and (not chain or p['previous']['url'] != chain[-1]['sourceUrl']))):
                break
            visited.add(url)
            chain.append({'sourceUrl': url, 'sourceSha256': f['sourceSha256'], 'page': p['page'],
                          'pagerLocator': p['locator'], 'markerQuote': p['markerQuote'],
                          'next': p['next'], 'previous': p['previous']})
            if p['page'] == total:
                if p.get('next'):
                    break
                proof = {'rule': VERSION, 'partNumber': part_number, 'total': total,
                         'resolvedObligation': OBLIGATION, 'pages': chain}
                for entry in chain:
                    resolved[(entry['sourceUrl'], entry['sourceSha256'])] = proof
                break
            matches = by_url.get((p.get('next') or {}).get('url'), [])
            current = matches[0] if len(matches) == 1 else None
    return resolved
