"""Offline handoff of admitted M02 media into the existing pending-asset flow.

The caller owns the transaction and must retain the locks and admitted snapshot
from ``_load_bridge_input``. That producer read checks current grants, source
roles, restore/M01 fences and package currentness. A blob hash is not authority.
This module never acquires, extracts PDF text, approves assets or commits.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from copy import deepcopy
from collections import Counter
import hashlib
from io import BytesIO
from pathlib import Path
from urllib.parse import urljoin, urlsplit
import warnings

from PIL import Image
from psycopg.types.json import Jsonb

from product_mvp.adapter_contract import AssetKind, ExtractionStatus, SourceDocument
from product_mvp.collection.blobs import BlobError
from product_mvp.collection.contracts import CollectionError, digest
# Internal shared proof readers: do not replace these with URL/path shortcuts.
from product_mvp.collection.extraction_bridge import (
    AL_GALLERY_IMAGE_METHOD, _address, _manifest, _official, _read, package_to_extraction,
)
from product_mvp.collection.preflight_denial import verified_denial
from product_mvp.collection.packages import capture_projection, decode_artifact, validate_capture
from product_mvp.collection.media_lineage import consumed_media_parent
from product_mvp.evidence.archive import ArchiveIntegrityError, SourceArchive
from product_mvp.evidence.capture import AssetRole, capture_asset, persist_captured_asset
from product_mvp.evidence.images import MAX_BYTES, MAX_PIXELS
from product_mvp.evidence.validation import AssetValidationStatus
from product_mvp.runtime.contracts import RuntimePersistenceError


class BridgeMediaError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class BridgeMediaIssue:
    code: str
    candidate_url: str | None = None


@dataclass(frozen=True, slots=True)
class BridgeMediaResult:
    captured: tuple = ()
    issues: tuple[BridgeMediaIssue, ...] = ()
    persisted: tuple = ()
    candidate_count: int = 0
    skipped_count: int = 0
    package_verified: bool = False
    binding_sha256: str | None = None
    candidate_correspondence: dict | None = None
    off_host: tuple = ()
    page_files: dict | None = None

    def job_output(self):
        """Existing SOURCE_CAPTURE proof keys; byte validity never implies approval."""
        output = {'candidateCount': self.candidate_count, 'capturedCount': len(self.persisted),
            'invalidCount': len(self.issues), 'skippedCount': self.skipped_count,
            'allAssetsPendingReview': True,
            'reasonCodes': list(dict.fromkeys(issue.code for issue in self.issues))}
        skipped_images = {}
        for entry in (self.candidate_correspondence or {}).get('entries', ()):
            if (entry.get('kind') != AssetKind.IMAGE.value or entry.get('disposition') != 'SKIPPED'
                    or entry.get('reasonCode') != 'MAX_ASSETS_PER_ROW'):
                continue
            address = entry['discoveryAddressSha256']
            skipped_images.setdefault(address, {'status': 'REVIEW', 'code': entry['reasonCode'],
                'addressSha256': address, 'sourceOrdinal': entry.get('sourceOrdinal', entry.get('ordinal')),
                **({'locatorSha256': entry['locatorSha256']} if 'locatorSha256' in entry else {})})
        if skipped_images:
            output['mediaReviewQuestions'] = list(skipped_images.values())
        if self.off_host:
            output['offHostMedia'] = [{'kind': kind, 'host': host, 'count': count} for kind, host, count in self.off_host]
        if self.page_files:
            output['pageFiles'] = deepcopy(self.page_files)
        if self.binding_sha256 is not None:
            output['bridgeMediaBindingSha256'] = self.binding_sha256
            if self.candidate_correspondence is not None:
                correspondence = deepcopy(self.candidate_correspondence)
                correspondence.setdefault('format', 'BRIDGE_MEDIA_CANDIDATES_V1')
                correspondence['bridgeMediaBindingSha256'] = self.binding_sha256
                correspondence['sha256'] = digest(correspondence)
                output['candidateCorrespondence'] = correspondence
        if self.candidate_correspondence and self.candidate_correspondence.get('format') == 'BRIDGE_MEDIA_CANDIDATES_V2':
            output.update(self.candidate_correspondence['counts'])
            output['mediaAliasPolicyVersion'] = self.candidate_correspondence['mediaAliasPolicyVersion']
        return output


class RetainedCaptureClient:
    """The existing capture_asset.get protocol, backed solely by sealed blobs.

    Construct only with a current admitted snapshot and candidates rederived
    from the selected primary. It has no transport, URL fetch or file-path API.
    """
    def __init__(self, *, package, row_id, primary_capture, snapshot, blob_store,
            access_domain, official_domains, candidates, max_asset_bytes):
        self.package, self.row_id, self.primary = package, row_id, primary_capture
        self.snapshot, self.store, self.domain = snapshot, blob_store, access_domain
        self.domains, self.candidates = official_domains, candidates
        self.byte_limit = max_asset_bytes

    def matching_work(self, candidate):
        """The same current-row/original-address/selected-parent selector as get."""
        parents = {'captureId': self.primary['captureId'], 'sha256': digest(self.primary['response'])}
        kind = 'IMAGE' if candidate.kind is AssetKind.IMAGE else 'PDF'
        matches = []
        for item in self.snapshot['work']:
            work = item['body']
            bound = self.row_id in work.get('rowIds', []) or work.get('rowId') == self.row_id or any(
                b.get('rowId') == self.row_id and b.get('workId') == item['workId']
                for b in self.snapshot.get('bindings', []))
            refs = [d.get('ref') for d in work.get('dependencyRefs', []) if d.get('kind') == 'DISCOVERY_PARENT']
            parent_matches = any(p == parents or p == {'captureId': parents['captureId'],
                'sha256': self.primary['response']['rawBlob']['sha256']} for p in refs)
            if not bound or work.get('materialClass') != kind:
                continue
            exact = work.get('addressRef', {}).get('exactSha256') == digest(candidate.url)
            if (not exact or not parent_matches) and not consumed_media_parent(package=self.package,
                    snapshot=self.snapshot, row_id=self.row_id, primary=self.primary,
                    item=item, kind=kind, url=candidate.url):
                continue
            matches.append(item)
        return matches

    def original_url(self, item, source_url):
        if item['body'].get('addressRef', {}).get('exactSha256') == digest(source_url):
            return source_url
        # Original requested address comes from admitted envelopes, never an
        # alias URL or a decoded/normalized comparison key.
        for capture in self.snapshot['captures']:
            if capture.get('workId') != item['workId']: continue
            domain = self._capture_domain(capture, self.snapshot['request'])
            url = _address(self.store, capture['body']['requestedAddress'], domain)
            if digest(url) == item['body'].get('addressRef', {}).get('exactSha256'):
                from .media_alias import image_key
                if image_key(url) != image_key(source_url):
                    raise BridgeMediaError('BRIDGE_MEDIA_ALIAS_KEY_MISMATCH')
                return url
        raise BridgeMediaError('BRIDGE_MEDIA_RETAINED_CAPTURE_REQUIRED')

    def get(self, url, *, expected_mime_types):
        self._primary_current()
        matching = [c for c in self.candidates if c.url == url]
        if len(matching) != 1:
            raise BridgeMediaError('BRIDGE_MEDIA_SELECTED_CANDIDATE_REQUIRED')
        candidate = matching[0]
        expected = ('image/*',) if candidate.kind is AssetKind.IMAGE else ('application/pdf',)
        if expected_mime_types != expected or not _official(url, self.domains):
            raise BridgeMediaError('BRIDGE_MEDIA_OFFICIAL_KIND_REQUIRED')
        # Bind the ORIGINAL discovered address, then select its terminal logical
        # acquisition. Earlier hops/retries are history, never alternative bodies.
        row = next(r for r in self.package['content']['rows'] if r['rowId'] == self.row_id)
        materials = {m['captureId']: m for m in self.package['content']['materials']
            if m['captureId'] in row['captureIds']}
        eligible = []
        kind = 'IMAGE' if candidate.kind is AssetKind.IMAGE else 'PDF'
        for item in self.matching_work(candidate):
            work = item['body']
            proof = self.snapshot.get('preflightDenials', {}).get(item['workId'])
            denial = verified_denial(self.snapshot['request'], item | ({'preflightDenial': proof} if proof is not None else {}))
            if denial is not None:
                projected = [w for w in self.package['content']['work'] if w['workId'] == item['workId']]
                if len(projected) != 1 or projected[0].get('preflightDenial') != denial:
                    raise BridgeMediaError('BRIDGE_MEDIA_PREFLIGHT_DENIAL_INVALID')
                raise BridgeMediaError('SOURCE_ACCESS_DENIED')
            original_url = self.original_url(item, url)
            events = [e['body'] for e in self.snapshot.get('discovery', {}).get('acquisitionEvents', [])
                if e['workId'] == item['workId']]
            terminal = events[-1] if events else None
            if terminal and terminal.get('state') == 'USE_VALIDATED_PRIOR':
                material, capture, request, current = self._prior(item['workId'], materials, terminal)
                self._redirect(current, original_url, terminal.get('target', {}), materials)
                response, domain = self._response(capture, material, request, prior=True)
                if response['requestedAddress'] != current['body']['requestedAddress']:
                    raise BridgeMediaError('BRIDGE_MEDIA_PRIOR_REPRESENTATION_MISMATCH')
            else:
                captures = [c for c in self.snapshot['captures'] if c.get('workId') == item['workId']
                    and c['captureId'] in materials and c['body'].get('status') == 200]
                if terminal:
                    captures = [c for c in captures if terminal.get('state') == 'VERIFY_NEW_CAPTURE'
                        and terminal.get('lastCaptureId') == c['captureId']]
                if len(captures) != 1:
                    raise BridgeMediaError('BRIDGE_MEDIA_RETAINED_CAPTURE_REQUIRED' if not captures else 'BRIDGE_MEDIA_CAPTURE_AMBIGUOUS')
                capture = captures[0]; material = materials[capture['captureId']]
                if capture.get('retainedUse'):
                    response, domain = self._retained_response(capture, material)
                    if (_address(self.store, response['requestedAddress'], domain) != original_url
                            or _address(self.store, response['finalAddress'], domain) != original_url):
                        raise BridgeMediaError('BRIDGE_MEDIA_ORIGINAL_ADDRESS_REQUIRED')
                else:
                    response, domain = self._response(capture, material, self.snapshot['request'])
                    self._redirect(capture, original_url, terminal.get('target', {}) if terminal else {}, materials)
            if material.get('materialClass') != kind:
                raise BridgeMediaError('BRIDGE_MEDIA_MIME_KIND_MISMATCH')
            eligible.append(self._document(response, material, original_url, kind, domain))
        if len(eligible) != 1:
            raise BridgeMediaError('BRIDGE_MEDIA_RETAINED_CAPTURE_REQUIRED' if not eligible else 'BRIDGE_MEDIA_CAPTURE_AMBIGUOUS')
        return eligible[0]

    def _primary_current(self):
        request, response = self.snapshot['request'], self.primary['response']
        if self.primary.get('retainedUseRef'):
            plan = self.snapshot['plans'][-1]
            selected = plan.get('productDiscovery', {}).get(self.row_id, {}).get('selected', {})
            rows = {w['workId'] for w in plan['work'] if self.row_id in w['rowIds']
                    and w['stage'] == 'HTML' and w.get('productCandidate') and not w.get('genericAcquisition')
                    and w.get('productDiscoveryStage') == selected.get('stage')
                    and w.get('addressRef') == selected.get('addressRef')}
            row = next(r for r in self.package['content']['rows'] if r['rowId'] == self.row_id)
            capture_id = self.primary['captureId']
            originals = [c for c in self.snapshot['captures'] if c['captureId'] == capture_id
                         and c['workId'] in rows and c.get('retainedUse')]
            materials = [m for m in self.package['content']['materials'] if m['captureId'] == capture_id
                         and capture_id in row['captureIds']
                         and m.get('retainedUseRef') == self.primary['retainedUseRef']]
            if len(rows) != 1 or len(originals) != 1 or len(materials) != 1:
                raise BridgeMediaError('BRIDGE_MEDIA_CURRENT_MATERIAL_USE_REQUIRED')
            if self._retained_response(originals[0], materials[0]) != (response, self.domain):
                raise BridgeMediaError('BRIDGE_MEDIA_CURRENT_MATERIAL_USE_REQUIRED')
            return
        if not self.primary.get('validatedPrior'):
            if (any(response.get(k) != request.get(k) for k in ('projectId', 'requestId', 'requestVersion'))
                    or response.get('requestFingerprint') != request.get('fingerprint')):
                raise BridgeMediaError('BRIDGE_MEDIA_CAPTURE_BINDING_INVALID')
            return
        # A historical selected HTML body still needs its CURRENT selected work,
        # exact material use and network304 authority, just like prior media.
        selected = self.snapshot['plans'][-1].get('productDiscovery', {}).get(self.row_id, {}).get('selected', {})
        works = [w for w in self.snapshot['plans'][-1]['work']
            if w.get('addressRef') == selected.get('addressRef') and self.row_id in w.get('rowIds', [])
            and w.get('stage') == 'HTML' and w.get('productDiscoveryStage') == selected.get('stage')
            and w.get('productCandidate') is True and not w.get('genericAcquisition')]
        row = next(r for r in self.package['content']['rows'] if r['rowId'] == self.row_id)
        materials = {m['captureId']: m for m in self.package['content']['materials']
            if m['captureId'] in row['captureIds'] and m.get('materialClass') == 'HTML'}
        if len(works) != 1:
            raise BridgeMediaError('BRIDGE_MEDIA_CURRENT_MATERIAL_USE_REQUIRED')
        events = [e['body'] for e in self.snapshot.get('discovery', {}).get('acquisitionEvents', [])
            if e['workId'] == works[0]['workId']]
        if not events or events[-1].get('state') != 'USE_VALIDATED_PRIOR':
            raise BridgeMediaError('BRIDGE_MEDIA_CURRENT_MATERIAL_USE_REQUIRED')
        material, prior, prior_request, _ = self._prior(works[0]['workId'], materials, events[-1])
        prior_response, domain = self._response(prior, material, prior_request, prior=True)
        if (prior['captureId'] != self.primary['captureId'] or prior_response != response
                or domain != self.domain):
            raise BridgeMediaError('BRIDGE_MEDIA_CURRENT_MATERIAL_USE_REQUIRED')

    def _retained_response(self, capture, material):
        from .retained_capture_reuse import projection, require_binding
        record = capture['retainedUse']
        work = next(w['body'] for w in self.snapshot['work'] if w['workId'] == capture['workId'])
        proof = require_binding(record, capture, self.snapshot['request'], work)
        if any(material.get(key) != value for key, value in projection(record).items()):
            raise BridgeMediaError('BRIDGE_MEDIA_CURRENT_MATERIAL_USE_REQUIRED')
        original_id = record['originalWorkId']
        original = {**capture, 'workId': original_id, 'currentGrantRefs': [capture['body']['grantRef']]}
        response, domain = self._response(original, {**material, 'workId': original_id}, capture['request'], prior=True)
        if proof['bodyRef'] not in material.get('blobRefs', ()):
            raise BridgeMediaError('BRIDGE_MEDIA_SEALED_BLOB_REQUIRED')
        return response, domain

    def _capture_domain(self, capture, request, *, prior=False):
        """Resolve only an already admitted capture's own server authority."""
        response, domain = capture['body'], capture.get('accessDomain')
        if (not isinstance(domain, str) or not domain
                or response.get('projectId') != self.package['projectId']
                or any(response.get(k) != request.get(k) for k in ('projectId', 'requestId', 'requestVersion'))
                or response.get('requestFingerprint') != request.get('fingerprint')
                or response.get('responseId') != capture.get('captureId')
                or response.get('workId') != capture.get('workId')):
            raise BridgeMediaError('BRIDGE_MEDIA_CAPTURE_BINDING_INVALID')
        if prior:
            if capture.get('currentGrantRefs') != [response.get('grantRef')]:
                raise BridgeMediaError('BRIDGE_MEDIA_ACCESS_PROOF_REQUIRED')
        else:
            dispatch = capture.get('dispatch') or {}
            if (dispatch.get('accessDomain') != domain or dispatch.get('access') != response.get('grantRef')
                    or dispatch.get('sourceRole') != response.get('sourceRoleRef')
                    or any(k in dispatch and dispatch[k] != response.get(k)
                        for k in ('projectId', 'requestId', 'requestVersion', 'requestFingerprint', 'workId'))):
                raise BridgeMediaError('BRIDGE_MEDIA_ACCESS_PROOF_REQUIRED')
        identity = response.get('acquisitionIdentity') or {}
        if ('accessDomainHash' in identity
                and identity['accessDomainHash'] != hashlib.sha256(domain.encode('utf8')).hexdigest()):
            raise BridgeMediaError('BRIDGE_MEDIA_ACCESS_PROOF_REQUIRED')
        return domain

    def _response(self, capture, material, request, *, prior=False):
        domain = self._capture_domain(capture, request, prior=prior)
        response = decode_artifact(_read(self.store, material['responseRef'], domain, 1024 * 1024))
        if (capture.get('body') != response or capture.get('responseRef') != material['responseRef']
                or capture.get('workId') != material['workId']
                or capture_projection(response) != material.get('capture')
                or response.get('responseId') != material['captureId'] or response.get('workId') != material['workId']):
            raise BridgeMediaError('BRIDGE_MEDIA_CAPTURE_BINDING_INVALID')
        validate_capture(response, request)
        return response, domain

    def _redirect(self, capture, original_url, target, materials):
        """Follow only retained acquisition parents, never body/URL heuristics."""
        seen = set()
        while True:
            domain = self._capture_domain(capture, self.snapshot['request'])
            requested = _address(self.store, capture['body']['requestedAddress'], domain)
            if not _official(requested, self.domains):
                raise BridgeMediaError('BRIDGE_MEDIA_OFFICIAL_KIND_REQUIRED')
            if not target:
                if requested != original_url:
                    raise BridgeMediaError('BRIDGE_MEDIA_ORIGINAL_ADDRESS_REQUIRED')
                return
            if (len(seen) >= 5 or capture['captureId'] in seen
                    or capture.get('dispatch', {}).get('acquisitionTarget') != target
                    or target.get('addressRef', {}).get('exactSha256') != digest(requested)):
                raise BridgeMediaError('BRIDGE_MEDIA_REDIRECT_CLOSURE_INVALID')
            seen.add(capture['captureId'])
            refs = [d.get('ref', {}) for d in target.get('dependencyRefs', []) if d.get('kind') == 'ACQUISITION']
            if len(refs) != 1:
                raise BridgeMediaError('BRIDGE_MEDIA_REDIRECT_CLOSURE_INVALID')
            ref = refs[0]
            parents = [c for c in self.snapshot['captures'] if c['captureId'] == ref.get('captureId')
                and c.get('workId') == capture.get('workId') and digest(c['body']) == ref.get('sha256')]
            if len(parents) != 1:
                raise BridgeMediaError('BRIDGE_MEDIA_REDIRECT_CLOSURE_INVALID')
            parent = parents[0]
            # Reopen the retained envelope, not the intermediate response body.
            material = materials.get(parent['captureId'])
            if material is None:
                raise BridgeMediaError('BRIDGE_MEDIA_REDIRECT_CLOSURE_INVALID')
            envelope, domain = self._response(parent, material, self.snapshot['request'])
            if envelope.get('status') not in (301, 302, 303, 307, 308):
                raise BridgeMediaError('BRIDGE_MEDIA_REDIRECT_CLOSURE_INVALID')
            location = _address(self.store, envelope['redirectProposal'], domain)
            base = _address(self.store, envelope['requestedAddress'], domain)
            if urljoin(base, location) != requested:
                raise BridgeMediaError('BRIDGE_MEDIA_REDIRECT_CLOSURE_INVALID')
            capture = parent
            target = parent.get('dispatch', {}).get('acquisitionTarget', {})

    def _prior(self, work_id, materials, terminal):
        """Use publication's exact current network-validation/authority closure."""
        discovery = self.snapshot.get('discovery') or {}
        matches = []
        for use in self.package['content'].get('materialUses', []):
            if (use.get('workId') != work_id or use.get('freshness') != 'NETWORK_VALIDATED'
                    or use.get('newBody') is not False):
                continue
            records = [r for r in discovery.get('materialUses', []) if r['identity'] == use.get('identity')
                and r.get('workId') == work_id and r.get('sha256') == use.get('restrictedRef', {}).get('sha256')
                and digest(r['body']) == r.get('sha256')]
            if len(records) != 1:
                continue
            record = records[0]; decision = record['body'].get('decision', record['body'])
            prior_ref = decision.get('priorCaptureRef') or {}
            priors = [p for p in discovery.get('priorCaptures', []) if p['captureId'] == use.get('priorCaptureId')
                and p['captureId'] == prior_ref.get('captureId') and digest(p['body']) == prior_ref.get('sha256')]
            validation_ref = decision.get('validationRef') or {}
            validations = [v for v in discovery.get('validations', []) if v['identity'] == validation_ref.get('validationId')
                and v.get('workId') == work_id and v.get('sha256') == validation_ref.get('sha256')
                and digest(v['body']) == v.get('sha256')]
            if len(priors) != 1 or len(validations) != 1:
                continue
            prior, validation = priors[0], validations[0]
            material = materials.get(prior['captureId'])
            currents = [c for c in self.snapshot['captures'] if c['captureId'] == validation['body'].get('captureId')
                and c.get('workId') == work_id and c['body'].get('status') == 304]
            if (not material or material.get('origin') != 'PRIOR_CAPTURE' or record['identity'] not in material.get('materialUseIds', [])
                    or decision.get('disposition') != 'USE_VALIDATED_PRIOR' or decision.get('freshness') != 'NETWORK_VALIDATED'
                    or decision.get('newBody') is not False or decision.get('acquiredAt') != prior['body'].get('acquiredAt')
                    or decision.get('verifiedBytesRef') != (prior['body'].get('decodedBlob') or prior['body'].get('rawBlob'))
                    or not prior.get('currentGrantRefs') or prior['currentGrantRefs'] != decision.get('currentGrantRefs')
                    or prior['currentGrantRefs'] != [prior['body'].get('grantRef')]
                    or validation['body'].get('priorCaptureRef') != prior_ref or use.get('validationId') != validation['identity']
                    or terminal.get('materialUseRef') != {'useId': record['identity'], 'sha256': record['sha256']}
                    or terminal.get('validationRef') != validation_ref or terminal.get('decision') != decision
                    or len(currents) != 1):
                continue
            current = currents[0]
            if terminal.get('lastCaptureId') != current['captureId'] or current['captureId'] not in materials:
                continue
            current_response, domain = self._response(current, materials[current['captureId']], self.snapshot['request'])
            if (current_response.get('rawBlob') is not None or current_response.get('grantRef') != prior['body'].get('grantRef')
                    or current_response.get('sourceRoleRef') != prior['body'].get('sourceRoleRef')
                    or domain != prior.get('accessDomain')):
                continue
            matches.append((material, prior, prior['request'], current))
        if len(matches) != 1:
            raise BridgeMediaError('BRIDGE_MEDIA_CURRENT_MATERIAL_USE_REQUIRED')
        return matches[0]

    def _document(self, response, material, original_url, kind, domain):
        final = _address(self.store, response['finalAddress'], domain)
        if (not _official(final, self.domains) or response.get('bodyComplete') is not True
                or response.get('validationRequired') is not False or not 200 <= response.get('status', 0) < 300
                or material.get('acquisitionStatus') != 'ACQUIRED'):
            raise BridgeMediaError('BRIDGE_MEDIA_RETAINED_BODY_REQUIRED')
        mime = response['declaredType'].split(';', 1)[0].strip().lower()
        if not (mime.startswith('image/') if kind == 'IMAGE' else mime == 'application/pdf'):
            raise BridgeMediaError('BRIDGE_MEDIA_MIME_KIND_MISMATCH')
        raw_ref = response.get('rawBlob')
        decoded_ref = response.get('decodedBlob') or raw_ref
        if not raw_ref or any(ref not in material.get('blobRefs', []) for ref in (raw_ref, decoded_ref)):
            raise BridgeMediaError('BRIDGE_MEDIA_SEALED_BLOB_REQUIRED')
        # Verify transport bytes first, then consume ONLY the installed decoded
        # derivative. No decompressor or network fallback exists in this bridge.
        raw = _read(self.store, raw_ref, domain, self.byte_limit)
        if response.get('contentEncoding') not in ('', 'identity', 'gzip', 'deflate', 'br'):
            raise BridgeMediaError('BRIDGE_MEDIA_CONTENT_ENCODING_UNSUPPORTED')
        if response.get('contentEncoding') not in ('', 'identity') and decoded_ref == raw_ref:
            raise BridgeMediaError('BRIDGE_MEDIA_DECODED_BLOB_REQUIRED')
        body = raw if decoded_ref == raw_ref else _read(self.store, decoded_ref, domain, self.byte_limit)
        return SourceDocument.from_bytes(requested_url=original_url, final_url=final,
            status_code=response['status'], content_type=response['declaredType'], body=body,
            fetched_at=response['acquiredAt'], method='m02_retained_media_v1')


