"""Installed offline passports, pinned as data through the existing private input."""
import json
from copy import deepcopy
from hashlib import sha256 as file_sha256
from pathlib import Path
from urllib.parse import urlsplit
from ..contracts import bounded_json, digest, fail, sha256, strict_integer
from ..http_transport import validate_url, TransportError
from ..domain_boundary import official_candidate

# Installation requires an explicit reviewed code/data release. No live probe.
def _american_lubrication_entry():
    raw = Path(__file__).with_name('american_lubrication_passport_v1.json').read_bytes()
    if file_sha256(raw).hexdigest() != 'c044b2f25f8d0efdd08337d3892737a27d967ef5f97836e02336cffaab9c85ba':
        fail('INVALID_INSTALLED_SEARCH_PASSPORT', 'Installed AL passport differs from the reviewed artifact.')
    body = json.loads(raw)
    body_sha256 = digest(body)
    return {'passport': body, 'passportSha256': body_sha256,
            'installedRef': {'id': 'american-lubrication', 'version': 1, 'sha256': body_sha256}}


VERIFIED_SEARCH_PASSPORT = {'www.americanlube.com': _american_lubrication_entry()}


def snapshot(domains):
    result = {}
    for host in sorted(VERIFIED_SEARCH_PASSPORT):
        if not official_candidate('https://' + host + '/', domains):
            continue
        entry = bounded_json(VERIFIED_SEARCH_PASSPORT[host], maximum=4_000_000)
        try:
            body = entry['passport']; ref = entry['installedRef']
            origin = body['origin']; parsed = urlsplit(origin)
            if (set(entry) != {'passport', 'passportSha256', 'installedRef'}
                    or body['format'] != 'M02_DOMAIN_PASSPORT_V1'
                    or validate_url(origin + '/').host != host or parsed.netloc != host
                    or parsed.scheme != 'https' or parsed.path or parsed.query or parsed.fragment
                    or not sha256(entry['passportSha256']) or digest(body) != entry['passportSha256']
                    or not isinstance(ref, dict) or set(ref) != {'id', 'version', 'sha256'}
                    or not isinstance(ref['id'], str) or not 1 <= len(ref['id']) <= 128
                    or not strict_integer(ref['version'], 1) or ref['sha256'] != entry['passportSha256']
                    or body['state'] not in {'PROPOSED', 'BLOCKED', 'POLICY_REVIEW'}
                    or not body['derivedFromCaptures']):
                raise ValueError()
        except (KeyError, TypeError, ValueError, TransportError):
            fail('INVALID_INSTALLED_SEARCH_PASSPORT', 'An intact installed official passport is required.')
        result[host] = deepcopy(entry)
    return result


def verify_pin(private):
    current = snapshot(private['sourcePolicy'].get('officialDomains', []))
    if private.get('searchPassports', {}) != current:
        fail('SEARCH_PASSPORT_REGISTRY_CHANGED', 'Installed search passport differs from its protected pin.', 409)
    return current
