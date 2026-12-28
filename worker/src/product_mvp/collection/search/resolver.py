"""Pure bounded route selection. Candidate URLs never prove identity or absence."""
from .passport import PART
from .routes import ROUTES


def resolve(passport, part):
    result = {'state': 'NOT_EXAMINED', 'candidates': [], 'route': None, 'reason': None, 'negativeBasis': None}
    if passport['state'] in ('BLOCKED', 'POLICY_REVIEW'):
        result['reason'] = passport['state']
        return result
    if 'catalogIndex' in passport:
        from .catalog_index import lookup_catalog_index
        from .passport import robots_allows
        if not isinstance(part, str) or not part.strip():
            return {**result, 'reason': 'UNSUPPORTED_PART'}
        index = passport['catalogIndex']
        candidate = lookup_catalog_index({**index, 'state': index['coverage']}, part)
        if candidate['state'] == 'REVIEW_AMBIGUOUS':
            return {**result, 'reason': 'REVIEW_AMBIGUOUS'}
        url = candidate.get('entry')
        if url and robots_allows(passport, url):
            return {**result, 'state': 'ROUTED', 'route': 'sitemap_catalog_index',
                    'candidates': [{'url': url, 'route': 'sitemap_catalog_index',
                                    'evidenceCeiling': 'CANDIDATE', 'absencePower': 'NONE'}]}
        return {**result, 'reason': 'NO_PROVEN_ROUTE'}
    if not isinstance(part, str) or not PART.fullmatch(part):
        result['reason'] = 'UNSUPPORTED_PART'
        return result
    for route in ROUTES:
        if route.applicable(passport):
            urls = route.candidates(passport, part)[:3]
            if urls:
                result.update(state='ROUTED', route=route.name, candidates=[{'url': url, 'route': route.name, 'evidenceCeiling': route.evidenceCeiling, 'absencePower': route.absencePower} for url in urls])
                return result
    result['reason'] = 'NO_PROVEN_ROUTE'
    return result
