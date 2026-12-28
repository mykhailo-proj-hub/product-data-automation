"""Offline V2 material bridge; collection admission remains the caller's duty.

A published projection is not source text. Resolve only its retained controlled
references, verify their bytes, and retain the existing ExtractionResult contract.
No acquisition, AI, approval, READY transition or customer write occurs here.
"""
from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from dataclasses import replace
from urllib.parse import parse_qs, unquote, urljoin, urlsplit, urlunsplit

from product_mvp.adapter_contract import (
    AssetCandidate, AssetKind, ClaimScope, ClaimStatus, ExtractionResult,
    ExtractionStatus, FieldEvidence, ProductCandidate, Provenance, SourceDocument,
    normalize_part_number, part_numbers_match,
)
from product_mvp.collection.blobs import BlobRef
from product_mvp.collection.html_dom_queries import (
    _chain, _visible, _products, _identity, _table_pairs, _dimension_tuple, TABLE_NOT_USED,
)
from product_mvp.collection.contracts import digest
from product_mvp.collection.packages import (
    capture_projection, contract_json, decode_artifact, validate_extraction,
)
from product_mvp.collection.sources import utc
from product_mvp.fields.measurements.labels import normalize_label, weight_kind
from product_mvp.fields.measurements.physical import AXES
from product_mvp.fields.measurements.policy import parse_quantity, canonical_unit, RATIOS
from product_mvp.fields.unit_of_measure import LABELS as UOM_LABELS, normalize_explicit_unit

AL_GALLERY_IMAGE_METHOD = 'm02_americanlube_gallery_image_v1'
_GALLERY_DESCRIPTOR = re.compile(r'(?:\([a-z]+(?:_[a-z]+)*\)|_[a-z]+(?:_[a-z]+)*)')

METHODS = {'M02_HTML_EXTRACTION_V1': 'm02_html_extract_v1',
           'M02_HTML_EXTRACTION_V2': 'm02_html_extract_v2'}
_BAD_LABEL = re.compile(r'\b(price|quote|cart|quantity|login|log in|phone|contact|email|warning|disclaimer)\b', re.I)
_SERVICE_IMAGE_TOKENS = {'logo', 'logos', 'placeholder', 'noimage', 'spinner', 'icon', 'icons'}
_AMBIGUOUS_IMAGE_TOKENS = {'loading', 'blank', 'spacer'}
_GLUED_IMAGE_WORD = re.compile(r'logo|placeholder|noimage|loading|spinner|blank|spacer|(?<!sil)icon')
_AMBIGUOUS_IMAGE_REVIEW = 'AMBIGUOUS_IMAGE_FILENAME_REQUIRES_REVIEW'
_FATAL_GAPS = {'HTML_PARSE_FAILURE', 'DECODING_REPLACEMENTS', 'UNKNOWN_DECLARED_ENCODING',
    'NON_TEXT_ENCODING_REJECTED', 'UNSUPPORTED_HTML_ENCODING', 'NON_SCALAR_UNICODE_REPAIRED',
    'INVALID_UNICODE_CHARACTER_REFERENCE_REPAIRED', 'DUPLICATE_HTML_ATTRIBUTE',
    'IMPLICIT_END_REPAIR', 'UNMATCHED_END_TAG', 'UNCLOSED_TAGS'}


# Owner order 1076. Filename filtering only, after the existing source/ownership gates.
def _image_tokens(value):
    value = re.sub(r'(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])', ' ', value)
    return re.findall(r'[^\W\d_]+', value.casefold())


def _has_service_image_token(tokens):
    return bool(_SERVICE_IMAGE_TOKENS.intersection(tokens) or
                any(a == 'no' and b == 'image' for a, b in zip(tokens, tokens[1:])))


def _image_filename_filter(filename):
    stem = filename.rpartition('.')[0] if '.' in filename else filename
    stem = re.sub(r'\d+(?:x\d+)+', ' ', stem, flags=re.I)
    tokens = _image_tokens(stem)
    if _has_service_image_token(tokens):
        return True, None
    if _AMBIGUOUS_IMAGE_TOKENS.intersection(tokens):
        if not set(tokens) - _AMBIGUOUS_IMAGE_TOKENS:
            return True, None
        return False, _AMBIGUOUS_IMAGE_REVIEW
    return False, _image_word_review(tokens)


# A service word glued to other letters ("brandlogo") proves nothing: keep the image, but only for review.
def _image_word_review(tokens):
    return _AMBIGUOUS_IMAGE_REVIEW if any(_GLUED_IMAGE_WORD.search(token) for token in tokens) else None


def _method(extraction):
    return METHODS[extraction['version']]


def _official(url, domains):
    try:
        parts = urlsplit(url)
        host = (parts.hostname or '').encode('idna').decode('ascii').lower().rstrip('.')
        return (parts.scheme in ('http', 'https') and host and parts.username is None
                and parts.password is None and parts.port in (None, 80, 443)
                and not any(ord(c) <= 32 for c in url)
                and any(host == d or host.endswith('.' + d) for d in domains))
    except (ValueError, UnicodeError, TypeError):
        return False


def _canonical(url):
    parts = urlsplit(url)
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path or '/', parts.query, ''))


def _read(store, ref, domain, limit):
    if not isinstance(ref, dict) or ref.get('format') != 'M02_BLOB_REF_V1':
        raise ValueError('BRIDGE_RETAINED_REFERENCE_REQUIRED')
    value = BlobRef(ref['sha256'], ref['sizeBytes'], ref['accessDomainHash'])
    if value.storage_key != ref.get('storageKey'):
        raise ValueError('BRIDGE_RETAINED_REFERENCE_INVALID')
    with store.open_verified(value, access_domain=domain, byte_limit=limit) as stream:
        return stream.read()


def _address(store, value, domain):
    retained = decode_artifact(_read(store, value['restrictedRef'], domain, 1024 * 1024))
    url = retained.get('url')
    if not isinstance(url, str) or hashlib.sha256(url.encode()).hexdigest() != value['exactSha256']:
        raise ValueError('BRIDGE_ADDRESS_BINDING_INVALID')
    return url


def _manifest_index(package):
    contract_json(package)
    if (package.get('format') != 'M02_PACKAGE_MANIFEST_V2'
            or package.get('content', {}).get('format') != 'M02_PACKAGE_CONTENT_V2'):
        raise ValueError('BRIDGE_HTML_V2_PACKAGE_REQUIRED')
    if (digest({k: v for k, v in package.items() if k != 'fingerprint'}) != package.get('fingerprint')
            or digest(package['content']) != package.get('contentSha256')):
        raise ValueError('BRIDGE_PACKAGE_INTEGRITY_FAILED')
    content = package['content']
    if (content.get('projectId') != package.get('projectId')
            or any(content.get('requestRef', {}).get(k) != package.get(k)
                   for k in ('requestId', 'requestVersion'))):
        raise ValueError('BRIDGE_PACKAGE_SCOPE_INVALID')
    rows={};materials={}
    for row in content.get('rows',[]):rows.setdefault(row.get('rowId'),[]).append(row)
    for ordinal,material in enumerate(content.get('materials',[])):
        capture_id=material.get('captureId')
        if capture_id in materials:raise ValueError('BRIDGE_MATERIAL_MEMBERSHIP_INVALID')
        materials[capture_id]=(ordinal,material)
    return rows,materials


def _manifest_materials(index,row_id,part):
    rows,materials=index;selected=rows.get(row_id,[])
    if len(selected)!=1 or not part or not part_numbers_match(selected[0].get('partText',''),part):
        raise ValueError('BRIDGE_INPUT_ROW_BINDING_REQUIRED')
    ids=selected[0].get('captureIds',[])
    if len(ids)!=len(set(ids)) or set(ids)-materials.keys():
        raise ValueError('BRIDGE_MATERIAL_MEMBERSHIP_INVALID')
    return [material for _,material in sorted(materials[capture_id] for capture_id in ids)]


def _manifest(package,row_id,part):
    return _manifest_materials(_manifest_index(package),row_id,part)