def _limits(max_assets_per_row, max_asset_bytes, max_image_pixels):
    if (type(max_assets_per_row) is not int or not 1 <= max_assets_per_row <= 30
            or type(max_asset_bytes) is not int or not 1 <= max_asset_bytes <= MAX_BYTES
            or type(max_image_pixels) is not int or not 1 <= max_image_pixels <= MAX_PIXELS):
        raise ValueError('BRIDGE_MEDIA_LIMIT_INVALID')


def _image_check(captured, max_image_pixels):
    if captured.candidate.kind is not AssetKind.IMAGE:
        return
    # Signature validation alone does not prove the retained file decodes.
    with warnings.catch_warnings():
        warnings.simplefilter('error', Image.DecompressionBombWarning)
        try:
            with Image.open(BytesIO(captured.document.body)) as image:
                if image.width * image.height > max_image_pixels or min(image.size) < 1:
                    raise BridgeMediaError('BRIDGE_MEDIA_IMAGE_PIXEL_LIMIT')
                image.load()
        except BridgeMediaError:
            raise
        except (OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning):
            raise BridgeMediaError('BRIDGE_MEDIA_IMAGE_DECODE_FAILED') from None


def _candidate_references(client, candidate):
    """Metadata only; ambiguity leaves the candidate unaccounted, never accepted."""
    result = {}
    try:
        matches = client.matching_work(candidate)
        if len(matches) == 1:
            item = matches[0]; wid = item['workId']; result['workId'] = wid
            events = [e['body'] for e in client.snapshot.get('discovery', {}).get('acquisitionEvents', []) if e['workId'] == wid]
            captures = [c for c in client.snapshot['captures'] if c['workId'] == wid]
            if events:
                captures = [c for c in captures if c['captureId'] == events[-1].get('lastCaptureId')]
            if len(captures) == 1:
                capture = captures[0]
                result.update(captureId=capture['captureId'], captureSha256=digest(capture['body']))
        if candidate.kind is AssetKind.DOCUMENT:
            parents = {'captureId': client.primary['captureId'], 'sha256': digest(client.primary['response'])}
            refs = []
            for record in client.snapshot.get('discovery', {}).get('consumptions', []):
                body = record['body']; sha = record['sha256']
                if digest(body) != sha or body.get('parentRef') != parents:
                    continue
                for edge in body.get('rejectedEdges', []):
                    if (edge.get('code') != 'ROW_MATERIAL_LIMIT' or edge.get('resource') != 'rowDocuments'
                            or client.row_id not in edge.get('rowIds', [])):
                        continue
                    pid = digest({'parentRef': body['parentRef'], 'extractionRef': body['extractionRef'],
                        'locator': edge['locator'], 'kind': 'PDF', 'exactSha256': digest(candidate.url)})
                    if pid == edge.get('proposalId'):
                        refs.append({'proposalId': pid, 'receiptSha256': sha, 'edgeSha256': digest(edge),
                            'parentRef': body['parentRef'], 'extractionRef': body['extractionRef'],
                            'locatorSha256': digest(edge['locator'])})
            if len(refs) == 1:
                result['proposalRef'] = refs[0]
    except (KeyError, TypeError, ValueError, CollectionError):
        # This optional correspondence never changes existing capture outcomes.
        return {}
    return result


