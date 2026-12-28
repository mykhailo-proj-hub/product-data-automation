"""Pure bounded compact passport shape. No SQL, files, parsing or installation."""
from copy import deepcopy
from urllib.parse import urlsplit, quote
import re
from uuid import UUID

from ..contracts import bounded_json, digest, fail, sha256, strict_integer
from ..http_transport import TransportError, validate_url
from .compact_robots import decode as compact_robots
from . import installation

GET_VERSION = 'M02_STATIC_GET_SEARCH_V1'

CONFIG_ID = 'installation-search-passport-v1'
KEY = 'searchPassportV1'
FORMAT = 'M02_COLLECTION_SEARCH_PASSPORT_V1'
CAPTURE_KEYS = {'url', 'status', 'bodySha256', 'captureRef', 'captureSha256',
    'projectId', 'dispatchId', 'dispatchSha256', 'resultId', 'resultSha256',
    'evidenceRole', 'bodyComplete', 'materialStatus', 'retainedLocator'}


def invalid():
    fail('INVALID_INSTALLED_SEARCH_PASSPORT', 'Intact compact references and independently confirmed official product proof required.')


def static_get_proof(body, captures):
    forms = [form for form in body['searchForms'] if form.get('state') == 'CONFIRMED']
    if len(forms) != 1:
        invalid()
    form = forms[0]
    if (set(form) != {'state', 'template', 'source', 'captureRef', 'proofVersion', 'confirmations', 'negativeControl', 'absencePower'}
            or form['proofVersion'] != GET_VERSION or form['source'] not in {'GET_FORM', 'SEARCH_ACTION'} or form['absencePower'] != 'NONE'
            or form['captureRef'] not in captures or captures[form['captureRef']]['evidenceRole'] not in {'DISCOVERY', 'CONFIRMATION'}
            or form['template'].count('{part}') != 1 or len(form['confirmations']) != 2):
        invalid()
    parts, queries, products = set(), set(), set()
    for proof in form['confirmations']:
        query, product = captures[proof['queryCaptureRef']], captures[proof['productCaptureRef']]
        locator = proof['resultLocator']; exact = proof['productProof']
        if (set(proof) != {'queryPart', 'queryCaptureRef', 'queryUrl', 'resultLocator', 'resultUrl', 'productCaptureRef', 'productProof'}
                or query['evidenceRole'] != 'QUERY_POSITIVE' or query['queryPart'] != proof['queryPart']
                or proof['queryUrl'] != query['url'] or query['url'] != form['template'].replace('{part}', quote(proof['queryPart'], safe=''))
                or product['evidenceRole'] != 'CONFIRMATION' or product['url'] != proof['resultUrl']
                or exact.get('decision') != 'ACCEPTED' or exact.get('sourceSha256') != product['bodySha256']
                or not sha256(exact.get('extractionSha256'))
                or locator.get('inputSha256') != query['bodySha256'] or locator.get('attribute') != 'href'
                or not isinstance(locator.get('path'), str) or not locator['path'].startswith('/')):
            invalid()
        parts.add(proof['queryPart'].casefold()); queries.add(proof['queryCaptureRef']); products.add(proof['productCaptureRef'])
    negative = form['negativeControl']; capture = captures[negative['queryCaptureRef']]
    if (set(negative) != {'queryPart', 'queryCaptureRef', 'queryUrl', 'result'}
            or negative['result'] != 'NO_CONTROL_RESULTS' or capture['evidenceRole'] != 'QUERY_NEGATIVE'
            or capture['queryPart'] != negative['queryPart'] or negative['queryPart'].casefold() in parts
            or negative['queryUrl'] != capture['url']
            or capture['url'] != form['template'].replace('{part}', quote(negative['queryPart'], safe=''))
            or len(parts) != 2 or len(queries) != 2 or len(products) != 2
            or len({captures[ref]['bodySha256'] for ref in queries}) != 2
            or len({captures[ref]['bodySha256'] for ref in products}) != 2
            or queries != {ref for ref, item in captures.items() if item['evidenceRole'] == 'QUERY_POSITIVE'}
            or products != {ref for ref, item in captures.items() if item['evidenceRole'] == 'CONFIRMATION'}
            or {negative['queryCaptureRef']} != {ref for ref, item in captures.items() if item['evidenceRole'] == 'QUERY_NEGATIVE'}):
        invalid()


