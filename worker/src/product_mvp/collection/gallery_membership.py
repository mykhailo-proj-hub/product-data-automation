"""Producer-only offline profile selection for source-bound gallery ranking."""
from __future__ import annotations

import hashlib
from urllib.parse import parse_qs, urlsplit

from product_mvp.adapter_contract import AssetKind, ExtractionStatus
from .contracts import digest
from .discovery import official_candidate
from .extraction_bridge import _extract_profile
from .gallery_priority import ANNOTATION, VERSION, suitable_profile
from .variant_object import _VariantIndexScope
from .jsonld_media import is_image, image_records, image_owner_index, owner_allows, ownership_base


def annotate(verified, *, document, extraction, request, work, domains, composition_ref, source_sha256):
    """Reconstruct membership at the server's verified-capture boundary.

    Only original DOM proposals can receive an annotation. Existing URLs,
    locators, row scopes and duplicate proposals are neither added nor removed.
    """
    result = {**verified, 'linkProposals': [
        {key: value for key, value in link.items() if key != ANNOTATION}
        for link in verified['linkProposals']]}
    profile = suitable_profile(document.final_url)
    if (not profile or document.status_code != 200
            or document.sha256 != hashlib.sha256(document.body).hexdigest()
            or extraction.get('bodySha256') != document.sha256
            or extraction.get('captureOriginalSha256') != source_sha256
            or extraction.get('captureRef', {}).get('captureId') != verified['parentRef'].get('captureId')
            or extraction.get('captureRef', {}).get('sourceUrl') not in (document.requested_url, document.final_url)):
        return result
    if not official_candidate(document.final_url, domains) or not official_candidate(document.requested_url, domains):
        return result
    owners = image_owner_index(image_records(
        extraction, base_url=ownership_base(extraction, document.final_url))[0])
    original = {(link.get('resolvedUrl'), digest(link['locator']))
        for link in extraction['linkProposals'] if not is_image(link)
        and (link.get('materialClass') == 'IMAGE' or link.get('kind') == 'media_links')}
    variant_scope = _VariantIndexScope(extraction, document)
    for row in request['rows']:
        rid, part = row['rowId'], row['partText']
        if rid not in work['rowIds'] or not row.get('goals'):
            continue
        selected = _extract_profile(document, extraction, part, domains, variant_scope=variant_scope)
        identity = selected.identity
        if (selected.status not in {ExtractionStatus.EXACT, ExtractionStatus.REVIEW}
                or 'HOLD:' in selected.reason or identity is None or not identity.exact
                or identity.requested_part_number != part or identity.observed_part_number != part
                or identity.provenance.source_sha256 != document.sha256
                or selected.source_document != document):
            continue
        requested = parse_qs(urlsplit(document.requested_url).query).get('variant', [])
        variant = parse_qs(urlsplit(identity.url).query).get('variant', [])
        if requested and (len(requested) != 1 or requested != variant):
            continue
        urls = {asset.url for asset in selected.assets if asset.kind == AssetKind.IMAGE
                and asset.provenance.source_sha256 == document.sha256}
        for link in result['linkProposals']:
            loc, url = link['locator'], link.get('resolvedUrl')
            if (rid not in link.get('rowIds', work['rowIds']) or url not in urls
                    or not owner_allows(url, part, owners)
                    or (url, digest(loc)) not in original
                    or loc.get('captureSha256') != source_sha256 or loc.get('inputSha256') != document.sha256):
                continue
            proof = {'version': VERSION, 'rowId': rid, 'part': part, 'profileId': profile,
                'sourceUrl': document.final_url, 'identityUrl': identity.url,
                'sourceSha256': source_sha256, 'inputSha256': document.sha256,
                'parentRef': verified['parentRef'], 'extractionRef': verified['extractionRef'],
                'compositionRef': composition_ref, 'sourceCompositionRef': extraction['compositionRef'],
                'url': url, 'locatorSha256': digest(loc)}
            link.setdefault(ANNOTATION, {})[rid] = {**proof, 'sha256': digest(proof)}
    return result