def _page(material, package, store, domain, domains, primary_capture=None):
    # Only retained HTML is eligible. Linked PDF contents are deliberately blocked.
    if material.get('materialClass') != 'HTML' or not material.get('extraction'):
        return None
    response = decode_artifact(_read(store, material['responseRef'], domain, 1024 * 1024))
    if primary_capture is not None and (primary_capture.get('captureId') != material['captureId']
            or primary_capture.get('response') != response or primary_capture.get('accessDomain') != domain):
        raise ValueError('BRIDGE_SELECTED_CAPTURE_BINDING_INVALID')
    validated_prior = primary_capture is not None and primary_capture.get('validatedPrior') is True
    from .retained_capture_reuse import ORIGIN as RETAINED_ORIGIN
    reused = material.get('origin') == RETAINED_ORIGIN
    if reused and (not primary_capture or not material.get('retainedUseRef')
            or primary_capture.get('retainedUseRef') != material['retainedUseRef']
            or material.get('originalCaptureRef') != {'captureId': material['captureId'], 'sha256': digest(response)}):
        raise ValueError('BRIDGE_RETAINED_CAPTURE_PROVENANCE_REQUIRED')
    if (capture_projection(response) != material.get('capture')
            or response.get('responseId') != material['captureId']
            or response.get('workId') != material.get('originalWorkId' if reused else 'workId')
            or response.get('projectId') != package['projectId']
            or not (validated_prior or reused) and (response.get('requestId') != package['requestId']
                or response.get('requestVersion') != package['requestVersion']
                or response.get('requestFingerprint') != package['content']['requestRef']['fingerprint'])):
        raise ValueError('BRIDGE_CAPTURE_BINDING_INVALID')
    if (response.get('bodyComplete') is not True or response.get('validationRequired') is not False
            or not 200 <= response.get('status', 0) < 300
            or response.get('declaredType', '').split(';')[0].lower() not in ('text/html', 'application/xhtml+xml')):
        return None
    final = _address(store, response['finalAddress'], domain)
    requested = _address(store, response['requestedAddress'], domain)
    if not _official(final, domains) or not _official(requested, domains):
        return None
    # Verify original bytes even when parsing an installed decoded derivative.
    original = _read(store, response['rawBlob'], domain, 50 * 1024 * 1024)
    decoded_ref = response.get('decodedBlob') or response['rawBlob']
    body = original if decoded_ref == response['rawBlob'] else _read(store, decoded_ref, domain, 50 * 1024 * 1024)
    extraction = validate_extraction(decode_artifact(_read(
        store, response['extractionRef'], domain, 64 * 1024 * 1024)), response)
    if material['extraction'].get('restrictedRef') != response['extractionRef']:
        raise ValueError('BRIDGE_EXTRACTION_REFERENCE_MISMATCH')
    if material.get('photoPolicyVersion') is not None:
        from .photo_place import VERSION as PHOTO_PLACE
        if material['photoPolicyVersion'] != PHOTO_PLACE:
            raise ValueError('BRIDGE_PHOTO_POLICY_UNKNOWN')
        extraction = {**extraction, 'photoPolicyVersion': PHOTO_PLACE}
    capture_url = extraction.get('captureRef', {}).get('sourceUrl')
    if capture_url is not None and capture_url != final:
        raise ValueError('BRIDGE_EXTRACTION_URL_BINDING_INVALID')
    utc(response['acquiredAt'])
    document = SourceDocument.from_bytes(requested_url=requested, final_url=final,
        status_code=response['status'], content_type=response['declaredType'], body=body,
        fetched_at=response['acquiredAt'], method=_method(extraction))
    return document, extraction


def html_text_boundary_issue(extraction, part):
    """Diagnostic only: a value issue is not a page-wide identity veto."""
    from .html_boundaries import BoundaryIndex
    return BoundaryIndex(extraction,part).first_issue()


def _table_source_excerpt(document, extraction, cell, label):
    """Exact decoded source span, with markup; offsets never slice raw bytes."""
    from .html_extract import _decode
    if extraction.get('_bridge_source_text') is not None:
        text = extraction['_bridge_source_text']
    elif hashlib.sha256(document.body).hexdigest() != extraction.get('bodySha256'):
        raise ValueError('BRIDGE_EXCERPT_INPUT_HASH_MISMATCH')
    else:
        text, encoding = _decode(document.body, extraction.get('captureRef', {}).get('declaredEncoding'))
        if encoding != extraction.get('encoding'):
            raise ValueError('BRIDGE_EXCERPT_DECODING_MISMATCH')
        extraction['_bridge_source_text'] = text
    table = next((n for n in _chain(extraction, cell['locator']) if n.get('tag') == 'table'), None)
    loc = table.get('locator', {}) if table else {}
    # Two-column key/value rows have a smaller exact span containing both facts.
    # Matrix headers can live in another row; retain their entire table instead.
    table_record = next((t for t in extraction['tables']
        if table and t['locator']['nodeId'] == table['nodeId']), None)
    row_cells = [c for c in table_record['cells'] if c['row'] == cell['row']] if table_record else []
    if (len(row_cells) == 2 and min(row_cells, key=lambda c: c['column'])['rawText'] == label):
        row = next((n for n in _chain(extraction, cell['locator']) if n.get('tag') == 'tr'), None)
        loc = row.get('locator', loc) if row else loc
    start, end = loc.get('start'), loc.get('end')
    if (loc.get('captureSha256') != extraction.get('captureOriginalSha256')
            or loc.get('inputSha256') != extraction.get('bodySha256')
            or loc.get('offsetUnit') != 'DECODED_UNICODE_CHARACTER'
            or loc.get('domVersion') != extraction['dom']['version']
            or type(start) is not int or type(end) is not int or not 0 <= start < end <= len(text)
            or loc.get('endStatus') != 'EXPLICIT_END_TAG'):
        raise ValueError('BRIDGE_EXCERPT_LOCATOR_INVALID')
    return text[start:end]


