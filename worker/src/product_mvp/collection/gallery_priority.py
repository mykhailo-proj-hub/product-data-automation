"""Pure source-bound evidence validation and IMAGE scheduling tiers."""
from __future__ import annotations

from urllib.parse import urlsplit

from .contracts import digest
from .jsonld_media import is_image, applies
from .profiles import SITE_PARSERS

VERSION = 'M02_PROFILE_GALLERY_PRIORITY_V1'
ANNOTATION = 'profileGalleryByRow'


def suitable_profile(url):
    # Explicitly suitable registered dispatcher; unknown hosts must never reach
    # _extract_profile's generic fallback or acquire new gallery heuristics.
    try:
        host = (urlsplit(url).hostname or '').casefold().rstrip('.')
    except (TypeError, ValueError):
        return None
    profile = SITE_PARSERS.get(host)
    return profile if profile == 'MERRILL_SHOPIFY_V1' else None


def evidence(link, row, verified):
    """Validate the server-computed per-row proof; a boolean flag is no proof."""
    annotations = link.get(ANNOTATION, {})
    proof = annotations.get(row['rowId']) if isinstance(annotations, dict) else None
    if not isinstance(proof, dict):
        return None
    body = {key: value for key, value in proof.items() if key != 'sha256'}
    loc = link.get('locator', {})
    if (proof.get('sha256') != digest(body) or proof.get('version') != VERSION
            or proof.get('rowId') != row['rowId'] or proof.get('part') != row['partText']
            or proof.get('profileId') != suitable_profile(proof.get('sourceUrl'))
            or not proof.get('profileId') or not proof.get('compositionRef')
            or proof.get('parentRef') != verified['parentRef'] or proof.get('extractionRef') != verified['extractionRef']
            or proof.get('sourceSha256') != loc.get('captureSha256')
            or proof.get('inputSha256') != loc.get('inputSha256')
            or proof.get('url') != link.get('resolvedUrl') or proof.get('locatorSha256') != digest(loc)):
        return None
    return proof


def tier(link, row, verified):
    if is_image(link) and applies(link, row['partText'], row['rowId']):
        return 0, None
    proof = evidence(link, row, verified)
    return (1, proof) if proof else (2, None)
