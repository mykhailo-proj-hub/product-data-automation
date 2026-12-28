"""One reserved HTTP hop -> retained bytes -> bounded HTML derivative.

The durable coordinator supplies current grants/claims and commits the returned
envelope under its fence. This layer never publishes, retries, redirects, grants
access, evaluates product facts or turns local file installation into SQL success.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import re
import time
from urllib.parse import urlsplit
from uuid import uuid4
import zlib

from .blobs import BlobRef, BlobStore
from .http_transport import DispatchPermit, SingleHopHttpTransport
from .html_extract import html_extract
from .item_data import MATERIAL as ITEM_DATA, body_ref, method_for, parse_item
from .material_extract import MATERIAL_CAPS, actual_cap, declared_cap, detect_type, inspect_material


class CaptureError(ValueError):
    pass


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf8')


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


@dataclass(frozen=True)
class CaptureContext:
    project_id: str
    request_id: str
    request_version: int
    request_fingerprint: str
    work_id: str
    assignment_generation: int
    access_domain: str
    collection_policy_ref: dict
    grant_ref: dict
    source_role_ref: dict | None = None
    language: str | None = None
    region: str | None = None

    def validate(self):
        for value in (self.project_id, self.request_id, self.work_id, self.access_domain):
            if not isinstance(value, str) or not 1 <= len(value) <= 256:
                raise CaptureError('Invalid capture identity')
        for value in (self.request_version, self.assignment_generation):
            if type(value) is not int or value < 1:
                raise CaptureError('Invalid capture version')
        if not isinstance(self.request_fingerprint, str) or not re.fullmatch('[0-9a-f]{64}', self.request_fingerprint):
            raise CaptureError('Invalid request fingerprint')
        for ref in (self.collection_policy_ref, self.grant_ref):
            if not isinstance(ref, dict) or not ref or len(canonical(ref)) > 16384:
                raise CaptureError('Bounded server policy and grant references required')
        for value in (self.language, self.region):
            if value is not None and (not isinstance(value, str) or len(value) > 128):
                raise CaptureError('Invalid representation context')
        if self.source_role_ref is not None and (not isinstance(self.source_role_ref, dict)
                                                or len(canonical(self.source_role_ref)) > 16384):
            raise CaptureError('Invalid source role reference')


def _json_blob(store, value, domain, cap):
    raw = canonical(value)
    if len(raw) > cap:
        raise CaptureError('Artifact exceeds its serialization limit')
    chunks = (raw[i:i+65536] for i in range(0, len(raw), 65536))
    return store.install(chunks, access_domain=domain, byte_limit=cap, completion=lambda: True).blob


def _address(store, url, domain, *, proposal=False):
    if not isinstance(url, str) or len(url) > (65536 if proposal else 16384):
        raise CaptureError('Invalid restricted address')
    # A bounded response header can exceed the address admission limit. Keep
    # that evidence while marking the proposal unusable; never lose its body.
    restricted = _json_blob(store, {'url': url}, domain, 512*1024 if proposal else 128*1024)
    # Preview does not claim that a heuristically redacted path/query is safe.
    # Exact significant parameters remain retrievable through authorized refs.
    origin, syntax = None, 'INVALID'
    try:
        if len(url) > 16384:
            raise ValueError('Address exceeds admission limit')
        parsed = urlsplit(url)
        if not parsed.scheme and not parsed.netloc:
            syntax = 'RELATIVE'
        elif parsed.scheme in ('https', 'http') and parsed.hostname:
            if parsed.username is None and parsed.password is None:
                host = parsed.hostname.encode('idna').decode('ascii')
                port = parsed.port
                if not any(ord(c) <= 32 or c in '/\\@' for c in host):
                    host = '['+host+']' if ':' in host else host
                    origin = f'{parsed.scheme}://{host}'+(f':{port}' if port else '')
                    syntax = 'ABSOLUTE'
    except (ValueError, UnicodeError):
        pass
    return {'origin': origin, 'syntaxStatus': syntax,
            'exactSha256': hashlib.sha256(url.encode()).hexdigest(), 'restrictedRef': restricted.to_payload()}


def _decode(store, raw_ref, domain, encoding, byte_limit):
    if encoding in ('', 'identity'):
        return (raw_ref, None) if raw_ref.size_bytes <= byte_limit else (None, 'DECODED_BODY_LIMIT_EXCEEDED')
    if encoding not in ('gzip', 'deflate'):
        return None, 'CONTENT_ENCODING_UNSUPPORTED'
    decoder = zlib.decompressobj(31 if encoding == 'gzip' else zlib.MAX_WBITS)
    state = {'complete': False}

    def chunks():
        emitted = 0
        ceiling = byte_limit
        prefix = bytearray()
        sniffed = False
        with store.open_verified(raw_ref, access_domain=domain, byte_limit=max(1, raw_ref.size_bytes)) as stream:
            while block := stream.read(65536):
                pending = block
                while pending:
                    remaining = ceiling - emitted
                    if remaining <= 0:
                        return
                    decoded = decoder.decompress(pending, min(65536 if sniffed else 4096-len(prefix), remaining))
                    pending = decoder.unconsumed_tail
                    emitted += len(decoded)
                    if not sniffed:
                        prefix.extend(decoded)
                        detected = detect_type(bytes(prefix))
                        if detected != 'UNKNOWN' or len(prefix) == 4096:
                            ceiling = min(ceiling, actual_cap(detected))
                            sniffed = True
                    if decoded:
                        yield decoded
                    if decoder.unused_data:
                        return  # Unsupported concatenation/trailing data is a gap.
            state['complete'] = decoder.eof and not decoder.unused_data and not decoder.unconsumed_tail

    decoded = store.install(chunks(), access_domain=domain, byte_limit=byte_limit,
                           completion=lambda: state['complete'], retain_partial=True)
    return decoded.blob, None if decoded.complete else 'DECOMPRESSION_INCOMPLETE_OR_LIMITED'


def _material_stream(response, *, cap, encoding, declared, state):
    """Sniff a bounded decoded prefix while preserving exact wire bytes.

    The inflater used for sniffing never emits more than 4096 bytes total.
    Actual material limits tighten both the live transport and later decoding.
    Unknown signatures use the conservative HTML ceiling after the prefix.
    """
    initial = declared_cap(declared)
    bound = min(cap, initial) if initial else cap
    state['effectiveEncodedByteLimit'] = bound
    response.constrain_byte_limit(bound)
    sniff = zlib.decompressobj(31 if encoding == 'gzip' else zlib.MAX_WBITS) if encoding in ('gzip', 'deflate') else None
    prefix = bytearray()
    decided = False
    for block in response.iter_bytes(4096):
        if not decided:
            if sniff:
                try:
                    prefix.extend(sniff.decompress(block, 4096-len(prefix)))
                except zlib.error:
                    decided = True
                    response.constrain_byte_limit(min(bound, MATERIAL_CAPS['HTML']))
            elif encoding in ('', 'identity'):
                prefix.extend(block[:4096-len(prefix)])
            else:
                decided = True
                response.constrain_byte_limit(min(bound, MATERIAL_CAPS['HTML']))
            detected = detect_type(bytes(prefix))
            state['detectedType'] = detected
            if detected == 'text/html' and re.search(br'(?:captcha|cf-chl-|challenge-platform|verify you are human|type=["\x27]password)', prefix, re.I):
                state['challengeDetected'] = True
            if detected != 'UNKNOWN' or len(prefix) == 4096 or response.transferred_bytes >= 4096:
                bound = min(bound, actual_cap(detected))
                response.constrain_byte_limit(bound)
                state['effectiveEncodedByteLimit'] = bound
                decided = True
        yield block


def collect_http_hop(permit: DispatchPermit, *, context: CaptureContext, store: BlobStore,
                     composition_ref: dict | str, transport: SingleHopHttpTransport | None = None,
                     headers: dict | None = None, decoded_byte_limit: int | None = None,
                     intended_material_class: str = 'HTML', material_context: dict | None = None, causal_policy=None):
    """Execute the same production transport path with optionally injected IO.

    Returned refs are installed files, not admitted captures or ready packages.
    SQL admission must still recheck all current claim/access/input fences.
    """
    from .html_causal_policy import VERSION as CAUSAL_VERSION
    if causal_policy is not None and causal_policy != CAUSAL_VERSION:
        raise CaptureError('Unsupported HTML causal policy')
    context.validate()
    if permit.grant_ref != digest(context.grant_ref):
        raise CaptureError('Permit and durable grant reference disagree')
    if not isinstance(intended_material_class, str) or intended_material_class not in MATERIAL_CAPS:
        raise CaptureError('Explicit supported material class required')
    if permit.method != method_for(intended_material_class):
        raise CaptureError('Request method does not belong to this material class')
    material_cap = MATERIAL_CAPS[intended_material_class]
    if decoded_byte_limit is None:
        decoded_byte_limit = material_cap
    if type(decoded_byte_limit) is not int or not 1 <= decoded_byte_limit <= material_cap:
        raise CaptureError('Finite material derivative limit required')
    if material_context is not None and (not isinstance(material_context, dict) or len(canonical(material_context)) > 256*1024):
        raise CaptureError('Invalid material source context')
    if intended_material_class in {'SITEMAP','CATALOG_JSON'} and (not material_context or not isinstance(material_context.get('sourceContext'), dict)
                                               or not material_context['sourceContext']):
        raise CaptureError('Sitemap requires retained robots/configuration source context')
    if not isinstance(composition_ref, (dict, str)) or len(canonical(composition_ref)) > 16384:
        raise CaptureError('Invalid extraction composition reference')
    started = time.monotonic()
    acquired_at = datetime.now(timezone.utc).isoformat()
    request_headers = {'user-agent': 'ProductMvpCollector', 'accept-encoding': 'identity', 'connection': 'close'}
    overrides = {}
    seen = set()
    for name, value in (headers or {}).items():
        if not isinstance(name, str) or not isinstance(value, str) or name.lower() in seen:
            raise CaptureError('Invalid or duplicate request header')
        seen.add(name.lower())
        request_headers[name.lower()] = value
        if name.lower() in ('connection','accept-encoding'):
            if value!=('close' if name.lower()=='connection' else 'identity'):
                raise CaptureError('Installed transport defaults cannot change')
        else:overrides[name.lower()] = value
    if len(canonical(request_headers)) > 65536:
        raise CaptureError('Request header metadata exceeds limit')
    header_ref = _json_blob(store, request_headers, context.access_domain, 128*1024)
    requested = _address(store, permit.url, context.access_domain)
    key = {'format': 'M02_ACQUISITION_KEY_V1', 'method': permit.method, 'requestedAddress': requested,
           'body': body_ref(permit.url, permit.item_site) if permit.method == 'POST' else {'kind': 'NONE'}, 'representationHeadersRef': header_ref.to_payload(),
           'language': context.language, 'region': context.region,
           'accessDomainHash': hashlib.sha256(context.access_domain.encode()).hexdigest(),
           'grantRef': context.grant_ref, 'collectionPolicyRef': context.collection_policy_ref,
           'transportCompositionRef': composition_ref}
    # Configured profile intention, independent of whether the safe final host applies it.
    if causal_policy is not None: key['causalPolicy'] = causal_policy
    acquisition_key = digest(key)
    raw = decoded = extraction_ref = None
    gaps = []
    with (transport or SingleHopHttpTransport()).open(permit, headers=overrides) as response:
        meta = response.metadata
        # Exact URLs and header values are private artifacts. Public envelopes
        # carry controlled references, including validators for later 304 use.
        final = _address(store, meta.actual_url, context.access_domain)
        response_headers = _json_blob(store, list(meta.headers), context.access_domain, 128*1024)
        location = _address(store, meta.exact_location, context.access_domain, proposal=True) if meta.exact_location else None
        if location and location['syntaxStatus'] == 'INVALID':
            gaps.append({'code': 'INVALID_REDIRECT_PROPOSAL', 'scope': 'REDIRECT'})
        absent = meta.body_absent_reason
        pairs = [(k.lower(), v) for k,v in meta.headers]
        def header(name):
            values = [v for k,v in pairs if k == name]
            return values[0] if len(values) == 1 else '' if not values else '[AMBIGUOUS]'
        content_type = header('content-type').lower()
        declared = content_type.split(';',1)[0].strip()
        encoding = header('content-encoding').lower().strip()
        stream_state = {'detectedType': 'UNKNOWN'}
        if not absent:
            raw = store.install(_material_stream(response, cap=min(material_cap, permit.byte_limit), encoding=encoding,
                                                 declared=declared, state=stream_state), access_domain=context.access_domain,
                                byte_limit=max(1, min(material_cap, permit.byte_limit)), completion=lambda: response.complete,
                                retain_partial=True)
            if not raw.complete:
                gaps.append({'code': raw.reason, 'scope': 'HTTP_BODY'})
                gaps.append({'code': 'MATERIAL_TRANSFER_LIMIT_OR_TRUNCATED', 'scope': 'MATERIAL'})
        capture = {'format': 'M02_HTTP_RESPONSE_V1', 'responseId': str(uuid4()),
            'projectId': context.project_id, 'requestId': context.request_id,
            'requestVersion': context.request_version, 'requestFingerprint': context.request_fingerprint,
            'workId': context.work_id, 'assignmentGeneration': context.assignment_generation,
            'attemptId': permit.attempt_id, 'reservationRef': permit.reservation_ref,
            'acquiredAt': acquired_at, 'acquisitionKey': acquisition_key, 'acquisitionIdentity': key,
            'method': permit.method, 'requestedAddress': requested, 'finalAddress': final,
            'status': meta.status, 'connectedIp': meta.connected_ip, 'responseHeadersRef': response_headers.to_payload(),
            'redirectProposal': location, 'redirectChain': [], 'grantRef': context.grant_ref,
            'sourceRoleRef': context.source_role_ref, 'bodyAbsentReason': absent,
            'rawBlob': raw.blob.to_payload() if raw else None, 'bodyComplete': raw.complete if raw else None,
            'transferredBytes': response.transferred_bytes, 'expandedBytes': 0,
            'validationRequired': meta.status == 304, 'gaps': gaps}
        capture.update(declaredType=declared, contentEncoding=encoding, intendedMaterialClass=intended_material_class,
                       materialStatus='BODY_ABSENT' if absent else 'BODY_INCOMPLETE', readComplete=False)
        capture.update(stream_state)
        if raw and not raw.complete:
            detected = stream_state['detectedType']
            if stream_state.get('challengeDetected'):
                gaps.append({'code': 'HTML_CHALLENGE_OR_LOGIN', 'scope': 'MATERIAL'})
            if ((intended_material_class == 'PDF' and detected not in ('UNKNOWN', 'application/pdf')) or
                (intended_material_class == 'IMAGE' and detected in ('text/html', 'application/pdf', 'application/xml', 'image/svg+xml'))):
                gaps.append({'code': 'MATERIAL_TYPE_MISMATCH', 'scope': 'MATERIAL'})
        if raw and raw.complete and 200 <= meta.status < 300:
            decoding_encoding = capture['contentEncoding']
            inspection_declared = declared
            if intended_material_class == 'SITEMAP' and decoding_encoding in ('', 'identity'):
                with store.open_verified(raw.blob, access_domain=context.access_domain,
                                         byte_limit=max(1, raw.blob.size_bytes)) as stream:
                    if stream.read(2) == b'\x1f\x8b':
                        decoding_encoding = 'gzip'
                        capture['sitemapContainerEncoding'] = 'gzip'
                        if declared in ('application/gzip', 'application/x-gzip'):
                            inspection_declared = 'application/xml'
            decoded, loss = _decode(store, raw.blob, context.access_domain,
                                    decoding_encoding, decoded_byte_limit)
            if decoded:
                capture['expandedBytes'] = decoded.size_bytes
                capture['decodedBlob'] = decoded.to_payload()
            if loss:
                gaps.append({'code': loss, 'scope': 'CONTENT_DECODING'})
                capture['materialStatus'] = 'DECODE_INCOMPLETE'
            if decoded and not loss:
                with store.open_verified(decoded, access_domain=context.access_domain, byte_limit=decoded_byte_limit) as stream:
                    body = stream.read(decoded_byte_limit + 1)
                detected = detect_type(body[:4096])
                # A more generous intended class cannot enlarge the actual
                # format's expanded byte ceiling.
                if len(body) > actual_cap(detected):
                    gaps.append({'code': 'ACTUAL_MATERIAL_DECODED_BYTE_LIMIT', 'scope': 'MATERIAL'})
                    capture.update(detectedType=detected, materialStatus='DECODED_LIMITED')
                    body = None
                inspected = inspect_material(body, intended_material_class, inspection_declared,
                    decoder_timeout_seconds=max(0, permit.deadline_monotonic - getattr(transport, 'monotonic', time.monotonic)())) if body is not None else None
                if inspected:
                    gaps.extend(inspected.pop('gaps'))
                    capture.update(inspected)
                if inspected and capture['materialStatus'] == 'ACQUIRED' and intended_material_class == 'HTML':
                    charset = re.search(r'charset\s*=\s*["\']?([^;\s"\']+)', content_type)
                    try:
                        extracted = html_extract(body, {'captureId': capture['responseId'], 'sha256': decoded.sha256,
                            'captureOriginalSha256': raw.blob.sha256, 'sourceUrl': meta.actual_url,
                            'declaredEncoding': charset.group(1) if charset else None}, composition_ref,
                            **({'causal_policy': causal_policy} if causal_policy is not None else {}))
                        extraction_ref = _json_blob(store, extracted, context.access_domain, 64*1024*1024)
                    except (ValueError, RecursionError):
                        gaps.append({'code': 'HTML_EXTRACTION_FAILED', 'scope': 'EXTRACTION'})
                elif inspected and capture['materialStatus'] == 'ACQUIRED' and intended_material_class == 'SITEMAP':
                    try:
                        from .sitemap import POLICY, parse_sitemap
                        extracted = parse_sitemap(body, sitemap_url=meta.actual_url,
                            part_terms=material_context.get('partTerms', ()), visited=material_context.get('visited', ()),
                            navigation_depth=material_context.get('navigationDepth', 0), limits=material_context.get('limits'),
                            policy_version=material_context.get('sitemapSelectionPolicyVersion', POLICY))
                        extracted.update(captureId=capture['responseId'], bodySha256=decoded.sha256,
                            captureOriginalSha256=raw.blob.sha256, sourceContext=material_context['sourceContext'],
                            compositionRef=composition_ref, linkProposals=extracted.pop('proposals'),
                            remainingUnknown=True)
                        extraction_ref = _json_blob(store, extracted, context.access_domain, 64*1024*1024)
                        capture['materialStatus'] = 'SITEMAP_PARSED' if extracted['parseComplete'] else 'SITEMAP_PARTIAL'
                    except (ValueError, RecursionError):
                        gaps.append({'code': 'SITEMAP_EXTRACTION_FAILED', 'scope': 'EXTRACTION'})
                elif inspected and capture['materialStatus'] == 'ACQUIRED' and intended_material_class == 'CATALOG_JSON':
                    try:
                        from .catalog import parse_catalog_page
                        extracted = parse_catalog_page(body, page_url=meta.actual_url,
                            feed_descriptor=material_context['descriptor'], page_number=material_context['pageNumber'],
                            source_context=material_context['sourceContext'], byte_limit=decoded_byte_limit)
                        extracted.update(captureId=capture['responseId'], captureOriginalSha256=raw.blob.sha256,
                            compositionRef=composition_ref)
                        extraction_ref = _json_blob(store, extracted, context.access_domain, 64*1024*1024)
                        capture['materialStatus'] = 'CATALOG_PARSED'
                    except (ValueError, RecursionError, KeyError):
                        gaps.append({'code': 'CATALOG_INCOMPLETE', 'scope': 'EXTRACTION'})
                        capture['materialStatus'] = 'CATALOG_PARTIAL'
                elif inspected and capture['materialStatus'] == 'ACQUIRED' and intended_material_class == ITEM_DATA:
                    try:
                        extracted = parse_item(body, url=meta.actual_url, site=permit.item_site)
                        extracted.update(captureId=capture['responseId'], captureOriginalSha256=raw.blob.sha256,
                            compositionRef=composition_ref)
                        extraction_ref = _json_blob(store, extracted, context.access_domain, 64*1024*1024)
                    except ValueError:
                        gaps.append({'code': 'ITEM_DATA_REJECTED', 'scope': 'EXTRACTION'})
                        capture['materialStatus'] = 'ITEM_DATA_REJECTED'
                elif intended_material_class == 'HTML':
                    gaps.append({'code': 'NON_HTML_REQUIRES_SEPARATE_READER', 'scope': 'EXTRACTION'})
        elif meta.status == 304:
            gaps.append({'code': 'PRIOR_REPRESENTATION_VALIDATION_REQUIRED', 'scope': 'CACHE_VALIDATION'})
        elif not 200 <= meta.status < 300:
            gaps.append({'code': 'HTTP_STATUS_REQUIRES_COORDINATOR_DECISION', 'scope': 'HTTP_STATUS'})
    capture['elapsedMilliseconds'] = max(0, int((time.monotonic()-started)*1000))
    capture['extractionRef'] = extraction_ref.to_payload() if extraction_ref else None
    artifact = _json_blob(store, capture, context.access_domain, 1024*1024)
    return {'format': 'M02_HTTP_HOP_RESULT_V1', 'response': capture, 'responseRef': artifact.to_payload(),
            'extractionRef': capture['extractionRef'], 'productionPackageEligible': False,
            'admissionRequired': True}