class MediaSourceIndex:
    """Media-only retained source model, indexed once per source operation.

    Shares the exact generic bridge selection with the independent alias reader.
    No facts, tables, field policy, site parser or approvals are generated here.
    Profile media keeps the explicit legacy writer until profile parity exists.
    """
    def __init__(self, document, extraction, domains):
        from .jsonld_media import image_records, image_owner_index
        self.document, self.domains = document, domains
        # Only a page planned under ADR 0069 carries this mark. Without it every stored project keeps its rule.
        self.by_place, self.shown, self.service_named = extraction.get('photoPolicyVersion') is not None, None, set()
        self.extraction = dict(extraction, _bridge_nodes={n['nodeId']: n for n in extraction['dom']['nodes']}, _bridge_source_text=None)
        base_href = next((n.get('attributes', {}).get('href') for n in extraction['dom']['nodes']
                         if n.get('tag') == 'base' and n.get('attributes', {}).get('href')), '')
        self.base = urljoin(document.final_url, base_href) if base_href else document.final_url
        self.structured, self.unsupported = image_records(self.extraction, base_url=self.base)
        self.owners = image_owner_index(self.structured)
        self.source_ordinals = {}
        for item in [*self.structured, *extraction['observations'], *extraction['linkProposals']]:
            raw = item.get('resolvedUrl', item.get('rawUrl', item.get('rawValue')))
            if not isinstance(raw, str) or not isinstance(item.get('locator'), dict): continue
            key = (urljoin(self.base, raw), digest(item['locator']))
            self.source_ordinals.setdefault(key, len(self.source_ordinals))
        products = _products(self.extraction)
        self.products_by_part = {}
        for obs in extraction['observations']:
            if (obs.get('structuredObjectId') in products and obs.get('rawLabel') in ('sku','mpn','model')
                    and isinstance(obs.get('rawValue'), str) and _visible(self.extraction, obs)):
                self.products_by_part.setdefault(normalize_part_number(obs['rawValue']), set()).add(obs['structuredObjectId'])
        self.visible_images_by_part, self.exact_owners_by_part = {}, {}
        for image in self.structured:
            part = image['locator']['ownerSku']
            self.exact_owners_by_part.setdefault(part,set()).add(image['locator']['ownerObjectId'])
            if _visible(self.extraction,image): self.visible_images_by_part.setdefault(part,[]).append(image)
        for image in self.unsupported:
            self.exact_owners_by_part.setdefault(image['ownerSku'],set()).add(image['ownerObjectId'])
        self.observations = [x for x in extraction['observations']
                             if x.get('rawLabel') in ('image','url','contentUrl','og:image')
                             and _visible(self.extraction, x) and isinstance(x.get('rawValue'), str)]
        self.links = []
        for link in extraction['linkProposals']:
            if not _visible(self.extraction, link) or not link.get('resolvedUrl'): continue
            if link['kind'] == 'document_links' and urlsplit(link['resolvedUrl']).path.lower().endswith('.pdf'):
                label = link.get('rawLabel', '')
                role = ('SpecificationSheet' if re.search(r'data\s*sheet|specification', label, re.I) else
                        'ManualsTutorials' if re.search(r'manual|instructions', label, re.I) else None)
                self.links.append((link, AssetKind.DOCUMENT, label, f'{label}; role={role or "UNRESOLVED"}', not bool(role)))
            elif link['kind'] == 'media_links':
                ancestors = list(_chain(self.extraction, link['locator']))
                gallery = any(re.search(r'gallery|product[-_ ]?(?:image|photo)', str(n.get('attributes', {})), re.I) for n in ancestors)
                image_node = ancestors and (ancestors[0].get('tag') == 'img' or ancestors[0].get('tag') == 'source'
                                and any(n.get('tag') == 'picture' for n in ancestors))
                if gallery and image_node:
                    self.links.append((link, AssetKind.IMAGE, str(link.get('rawAttributes', {}).get('alt', '')), link['resolvedUrl'], False))
        self.jsonld_ids = {o['objectId'] for o in extraction['structuredObjects'] if o.get('channel') == 'jsonld'}
        self.image_owners = {o['objectId']: o['parentObjectId'] for o in extraction['structuredObjects']
                             if o.get('channel') == 'jsonld' and o.get('relation') == 'image'}
        self.objects = extraction['structuredObjects']

    def _profile_images(self, part):
        """Closed link/thumbnail pairs are proposals, never accepted images."""
        from .microdata_owner import eligible_final_url, selected, resolve
        policy = selected(self.extraction)
        if (policy is None or not eligible_final_url(self.document.final_url)
                or self.extraction.get('captureRef', {}).get('sourceUrl') != self.document.final_url
                or self.extraction.get('captureOriginalSha256') != self.document.sha256):
            return None
        nodes = self.extraction['_bridge_nodes']
        root = nodes.get(policy['productNodeId'], {})
        if (root.get('tag') != 'div' or root.get('attributes', {}).get('id') != 'item'
                or not resolve(self.extraction, nodes, part)['exact']):
            return None
        primary, galleries = [], []
        for link in self.extraction['linkProposals']:
            node = nodes.get(link.get('locator', {}).get('nodeId'), {})
            children = node.get('childNodeIds', ())
            child = nodes.get(children[0], {}) if len(children) == 1 else {}
            if (node.get('tag') != 'a' or child.get('tag') != 'img'
                    or child.get('childNodeIds') or ''.join(node.get('directText', ())).strip()
                    or ''.join(child.get('directText', ())).strip()
                    or not _visible(self.extraction, link)
                    or not _visible(self.extraction, child)):
                continue
            raw = node.get('attributes', {}).get('href')
            thumbnail = child.get('attributes', {}).get('src')
            if not isinstance(raw, str) or not isinstance(thumbnail, str):
                continue
            chain = list(_chain(self.extraction, link['locator']))
            if not any(n['nodeId'] == root['nodeId'] for n in chain):
                continue
            inner = chain[:next(i for i,n in enumerate(chain) if n['nodeId'] == root['nodeId'])]
            edge = [child, *inner]
            gallery = any(n.get('tag') == 'div'
                and 'addtl-images' in str(n.get('attributes', {}).get('class', '')).split()
                for n in inner)
            labels = ' '.join(str(n.get('attributes', {}).get(k, ''))
                for n in [child, *chain] for k in ('class', 'id', 'alt', 'title', 'role'))
            if (any('itemscope' in n.get('attributes', {}) or 'itemprop' in n.get('attributes', {})
                    or any(k.casefold() in {'isrelatedto', 'issimilarto', 'hasvariant', 'isvariantof', 'itemlistelement'}
                        for k in n.get('attributes', {})) for n in edge)
                    or not (gallery or any(set(str(n.get('attributes', {}).get('class', '')).split())
                        & {'item-image', 'primary-image'} for n in inner))
                    or re.search(r'related|similar|variant|recommend|upsell|crosssell|banner|advert|promo', labels, re.I)
                    or _has_service_image_token(_image_tokens(labels))):
                continue
            url = urljoin(self.document.final_url, raw)
            target, preview = urlsplit(url), urlsplit(urljoin(self.document.final_url, thumbnail))
            if (url != link.get('resolvedUrl') or not eligible_final_url(url)
                    or target.hostname != urlsplit(self.document.final_url).hostname
                    or not target.path.startswith(('/catalog/items/', '/catalog/addimages/'))
                    or not eligible_final_url(preview.geturl()) or preview.hostname != target.hostname):
                continue
            decoded_path = unquote(target.path)
            if '\\' in decoded_path or any(segment in {'.', '..'} for segment in decoded_path.split('/')):
                continue
            filename = unquote(target.path.rsplit('/', 1)[-1])
            stem, dot, suffix = filename.rpartition('.')
            if ('/' in filename or '\\' in filename or not dot
                    or suffix.lower() not in {'jpg', 'jpeg', 'png', 'gif', 'webp'}):
                continue
            if not part_numbers_match(stem, part):
                if not gallery or not target.path.startswith('/catalog/addimages/'):
                    continue
                item_code, image_stem = normalize_part_number(part), normalize_part_number(stem)
                # Alphabetic descriptor words cannot carry another catalog SKU.
                if (not image_stem.startswith(item_code)
                        or not _GALLERY_DESCRIPTOR.fullmatch(image_stem[len(item_code):])):
                    continue
            same_file = preview.path == target.path and preview.query == target.query
            if preview.path == '/thumb.php' and not target.query:
                params = parse_qs(preview.query, keep_blank_values=True)
                same_file = (set(params) <= {'file', 'sizex', 'sizey'} and len(params.get('file', ())) == 1
                    and params['file'][0] in {target.path, target.path.lstrip('/')}
                    and all(len(v) == 1 and re.fullmatch('[0-9]{1,5}', v[0])
                        for k,v in params.items() if k != 'file'))
            if same_file:
                (galleries if gallery else primary).append((link, gallery))
        return (*primary, *galleries)

    def records(self, part, *, product_ids=None, literal=None):
        from .jsonld_media import applies, owner_allows
        from .visible_label_replay import PRODUCT_MEDIA_METHOD
        product_ids = self.products_by_part.get(normalize_part_number(part), set()) if product_ids is None else product_ids
        exact_owners = self.exact_owners_by_part.get(part,set())
        images = {o['objectId'] for o in self.objects if o.get('parentObjectId') in product_ids and o.get('relation') == 'image'}
        result, seen = [], set()
        self.off_host = set()  # Files the page offers on a site nobody approved: reported, never collected.
        visible_images, gallery_images = None, set()
        if len(product_ids) <= 1 and len(self.products_by_part) <= 1:
            from .html_extract import ordered_extraction
            from .visible_label_replay import document_visible_label_proof, visible_owner_images
            literal = literal or document_visible_label_proof(self.document, self.extraction, part)
            if literal:
                ordered = ordered_extraction(self.extraction, self.document.body)
                gallery_images = visible_owner_images(ordered, literal, gallery_only=True)
                visible_images = gallery_images or (visible_owner_images(ordered, literal) if not product_ids else None)
        profile_images = self._profile_images(part)
        profile_urls = {item['resolvedUrl'] for item, _ in profile_images} if profile_images is not None else None
        def add(item, raw, kind, label, excerpt, review=False, owned=False, review_reason=None, method=None):
            url = urljoin(self.base, raw)
            official = _official(url, self.domains)
            if kind == AssetKind.IMAGE and gallery_images and method != PRODUCT_MEDIA_METHOD:
                return
            if visible_images is not None and (kind != AssetKind.IMAGE or
                    (item['locator'].get('start'), url) not in visible_images):
                review, review_reason = True, 'SOURCE_APPLICABILITY_REQUIRES_REVIEW'
            if kind == AssetKind.IMAGE and profile_urls is not None:
                if url not in profile_urls:return
                review, review_reason = True, 'PRODUCT_IMAGE_OPERATOR_REVIEW_REQUIRED'
            if kind == AssetKind.IMAGE and not owned and not owner_allows(url, part, self.owners): return
            filename = unquote(urlsplit(url).path.rsplit('/', 1)[-1])
            if not filename: return
            if kind == AssetKind.IMAGE:
                reject, filename_review = _image_filename_filter(filename)
                label_tokens = _image_tokens(label)
                if reject or _has_service_image_token(label_tokens): return
                filename_review = filename_review or _image_word_review(label_tokens)
                if filename_review:
                    review, review_reason = True, filename_review
            if not official:
                parsed = urlsplit(url)
                if parsed.hostname and parsed.scheme in ('http', 'https'): self.off_host.add((kind.value, parsed.hostname, url))
                return
            loc = item['locator']; key = digest({'url':url, 'locator':loc})
            if key in seen: return
            seen.add(key)
            result.append({'url':url, 'kind':kind.value, 'filename':filename, 'excerpt':excerpt, 'review':review,
                           'locator':loc, 'locatorSha256':digest(loc), 'sourceOrdinal':self.source_ordinals[(url, digest(loc))],
                           **({'reviewReason':review_reason} if review_reason else {}), **({'method':method} if method else {})})
        for link, gallery in profile_images or ():
            add(link, link['resolvedUrl'], AssetKind.IMAGE, '', link['resolvedUrl'], True,
                review_reason='PRODUCT_IMAGE_OPERATOR_REVIEW_REQUIRED',
                method=AL_GALLERY_IMAGE_METHOD if gallery else None)
        for image in self.visible_images_by_part.get(part,()):
            if applies(image, part): add(image, image['rawUrl'], AssetKind.IMAGE, '', image['rawUrl'], owned=True)
        if visible_images:
            for link in self.extraction['linkProposals']:
                if (link['locator'].get('start'), link.get('resolvedUrl')) in visible_images:
                    add(link, link['resolvedUrl'], AssetKind.IMAGE, '', link['resolvedUrl'],
                        owned=not gallery_images, method=PRODUCT_MEDIA_METHOD if gallery_images else None)
        for obs in self.observations:
            owner = obs.get('structuredObjectId')
            if (obs.get('channel') == 'jsonld' and owner in self.jsonld_ids
                    and urlsplit(obs['rawValue']).scheme.lower() in ('http','https')
                    and self.image_owners.get(owner,owner) not in exact_owners): continue
            if (owner in product_ids and obs.get('rawLabel') == 'image'
                    or owner in images and obs.get('rawLabel') in ('url','contentUrl') or obs.get('rawLabel') == 'og:image'):
                add(obs, obs['rawValue'], AssetKind.IMAGE, '', obs['rawValue'])
        for link, kind, label, excerpt, review in self.links:
            add(link, link['resolvedUrl'], kind, label, excerpt, review)
        if len(self.products_by_part) > 1:
            # M1 cannot turn the rest of a mixed page's gallery/documents into
            # exact media. Keep only literal, singly owned Product image edges.
            result = [item for item in result if item['locator'].get('kind') == 'JSONLD_PRODUCT_IMAGE'
                and item['locator'].get('ownerObjectId') in product_ids
                and owner_allows(item['url'],item['locator'].get('ownerSku'),self.owners)]
        own = self._own_files(part, [item['url'] for item in result])
        if self.by_place:
            return self._by_place(part, result, own)
        return result if own is None else [item for item in result if item['url'] in own]

    def _by_place(self, part, result, own):
        """Photos by their place on the page (ADR 0069), each only a proposal. Documents keep their rule."""
        from .jsonld_media import applies
        from .photo_place import DOUBT, METHOD, OTHER_ITEM, TAKE, finder, item_photos, original, pictures
        if self.shown is None:
            self.shown = pictures(self.extraction, self.document.final_url)
        image, find = AssetKind.IMAGE.value, finder(self.shown)
        kept = [item for item in result if own is None or item['kind'] != image and item['url'] in own]
        here, stated = {}, {}
        for item in kept:
            if item['kind'] == image:
                here.setdefault(id(find(item['url'])), []).append(item)
        for link in self.structured:
            if applies(link, part):
                stated.setdefault(id(find(link['resolvedUrl'])), []).append(link)
        placed, told = [], set()
        for picture, verdict, reason, _ in item_photos(self.extraction, self.document.final_url, part, shown=self.shown):
            if verdict == OTHER_ITEM:
                told.add(id(picture))
            if verdict not in {TAKE, DOUBT}:
                continue
            if id(picture) in here:
                if verdict == DOUBT:
                    for item in here[id(picture)]:
                        item.update(review=True, reviewReason='PHOTO_PLACE_' + reason)
                continue
            for link in stated.get(id(picture)) or original(picture):
                url, loc = link['resolvedUrl'], link['locator']
                filename = unquote(urlsplit(url).path.rsplit('/', 1)[-1])
                if not filename or _image_filename_filter(filename)[0]:
                    self.service_named.add(url)
                    continue
                if not _official(url, self.domains):
                    self.off_host.add((image, urlsplit(url).hostname, url))
                    continue
                placed.append({'url': url, 'kind': image, 'filename': filename, 'excerpt': url, 'review': True,
                    'locator': loc, 'locatorSha256': digest(loc), 'sourceOrdinal': self.source_ordinals[(url, digest(loc))],
                    'reviewReason': 'PHOTO_PLACE_' + reason, 'method': METHOD})
        if own is None:
            return kept + placed
        # What the older rule offered for this item stays, unless the page gives it to a neighbour.
        told |= {id(find(item['url'])) for item in placed}
        return placed + [item for item in result if item['kind'] == image and item['url'] in own and id(find(item['url'])) not in told] + kept

    def _own_files(self, part, urls):
        """Series pages offer files of other items too: keep what the bridge itself keeps, or None for other pages."""
        matches, product_ids, mixed = _identity(self.extraction, part)
        if matches or product_ids or mixed or not _official(self.document.final_url, self.domains):
            return None
        from .selected_item import item_images, selected_item_proof
        from .series_row import named_as_page, series_row_proof
        proof = selected_item_proof(self.extraction, self.document.final_url, part)
        if proof:
            return set(item_images(self.extraction, proof))
        if series_row_proof(self.extraction, self.document.final_url, part):
            return {url for url in urls if named_as_page(url, self.document.final_url)}
        return None

    def candidates(self, part, *, safe=True, product_ids=None, literal=None):
        result, seen = [], set()
        for item in self.records(part, product_ids=product_ids, literal=literal):
            if item['url'] in seen: continue
            seen.add(item['url'])
            proof = Provenance(_canonical(self.document.final_url), str(item['excerpt']),
                               item.get('method') or _method(self.extraction), self.document.fetched_at, self.document.sha256)
            result.append(AssetCandidate(AssetKind(item['kind']), item['url'], item['filename'], proof,
                item['review'] or not safe, 'SOURCE_APPLICABILITY_REQUIRES_REVIEW' if not safe and not str(item.get('reviewReason')).startswith('PHOTO_PLACE_') else
                (item.get('reviewReason') or 'DOCUMENT_ROLE_REQUIRES_REVIEW') if item['review'] else None))
        return result


