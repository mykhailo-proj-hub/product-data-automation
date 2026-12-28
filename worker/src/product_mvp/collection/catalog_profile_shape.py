"""Pure bounded catalog profile shape; no SQL, blobs or runtime installation."""
from copy import deepcopy
from uuid import UUID

from .contracts import bounded_json, fail, sha256, strict_integer
from .catalog import validate_descriptor

KEY = 'verifiedCatalogV1'
FORMAT = 'M02_VERIFIED_CATALOG_PROFILE_V1'


def invalid():
    fail('INVALID_VERIFIED_CATALOG', 'An admitted same-origin Shopify robots proof is required.')


def validate_registry(value, *, legacy_catalog):
    from .search.profile_shape import CAPTURE_KEYS
    from .search.installation import snapshot as search_snapshot
    value = bounded_json(value, maximum=128000)
    try:
        if (set(value) != {'format', 'entries'} or value['format'] != FORMAT
                or not isinstance(value['entries'], dict) or not 1 <= len(value['entries']) <= 16):
            invalid()
        for host, item in value['entries'].items():
            if set(item) != {'descriptor', 'capture'} or host in legacy_catalog or search_snapshot([host]):
                invalid()
            descriptor = item['descriptor']
            if descriptor != validate_descriptor(host, descriptor['entry']) or descriptor['host'] != host:
                invalid()
            if descriptor['entry']['maxPages'] > 5:
                invalid()
            capture = item['capture']
            if (set(capture) != CAPTURE_KEYS or capture['url'] != 'https://' + host + '/robots.txt'
                    or capture['status'] != 200 or type(capture['status']) is not int
                    or capture['bodyComplete'] is not True or capture['materialStatus'] != 'ROBOTS'
                    or capture['evidenceRole'] != 'DISCOVERY' or capture['dispatchId'] != capture['resultId']
                    or not isinstance(capture['projectId'], str) or not 1 <= len(capture['projectId']) <= 64
                    or any(not sha256(capture[k]) for k in ('bodySha256', 'captureSha256', 'dispatchSha256', 'resultSha256'))):
                invalid()
            for key in ('captureRef', 'dispatchId', 'resultId'):
                if str(UUID(capture[key])) != capture[key]:
                    invalid()
            locator = capture['retainedLocator']
            if (set(locator) != {'kind', 'sha256', 'sizeBytes'}
                    or locator['kind'] != 'ADMITTED_CAPTURE_BODY' or locator['sha256'] != capture['bodySha256']
                    or not strict_integer(locator['sizeBytes'], 1, 10 * 1024**2)):
                invalid()
    except (KeyError, TypeError, ValueError, AttributeError):
        invalid()
    return deepcopy(value)