def validate_registry(value):
    """Validate metadata/SHA only; installation independently proves assertions."""
    value = bounded_json(value, maximum=128000)
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            if any(key.casefold() in {'body', 'bodybase64', 'rawbody', 'rawbodybase64'} for key in item):
                invalid()
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    if (not isinstance(value, dict) or set(value) != {'format', 'entries'}
            or value['format'] != FORMAT or not isinstance(value['entries'], dict)
            or not 1 <= len(value['entries']) <= 16):
        invalid()
    try:
        for host, entry in value['entries'].items():
            if (not isinstance(entry, dict) or set(entry) != {'passport', 'passportSha256', 'installedRef', 'captures'}
                    or not isinstance(host, str) or validate_url('https://' + host + '/').host != host
                    or host in installation.snapshot([host])
                    or not isinstance(entry['captures'], list) or not 4 <= len(entry['captures']) <= 32):
                invalid()
            origin = 'https://' + host
            urls, refs, addresses, confirmations, capture_map = set(), {}, {}, set(), {}
            for capture in entry['captures']:
                query_role = capture.get('evidenceRole') in {'QUERY_POSITIVE', 'QUERY_NEGATIVE'} if isinstance(capture, dict) else False
                if (not isinstance(capture, dict) or set(capture) != CAPTURE_KEYS | ({'queryPart'} if query_role else set())
                        or capture['url'] in urls or capture['captureRef'] in refs
                        or capture['evidenceRole'] not in {'DISCOVERY', 'CONFIRMATION', 'QUERY_POSITIVE', 'QUERY_NEGATIVE'}
                        or capture['bodyComplete'] is not True
                        or capture['materialStatus'] not in {'HTML', 'ROBOTS'}
                        or type(capture['status']) is not int or capture['status'] not in {200, 404, 410}
                        or urlsplit(capture['url']).scheme != 'https'
                        or urlsplit(capture['url']).netloc != host
                        or validate_url(capture['url']).host != host
                        or not isinstance(capture['projectId'], str) or not 1 <= len(capture['projectId']) <= 64
                        or any(not sha256(capture[key]) for key in
                            ('bodySha256', 'captureSha256', 'dispatchSha256', 'resultSha256'))
                        or capture['dispatchId'] != capture['resultId']):
                    invalid()
                if query_role and (not isinstance(capture['queryPart'], str)
                        or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9-]{0,127}', capture['queryPart'])):
                    invalid()
                for key in ('captureRef', 'dispatchId', 'resultId'):
                    if str(UUID(capture[key])) != capture[key]:
                        invalid()
                locator = capture['retainedLocator']
                if (not isinstance(locator, dict) or set(locator) != {'kind', 'sha256', 'sizeBytes'}
                        or locator['kind'] != 'ADMITTED_CAPTURE_BODY' or locator['sha256'] != capture['bodySha256']
                        or not strict_integer(locator['sizeBytes'], 0, 10 * 1024**2)):
                    invalid()
                robots = capture['url'] == origin + '/robots.txt'
                if (robots != (capture['materialStatus'] == 'ROBOTS')
                        or not robots and capture['status'] != 200
                        or robots and capture['evidenceRole'] != 'DISCOVERY'):
                    invalid()
                urls.add(capture['url']); refs[capture['captureRef']] = capture['bodySha256']
                addresses[capture['captureRef']] = capture['url']
                capture_map[capture['captureRef']] = capture
                if capture['evidenceRole'] == 'CONFIRMATION':
                    confirmations.add(capture['captureRef'])
            body = entry['passport']; ref = entry['installedRef']
            if (not isinstance(body, dict) or body.get('format') != 'M02_DOMAIN_PASSPORT_V1'
                    or body.get('origin') != origin or body.get('state') != 'PROPOSED'
                    or not sha256(entry['passportSha256']) or digest(body) != entry['passportSha256']
                    or not strict_integer(body.get('effectiveIntervalMilliseconds'), 1000, 86400000)
                    or not isinstance(ref, dict) or set(ref) != {'id', 'version', 'sha256'}
                    or not isinstance(ref['id'], str) or not 1 <= len(ref['id']) <= 128
                    or not strict_integer(ref['version'], 1) or ref['sha256'] != entry['passportSha256']):
                invalid()
            if compact_robots(body['robots'], body['userAgent']).state not in {'RULES', 'NO_RULES'}:
                invalid()
            derived = body['derivedFromCaptures']
            if ({item['ref']: item['sha256'] for item in derived} != refs or len(derived) != len(refs)):
                invalid()
            form = body['urlForm']
            if not isinstance(form, dict) or form.get('state') != 'CONFIRMED':
                static_get_proof(body, capture_map)
                continue
            proofs = form['confirmations']
            if (form.get('state') != 'CONFIRMED' or len(proofs) < 2
                    or {proof['captureRef'] for proof in proofs} != confirmations
                    or len({proof['productID'].casefold() for proof in proofs}) != len(proofs)
                    or len({proof['canonical'] for proof in proofs}) != len(proofs)
                    or len({proof['sourceSha256'] for proof in proofs}) != len(proofs)
                    or any(proof.get('decision') != 'ACCEPTED' or refs[proof['captureRef']] != proof['sourceSha256']
                        or addresses[proof['captureRef']] != proof['canonical']
                        or urlsplit(proof['canonical']).netloc != host for proof in proofs)):
                invalid()
    except (KeyError, TypeError, ValueError, AttributeError, TransportError):
        invalid()
    return deepcopy(value)