def capture_bridge_media(*, extraction, package, row_id, primary_capture, snapshot,
        blob_store, access_domain, official_domains, storage_root, max_assets_per_row=12,
        max_asset_bytes=MAX_BYTES, max_image_pixels=MAX_PIXELS):
    """Verify selected-page candidates and archive retained bytes, without DB writes.

    Snapshot is the trusted producer read from the caller's still-held lock and
    transaction, never a client supplied JSON object. Missing/uncertain media is
    returned as a review issue. No candidate is substituted or auto-approved.
    """
    _limits(max_assets_per_row, max_asset_bytes, max_image_pixels)
    count = min(len(extraction.assets), max_assets_per_row)
    try:
        request = snapshot['request']
        if (not primary_capture or primary_capture.get('accessDomain') != access_domain
                or not snapshot.get('semanticHash')
                or snapshot['semanticHash'] != package['content'].get('sourceBindingSha256')
                or any(request.get(k) != package.get(k) for k in ('projectId', 'requestId', 'requestVersion'))
                or request.get('fingerprint') != package['content']['requestRef']['fingerprint']):
            raise BridgeMediaError('BRIDGE_MEDIA_CURRENT_PACKAGE_REQUIRED')
        _manifest(package, row_id, extraction.requested_part_number)
        checked = package_to_extraction(package, row_id=row_id,
            requested_part_number=extraction.requested_part_number, official_domains=official_domains,
            blob_store=blob_store, access_domain=access_domain, primary_capture=primary_capture)
        # Use the same D9 identity eligibility as the extraction bridge; field
        # review does not approve assets or invalidate their retained bytes.
        if (checked != extraction or checked.identity is None or not checked.identity.exact
                or 'HOLD:' in checked.reason
                or checked.status not in {ExtractionStatus.EXACT, ExtractionStatus.REVIEW}):
            raise BridgeMediaError('BRIDGE_MEDIA_EXTRACTION_MISMATCH')
    except (BridgeMediaError, BlobError, CollectionError, ValueError, KeyError) as error:
        code = getattr(error, 'code', None) or (str(error) if isinstance(error, ValueError) else 'BRIDGE_MEDIA_PROOF_INVALID')
        return BridgeMediaResult(issues=(BridgeMediaIssue(code),), candidate_count=count)
    client = RetainedCaptureClient(package=package, row_id=row_id, primary_capture=primary_capture,
        snapshot=snapshot, blob_store=blob_store, access_domain=access_domain,
        official_domains=official_domains, candidates=checked.assets, max_asset_bytes=max_asset_bytes)
    from .media_alias import VERSION as MEDIA_VERSION, validate_versions
    receipts = [r['body'] for r in snapshot.get('discovery', {}).get('consumptions', [])
                if r.get('captureId', r.get('identity')) == primary_capture['captureId']]
    for receipt in receipts: validate_versions(receipt)
    marked = [r for r in receipts if r.get('mediaAliasPolicyVersion') == MEDIA_VERSION
              and row_id in r.get('mediaAliasRowIds', [row_id])]
    alias_installed = any(p.get('mediaAliasBinding',{}).get('isAlias') and row_id in p.get('rowIds',[])
        for r in receipts for p in r.get('proposals',[])) or any(b.get('mediaAliasIsAlias')
        and row_id in b.get('rowIds',[]) for b in (snapshot.get('plans') or [{}])[-1].get('bindingsByProposalId',{}).values())
    prior_work = {e['workId'] for e in snapshot.get('discovery',{}).get('acquisitionEvents',[])
        if e['body'].get('state')=='USE_VALIDATED_PRIOR'}
    prior_bound = bool(primary_capture.get('validatedPrior')) or any(w['workId'] in prior_work
        and (row_id in w['body'].get('rowIds',[]) or any(b.get('rowId')==row_id and b.get('workId')==w['workId']
            for b in snapshot.get('bindings',[]))) and w['body'].get('materialClass') in {'IMAGE','PDF','HTML'} for w in snapshot['work'])
    if marked and (alias_installed or not prior_bound):
        return _capture_v2(client, checked, storage_root, max_assets_per_row, max_image_pixels)
    archive = SourceArchive(Path(storage_root) / 'media/merrill-runtime')
    off_host, page_files = _left_on_the_page(client, checked)
    captured, issues, entries = [], [], []
    for ordinal, candidate in enumerate(checked.assets):
        entry = {'ordinal': ordinal, 'kind': candidate.kind.value,
            'discoveryAddressSha256': digest(candidate.url),
            'httpAddressSha256': hashlib.sha256(candidate.url.encode('utf-8')).hexdigest(),
            **_candidate_references(client, candidate)}
        if ordinal >= max_assets_per_row:
            entries.append({**entry, 'disposition': 'SKIPPED', 'reasonCode': 'MAX_ASSETS_PER_ROW'})
            continue
        try:
            item = capture_asset(http=client, candidate=candidate, archive=archive)
            if item.validation.status is not AssetValidationStatus.VALID:
                raise BridgeMediaError(item.validation.review_reason or 'BRIDGE_MEDIA_BYTE_VALIDATION_FAILED')
            _image_check(item, max_image_pixels)
            captured.append(item)
            entries.append({**entry, 'disposition': 'CAPTURED', 'assetSha256': item.document.sha256})
        except (BridgeMediaError, BlobError, CollectionError, ArchiveIntegrityError, ValueError, KeyError) as error:
            code = getattr(error, 'code', None) or (str(error) if isinstance(error, ValueError) else 'BRIDGE_MEDIA_ARCHIVE_FAILED')
            issues.append(BridgeMediaIssue(code, candidate.url))
            entries.append({**entry, 'disposition': 'REFUSED', 'reasonCode': code})
    return BridgeMediaResult(tuple(captured), tuple(issues), candidate_count=count,
        skipped_count=max(0, len(checked.assets)-count), package_verified=True,
        candidate_correspondence={'entries': entries}, off_host=off_host, page_files=page_files)