def _extract_variant_object(document, extraction, part, domains, boundary, index, record):
    """Scoped mixed-page branch: no generic exact fallback or physical facts."""
    from .variant_object import METHOD
    def provenance(item):
        return Provenance(document.final_url, item['quote'], METHOD, document.fetched_at, document.sha256)
    try:
        props = index.properties(record, part, {}, domains)
        images = index.images(record, part, {}, domains)
        identity_key = next(k for k in ('sku','mpn') if isinstance(record['value'].get(k), str))
        identity_proof = index.property_proof(record, part, record['pointer'] + '/' + identity_key, {})
    except (ValueError, KeyError, TypeError) as exc:
        return ExtractionResult(ExtractionStatus.REVIEW, part, document.final_url, None,
            (), (), 'HOLD:' + str(exc), document)
    url = props['url']['value'] if 'url' in props else document.final_url
    identity = ProductCandidate(part, identity_proof['value'], url,
        props.get('name', {}).get('value', ''), 1, provenance(identity_proof))
    evidence = []
    for prop, field in [('name','Name'), ('description','Description'), ('url','Manuf Link')]:
        if prop not in props: continue
        item = props[prop]
        editorial = prop != 'url'
        evidence.append(FieldEvidence(field, item['value'], prop, provenance(item),
            ClaimStatus.MISSING if editorial else ClaimStatus.SUPPORTED_CURRENT,
            ClaimScope.EXACT_VARIANT, editorial,
            'RAW_TEXT_REQUIRES_EDITORIAL_REVIEW' if editorial else None))
    # Page-level metadata remains available as a family suggestion, never exact.
    for obs in extraction['observations']:
        if (obs.get('channel') == 'declarative' and obs.get('rawLabel') in ('description','og:description')
                and isinstance(obs.get('rawValue'), str) and _visible(dict(extraction,_bridge_nodes=boundary.nodes),obs)):
            evidence.append(FieldEvidence('Description', obs['rawValue'], obs['rawLabel'],
                Provenance(document.final_url, obs['rawValue'], _method(extraction), document.fetched_at, document.sha256),
                ClaimStatus.MISSING, ClaimScope.FAMILY_SERIES, True, 'FAMILY_SOURCE_REQUIRES_REVIEW'))
    assets = []
    for item in images:
        filename = unquote(urlsplit(item['value']).path.rsplit('/', 1)[-1])
        reject, filename_review = _image_filename_filter(filename)
        if not reject:
            assets.append(AssetCandidate(AssetKind.IMAGE, item['value'], filename,
                provenance(item), bool(filename_review), filename_review))
    if extraction.get('photoPolicyVersion') is not None:
        known = {asset.url for asset in assets}
        assets += [a for a in MediaSourceIndex(document, extraction, domains).candidates(part) if a.url not in known]
    reason = 'Exact singleton Product confirmed; EXACT_VARIANT_OBJECT_V1; FAMILY_REMAINDER_NOT_EXACT'
    if boundary.value_issues:
        reason += '; LOCAL_VALUE_HOLD(' + ','.join(sorted(set(boundary.value_issues.values()))) + ')'
    return ExtractionResult(ExtractionStatus.EXACT, part, url, identity, tuple(evidence), tuple(assets), reason, document)


