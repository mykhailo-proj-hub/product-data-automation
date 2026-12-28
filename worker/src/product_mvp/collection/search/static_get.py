"""Install-only proof of one declared static GET form. Never executes a query."""
from copy import deepcopy
from urllib.parse import quote, urlsplit, parse_qsl, urljoin

from .. import contracts as c
from ..html_extract import html_extract
from ..html_causal_policy import VERSION as CAUSAL_VERSION
from ..http_transport import TransportError, validate_url
from .confirmation import confirm_product
from .get_result import VERSION, classify
from .passport import PART, robots_allows, _Page, same_origin


class _DeclaredPage(_Page):
    """449-only successful-control fence; legacy declaration output is intact."""
    def __init__(self, text):
        self.external_controls = False
        super().__init__(text)

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        attributes = dict(attrs)
        if not attributes.get('name') or 'disabled' in attributes:
            return
        if attributes.get('form') and tag in {'input', 'select', 'textarea', 'button', 'object'}:
            self.external_controls = True
        if (self.form is not None and (tag in {'select', 'textarea', 'object'}
                or tag == 'button' and attributes.get('type', 'submit').lower() not in {'button', 'reset'})):
            self.form['unmodelledControls'] = True


def exact_template(form, origin):
    template = form.get('template')
    if not isinstance(template, str) or form.get('source') not in {'GET_FORM', 'SEARCH_ACTION'} or template.count('{part}') != 1:
        return False
    parsed = urlsplit(template)
    if not same_origin(origin, template) or parsed.fragment or '{part}' in parsed.path:
        return False
    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    return (len({key for key, _ in pairs}) == len(pairs)
        and sum(value == '{part}' for _, value in pairs) == 1
        and all('{' not in key and '}' not in key and ('{' not in value and '}' not in value or value == '{part}') for key, value in pairs))


def declared_single_variable(form, capture):
    if form['source'] == 'SEARCH_ACTION':
        return True  # build_passport already requires its declared HTTP GET.
    parameter = next(key for key, value in parse_qsl(urlsplit(form['template']).query) if value == '{part}')
    page = _DeclaredPage(capture['body'].decode('utf-8', errors='replace'))
    if page.external_controls:
        return False
    for declared in page.forms:
        variables = [item for item in declared['inputs'] if item.get('name')
            and item.get('type', '').lower() not in {'hidden', 'submit', 'button', 'reset', 'image'}]
        if (not declared.get('unmodelledControls') and declared['method'] == 'get'
                and urljoin(capture['url'], declared['action']) == form['template'].split('?', 1)[0]
                and len(variables) == 1 and variables[0]['name'] == parameter
                and variables[0].get('type', '').lower() in {'', 'text', 'search'}):
            return True
    return False


def prove(passport, captures):
    origin = passport['origin']
    positives = [capture for capture in captures if capture.get('evidenceRole') == 'QUERY_POSITIVE']
    negatives = [capture for capture in captures if capture.get('evidenceRole') == 'QUERY_NEGATIVE']
    products = [capture for capture in captures if capture.get('evidenceRole') == 'CONFIRMATION']
    if (len(positives) != 2 or len(negatives) != 1
            or len({capture.get('queryPart', '').casefold() for capture in positives}) != 2
            or len({capture.get('sourceSha256') for capture in positives}) != 2
            or not all(PART.fullmatch(capture.get('queryPart', '')) for capture in positives + negatives)
            or negatives[0]['queryPart'].casefold() in {capture['queryPart'].casefold() for capture in positives}):
        return passport
    proved = {}
    declarations = {capture['captureRef']: capture for capture in captures if capture.get('evidenceRole') in {'DISCOVERY', 'CONFIRMATION'}}
    for form in passport['searchForms']:
        if (not exact_template(form, origin) or form.get('captureRef') not in declarations
                or not declared_single_variable(form, declarations[form['captureRef']])):
            continue
        if any(capture['status'] != 200 or capture.get('bodyComplete') is not True
                or not robots_allows(passport, capture['url'])
                or capture['url'] != form['template'].replace('{part}', quote(capture['queryPart'], safe=''))
                for capture in positives + negatives):
            continue
        confirmations = []
        for query in positives:
            extracted = html_extract(query['body'], {'sha256': query['sourceSha256'], 'sourceUrl': query['url']},
                'STATIC_GET_SEARCH_PROOF_V1', causal_policy=CAUSAL_VERSION)
            selected = classify(extracted, origin, query['queryPart'])
            if selected['decision'] != 'CANDIDATE':
                break
            link = selected['links'][0]
            exact = link['resolvedUrl'].partition('#')[0]
            matching = [product for product in products if product['url'] == exact]
            if len(matching) != 1 or not robots_allows(passport, exact):
                break
            product = matching[0]
            page = _Page(product['body'].decode('utf-8', errors='replace'))
            if len(set(page.canonicals)) != 1 or not page.canonicals[0].strip():
                break
            try:
                if validate_url(urljoin(exact, page.canonicals[0])).exact_url != validate_url(exact).exact_url:
                    break
            except TransportError:
                break
            proof = confirm_product(product, query['queryPart'], origin)
            if not proof or proof['decision'] != 'ACCEPTED':
                break
            confirmations.append({'queryPart': query['queryPart'], 'queryCaptureRef': query['captureRef'],
                'queryUrl': query['url'], 'resultLocator': deepcopy(link['locator']),
                'resultUrl': exact, 'productCaptureRef': product['captureRef'], 'productProof': proof})
        if (len(confirmations) != 2 or len({proof['productCaptureRef'] for proof in confirmations}) != 2
                or len({proof['productProof']['sourceSha256'] for proof in confirmations}) != 2):
            continue
        negative = negatives[0]
        extracted = html_extract(negative['body'], {'sha256': negative['sourceSha256'], 'sourceUrl': negative['url']},
            'STATIC_GET_SEARCH_PROOF_V1', causal_policy=CAUSAL_VERSION)
        if classify(extracted, origin, negative['queryPart'])['reason'] == 'REVIEW_SEARCH_RESULT_CONTEXT':
            continue
        blocked_urls = {proof['resultUrl'] for proof in confirmations}
        blocked_parts = {proof['queryPart'].casefold() for proof in confirmations} | {negative['queryPart'].casefold()}
        if any(link.get('resolvedUrl', '').partition('#')[0] in blocked_urls
                or isinstance(link.get('rawLabel'), str) and link['rawLabel'].strip().casefold() in blocked_parts
                for link in extracted.get('linkProposals', [])):
            continue
        proved.setdefault(form['template'], {**form, 'state': 'CONFIRMED', 'proofVersion': VERSION, 'confirmations': confirmations,
            'negativeControl': {'queryPart': negative['queryPart'], 'queryCaptureRef': negative['captureRef'],
                'queryUrl': negative['url'], 'result': 'NO_CONTROL_RESULTS'}, 'absencePower': 'NONE'})
    if len(proved) != 1:
        return passport
    result = deepcopy(passport)
    result['searchForms'] = [next(iter(proved.values()))]
    return result
