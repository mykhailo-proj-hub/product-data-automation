"""Row-bound passport candidates and honest unavailable metadata; no fetching."""
from urllib.parse import urlsplit
from ..contracts import digest
from ..planner import _work
from ..discovery import new_product_discovery, transition_product_discovery
from .resolver import resolve
from .examination import NO_CANDIDATE, reason


def is_home(url):
    try:
        parsed = urlsplit(url)
        return parsed.scheme in {'http', 'https'} and parsed.path in {'', '/'} and not parsed.query
    except (TypeError, ValueError):
        return False


def unavailable(row_id, code):
    assert code in NO_CANDIDATE
    body = {'rowId': row_id, 'rowIds': [row_id], 'materialClass': 'HTML',
        'stage': 'UNAVAILABLE', 'parents': [], 'operation': 'collection', 'reason': reason(code)}
    return {'workId': digest(body), **body}


def terminal_unavailable(work):
    value = work.get('reason')
    code = value.removeprefix('SEARCH_NOT_EXAMINED:') if isinstance(value, str) else None
    return code in NO_CANDIDATE and work == unavailable(work.get('rowId'), code)


def row_seed(request, row, passports):
    routes = [resolve(entry['passport'], row['partText']) | {'host': host, 'entry': entry}
        for host, entry in passports.items()]
    routed = next((item for item in routes if item['candidates']), None)
    state = new_product_discovery(has_comment=False)
    for stage, code in (('CATALOG', 'NO_VERIFIED_CATALOG'), ('SITEMAP', 'PASSPORT_ROUTE')):
        state = transition_product_discovery(state, stage, status='SKIPPED', reason=code)
    if routed is None:
        code = routes[0]['reason'] if routes else 'NO_INSTALLED_PASSPORT'
        state = transition_product_discovery(state, 'SITE_SEARCH', status='FAILED', reason=reason(code))
        return [unavailable(row['rowId'], code)], state, []
    state = transition_product_discovery(state, 'SITE_SEARCH', status='RUNNING')
    entry = routed['entry']; origin = entry['passport']['origin']
    provenance = {'kind': 'PASSPORT_ROUTE', 'passportSha256': entry['passportSha256'],
        'installedRef': entry['installedRef'], 'route': routed['route']}
    robot = _work(request, [row['rowId']], origin + '/robots.txt', origin, 'ROBOTS', [], provenance)
    robot['locator'] = provenance
    work = [robot]; urls = []
    for candidate in routed['candidates']:
        url = candidate['url']; urls.append(url)
        item = _work(request, [row['rowId']], url, origin, 'HTML', [robot['workId']], {'ordinal': 0})
        item.update(addressRef={'kind': 'DISCOVERED_ADDRESS', 'exactSha256': digest(url)},
            sourceRef=provenance, locator=provenance, discoveryRoute=routed['route'],
            productDiscoveryStage='SITE_SEARCH', productCandidate=routed['route'] != 'site_search_get')
        if routed['route'] == 'site_search_get':
            item['searchQueryPart'] = row['partText']
        work.append(item)
    return work, state, urls


def legacy_seed_urls(request, policy, feeds):
    """Keep the old private URL vector even when a supplied home is no work."""
    # A homepage in this protected legacy URL vector does not represent work.
    from ..planner import seed_plan
    from ..catalog import page_link
    from ..discovery import official_candidate
    urls = []
    for row in request['rows']:
        if not row['goals']: continue
        entries = list(dict.fromkeys([*policy.get('commentUrlsByRow', {}).get(row['rowId'], []),
            *policy['sourceUrls']['value']]))
        candidates = [url for url in (entries or [page_link(request, entry, 1, [row['rowId']])['resolvedUrl']
            for entry in feeds.values()] or ['https://' + host + '/sitemap.xml' for host in policy['officialDomains']])
            if official_candidate(url, policy['officialDomains'])]
        plan = seed_plan({**request, 'rows': [row]}, source_policy={**policy,
            'sourceUrls': {**policy['sourceUrls'], 'value': candidates}})
        for work in plan['work']:
            if work.get('addressRef', {}).get('kind') == 'SOURCE_URL':
                url = candidates[work['addressRef']['ordinal']]
                if url not in urls: urls.append(url)
    return urls