def _extract_selected_item(document, extraction, part, domains, boundary, proof):
    """Exact item of a series page: the rest of the page stays series text for review."""
    from .selected_item import METHOD, item_images, series_texts
    def provenance(excerpt, method):
        return Provenance(document.final_url, excerpt, method, document.fetched_at, document.sha256)
    label = provenance(f"{proof['label']}: {proof['number']}", METHOD)
    evidence = [FieldEvidence('Manuf Link', document.final_url, 'Manuf Link', label,
        ClaimStatus.SUPPORTED_CURRENT, ClaimScope.EXACT_VARIANT)]
    if proof['name']:
        evidence.append(FieldEvidence('Name', proof['name'], proof['label'], provenance(proof['name'], _method(extraction)),
            ClaimStatus.MISSING, ClaimScope.EXACT_VARIANT, True, 'RAW_TEXT_REQUIRES_EDITORIAL_REVIEW'))
    for source, text in series_texts(extraction, proof):
        evidence.append(FieldEvidence('Description', text, source, provenance(text, _method(extraction)),
            ClaimStatus.MISSING, ClaimScope.FAMILY_SERIES, True, 'FAMILY_SOURCE_REQUIRES_REVIEW'))
    for name, value, _ in boundary.pairs:
        if name.strip() and value.strip() and not _BAD_LABEL.search(name) and not re.search(r'[$€£]', value):
            evidence.append(FieldEvidence('Specification', {'parameter': name, 'value': value}, name,
                provenance(f'{name}: {value}', _method(extraction)), ClaimStatus.MISSING, ClaimScope.FAMILY_SERIES,
                True, 'FAMILY_SOURCE_REQUIRES_REVIEW'))
    assets = [AssetCandidate(AssetKind.IMAGE, url, unquote(urlsplit(url).path.rsplit('/', 1)[-1]),
        provenance(url, _method(extraction)), True, 'PRODUCT_IMAGE_OPERATOR_REVIEW_REQUIRED')
        for url in item_images(extraction, proof) if _official(url, domains)]
    if extraction.get('photoPolicyVersion') is not None:
        assets = [a for a in MediaSourceIndex(document, extraction, domains).candidates(part) if a.kind == AssetKind.IMAGE]
    identity = ProductCandidate(part, proof['number'], document.final_url, proof['name'] or '', 1, label)
    return ExtractionResult(ExtractionStatus.EXACT, part, document.final_url, identity, tuple(evidence), tuple(assets),
        f'Exact Part # confirmed in retained HTML; {METHOD}; FAMILY_REMAINDER_NOT_EXACT', document)


def _extract_series_row(document, extraction, part, domains, proof):
    """Exact row of a series table: its own cells are the item's, the rest is series text for review."""
    from .series_row import METHOD, row_series_texts, suggested_name
    indexed = dict(extraction, _bridge_nodes={n['nodeId']: n for n in extraction['dom']['nodes']}, _bridge_source_text=None)
    def provenance(excerpt, method=None):
        return Provenance(document.final_url, excerpt, method or _method(extraction), document.fetched_at, document.sha256)
    label = provenance(f"{proof['label']}: {proof['number']}", METHOD)
    evidence = [FieldEvidence('Manuf Link', document.final_url, 'Manuf Link', label,
        ClaimStatus.SUPPORTED_CURRENT, ClaimScope.EXACT_VARIANT)]
    for item in proof['cells']:
        name, value = item['label'], item['value']
        if _BAD_LABEL.search(name) or re.search(r'[$€£]|\.\.\.|…', value):
            continue
        try:
            excerpt = _table_source_excerpt(document, indexed, item['cell'], name)
        except ValueError:
            continue  # An incomplete source span cannot support this table fact.
        evidence.append(FieldEvidence('Specification', {'parameter': name, 'value': value}, name, provenance(excerpt),
            ClaimStatus.SUPPORTED_CURRENT if item['ready'] else ClaimStatus.MISSING, ClaimScope.EXACT_VARIANT,
            not item['ready'], None if item['ready'] else 'TABLE_COLUMN_MEANING_REQUIRES_REVIEW'))
    name, difference = suggested_name(proof), proof['difference']
    if name:
        # Quotes of the page only: the series line, this item's own cells and the note that explains its number.
        quotes = [proof['line'], '; '.join(f'{k}: {v}' for k, v in [(proof['label'], proof['number']), *difference['cells']])]
        quotes += [difference['note']['text']] if difference['note'] else []
        evidence.append(FieldEvidence('Name', name, 'series line and difference', provenance('\n'.join(quotes), METHOD),
            ClaimStatus.MISSING, ClaimScope.FAMILY_SERIES, True, 'SERIES_NAME_REQUIRES_REVIEW'))
    if difference and difference['note']:
        evidence.append(FieldEvidence('Description', difference['note']['word'], 'number suffix', provenance(difference['note']['text']),
            ClaimStatus.MISSING, ClaimScope.EXACT_VARIANT, True, 'SERIES_NUMBER_SUFFIX_REQUIRES_REVIEW'))
    for source, text in row_series_texts(extraction, proof):
        evidence.append(FieldEvidence('Description', text, source, provenance(text),
            ClaimStatus.MISSING, ClaimScope.FAMILY_SERIES, True, 'FAMILY_SOURCE_REQUIRES_REVIEW'))
    assets = MediaSourceIndex(document, extraction, domains).candidates(part, safe=False)
    identity = ProductCandidate(part, proof['number'], document.final_url, '', 1, label)
    return ExtractionResult(ExtractionStatus.EXACT, part, document.final_url, identity, tuple(evidence), tuple(assets),
        f'Exact Part # confirmed in retained HTML; {METHOD}; FAMILY_REMAINDER_NOT_EXACT', document)


