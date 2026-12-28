"""Pure bounded seed planner. Only plans, never grants or fetches sources."""
from urllib.parse import urlsplit

from .contracts import digest, fail
from .http_transport import validate_url, TransportError
from .discovery import initial_routes, split_address


def seed_plan(request, *, source_policy):
    rows = request['rows']
    selected = [row['rowId'] for row in rows if row['goals']]
    work, candidates, gaps = [], [], []
    if not selected:
        return _plan(request, work, gaps)
    limits = request['effectiveLimits']
    urls = source_policy['sourceUrls']['value']
    if not isinstance(urls, list):
        fail('INVALID_SOURCE_POLICY', 'Captured URL hints must be a list.')
    cap = limits['rowCandidates']
    material_counts = {'HTML': 0, 'PDF': 0, 'IMAGE': 0}
    seen = set()
    for ordinal, url in enumerate(urls):
        provenance = {'kind': 'M01_SOURCE_URL', 'ordinal': ordinal,
                      'policySha256': digest(source_policy)}
        try:
            url, _ = split_address(url)
            valid = validate_url(url)
        except (ValueError, TypeError, TransportError):
            gaps.append({'code': 'SOURCE_URL_UNSUPPORTED', 'sourceRef': provenance})
            continue
        if url in seen:
            continue
        seen.add(url)
        if len(candidates) == cap:
            gaps.append({'code': 'SEED_CANDIDATE_LIMIT', 'sourceRef': provenance})
            continue
        route = initial_routes(request, [url])['routes'][0]
        kind = route['intendedMaterial']
        quota = {'HTML':'rowHtmlMaterials','PDF':'rowDocuments','IMAGE':'rowMediaFiles'}[kind]
        if material_counts[kind] >= limits[quota]:
            gaps.append({'code':'SEED_MATERIAL_LIMIT','sourceRef':provenance,'materialClass':kind})
            continue
        material_counts[kind] += 1
        origin = 'https://' + valid.host
        candidates.append((url, origin, provenance, kind))
    robots = {}
    for url, origin, provenance, kind in candidates:
        if origin not in robots:
            robots[origin] = _work(request, selected, origin + '/robots.txt', origin,
                                  'ROBOTS', [], {'kind': 'ROBOTS_BOOTSTRAP', 'sourceRef': provenance})
            work.append(robots[origin])
        work.append(_work(request, selected, url, origin, kind, [robots[origin]['workId']], provenance))
    if not candidates:
        gaps.append({'code': 'SEARCH_EXECUTOR_UNAVAILABLE' if source_policy['sourceSearchAllowed']['value']
                     else 'SOURCE_URL_REQUIRED', 'rowIds': selected})
    # Technical channels remain explicit dependencies; a fetched HTML page does
    # not claim that linked documents, media or browser-only states were read.
    for row in rows:
        classes = sorted({kind for goal in row['goals'] for kind in goal['materialClasses'] if kind != 'HTML'})
        for kind in classes:
            work.append({'workId': digest({'rowId': row['rowId'], 'material': kind, 'stage': 'UNAVAILABLE'}),
                'rowId': row['rowId'], 'rowIds': [row['rowId']], 'materialClass': kind,
                'stage': 'UNAVAILABLE', 'parents': [], 'operation': 'collection',
                'reason': 'GOAL_MAPPING_UNAVAILABLE' if kind == 'UNMAPPED' else 'MATERIAL_READER_PENDING'})
    return _plan(request, work, gaps)


def _work(request, rows, url, origin, stage, parents, provenance):
    material = 'CATALOG_JSON' if stage == 'CATALOG' else stage
    key = {'url': url, 'stage': stage, 'requestFingerprint': request['fingerprint']}
    return {'workId': digest(key), 'rowId': rows[0], 'rowIds': list(rows),
        'stage': stage, 'materialClass': material, 'operation': 'collection',
        'addressRef': ({'kind':'ROBOTS_BOOTSTRAP','exactSha256':digest(url)} if stage=='ROBOTS' else
                       {'kind':'SOURCE_URL','ordinal':provenance['ordinal'],'exactSha256':digest(url)}),
        'origin': origin, 'resourceId': digest({'url': url}),
        'purpose': stage if stage in {'ROBOTS', 'CATALOG', 'SITEMAP'} else 'CANDIDATE_RESEARCH',
        'parents': parents, 'dependencyRefs':[{'kind':'ROBOTS','ref':{'workId':p}} for p in parents],
        'sourceRef': provenance, 'reason': 'SOURCE_ACCESS_CHECK_REQUIRED',
        'logicalChargeKey':digest({'requestFingerprint':request['fingerprint'],'materialClass':material,
                                   'exactAddressSha256':digest(url)}),
        'navigationDepth': 0, 'productLinkDepth': 0, 'paginationPage': 0}


def _plan(request, work, gaps):
    quotas={'HTML':'rowHtmlMaterials','PDF':'rowDocuments','IMAGE':'rowMediaFiles'}
    usage={row['rowId']:{name:0 for name in ('rowCandidates','rowHtmlMaterials','rowDocuments','rowMediaFiles','rowSearches')}
           for row in request['rows']}
    charges={row['rowId']:[] for row in request['rows']}
    for item in work:
        if item['stage'] not in quotas: continue
        for row_id in item['rowIds']:
            usage[row_id]['rowCandidates']+=1
            usage[row_id][quotas[item['stage']]]+=1
            charges[row_id].append(item['logicalChargeKey'])
    plan = {'format': 'M02_PLAN_V1', 'planRevision': 1, 'requestFingerprint': request['fingerprint'],
        'rowIds': [row['rowId'] for row in request['rows']], 'work': work,
        'gaps': gaps, 'previousRef': None, 'discoveryState': 'SEEDS_ONLY',
        'usageByRow':usage,'chargedKeysByRow':charges,'bindingsByProposalId':{},
        'listingPagesByChainId':{},'expansionRefs':[],'discoveryRemainders':[]}
    plan['compatibilityDigest'] = digest(plan)
    return plan