def _hosts(index):
    return tuple((*key, n) for key, n in sorted(Counter((kind, host) for kind, host, _ in index.off_host).items()))


def _page_files(index, part, records):
    """Only a page collected under ADR 0069 reports what it shows and the item did not get."""
    if not index.by_place:
        return None
    from .photo_place import page_files
    return page_files(index.extraction, index.document.final_url, part, {record['url'] for record in records},
                      shown=index.shown, service=index.service_named)


def _left_on_the_page(client, checked):
    """The same reports for rows accounted by the older media route."""
    from .extraction_bridge import _page, MediaSourceIndex
    from .profiles import SITE_PARSERS
    if SITE_PARSERS.get(urlsplit(checked.source_document.final_url).hostname):
        return (), None
    material = next(m for m in client.package['content']['materials'] if m['captureId'] == client.primary['captureId'])
    document, extracted = _page(material, client.package, client.store, client.domain, client.domains, client.primary)
    index = MediaSourceIndex(document, extracted, client.domains)
    records = index.records(checked.requested_part_number)
    return _hosts(index), _page_files(index, checked.requested_part_number, records)


def _capture_v2(client, checked, storage_root, maximum, max_image_pixels):
    from .media_alias import (VERSION, CORRESPONDENCE, groups, seal_entry, inventory_summary)
    from .extraction_bridge import _page, MediaSourceIndex
    from .profiles import SITE_PARSERS
    try:
        if SITE_PARSERS.get(urlsplit(checked.source_document.final_url).hostname):
            raise BridgeMediaError('BRIDGE_MEDIA_ALIAS_PROFILE_UNSUPPORTED')
        row = next(r for r in client.package['content']['rows'] if r['rowId'] == client.row_id)
        material = next(m for m in client.package['content']['materials'] if m['captureId'] == client.primary['captureId'])
        document, extracted = _page(material, client.package, client.store, client.domain, client.domains, client.primary)
        index = MediaSourceIndex(document, extracted, client.domains)
        occurrences = index.records(row['partText'])
        if {x['url'] for x in occurrences} != {c.url for c in checked.assets}:
            raise BridgeMediaError('BRIDGE_MEDIA_SOURCE_OCCURRENCE_REQUIRED')
    except (BridgeMediaError, BlobError, CollectionError, ValueError, KeyError, TypeError) as error:
        return BridgeMediaResult(issues=(BridgeMediaIssue(getattr(error,'code',None) or str(error)),), package_verified=False)
    source_ref = {'packageRef': {k:client.package[k] for k in ('projectId','requestId','requestVersion','packageId','revision','fingerprint')},
        'captureId':client.primary['captureId'], 'captureSha256':digest(client.primary['response']),
        'extractionRef':client.primary['response']['extractionRef']}
    archive = SourceArchive(Path(storage_root) / 'media/merrill-runtime')
    attempts, items, candidates = {}, [], {c.url:c for c in checked.assets}
    for ordinal, candidate in enumerate(checked.assets):
        refs = _candidate_references(client, candidate)
        matched = client.matching_work(candidate)
        if len(matched) == 1:
            refs['workAddressSha256'] = matched[0]['body']['addressRef']['exactSha256']
        item = {'url':candidate.url, 'ordinal':ordinal, 'refs':refs, 'candidate':candidate}
        if refs.get('workId'):
            item['workId'] = refs['workId']
            item['admissionRevision'] = matched[0].get('planRevision', 2**63)
        try:
            # Validate each known representation before equating its bytes. This
            # also preserves an independently specific refusal within a URL key.
            value = capture_asset(http=client, candidate=candidate, archive=archive)
            if value.validation.status is not AssetValidationStatus.VALID:
                raise BridgeMediaError(value.validation.review_reason or 'BRIDGE_MEDIA_BYTE_VALIDATION_FAILED')
            _image_check(value, max_image_pixels)
            attempts[candidate.url] = value
            exact_work = refs.get('workAddressSha256')==digest(candidate.url)
            item.update(validTerminal=exact_work, captureId=refs.get('captureId',''))
            if exact_work: item['verifiedSha256']=value.document.sha256
        except (BridgeMediaError, BlobError, CollectionError, ArchiveIntegrityError, ValueError, KeyError) as error:
            code = getattr(error,'code',None) or str(error)
            attempts[candidate.url] = code
            # Missing alias work is not a separate refusal. A retained matched
            # representation failing validation remains an independent refusal.
            item['specificRefusal'] = bool(refs.get('captureId'))
        items.append(item)
    image_items = [i for i in items if i['candidate'].kind is AssetKind.IMAGE]
    grouped = groups(image_items)
    grouped.extend((i,[i],None) for i in items if i['candidate'].kind is not AssetKind.IMAGE)
    grouped.sort(key=lambda g: min(i['ordinal'] for i in g[1]))
    entries, captured, issues, binaries = [], [], [], {}
    source_by_url = {}
    for occurrence in occurrences: source_by_url.setdefault(occurrence['url'], []).append(occurrence)
    used = 0
    from .media_alias import image_key
    for number, (representative, members, _) in enumerate(grouped):
        # Stable retained captures/work outrank source-only candidates. Multiple
        # known byte conflicts were split by groups; unknowns never pick one.
        value = attempts[representative['url']]
        records = [o for member in members for o in source_by_url[member['url']]]
        first = next(o for o in records if o['url'] == representative['url'])
        records = [first] + [o for o in records if o is not first]
        refs = representative['refs']
        def base(o):
            return {'sourceOrdinal':o['sourceOrdinal'], 'locatorSha256':o['locatorSha256'],
                'sourceRef':source_ref, 'kind':o['kind'], 'discoveryAddressSha256':digest(o['url']),
                'httpAddressSha256':hashlib.sha256(o['url'].encode()).hexdigest(), **refs}
        entry = base(first)
        binary = None if isinstance(value, str) else (first['kind'], value.document.sha256)
        if binary in binaries and binary is not None:
            target = binaries[binary]
            entry.update(disposition='ALIAS_OF', aliasRelation='VERIFIED_BYTES', aliasKeyVersion=VERSION,
                aliasOf={'entryId':target['entryId'],'entrySha256':target['entrySha256']}, assetSha256=value.document.sha256)
            entry['verifiedBytesWorkRef'] = deepcopy(refs)
            entry.update({k:target[k] for k in ('workId','captureId','captureSha256','workAddressSha256') if k in target})
        elif used >= maximum:
            entry.update(disposition='SKIPPED', reasonCode='MAX_ASSETS_PER_ROW')
        elif isinstance(value, str):
            used += 1
            entry.update(disposition='REFUSED', reasonCode=value)
            issues.append(BridgeMediaIssue(value, representative['url']))
        else:
            used += 1
            entry.update(disposition='CAPTURED', assetSha256=value.document.sha256,
                assetSourceAddressSha256=digest(value.document.final_url))
            captured.append(value)
        entry = seal_entry(entry); entries.append(entry)
        if binary and entry['disposition']=='CAPTURED': binaries[binary]=entry
        target = binaries.get(binary, entry) if entry['disposition']=='ALIAS_OF' else entry
        for occurrence in records[1:]:
            alias = base(occurrence)
            if occurrence['kind']=='DOCUMENT' and isinstance(value,str):
                alias.update(disposition=entry['disposition'],reasonCode=entry['reasonCode'])
                if entry['disposition']=='REFUSED': issues.append(BridgeMediaIssue(entry['reasonCode'],occurrence['url']))
            else:
                relation = 'URL_VARIANT' if occurrence['kind']=='IMAGE' and image_key(occurrence['url'])==image_key(first['url']) and target is entry else 'VERIFIED_BYTES'
                alias.update(disposition='ALIAS_OF', aliasRelation=relation, aliasKeyVersion=VERSION,
                    aliasOf={'entryId':target['entryId'],'entrySha256':target['entrySha256']})
                if relation=='VERIFIED_BYTES':
                    alias.update(assetSha256=value.document.sha256,verifiedBytesWorkRef=deepcopy(refs))
                alias.update({k:target[k] for k in ('workId','captureId','captureSha256','workAddressSha256') if k in target})
            entries.append(seal_entry(alias))
    counts = inventory_summary(entries)
    payload = {'format':CORRESPONDENCE, 'mediaAliasPolicyVersion':VERSION, 'rowId':client.row_id,
               'sourceRef':source_ref, 'entries':entries, 'counts':counts}
    return BridgeMediaResult(tuple(captured), tuple(issues), candidate_count=counts['candidateCount'],
        skipped_count=counts['skippedCount'], package_verified=True, candidate_correspondence=payload,
        off_host=_hosts(index), page_files=_page_files(index, row['partText'], occurrences))