def _extract(document, extraction, part, domains, *, boundary_index=None, variant_scope=None):
    from .html_boundaries import BoundaryIndex
    boundary_index = boundary_index or BoundaryIndex(extraction,part,source_url=document.final_url,source_document=document)
    from .variant_object import index_for
    variant_index = index_for(extraction, document, boundary_index, variant_scope=variant_scope)
    selected, variant_issue = variant_index.select(part)
    # Preserve the legacy gap reason only when its existing predicate closes
    # extraction anyway. Unknown DOM/completeness failures retain the M1 veto.
    if variant_issue == 'VARIANT_OBJECT_EXTRACTION_INCOMPLETE' and any(
            g['code'] in _FATAL_GAPS or 'LIMIT' in g['code'] or 'TRUNCAT' in g['code']
            for g in extraction['gaps']):
        variant_issue = None
    if variant_issue in {'DUPLICATE_EXACT_VARIANT_OBJECT', 'DUPLICATE_VARIANT_OFFER_IDENTIFIER'} or boundary_index.mixed_products and variant_issue:
        return ExtractionResult(ExtractionStatus.REVIEW, part, document.final_url, None,
            (), (), 'HOLD:' + variant_issue, document)
    if boundary_index.mixed_products and selected is not None:
        if boundary_index.identity_issue:
            return ExtractionResult(ExtractionStatus.REVIEW, part, document.final_url, None,
                (), (), 'HOLD:' + boundary_index.identity_issue, document)
        return _extract_variant_object(document, extraction, part, domains, boundary_index, variant_index, selected)
    issue = boundary_index.identity_issue
    if issue:
        return ExtractionResult(ExtractionStatus.REVIEW, part, document.final_url, None,
            (), (), 'HOLD:' + issue, document)
    if (not boundary_index.matches and not boundary_index.product_ids and not boundary_index.mixed_products
            and _official(document.final_url, domains)):
        from .selected_item import selected_item_proof
        selected_item = selected_item_proof(extraction, document.final_url, part)
        if selected_item:
            return _extract_selected_item(document, extraction, part, domains, boundary_index, selected_item)
        from .series_row import series_row_proof
        series_row = series_row_proof(extraction, document.final_url, part)
        if series_row:
            return _extract_series_row(document, extraction, part, domains, series_row)
    # Index once; repeated provenance/visibility checks must not rescan the DOM.
    extraction = dict(extraction, _bridge_nodes={n['nodeId']: n for n in extraction['dom']['nodes']}, _bridge_source_text=None)
    source_url = _canonical(document.final_url)
    base_href = next((n.get('attributes', {}).get('href') for n in extraction['dom']['nodes']
        if n.get('tag') == 'base' and n.get('attributes', {}).get('href')), '')
    asset_base = urljoin(document.final_url, base_href) if base_href else document.final_url
    canonical = {_canonical(link['resolvedUrl']) for link in extraction['linkProposals']
        if 'canonical' in str(link.get('rawAttributes', {}).get('rel', '')).lower().split()
        and link.get('resolvedUrl') and _official(link['resolvedUrl'], domains)}
    url = next(iter(canonical)) if len(canonical) == 1 else source_url
    def proof(excerpt):
        return Provenance(source_url, str(excerpt), _method(extraction), document.fetched_at, document.sha256)
    matches, product_ids, mixed_products = boundary_index.matches, boundary_index.product_ids, boundary_index.mixed_products
    # A data table without products gives no values, but does not question the page's own product.
    unused_tables = [i for i in boundary_index.table_issues if i == TABLE_NOT_USED]
    pairs, issues = boundary_index.pairs, [i for i in boundary_index.table_issues if i != TABLE_NOT_USED]
    from .search.visible_label import catalog_canonical_warnings, exact_catalog_canonical, multiple_catalog_canonical_tags
    canonical_warnings = catalog_canonical_warnings(
        extraction, document.final_url, 'https://' + urlsplit(document.final_url).netloc)
    if (len(canonical) > 1 or multiple_catalog_canonical_tags(extraction)) and not (
            canonical_warnings or exact_catalog_canonical(extraction, document.final_url)):
        issues.append('HOLD:CONFLICTING_CANONICAL_URLS')
    from .html_causal_policy import nonmaterial, value_hold
    from .reviewed_description import reviewed_description_prefix
    causal = (boundary_index.causal if boundary_index.microdata_owner
        and boundary_index.microdata_owner['exact'] and not matches and not product_ids and not mixed_products else None)
    gaps = {g['code'] for i, g in enumerate(extraction['gaps']) if not nonmaterial(causal, i, g)}
    repair = None
    if causal is None and gaps & _FATAL_GAPS == {'IMPLICIT_END_REPAIR'} and not any(
            'LIMIT' in gap or 'TRUNCAT' in gap for gap in gaps):
        from .closed_product_scope import disjoint_end_repair
        repair = disjoint_end_repair(extraction, boundary_index, asset_base, document.body)
        if repair is not None:
            gaps.remove('IMPLICIT_END_REPAIR')
    if gaps & _FATAL_GAPS or any('LIMIT' in g or 'TRUNCAT' in g for g in gaps):
        issues.append('HOLD:TRUNCATED_SOURCE')
    if extraction.get('pageSignals'):
        issues.append('REVIEW:SOURCE_PAGE_SIGNALS')
    if mixed_products:
        issues.append('HOLD:MIXED_VARIANT_PRODUCTS')
    owner = boundary_index.microdata_owner
    owner_route = (not matches and not product_ids and not mixed_products
        and owner is not None and owner['exact'])
    offer_scopes = {obj.get('locator', {}).get('nodeId') for obj in extraction['structuredObjects']
        if obj.get('channel') == 'microdata' and set((obj.get('rawAttributes', {}).get('itemtype') or '').split())
        & {'http://schema.org/Offer', 'https://schema.org/Offer'}} if owner_route else set()
    clean_pairs, quarantined_pairs, notices = [], [], list(unused_tables)
    for label, value, cell in pairs:
        if causal:
            root = boundary_index.nodes[causal['productNodeId']]['locator']
            loc = cell['locator']
            if not root['start'] <= loc['start'] <= loc['end'] <= root['end']:continue
        if owner_route:
            row = next((node for node in _chain(extraction, cell['locator']) if node.get('tag') == 'tr'), None)
            scope_node = next((node for node in _chain(extraction, row['locator'])
                if 'itemscope' in node.get('attributes', {})), None) if row is not None else None
            if scope_node is not None and scope_node['nodeId'] in offer_scopes:
                # Offer rows are commercial; their raw cells can still prove identity.
                notices.append('EXCLUDED_COMMERCIAL_OFFER_ROW')
                continue
        pair_hold = boundary_index.table_fact_issue(label,cell) if owner_route else None
        if pair_hold or cell['locator']['nodeId'] in boundary_index.value_issues:
            if owner_route: quarantined_pairs.append((label, value, cell, pair_hold or boundary_index.value_issues[cell['locator']['nodeId']]))
            continue  # Retain the artifact observation, never offer the unsafe fact/derivation.
        if not label.strip() or not value.strip():
            continue
        if (_BAD_LABEL.search(label) and normalize_label(label) != 'package quantity') or re.search(r'[$€£]|\b(add to cart|request a quote|sign in)\b', value, re.I):
            # A commerce row is not a technical fact; its presence in the selected
            # table also prevents that table from silently producing ready facts.
            issues.append('REVIEW:UI_OR_COMMERCE_CONTENT')
            continue
        if normalize_label(label) in ('part #', 'part number', 'sku', 'model') and not part_numbers_match(value, part):
            issues.append('HOLD:MIXED_VARIANT_IDENTITY')
        tokens = re.findall(r'(?<![\w-])[A-Za-z0-9]+(?:-[A-Za-z0-9]+)+(?![\w-])', value)
        if any(part_numbers_match(t, part) for t in tokens) and len({normalize_part_number(t) for t in tokens}) > 1:
            issues.append('HOLD:MIXED_VARIANT_VALUE')
        if '...' in value or '…' in value:
            issues.append('HOLD:TRUNCATED_VALUE')
        clean_pairs.append((label, value, cell))
    values = defaultdict(set)
    for label, value, _ in clean_pairs:
        values[normalize_label(label)].add(value.strip().casefold())
    if any(len(v) > 1 for v in values.values()):
        issues.append('HOLD:SOURCE_CONFLICT')
    if causal and owner and owner['exact'] and variant_issue == 'VARIANT_OBJECT_EXTRACTION_INCOMPLETE':
        variant_issue = None
    owner_exact = (not matches and not product_ids and not mixed_products
        and not issues and (causal is not None or not boundary_index.value_issues) and variant_issue is None
        and owner is not None and owner['exact'])
    if owner_exact:
        matches, product_ids = owner['matches'], set(owner['productIds'])
    literal = None
    if not matches and not mixed_products and not issues and not variant_issue and _official(document.final_url, domains):
        from .visible_label_replay import document_visible_label_proof
        literal = document_visible_label_proof(document, boundary_index.extraction, part)
    exact = bool(matches or literal)
    if canonical_warnings and not exact:
        issues.append('HOLD:CONFLICTING_CANONICAL_URLS')
    safe = exact and not issues
    prefix = reviewed_description_prefix(document.body, extraction, causal) if safe and part == '2003' else None
    scope = ClaimScope.EXACT_VARIANT if exact else ClaimScope.FAMILY_SERIES
    evidence, assets = [], []
    def add(field, value, label, excerpt, review=False, reason=None, *, evidence_scope=None):
        review = review or not safe
        evidence.append(FieldEvidence(field, value, label, proof(excerpt),
            ClaimStatus.MISSING if review else ClaimStatus.SUPPORTED_CURRENT,
            evidence_scope if evidence_scope is not None else scope,
            review, reason or (';'.join(dict.fromkeys(issues)) if issues else 'EXACT_APPLICABILITY_REQUIRED' if not exact else None)))
    for label, value, cell, hold in quarantined_pairs:
        add('Specification', {'parameter': label, 'value': value}, label, f'{label}: {value}', True, 'HOLD:' + hold)
        notices.append('LOCAL_TABLE_FACT_HOLD:' + hold)
    identity = None
    warning = 'WARNING:EXTRA_CANONICAL_URLS ' + ', '.join(canonical_warnings) if canonical_warnings and safe else ''
    if warning:
        notices.append(warning)
    if literal:
        from .search.visible_label import METHOD
        excerpt = f"{literal['label']}: {literal['sku']}"
        provenance = Provenance(url, excerpt, METHOD, document.fetched_at, document.sha256)
        identity = ProductCandidate(part, literal['sku'], url, '', 1, provenance)
        evidence.append(FieldEvidence('Manuf Link', url, 'Manuf Link', provenance,
                                      ClaimStatus.SUPPORTED_CURRENT, ClaimScope.EXACT_VARIANT))
    elif matches:
        match = matches[0]
        identity_excerpt = match['rawValue']
        if extraction['version'] == 'M02_HTML_EXTRACTION_V2':
            cell = next((c for t in extraction['tables'] for c in t['cells']
                if c['locator'] == match.get('locator')), None)
            if cell:
                identity_excerpt = _table_source_excerpt(document, extraction, cell, '')
        identity = ProductCandidate(part, match['rawValue'], url, '', 1, proof(identity_excerpt))
        add('Manuf Link', url, 'Manuf Link', identity_excerpt)
    def add_table(field, value, label, excerpt, review=False, reason=None):
        # The unused table may compare variants, so a neighbouring table may describe another one.
        add(field, value, label, excerpt, review or bool(unused_tables),
            reason or ('PAGE_HAS_UNUSED_TABLE' if unused_tables else None))

    for label, value, cell in clean_pairs:
        try:
            excerpt = (f'{label}: {value}' if extraction['version'] == 'M02_HTML_EXTRACTION_V1'
                       else _table_source_excerpt(document, extraction, cell, label))
        except ValueError:
            continue  # An incomplete source span cannot support this table fact.
        key, kind = normalize_label(label), weight_kind(label)
        qualified = kind not in (None, 'NET', 'PLAIN')
        quantity = parse_quantity(label, value)
        tuple_label = bool(re.match(r'^(?:overall |product )?dimensions\b', key))
        tuple_values = _dimension_tuple(label, value) if tuple_label else []
        unresolved = (kind and (not quantity or quantity['unit'] != 'lb')
            or AXES.get(key) and not kind and (not quantity or quantity['unit'] != 'in')
            or tuple_label and not tuple_values)
        if literal:
            continue  # A visible identity alone does not prove ownership of BASE table facts.
        add_table('Specification', {'parameter': label, 'value': value}, label, excerpt,
            qualified or bool(unresolved), 'QUALIFIED_WEIGHT_REQUIRES_REVIEW' if qualified else
            'NUMBER_UNIT_OR_AXIS_UNVERIFIED' if unresolved else None)
        if kind:
            add_table('Weight', value, label, excerpt,
                qualified or not quantity or quantity['unit'] != 'lb',
                'QUALIFIED_WEIGHT_REQUIRES_REVIEW' if qualified else 'NUMBER_OR_UNIT_UNVERIFIED' if not quantity else None)
        elif AXES.get(key) in ('length', 'width', 'height'):
            add_table(AXES[key].title(), value, label, excerpt,
                not quantity or quantity['unit'] != 'in', 'NUMBER_OR_UNIT_UNVERIFIED' if not quantity else None)
        elif key == 'depth':
            # Depth has no approved arbitrary mapping to an output axis. Keep
            # the raw specification for the canonical physical handler.
            pass
        elif tuple_label:
            for name, component in tuple_values:
                add_table(name, component, label, excerpt)
        elif key in UOM_LABELS | {'unit', 'package quantity'}:
            unit = normalize_explicit_unit(value) if key != 'package quantity' else None
            add_table('Unit of Measure', unit or value, label, excerpt, not bool(unit),
                'SOLD_UNIT_SOURCE_UNRESOLVED' if not unit else None)
    # Raw S-field facts remain reviewable; no generated Name/Description here.
    title = None
    for obs in extraction['observations']:
        label, value = obs.get('rawLabel'), obs.get('rawValue')
        if not isinstance(value, str) or not value.strip() or not _visible(extraction, obs):
            continue
        if obs['locator'].get('nodeId') in boundary_index.value_issues:
            if (causal and obs.get('structuredObjectId') in product_ids
                    and label in ('name', 'description')):
                add('Name' if label == 'name' else 'Description', value, label, value, True,
                    'HOLD:' + boundary_index.value_issues[obs['locator']['nodeId']])
                if label == 'description' and prefix and prefix['nodeId'] == obs['locator']['nodeId']:
                    add('Description', prefix['rawText'], label, prefix['rawText'], True,
                        'RAW_TEXT_REQUIRES_EDITORIAL_REVIEW')
            continue
        owned = obs.get('structuredObjectId') in product_ids
        if owned and label in ('name', 'description'):
            add('Name' if label == 'name' else 'Description', value, label, value, True, 'RAW_TEXT_REQUIRES_EDITORIAL_REVIEW')
            if label == 'name':
                title = value
        elif not causal and label in ('description', 'og:description') and obs.get('channel') == 'declarative':
            add('Description', value, label, value, True, 'RAW_TEXT_REQUIRES_EDITORIAL_REVIEW',
                evidence_scope=ClaimScope.FAMILY_SERIES if mixed_products else scope)
        elif obs.get('channel') == 'text' and obs.get('textRole') == 'HEADING' and not title:
            if causal:
                root = boundary_index.nodes[causal['productNodeId']]['locator']
                loc = obs['locator']
                if not root['start'] <= loc['start'] <= loc['end'] <= root['end']:continue
            node = next(_chain(extraction, obs['locator']), {})
            if node.get('tag') == 'h1':
                title = value
    if title and identity:
        identity = ProductCandidate(part, identity.observed_part_number, url, title, 1, identity.provenance)
        if not any(e.field == 'Name' for e in evidence):
            add('Name', title, 'h1', title, True, 'RAW_TEXT_REQUIRES_EDITORIAL_REVIEW')
    if literal:
        from .html_extract import ordered_extraction
        from .visible_label_replay import visible_owner_description
        for quote, locator in visible_owner_description(ordered_extraction(boundary_index.extraction, document.body), literal):
            add('Description', quote, locator['tag'], quote, True, 'RAW_TEXT_REQUIRES_EDITORIAL_REVIEW')
    assets.extend(MediaSourceIndex(document, extraction, domains).candidates(
        part, safe=safe, product_ids=product_ids, literal=literal))
    if owner_exact:
        for i,asset in enumerate(assets):
            state = boundary_index.asset_state(asset.url)
            if state != 'SAFE':
                hold = 'CAUSAL_ASSET_ZONE' if state == 'UNSAFE' else 'CAUSAL_ASSET_LOCATOR_UNPROVEN'
                assets[i] = replace(asset,review_required=True,review_reason='HOLD:' + hold)
                notices.append('LOCAL_ASSET_HOLD:' + hold)
    reason = ';'.join(dict.fromkeys(issues)) or ('Exact Part # confirmed in retained HTML.' if exact else 'Exact Part # not confirmed in candidate HTML.')
    if repair is not None:
        import json
        reason += '; NONMATERIAL_END_REPAIR ' + json.dumps(repair, ensure_ascii=True, sort_keys=True, separators=(',', ':'))
    if boundary_index.value_issues:
        reason += '; LOCAL_VALUE_HOLD(' + ','.join(sorted(set(boundary_index.value_issues.values()))) + ')'
    if owner_exact:
        reason += '; ' + owner['version']
    if notices:
        reason += '; ' + '; '.join(dict.fromkeys(notices))
    status = ExtractionStatus.EXACT if safe else ExtractionStatus.REVIEW
    if not matches and not pairs and not extraction['observations']:
        status, reason = ExtractionStatus.NO_SOURCE, 'No product observations in checked HTML.'
    return ExtractionResult(status, part, url, identity, tuple(evidence), tuple(assets), reason, document)


