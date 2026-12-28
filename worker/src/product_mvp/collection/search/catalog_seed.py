"""Explicit catalog admission. A charge owner is never an item match."""
import re
from urllib.parse import urlsplit

from ..contracts import digest, fail
from ..http_transport import TransportError, validate_url
from ..planner import _plan, _work
from ..sources import exact_origin, grant_allows
from .catalog_index_shape import PREFIX_BRANCH_KIND, valid_explicit_prefix


def _deny(code):
    fail('CATALOG_INDEX_' + code, 'A complete unambiguous project catalog is required.', 409)


def project_input(policy):
    """Preserve the existing explicit per-item and URL-list build contracts."""
    return not any(policy.get('commentUrlsByRow', {}).values()) and all(
        urlsplit(u).path in ('', '/') or urlsplit(u).path.lower().endswith(('.xml', '.xml.gz'))
        for u in policy['sourceUrls']['value'])


def _scope(policy):
    domains = policy.get('officialDomains', [])
    hints = policy['sourceUrls']['value']
    if len(domains) != 1 or len(hints) > 1 or not project_input(policy):
        _deny('AMBIGUOUS')
    origin = exact_origin('https://' + domains[0])
    hint = hints[0] if hints else origin
    if hint not in (origin, origin + '/'):
        _check_url(origin, hint)
        return {'origin': origin, 'indexSha256': digest(hint)}
    return {'origin': origin, 'indexSha256': None}


def _check_url(origin, url):
    try:
        parsed = urlsplit(url)
        if (validate_url(url).exact_url == url and 'https://' + parsed.netloc == origin
                and parsed.scheme == 'https' and not parsed.query and not parsed.fragment
                and parsed.path.lower().endswith(('.xml', '.xml.gz'))):
            return
    except (ValueError, TypeError, TransportError):
        pass
    _deny('DECLARATION_MISMATCH')


def _declaration(scope, urls):
    if not urls:
        _deny('DECLARATION_REQUIRED')
    if len(urls) != 1:
        _deny('AMBIGUOUS')
    _check_url(scope['origin'], urls[0])
    if ((not scope.get('catalogBranch') and urls[0] == scope['origin'] + '/product-sitemap.xml')
            or scope['indexSha256'] not in (None, digest(urls[0]))):
        _deny('DECLARATION_MISMATCH')


def approved_branch(settings, manufacturer, origin):
    from product_mvp.inputs.context_resolver import ContextResolutionError, _file_context

    try:
        base = _file_context(settings, settings.m01_runtime_base_context)
    except ContextResolutionError as error:
        fail(error.code, 'Approved installation runtime context is unavailable.', 503)
    policy = base.payload.source_policy
    choice = policy.catalog_branch
    if choice is None:
        return None
    if (base.payload.identity.manufacturer != manufacturer
            or not any(tier.tier.value == 'OFFICIAL' and tier.enabled and urlsplit(origin).hostname in tier.domains
                       for tier in policy.tiers)
            or not valid_explicit_prefix(choice.product_path_prefix)):
        _deny('DECLARATION_MISMATCH')
    return choice.model_dump(by_alias=True) | {'baseSha256': base.approval.context_sha256}


def robots_text(scope, text):
    """Use the same extension syntax as the passport, preserving line numbers."""
    lines = text.removeprefix('\ufeff').splitlines()
    declared = []
    for index, line in enumerate(lines):
        key, sep, url = line.split('#', 1)[0].partition(':')
        if sep and key.strip().lower() == 'sitemap':
            declared.append(url.strip())
            lines[index] = 'Sitemap: ' + url.strip()
    _declaration(scope, declared)
    return '\n'.join(lines)


def _time_budget(limits, intervals):
    # Even zero-latency replies must fit the serial minimum start interval.
    if intervals * limits['originStartIntervalMilliseconds'] >= 1000 * min(
            limits['requestWallSeconds'], limits['rowWallSeconds']):
        _deny('BUILD_CAPACITY')


def _rows(request, count):
    rows = [row['rowId'] for row in request['rows'] if row['goals']]
    limits = request['effectiveLimits']
    # The shared robots hop is a single physical send charged to every row.
    capacity = min(limits['rowCandidates'], limits['rowHtmlMaterials'], limits['rowRequests'] - 1)
    if (not rows or count > capacity * len(rows)
            or count + 1 > min(limits['requestRequests'], limits['global24hRequests'])):
        _deny('BUILD_CAPACITY')
    return rows


def _robots(request, scope, rows):
    origin = scope['origin']
    return _work(request, rows, origin + '/robots.txt', origin, 'ROBOTS', [],
                 {'kind': 'ROBOTS_BOOTSTRAP', 'sourceRef': request.get('sourcePolicy')})


def _scoped(request, scope, work):
    plan = _plan(request, work, [])
    plan['projectCatalog'] = scope
    plan['compatibilityDigest'] = digest({k: v for k, v in plan.items() if k != 'compatibilityDigest'})
    return plan


def bootstrap_plan(request, policy, *, catalog_branch=None):
    scope = _scope(policy)
    if catalog_branch is not None:
        scope['catalogBranch'] = catalog_branch
    rows = _rows(request, 0)
    limits = request['effectiveLimits']
    if catalog_branch is not None and limits['originStartIntervalMilliseconds'] < 5050:
        _deny('BUILD_INTERVAL')
    _time_budget(limits, 2)
    if (min(limits['rowRequests'], limits['requestRequests'], limits['global24hRequests']) < 3
            or limits['rowCandidates'] < 2 or limits['navigationDepth'] < 2):
        _deny('BUILD_CAPACITY')
    # Discriminate bootstrap evidence admitted under the exact-grant contract.
    scope['exactGrants'] = True
    return _scoped(request, scope, [_robots(request, scope, rows)])