def _binding_sha256(args):
    package, primary = args['package'], args['primary_capture']
    row = next(r for r in package['content']['rows'] if r['rowId'] == args['row_id'])
    materials = [m for m in package['content']['materials'] if m['captureId'] in row['captureIds']]
    selected = next(m for m in materials if m['captureId'] == primary['captureId'])
    return digest({'packageRef': {k: package[k] for k in ('packageId', 'revision', 'fingerprint')},
        'rowId': args['row_id'], 'selectedPrimary': {'captureId': primary['captureId'],
            'responseRef': selected['responseRef'], 'responseSha256': digest(primary['response'])},
        'media': sorted([m for m in materials if m.get('materialClass') in {'IMAGE', 'PDF'}], key=lambda m: m['captureId']),
        'limits': {'maxAssetsPerRow': args.get('max_assets_per_row', 12),
            'maxAssetBytes': args.get('max_asset_bytes', MAX_BYTES), 'maxImagePixels': args.get('max_image_pixels', MAX_PIXELS)}})


def persist_bridge_media(connection, *, scope, candidate_id, source_capture_job_run_id,
        lease_token, **capture_args):
    """Persist through capture.persist_captured_asset in the caller's extraction transaction.

    Caller starts/finishes SOURCE_CAPTURE with existing stage helpers. A genuine
    current lease and RUNNING source job are mandatory even for an empty result.
    """
    job = None if scope.row_status != 'RUNNING' else connection.execute('''SELECT job.output FROM job_runs job
        JOIN adapter_row_runs row ON row.id=job.adapter_row_run_id
        JOIN adapter_runs run ON run.id=row.adapter_run_id
        WHERE job.id=%s AND job.project_id=%s AND job.product_row_id=%s
        AND job.adapter_run_id=%s AND job.adapter_row_run_id=%s AND job.project_context_version_id=%s
        AND job.stage_code='SOURCE_CAPTURE' AND job.status='RUNNING'
        AND row.status='RUNNING' AND row.lease_token=%s::uuid AND row.lease_expires_at>clock_timestamp()
        AND run.status='RUNNING' FOR UPDATE OF job,row''',
        (source_capture_job_run_id, scope.project_id, scope.product_row_id, scope.adapter_run_id,
         scope.adapter_row_run_id, scope.project_context_version_id, lease_token)).fetchone()
    if job is None:
        raise RuntimePersistenceError('BRIDGE_MEDIA_SOURCE_JOB_LEASE_REQUIRED')
    if (scope.project_id != capture_args['package']['projectId']
            or scope.part_number != capture_args['extraction'].requested_part_number):
        raise RuntimePersistenceError('BRIDGE_MEDIA_RUNTIME_SCOPE_MISMATCH')
    result = capture_bridge_media(**capture_args)
    if not result.package_verified:
        return result
    binding = _binding_sha256(capture_args)
    output = job[0] or {}
    if not isinstance(output, dict):
        raise RuntimePersistenceError('BRIDGE_MEDIA_JOB_OUTPUT_INVALID')
    previous = output.get('bridgeMediaBindingSha256')
    if previous is not None and previous != binding:
        raise RuntimePersistenceError('BRIDGE_MEDIA_IMMUTABLE_BINDING_CONFLICT')
    if previous is None:
        connection.execute('UPDATE job_runs SET output=%s WHERE id=%s',
            (Jsonb(output | {'bridgeMediaBindingSha256': binding}), source_capture_job_run_id))
    image_index, persisted = 0, []
    # Role proposal is the existing runtime algorithm; M04 must explicitly approve.
    for captured in result.captured:
        role = AssetRole.OTHER
        if captured.candidate.kind is AssetKind.IMAGE:
            if captured.candidate.provenance.method == AL_GALLERY_IMAGE_METHOD:
                role = AssetRole.GALLERY_IMAGE
            else:
                role = AssetRole.PRIMARY_IMAGE if image_index == 0 else AssetRole.GALLERY_IMAGE
                image_index += 1
        persisted.append(persist_captured_asset(connection, scope=scope, candidate_id=candidate_id,
            captured=captured, source_capture_job_run_id=source_capture_job_run_id,
            role=role, archive_store='media/merrill-runtime'))
    return replace(result, persisted=tuple(persisted), binding_sha256=binding)