class _OfflinePolicy:
    """The site parser can consult official URL policy but cannot acquire bytes."""
    def __init__(self, domains):
        self.domains = tuple(domains)

    def url_allowed_by_policy(self, url):
        return bool(_official(url, self.domains))

    def get(self, *args, **kwargs):
        raise RuntimeError('BRIDGE_NETWORK_FORBIDDEN')


def _extract_profile(document, extraction, part, domains, *, variant_scope=None):
    """Dispatch only after retained capture checks and by trusted final host."""
    from .html_boundaries import BoundaryIndex
    boundary_index = BoundaryIndex(extraction,part,source_url=document.final_url,source_document=document)
    issue = boundary_index.identity_issue
    if issue:
        return ExtractionResult(ExtractionStatus.REVIEW, part, document.final_url, None,
            (), (), 'HOLD:' + issue, document)
    from .profiles import SITE_PARSERS
    host = (urlsplit(document.final_url).hostname or '').casefold().rstrip('.')
    parser = SITE_PARSERS.get(host) if _official(document.final_url, domains) else None
    from .visible_part import require_visible
    if parser != 'MERRILL_SHOPIFY_V1':
        result = _extract(document, extraction, part, domains, boundary_index=boundary_index, variant_scope=variant_scope)
        return require_visible(result, boundary_index, document)
    from .discovery import product_extraction_failure
    if product_extraction_failure(extraction, structured_exact=True) or extraction.get('pageSignals'):
        return ExtractionResult(ExtractionStatus.REVIEW, part, document.final_url, None,
            (), (), 'HOLD:EXTRACTION_INCOMPLETE', document)
    from product_mvp.adapters.merrill import MerrillAdapter
    result = MerrillAdapter(http=_OfflinePolicy(domains)).extract_document(document, part)
    if result.identity is None or not result.identity.exact:
        return result
    requested_variant = parse_qs(urlsplit(document.final_url).query).get('variant', [])
    selected_variant = parse_qs(urlsplit(result.identity.url).query).get('variant', [])
    if requested_variant and (len(requested_variant) != 1 or requested_variant != selected_variant):
        return ExtractionResult(ExtractionStatus.AMBIGUOUS, part, document.final_url, None,
            (), (), 'HOLD:VARIANT_IDENTITY_MISMATCH', document)
    result = require_visible(result, boundary_index, document)
    if result.identity is None:
        return result
    # Legacy runtime/adapter_run.py derives Manuf Link from this exact identity,
    # including its original snapshot-bound provenance, rather than another URL.
    link = FieldEvidence('Manuf Link', result.identity.url, 'Manuf Link', result.identity.provenance,
        ClaimStatus.SUPPORTED_CURRENT, ClaimScope.EXACT_VARIANT)
    if not boundary_index.value_issues:
        return replace(result, evidence=(link, *result.evidence))
    evidence = tuple(item for item in (link, *result.evidence) if boundary_index.fact_state({
        'name':item.field,'value':item.value,'excerpt':item.provenance.excerpt,
        'method':item.provenance.method,'sourceSha256':item.provenance.source_sha256,
        'sourceUrl':item.provenance.url}) == 'SAFE')
    assets = tuple(item for item in result.assets if boundary_index.asset_state(item.url) == 'SAFE')
    return replace(result, evidence=evidence, assets=assets)