def project_plan(request, policy, spec, parent, declarations, *, catalog_branch=None):
    """Only called after native branch verification and exact manifest coverage."""
    scope = _scope(policy)
    if catalog_branch is not None:
        scope['catalogBranch'] = catalog_branch
    _declaration(scope, declarations)
    if parent != declarations[0] or spec['origin'] != scope['origin']:
        _deny('DECLARATION_MISMATCH')
    scope['indexSha256'] = digest(parent)
    scope['build'] = True
    manifest = spec['manifest']
    rows = _rows(request, len(manifest))
    _time_budget(request['effectiveLimits'], len(manifest))
    robot = _robots(request, scope, rows)
    work, urls = [robot], {robot['workId']: spec['origin'] + '/robots.txt'}
    size, extra = divmod(len(manifest), len(rows))
    for index, rid in enumerate(rows):
        for _ in range(size + (index < extra)):
            ordinal = len(work) - 1
            url = manifest[ordinal]
            source = {'kind': 'CATALOG_BRANCH', 'ordinal': ordinal,
                      'captureRef': spec['branch']['captureRef'], 'captureSha256': spec['branch']['captureSha256']}
            item = _work(request, [rid], url, spec['origin'], 'HTML', [robot['workId']], source)
            item['addressRef'] = {'kind': 'DISCOVERED_ADDRESS', 'exactSha256': digest(url)}
            urls[item['workId']] = url
            work.append(item)
    return _scoped(request, scope, work), urls


def catalog_links(scope, work, response, links, remainder, *, sitemap_proof=None):
    """Narrow verified discovery to the declared parent and the stock product branch."""
    if work['stage'] == 'ROBOTS':
        if response.get('status') != 200 or response.get('bodyComplete') is not True:
            _deny('DECLARATION_REQUIRED')
        declared = [link for link in links if link.get('locator', {}).get('kind') == 'ROBOTS_SITEMAP']
        _declaration(scope, [link['resolvedUrl'] for link in declared])
        return [] if scope.get('build') else declared
    if scope.get('build'):
        # Captures in this request can supply index entries only. Product links,
        # identity and media belong to the independent business request.
        return []
    if scope.get('catalogBranch', {}).get('branchKind') == PREFIX_BRANCH_KIND:
        if (work['stage'] != 'SITEMAP'
                or work.get('sourceRef', {}).get('locator', {}).get('kind') != 'ROBOTS_SITEMAP'
                or scope['indexSha256'] not in (None, work['addressRef']['exactSha256'])
                or response.get('status') != 200 or response.get('bodyComplete') is not True
                or response.get('gaps') or sitemap_proof is not True
                or not remainder or remainder.get('unexaminedEntries') != 0):
            _deny('BUILD_BRANCH_INCOMPLETE')
        return []
    branch = scope['origin'] + '/product-sitemap.xml'
    if work['stage'] != 'SITEMAP' or work['addressRef']['exactSha256'] == digest(branch):
        return []
    # The parent must be fully examined. URLSET leaf rejections are expected
    # for paths without a Part in the slug and were handled above.
    if (not remainder or remainder.get('incomplete') or remainder.get('unexaminedEntries') != 0
            or remainder.get('unselectedEntries') != 0):
        _deny('AMBIGUOUS')
    matches = [link for link in links if link.get('materialClass') == 'SITEMAP'
               and re.fullmatch(r'/products?-sitemap(?:-?\d+)?\.xml(?:\.gz)?',
                                urlsplit(link['resolvedUrl']).path, re.I)]
    if len(matches) > 1:
        _deny('AMBIGUOUS')
    if not matches or matches[0]['resolvedUrl'] != branch:
        _deny('BRANCH_REQUIRED')
    return matches


def require_exact_access(grants, manufacturer, work, target, url, selected, now):
    # Deny only, after stock selection. No redirect or path-wide fallback.
    if (target['addressRef']['exactSha256'] != work['addressRef']['exactSha256']
            or digest(url) != work['addressRef']['exactSha256']
            or work['resourceId'] != digest({'url': url}) or target['resourceId'] != work['resourceId']):
        _deny('BUILD_HOP')
    by_action = {'read': [], 'archive': []}
    for body, sha in grants:
        if body['resourceId'] != work['resourceId']:
            continue
        for action, matches in by_action.items():
            if grant_allows(body, manufacturer=manufacturer, origin=work['origin'], path=urlsplit(url).path,
                    resource_id=work['resourceId'], method='GET', purpose=work['purpose'],
                    material_type=work['materialClass'], access_context_version=body['accessContextVersion'],
                    action=action.upper(), now=now):
                matches.append(sha)
    for action, matches in by_action.items():
        if len(matches) > 1:
            _deny('AMBIGUOUS')
        if matches != [selected[action]['sha256']]:
            _deny('BUILD_EXACT_GRANT_REQUIRED')


def require_complete_index(index, *, allow_page_exclusions=False):
    affected = set(index.get('ambiguous', {})) | set(index.get('canonicalConflicts', {}))
    if affected and (not allow_page_exclusions or affected.intersection(index['entries'])):
        _deny('AMBIGUOUS')
    if index['state'] != 'COMPLETE' or index.get('examinedUnavailable'):
        _deny('BUILD_BRANCH_INCOMPLETE')
