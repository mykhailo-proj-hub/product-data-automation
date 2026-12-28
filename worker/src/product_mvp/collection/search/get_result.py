"""Finite exact-result link classification over an already verified extraction."""
import json
import re
from urllib.parse import urlsplit

from ..http_transport import validate_url, TransportError
from ..contracts import digest, fail
from ..discovery import product_extraction_failure
from .profile_shape import GET_VERSION as VERSION



def search_work(work):
    locator = work.get('locator', {})
    return (locator.get('kind') == 'PASSPORT_ROUTE' and locator.get('route') == 'site_search_get'
        and work.get('productCandidate') is False)


def product_locator(parent_work, proposal, parent_ref):
    expected = {**parent_work.get('locator', {}), 'route': 'site_search_get_product',
        'queryParentRef': parent_ref, 'resultLocatorSha256': digest(proposal['locator'])}
    if not search_work(parent_work) or proposal.get('passportRoute') != expected:
        fail('REVIEW_SEARCH_RESULT_CONTEXT', 'Exact retained search-result linkage required.', 409)
    return expected


def ordinary_link(link, nodes):
    locator = link.get('locator', {})
    node = nodes.get(locator.get('nodeId'))
    if (not node or node.get('tag') != 'a' or locator.get('attribute') != 'href'
            or link.get('hiddenSignals') or link.get('contentRole') != 'CANDIDATE_SOURCE_CONTENT'):
        return False
    seen = set()
    while node is not None:
        if node['nodeId'] in seen or node.get('hiddenSignals'):
            return False
        seen.add(node['nodeId'])
        attrs = node.get('attributes', {})
        labels = ' '.join(str(attrs.get(key, '')) for key in ('id', 'class', 'role', 'itemprop'))
        if (node.get('tag') in {'nav', 'header', 'footer', 'form', 'button', 'input', 'select', 'aside'}
                or re.search(r'accessor|related|similar|recommend|upsell|cross.?sell|banner|advert|promo', labels, re.I)):
            return False
        node = nodes.get(node.get('parentNodeId'))
    return True


def classify(extracted, origin, part):
    result = {'version': VERSION, 'queryPart': part, 'decision': 'REVIEW',
        'reason': 'REVIEW_SEARCH_RESULT_MISSING', 'links': []}
    if (not isinstance(extracted, dict) or extracted.get('pageSignals')
            or product_extraction_failure(extracted)):
        return {**result, 'reason': 'REVIEW_SEARCH_RESULT_CONTEXT'}
    nodes = {node['nodeId']: node for node in extracted.get('dom', {}).get('nodes', [])}
    matches, foreign = {}, False
    for link in extracted.get('linkProposals', []):
        # The visible anchor token identifies only a result link. Product truth
        # still requires a separately acquired official page and EXACT gate.
        if (not isinstance(link.get('rawLabel'), str) or link['rawLabel'].strip().casefold() != part.casefold()
                or not ordinary_link(link, nodes)):
            continue
        try:
            exact = link['resolvedUrl'].partition('#')[0]
            valid = validate_url(exact)
            if urlsplit(exact).scheme != 'https' or urlsplit(exact).netloc != urlsplit(origin).netloc:
                foreign = True
                continue
        except (KeyError, TypeError, ValueError, TransportError):
            foreign = True
            continue
        # Equivalent repeated anchors dedupe by canonical address, never rank.
        matches.setdefault(valid.exact_url, json.loads(json.dumps(link)))
    if foreign:
        return {**result, 'reason': 'REVIEW_SEARCH_RESULT_CONTEXT'}
    if len(matches) > 1:
        return {**result, 'reason': 'REVIEW_SEARCH_RESULT_AMBIGUOUS'}
    if len(matches) == 1:
        return {**result, 'decision': 'CANDIDATE', 'reason': 'EXACT_RESULT_LINK', 'links': list(matches.values())}
    return result