def package_to_extraction(package, *, row_id, requested_part_number, official_domains, blob_store, access_domain, primary_capture=None):
    """Consume a caller-admitted published V2 row, never acquire new evidence.

    Caller must check current package revision, project permission/grant, fences
    and frozen M01 row binding before invoking this offline function. Hashes
    below establish integrity, not permission or business approval.
    """
    domains = tuple(str(d).encode('idna').decode('ascii').lower().rstrip('.') for d in official_domains)
    if not domains or any(not d or '/' in d or ':' in d for d in domains):
        raise ValueError('BRIDGE_OFFICIAL_DOMAINS_REQUIRED')
    materials = _manifest(package, row_id, requested_part_number)
    if primary_capture is not None:
        materials = [m for m in materials if m['captureId'] == primary_capture.get('captureId')]
        if len(materials) != 1:
            return ExtractionResult(ExtractionStatus.REVIEW, requested_part_number, None, None,
                (), (), 'HOLD:SELECTED_CAPTURE_PROVENANCE_REQUIRED', None)
    results = []
    for material in materials:
        page = _page(material, package, blob_store, access_domain, domains, primary_capture)
        if page:
            results.append(_extract_profile(*page, requested_part_number, domains))
    exact = [r for r in results if r.status == ExtractionStatus.EXACT]
    # Keep a structured-only peer ambiguous even though its identity is withheld.
    peers = [r for r in results if r.identity is not None or r.reason.endswith('HOLD:VISIBLE_PART_REQUIRED')]
    if len(exact) == 1 and len(peers) == 1:
        return exact[0]
    if len(peers) > 1:
        return ExtractionResult(ExtractionStatus.AMBIGUOUS, requested_part_number, None, None,
            (), (), 'HOLD:MULTIPLE_EXACT_SOURCE_CAPTURES', None)
    if results:
        return next((r for r in results if r.identity is not None), results[0])
    return ExtractionResult(ExtractionStatus.NO_SOURCE, requested_part_number, None, None,
        (), (), 'No eligible official HTML source in the checked package row.', None)
