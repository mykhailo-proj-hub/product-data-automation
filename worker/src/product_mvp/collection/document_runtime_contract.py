"""Inert, bounded document execution wire contracts (J250 design section 2).

All validators establish structure and supplied immutable lineage only. They do
not check current SQL grants/cache restrictions/restore state, release a permit,
observe a process stop, reserve/settle resources, or authorize publication.
In particular resourceReceipt.terminationReason is an untrusted measurement,
never isolation proof. Parent admission must resolve retained references and
repeat current eligibility checks under its existing authority locks.

Native owner API: validate_inventory_job/result, validate_document_job/result
(the existing V1 contracts), validate_document_child_context and
validate_document_completion. Integration API adds validate_document_authority,
validate_document_dispatch and validate_document_checkpoint. Builders below
construct envelopes around caller-supplied records/actual measurements; none
invent successful execution or resource counters. Returned values are frozen.

New nested schemas are deliberately small: content refs are {id,sha256}; policy
refs retain the existing ObjectRef schema. Deadlines retain the production
attemptDeadlineAt/attemptDeadlineMonotonicMilliseconds/hostBootId names. The
composition manifest embeds the existing installed-composition receipt, pinned
image/sandbox digests, explicit native models manifest and exact native options.
It contains no import name, command, host path, URL or credential. An installed
native adapter must compare its own measured identity before opening input.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from dataclasses import fields
from functools import wraps

from .document_model import (BINDING_KEYS, DocumentError, DocumentLimits,
    bounded_value, canonical_digest, contract, exact, freeze, integer, invalid,
    job_bindings, sequence, sha256, text, validate_blob_ref, validate_document_job,
    validate_retained_basis_ref)
from .document_extract import _validate_inventory, validate_document_result
from .document_plan import ROUTE_COSTS

AUTHORITY_VERSION = 'M02_DOCUMENT_AUTHORITY_V1'
INVENTORY_JOB_VERSION = 'M02_DOCUMENT_INVENTORY_JOB_V1'
INVENTORY_RESULT_VERSION = 'M02_DOCUMENT_INVENTORY_RESULT_V1'
DISPATCH_VERSION = 'M02_DOCUMENT_DISPATCH_V1'
CHILD_CONTEXT_VERSION = 'M02_DOCUMENT_CHILD_CONTEXT_V1'
COMPLETION_VERSION = 'M02_DOCUMENT_COMPLETION_V1'
CHECKPOINT_VERSION = 'M02_DOCUMENT_CHECKPOINT_V1'
COMPOSITION_VERSION = 'M02_DOCUMENT_COMPOSITION_MANIFEST_V1'
RESOURCE_RECEIPT_VERSION = 'M02_DOCUMENT_RESOURCE_RECEIPT_V1'
INPUT_FILE = '/input/document.pdf'
OUTPUT_DIRECTORY = '/work/output'
SERIALIZATION = 'M02_CANONICAL_JSON_V1'
MAX_CONTEXT_BYTES = 1024 * 1024
MAX_COMPLETION_BYTES = 8 * 1024 * 1024
MAX_BOOKMARKS = 1000
MAX_RESOURCE_ATTEMPTS = 100_000
MAX_RESOURCE_PAGE_NUMBER = DocumentLimits().max_page_count
OPERATIONS = {'DOCUMENT_INVENTORY': 'INVENTORY', 'DOCUMENT_PAGE': 'PAGE'}
NATIVE_CAPABILITIES = {'NATIVE_TEXT_V1': 'NATIVE', 'NATIVE_SIMPLE_TABLE_V1': 'LAYOUT'}
TELEMETRY_KEYS = {'elapsedMilliseconds', 'peakMemoryBytes', 'temporaryBytes',
    'digitalPageAttempts', 'heavyPageAttempts', 'ocrPageAttempts', 'terminationReason'}
DEADLINE_KEYS = {'attemptDeadlineAt', 'attemptDeadlineMonotonicMilliseconds', 'hostBootId'}
INVENTORY_JOB_KEYS = BINDING_KEYS | {'format', 'inputBlob', 'dependencyRefs', 'composition', 'limits'}
AUTHORITY_KEYS = {'format', 'projectId', 'requestId', 'requestVersion', 'requestFingerprint',
    'sourceWorkId', 'captureRef', 'inputBlob', 'access', 'materialUseRef', 'originalCapturedAt',
    'reuseBasis', 'restoreGeneration', 'executorProfileRef', 'documentCompositionRef', 'inputVerificationRef'}
DISPATCH_KEYS = {'format', 'kind', 'operation', 'projectId', 'dispatchId', 'requestId',
    'requestVersion', 'requestFingerprint', 'workId', 'attemptId', 'reservationId',
    'assignmentGeneration', 'workerIdentity', 'restoreGeneration', 'workDefinitionSha256',
    'planRevision', 'compatibilityDigest', 'authorityRef', 'job', 'jobSha256',
    'reservationRef', 'executorProfileRef', 'documentCompositionRef'} | DEADLINE_KEYS
CHECKPOINT_KEYS = {'format', 'checkpointId', 'dispatchRef', 'jobSha256', 'captureRef',
    'inputBlob', 'authorityRef', 'inventoryRef', 'pagePlanRef', 'physicalPage', 'route',
    'compositionRef', 'resultRef', 'dependencies', 'coverage', 'resourceSettlementRef'}


def _boundary(function):
    """Normalize errors from existing source/cache validators without hiding imports."""
    @wraps(function)
    @contract
    def checked(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except ValueError as error:
            if isinstance(error, DocumentError):
                raise
            invalid('Invalid retained document lineage.')
    return checked


@contract
def decode_document_json(raw, *, limits=None, maximum_bytes=MAX_COMPLETION_BYTES):
    """Parse bounded UTF-8 wire JSON, rejecting duplicate keys and nonfinite numbers.

    Decoding a value is not schema validation; call the typed validator next.
    Callers must bound their stream read before calling this function.
    """
    limits = DocumentLimits.from_value(limits)
    if not integer(maximum_bytes, 1, limits.max_output_bytes):
        invalid('Invalid wire byte ceiling.')
    if not isinstance(raw, (bytes, str)):
        invalid('Expected UTF-8 JSON bytes or text.')
    if len(raw) > maximum_bytes:
        invalid('Document wire byte ceiling exceeded.', 'DOCUMENT_OUTPUT_LIMIT')
    encoded = raw.encode('utf-8') if isinstance(raw, str) else raw
    if len(encoded) > maximum_bytes:
        invalid('Document wire byte ceiling exceeded.', 'DOCUMENT_OUTPUT_LIMIT')
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                invalid('Duplicate document JSON key.')
            result[key] = value
        return result
    def constant(_):
        invalid('Nonfinite document JSON number.')
    try:
        value = json.loads(encoded.decode('utf-8'), object_pairs_hook=pairs, parse_constant=constant)
    except (ValueError, UnicodeError, RecursionError):
        invalid('Malformed document JSON.')
    return freeze(bounded_value(value, limits))


@contract
def content_ref(identity, value):
    """Reference actual supplied immutable content, without retaining or trusting it."""
    if not text(identity, 512):
        invalid('Invalid content reference identity.')
    return freeze({'id': identity, 'sha256': canonical_digest(bounded_value(value))})


@contract
def authority_ref(authority):
    digest = canonical_digest(bounded_value(authority))
    return freeze({'id': digest, 'sha256': digest})


def _ref(value, identity='id'):
    exact(value, {identity, 'sha256'}, 'immutable reference')
    if not text(value[identity], 512) or not sha256(value['sha256']):
        invalid('Invalid immutable reference.')


def _policy_ref(value):
    exact(value, {'kind', 'id', 'version', 'sha256', 'serialization'}, 'policy reference')
    if (value['kind'] != 'EXECUTOR' or not text(value['id'], 128)
            or not integer(value['version'], 1) or not sha256(value['sha256'])
            or value['serialization'] != SERIALIZATION):
        invalid('Exact existing executor policy reference required.')


def _same(left, right, message):
    if canonical_digest(left) != canonical_digest(right):
        invalid(message, 'DOCUMENT_LINEAGE_MISMATCH')


def _utc(value):
    if not text(value, 64):
        invalid('An explicit bounded UTC timestamp is required.')
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        invalid('Invalid UTC timestamp.')
    if parsed.tzinfo is None or parsed.utcoffset() != timezone.utc.utcoffset(parsed):
        invalid('An explicit UTC timestamp is required.')
    return parsed


def _deadline(value):
    exact(value, DEADLINE_KEYS, 'original deadline')
    _utc(value['attemptDeadlineAt'])
    if (not integer(value['attemptDeadlineMonotonicMilliseconds'], 1)
            or not text(value['hostBootId'], 128)):
        invalid('Original monotonic deadline and host boot binding required.')


def _access(value):
    exact(value, {'read', 'archive', 'accessContextVersion'}, 'access context')
    if not text(value['accessContextVersion'], 128):
        invalid('Invalid access context identity.')
    for action in ('read', 'archive'):
        ref = exact(value[action], {'grantId', 'version', 'sha256', 'serialization',
            'originGroup', 'accessContextVersion'}, 'actual access grant reference')
        if (not text(ref['grantId'], 128) or not integer(ref['version'], 1)
                or not sha256(ref['sha256']) or ref['serialization'] != SERIALIZATION
                or not text(ref['originGroup'], 128)
                or ref['accessContextVersion'] != value['accessContextVersion']):
            invalid('Invalid actual access grant reference.')
    if value['read']['originGroup'] != value['archive']['originGroup']:
        invalid('READ and ARCHIVE origin groups disagree.')


@contract
def read_grant_ref(access):
    """Project actual READ version to document V1 revision; never a combined grant."""
    _access(access)
    ref = access['read']
    return freeze({'grantId': ref['grantId'], 'revision': ref['version'], 'sha256': ref['sha256']})


@contract
def validate_composition_manifest(value, composition=None):
    value = bounded_value(value)
    exact(value, {'format', 'id', 'version', 'capability', 'installedComposition',
        'imageSha256', 'sandboxPolicySha256', 'models', 'options'}, 'native composition manifest')
    if (value['format'] != COMPOSITION_VERSION or value['capability'] not in NATIVE_CAPABILITIES
            or not text(value['id'], 128) or not text(value['version'], 128)
            or not sha256(value['imageSha256']) or not sha256(value['sandboxPolicySha256'])):
        invalid('Unsupported native composition manifest.')
    installed = exact(value['installedComposition'], {'format', 'codeSha256',
        'dependenciesSha256', 'sourceCount'}, 'installed composition')
    if (installed['format'] != 'M02_INSTALLED_COMPOSITION_V1'
            or not sha256(installed['codeSha256']) or not sha256(installed['dependenciesSha256'])
            or not integer(installed['sourceCount'], 1, 4096)):
        invalid('Exact installed code and distribution identity required.')
    models = exact(value['models'], {'format', 'models'}, 'native models manifest')
    if models['format'] != 'M02_DOCUMENT_MODELS_V1' or models['models'] != []:
        invalid('Native composition requires an explicit empty-model manifest.')
    options = exact(value['options'], {'format', 'method', 'languages', 'device', 'threads'}, 'native options')
    expected_method = {'NATIVE_TEXT_V1': 'NATIVE_TEXT', 'NATIVE_SIMPLE_TABLE_V1': 'NATIVE_SIMPLE_TABLE'}[value['capability']]
    langs = sequence(options['languages'], 16, 'native languages')
    if (options['format'] != 'M02_NATIVE_DOCUMENT_OPTIONS_V1' or options['method'] != expected_method
            or not langs or any(not text(lang, 32) for lang in langs) or len(set(langs)) != len(langs)
            or options['device'] != 'cpu' or not integer(options['threads'], 1, 64)):
        invalid('Invalid exact native options.')
    if composition is not None:
        _same(composition, composition_from_manifest(value), 'Composition is not the manifest projection.')
    return freeze(value)


@contract
def composition_from_manifest(manifest):
    """Map retained native manifest to the unchanged document V1 composition."""
    manifest = validate_composition_manifest(manifest)
    options = manifest['options']
    return freeze({'id': manifest['id'], 'version': manifest['version'],
        'sha256': canonical_digest(manifest), 'modelsSha256': canonical_digest(manifest['models']),
        'optionsSha256': canonical_digest(options), 'languages': options['languages'],
        'device': options['device'], 'threads': options['threads']})


@contract
def validate_inventory_job(value, limits=None):
    """Structural operation, with no physical page, route or content permission."""
    installation = DocumentLimits.from_value(limits)
    value = bounded_value(value, installation)
    retained = 'retainedBasisRef' in value
    exact(value, INVENTORY_JOB_KEYS | ({'retainedBasisRef'} if retained else set()), 'inventory job')
    if value['format'] != INVENTORY_JOB_VERSION:
        invalid('Unsupported inventory job version.')
    # The existing V1 validator requires physicalPages. Keep these same common
    # field rules here rather than inventing a page or widening the V1 contract.
    for key in ('projectId', 'requestId', 'workId', 'attemptId', 'restoreGeneration', 'reservationId'):
        if not text(value[key], 128):
            invalid('Invalid inventory job identity.')
    for key in ('requestVersion', 'assignmentGeneration'):
        if not integer(value[key], 1):
            invalid('Invalid inventory job revision.')
    for key in ('requestFingerprint', 'planCompatibilitySha256'):
        if not sha256(value[key]):
            invalid('Invalid inventory job binding digest.')
    if retained:
        validate_retained_basis_ref(value['retainedBasisRef'])
        if value['grantRef'] is not None:
            invalid('Retained inventory requires JSON null grantRef.')
    else:
        grant = exact(value['grantRef'], {'grantId', 'revision', 'sha256'}, 'READ projection')
        if not text(grant['grantId']) or not integer(grant['revision'], 1) or not sha256(grant['sha256']):
            invalid('Invalid inventory READ projection.')
    _ref(value['captureRef'], 'captureId')
    effective = DocumentLimits.from_value(value['limits'])
    if any(getattr(effective, field.name) > getattr(installation, field.name) for field in fields(effective)):
        invalid('Inventory limits cannot exceed installation limits.')
    validate_blob_ref(value['inputBlob'], effective.max_input_bytes)
    if not value['inputBlob']['sizeBytes']:
        invalid('Inventory input cannot be empty.')
    for ref in sequence(value['dependencyRefs'], 1000, 'inventory dependencies'):
        exact(ref, {'kind', 'id', 'sha256'}, 'dependency reference')
        if not text(ref['kind'], 64) or not text(ref['id']) or not sha256(ref['sha256']):
            invalid('Invalid inventory dependency.')
    comp = exact(value['composition'], {'id', 'version', 'sha256', 'modelsSha256',
        'optionsSha256', 'languages', 'device', 'threads'}, 'document composition')
    langs = sequence(comp['languages'], 16, 'composition languages')
    if (not text(comp['id']) or not text(comp['version'], 128) or not text(comp['device'], 64)
            or not integer(comp['threads'], 1, 64) or not langs
            or any(not text(lang, 32) for lang in langs) or len(set(langs)) != len(langs)
            or any(not sha256(comp[key]) for key in ('sha256', 'modelsSha256', 'optionsSha256'))):
        invalid('Exact inventory composition required.')
    return freeze(value)


def _job(value, limits=None):
    if not isinstance(value, dict):
        invalid('Expected document job object.')
    if value.get('format') == INVENTORY_JOB_VERSION:
        return validate_inventory_job(value, limits)
    return validate_document_job(value, limits)


def _telemetry(value, limits, *, inventory=False, bounded=True):
    exact(value, TELEMETRY_KEYS, 'actual telemetry')
    maxima = {'elapsedMilliseconds': limits.max_elapsed_milliseconds,
        'peakMemoryBytes': limits.max_memory_bytes, 'temporaryBytes': limits.max_temporary_bytes}
    for key in TELEMETRY_KEYS - {'terminationReason'}:
        if not integer(value[key], 0, maxima.get(key, limits.max_pages) if bounded else 2**63-1):
            invalid('Invalid measured resource telemetry; no clamping is allowed.')
    if value['terminationReason'] is not None and not text(value['terminationReason'], 128):
        invalid('Invalid measured termination reason.')
    if inventory and any(value[key] != 0 for key in ('digitalPageAttempts', 'heavyPageAttempts', 'ocrPageAttempts')):
        invalid('Structural inventory cannot consume or claim content page attempts.')


@contract
def inventory_allows_page_work(inventory):
    """Structural prerequisites for addressed pages, not a page-map/admission proof.

    A partial/unknown tree does not disqualify a verified explicit physical page.
    Repair needs retained diagnostics; neither that text nor this boolean proves
    the repair/page mapping. Parent must verify the actual original page/input
    mapping and current authority before work. Unknown total stays unknown.
    """
    inventory = bounded_value(inventory)
    _validate_inventory(inventory, DocumentLimits())
    return (inventory['scope'] == 'STRUCTURE_ONLY'
        and inventory['byteComplete'] and inventory['actualType'] == 'PDF'
        and not inventory['encrypted'] and (not inventory['repaired'] or bool(inventory['diagnostics'])))


@contract
def validate_inventory_result(value, job, limits=None):
    job = validate_inventory_job(job, limits)
    limits = DocumentLimits.from_value(job['limits'])
    value = bounded_value(value, limits)
    exact(value, {'format', 'jobSha256', 'bindings', 'composition', 'inventory',
        'bookmarks', 'telemetry', 'executionOutcome'}, 'inventory result')
    if value['format'] != INVENTORY_RESULT_VERSION:
        invalid('Unsupported inventory result version.')
    _same(value['jobSha256'], canonical_digest(job), 'Inventory job digest mismatch.')
    _same(value['bindings'], job_bindings(job), 'Inventory bindings mismatch.')
    _same(value['composition'], job['composition'], 'Inventory composition mismatch.')
    inv = value['inventory']
    _validate_inventory(inv, limits)
    if inv['scope'] != 'STRUCTURE_ONLY':
        invalid('Inventory operation cannot examine content streams.')
    for bookmark in sequence(value['bookmarks'], MAX_BOOKMARKS, 'bookmarks'):
        exact(bookmark, {'physicalPage', 'title', 'objectRef'}, 'structural bookmark')
        maximum = inv['pageCount'] or limits.max_page_count
        if (bookmark['physicalPage'] is not None and not integer(bookmark['physicalPage'], 1, maximum)
                or not text(bookmark['title'], 2000, empty=True) or not text(bookmark['objectRef'], 512)):
            invalid('Invalid bounded structural bookmark.')
    _telemetry(value['telemetry'], limits, inventory=True)
    if value['executionOutcome'] not in {'SUCCESS', 'PARTIAL', 'FAILED', 'CANCELLED'}:
        invalid('Invalid inventory execution outcome.')
    if value['executionOutcome'] == 'SUCCESS' and (not inventory_allows_page_work(inv)
            or inv['pageCountState'] != 'KNOWN'
            or value['telemetry']['terminationReason'] is not None):
        invalid('Unusable or interrupted inventory cannot silently unlock page work.')
    return freeze(value)


@contract
def build_inventory_result(job, *, inventory, bookmarks, telemetry, execution_outcome):
    """Envelope supplied structural observations and measured counters; no defaults."""
    job = validate_inventory_job(job)
    return validate_inventory_result({'format': INVENTORY_RESULT_VERSION,
        'jobSha256': canonical_digest(job), 'bindings': job_bindings(job),
        'composition': job['composition'], 'inventory': inventory, 'bookmarks': bookmarks,
        'telemetry': telemetry, 'executionOutcome': execution_outcome}, job)


def _authority_shape(value, limits=None):
    limits = DocumentLimits.from_value(limits)
    value = bounded_value(value, limits)
    exact(value, AUTHORITY_KEYS, 'retained document authority')
    if value['format'] != AUTHORITY_VERSION:
        invalid('Unsupported document authority version.')
    for key in ('projectId', 'requestId', 'sourceWorkId', 'restoreGeneration'):
        if not text(value[key], 128):
            invalid('Invalid document authority identity.')
    if not integer(value['requestVersion'], 1) or not sha256(value['requestFingerprint']):
        invalid('Invalid authority request binding.')
    _ref(value['captureRef'], 'captureId')
    validate_blob_ref(value['inputBlob'], limits.max_input_bytes)
    if value['inputBlob']['sizeBytes'] == 0:
        invalid('Empty document input is not admitted.')
    if isinstance(value['reuseBasis'], dict) and value['reuseBasis'].get('kind') == 'RETAINED_PROCESSING':
        validate_retained_basis_ref(value['reuseBasis'])
        if value['access'] is not None or value['materialUseRef'] is not None:
            invalid('Retained PROCESS authority cannot contain HTTP access or material use.')
    else:
        _access(value['access'])
    _utc(value['originalCapturedAt'])
    _policy_ref(value['executorProfileRef'])
    for key in ('documentCompositionRef', 'inputVerificationRef'):
        _ref(value[key])
    basis = value['reuseBasis']
    if not isinstance(basis, dict):
        invalid('Explicit acquisition/reuse discriminant required.')
    if basis.get('kind') == 'RETAINED_PROCESSING':
        validate_retained_basis_ref(basis)
    elif basis.get('kind') == 'CURRENT_ACQUISITION':
        exact(basis, {'kind'}, 'current acquisition basis')
        if value['materialUseRef'] is not None:
            invalid('Current acquisition must not invent a material use.')
    elif basis.get('kind') == 'VALIDATED_PRIOR':
        exact(basis, {'kind', 'representationKey', 'cachePolicyProof',
            'restrictionRef', 'reuseObservationSequence'}, 'validated prior basis')
        _ref(value['materialUseRef'], 'useId')
        if not integer(basis['reuseObservationSequence'], 1):
            invalid('Accepted ordered reuse observation required.')
        # Preserve the checked-in representation/cache proof fields verbatim.
        key = exact(basis['representationKey'], {'format', 'keySha256', 'projectId',
            'accessScopeRef', 'exactAddressSha256', 'method', 'bodySha256', 'language',
            'region', 'varyRequestValues'}, 'existing representation key')
        if (key['format'] != 'M02_REPRESENTATION_KEY_V1' or key['projectId'] != value['projectId']
                or key['method'] != 'GET' or key['bodySha256'] is not None
                or not sha256(key['exactAddressSha256']) or not sha256(key['keySha256'])):
            invalid('Invalid original representation identity.')
        _same(key['accessScopeRef'], value['access'], 'Reuse cannot change access partitions.')
        _same(key['keySha256'], canonical_digest({k: v for k, v in key.items() if k != 'keySha256'}),
              'Representation digest mismatch.')
        for field in ('language', 'region'):
            if key[field] is not None and not text(key[field], 2048, empty=True):
                invalid('Invalid representation context.')
        vary = key['varyRequestValues']
        if (not isinstance(vary, dict) or len(vary) > 64 or any(
                not re.fullmatch(r"[!#$%&'*+.^_`|~0-9a-z-]+", name)
                or not text(raw, 16384, empty=True) for name, raw in vary.items())
                or any(name in vary for name in ('if-match', 'if-none-match', 'if-modified-since',
                    'if-unmodified-since', 'if-range'))):
            invalid('Invalid exact Vary request values.')
        proof = exact(basis['cachePolicyProof'], {'format', 'projectId', 'priorCaptureRef',
            'representationKeySha256', 'priorObservationSequence', 'asOfObservationSequence',
            'legacyCaptureCutoff', 'restrictionRef'}, 'existing cache policy proof')
        if (proof['format'] != 'M02_CACHE_REUSE_POLICY_CHECK_V1'
                or proof['projectId'] != value['projectId']
                or proof['representationKeySha256'] != key['keySha256']
                or not integer(proof['priorObservationSequence'], 1)
                or not integer(proof['legacyCaptureCutoff'])
                or proof['priorObservationSequence'] <= proof['legacyCaptureCutoff']
                or proof['asOfObservationSequence'] != basis['reuseObservationSequence']
                or type(proof['asOfObservationSequence']) is not int
                or proof['asOfObservationSequence'] <= proof['priorObservationSequence']):
            invalid('Invalid source-bound ordered cache proof.')
        _same(proof['priorCaptureRef'], value['captureRef'], 'Cache proof substituted original capture.')
        _same(proof['restrictionRef'], basis['restrictionRef'], 'Cache restriction reference mismatch.')
        if basis['restrictionRef'] is not None:
            _ref(basis['restrictionRef'], 'restrictionId')
    else:
        invalid('Unknown document reuse basis.')
    return freeze(value)


def _job_authority(job, authority):
    for key in ('projectId', 'requestId', 'requestVersion', 'requestFingerprint', 'restoreGeneration',
                'captureRef', 'inputBlob'):
        _same(job[key], authority[key], 'Document job/authority binding mismatch: ' + key)
    if authority['reuseBasis']['kind'] == 'RETAINED_PROCESSING':
        if job['grantRef'] is not None:
            invalid('Retained PROCESS job cannot carry HTTP grants.')
        _same(job.get('retainedBasisRef'), authority['reuseBasis'], 'Retained PROCESS job basis mismatch.')
    else:
        if 'retainedBasisRef' in job:
            invalid('HTTP document job cannot carry retained PROCESS basis.')
        _same(job['grantRef'], read_grant_ref(authority['access']), 'Job must project the actual READ reference.')
    expected = authority_ref(authority)
    refs = [ref for ref in job['dependencyRefs'] if ref['kind'] == 'DOCUMENT_AUTHORITY']
    if len(refs) != 1:
        invalid('Exactly one DOCUMENT_AUTHORITY dependency is required.')
    _same(refs[0], {'kind': 'DOCUMENT_AUTHORITY', **expected}, 'Job authority dependency mismatch.')
    _same(authority['documentCompositionRef'], {'id': job['composition']['id'],
        'sha256': job['composition']['sha256']}, 'Authority composition mismatch.')


@_boundary
def validate_document_authority(body, *, job, capture, material_use, grant_bodies,
                                restriction=None, retained_basis=None, limits=None):
    """Validate retained closure; caller supplies original capture and actual grants.

    capture is the existing M02_HTTP_RESPONSE_V1 body; material_use is its
    M02_MATERIAL_USE_V1 body or None; grant_bodies is {read,archive}. These are
    parent-only values. No clock/current-head assertion is made here. Existing
    source/cache validators validate historical syntax and ordered proof only.
    inputVerificationRef still needs a retained verifier receipt resolved by
    integration; the contract does not reread a file or certify its bytes.
    """
    from .sources import validate_grant
    from .cache_policy import require_reuse_policy
    body = _authority_shape(body, limits)
    job = _job(job, limits)
    _job_authority(job, body)
    capture = bounded_value(capture)
    if (capture.get('format') != 'M02_HTTP_RESPONSE_V1'
            or capture.get('responseId') != body['captureRef']['captureId']
            or capture.get('projectId') != body['projectId']
            or canonical_digest(capture) != body['captureRef']['sha256']
            or (capture.get('decodedBlob') or capture.get('rawBlob')) != bounded_value(body['inputBlob'])
            or capture.get('bodyComplete') is not True
            or capture.get('detectedType') != 'application/pdf'
            or capture.get('acquiredAt') != body['originalCapturedAt']):
        invalid('Authority must preserve original complete PDF capture/input/time.')
    if body['reuseBasis']['kind'] == 'RETAINED_PROCESSING':
        basis = bounded_value(retained_basis)
        if (not isinstance(basis, dict) or basis.get('format') != 'M02_RETAINED_DOCUMENT_INPUT_BASIS_V1'
                or material_use is not None or restriction is not None or grant_bodies is not None
                or capture.get('status') != 200 or capture.get('method') != 'GET'
                or capture.get('rawBlob') != body['inputBlob']
                or capture.get('decodedBlob') not in (None, body['inputBlob'])):
            invalid('Retained PROCESS requires its exact retained basis and original raw PDF.')
        _same(retained_basis_ref(basis), body['reuseBasis'], 'Retained PROCESS basis body mismatch.')
        expected = {'projectId': body['projectId'], 'requestId': body['requestId'],
            'requestVersion': body['requestVersion'], 'sourceWorkId': body['sourceWorkId'],
            'captureId': body['captureRef']['captureId'], 'captureSha256': body['captureRef']['sha256'],
            'blobSha256': body['inputBlob']['sha256'], 'inputVerificationRef': body['inputVerificationRef']}
        for key, expected_value in expected.items():
            _same(basis.get(key), expected_value, 'Retained PROCESS basis lineage mismatch: ' + key)
        member = basis.get('captureRef')
        if not isinstance(member, dict):
            invalid('Exact original retained member required.')
        for key, expected_value in {'requestId': capture.get('requestId'),
                'requestVersion': capture.get('requestVersion'),
                'captureId': body['captureRef']['captureId'], 'captureSha256': body['captureRef']['sha256'],
                'blobSha256': body['inputBlob']['sha256']}.items():
            _same(member.get(key), expected_value, 'Retained original member mismatch: ' + key)
        return body
    if retained_basis is not None:
        invalid('HTTP authority cannot contain a retained PROCESS basis.')
    _same(capture.get('grantRef'), body['access'], 'Original bytes cannot cross access partitions.')
    exact(grant_bodies, {'read', 'archive'}, 'retained grant bodies')
    bodies = {}
    for action in ('read', 'archive'):
        grant = validate_grant(bounded_value(grant_bodies[action]))
        ref = body['access'][action]
        if (grant['grantId'] != ref['grantId'] or grant['version'] != ref['version']
                or canonical_digest(grant) != ref['sha256']
                or grant['originGroup'] != ref['originGroup']
                or grant['accessContextVersion'] != ref['accessContextVersion']
                or action.upper() not in grant['actions'] or 'PDF' not in grant['materialTypes']):
            invalid('Retained grant body/hash/action does not match its actual reference.')
        bodies[action] = grant
    # READ and ARCHIVE can legitimately have different path/purpose/material
    # sets. Keep each complete body and require the same source identity; exact
    # target/purpose/action admission is performed by the parent's _access.
    for key in ('manufacturer', 'origin', 'originGroup', 'accessContextVersion'):
        _same(bodies['read'][key], bodies['archive'][key], 'Retained source/purpose/material scope mismatch.')
    if body['reuseBasis']['kind'] == 'CURRENT_ACQUISITION':
        if material_use is not None or restriction is not None:
            invalid('Current acquisition cannot invent prior-use/cache records.')
        for key in ('requestId', 'requestVersion', 'requestFingerprint'):
            _same(capture.get(key), body[key], 'Current acquisition request mismatch.')
        _same(capture.get('workId'), body['sourceWorkId'], 'Current acquisition source work mismatch.')
    else:
        basis = body['reuseBasis']
        use = bounded_value(material_use)
        exact(use, {'format', 'workId', 'decision', 'dispatchId', 'reuseObservationSequence',
            'cachePolicyProof'}, 'existing admitted material use')
        if (use['format'] != 'M02_MATERIAL_USE_V1' or not text(use['dispatchId'], 128)
                or use['workId'] != body['sourceWorkId']
                or use['reuseObservationSequence'] != basis['reuseObservationSequence']
                or type(use['reuseObservationSequence']) is not int
                or body['materialUseRef'] != {'useId': canonical_digest(use), 'sha256': canonical_digest(use)}):
            invalid('Material use identity/order/source mismatch.')
        decision = exact(use['decision'], {'format', 'representationKeySha256', 'disposition',
            'code', 'priorCaptureRef', 'verifiedBytesRef', 'validationRef', 'acquiredAt',
            'currentGrantRefs', 'newBody', 'freshness'}, 'existing validated-prior decision')
        if (decision['format'] != 'M02_FRESHNESS_DECISION_V1'
                or decision['disposition'] != 'USE_VALIDATED_PRIOR'
                or decision['code'] != 'HTTP_304_VALIDATION' or decision['freshness'] != 'NETWORK_VALIDATED'
                or decision['newBody'] is not False or decision['acquiredAt'] != body['originalCapturedAt']
                or decision['representationKeySha256'] != basis['representationKey']['keySha256']):
            invalid('Document reuse requires the actual admitted validated-prior decision.')
        _ref(decision['validationRef'], 'validationId')
        _same(decision['priorCaptureRef'], body['captureRef'], 'Reuse changed original acquisition.')
        _same(decision['verifiedBytesRef'], body['inputBlob'], 'Reuse changed original input.')
        _same(decision['currentGrantRefs'], [body['access']], 'Reuse changed actual access context.')
        _same(use['cachePolicyProof'], basis['cachePolicyProof'], 'Reuse cache proof mismatch.')
        require_reuse_policy(bounded_value(basis['cachePolicyProof']), bounded_value(body['captureRef']),
            bounded_value(basis['representationKey']), accepted_sequence=basis['reuseObservationSequence'],
            restriction=restriction)
    return body


@contract
def retained_basis_ref(body):
    body = bounded_value(body)
    if not isinstance(body, dict) or body.get('format') != 'M02_RETAINED_DOCUMENT_INPUT_BASIS_V1':
        invalid('Actual retained document input basis required.')
    return freeze(validate_retained_basis_ref({'kind': 'RETAINED_PROCESSING',
        'inputId': body.get('inputId'), 'sha256': canonical_digest(body)}))


@contract
def bind_document_authority(job, authority):
    """Add one digest dependency to an otherwise valid job; never checks current access.

    Build the authority from the original capture/access/use, then call this
    function, then validate_document_authority with all retained parent records.
    This order avoids any job/authority digest cycle.
    """
    authority = _authority_shape(authority)
    job = bounded_value(_job(job))
    if any(ref['kind'] == 'DOCUMENT_AUTHORITY' for ref in job['dependencyRefs']):
        invalid('Authority dependency already present; do not silently replace it.')
    job['dependencyRefs'].append({'kind': 'DOCUMENT_AUTHORITY', **authority_ref(authority)})
    job = _job(job)
    _job_authority(job, authority)
    return job


@contract
def validate_document_dispatch(value, *, authority, composition, limits=None):
    authority = _authority_shape(authority, limits)
    value = bounded_value(value, limits)
    exact(value, DISPATCH_KEYS, 'typed document dispatch')
    if value['format'] != DISPATCH_VERSION or value['kind'] != 'DOCUMENT' or value['operation'] not in OPERATIONS:
        invalid('Unknown document dispatch kind/operation.')
    job = _job(value['job'], limits)
    expected_operation = 'DOCUMENT_INVENTORY' if job['format'] == INVENTORY_JOB_VERSION else 'DOCUMENT_PAGE'
    if value['operation'] != expected_operation:
        invalid('Typed operation and job kind disagree.')
    _job_authority(job, authority)
    for key in ('projectId', 'requestId', 'requestVersion', 'requestFingerprint', 'workId',
                'attemptId', 'reservationId', 'assignmentGeneration', 'restoreGeneration'):
        _same(value[key], job[key], 'Dispatch/job binding mismatch: ' + key)
    for key in ('dispatchId', 'workerIdentity'):
        if not text(value[key], 128):
            invalid('Invalid dispatch identity.')
    if (not sha256(value['workDefinitionSha256']) or not integer(value['planRevision'], 1)
            or value['compatibilityDigest'] != job['planCompatibilitySha256']):
        invalid('Invalid work definition/plan compatibility binding.')
    _same(value['jobSha256'], canonical_digest(job), 'Dispatch job digest mismatch.')
    _same(value['authorityRef'], authority_ref(authority), 'Dispatch authority mismatch.')
    _ref(value['reservationRef'])
    if value['reservationRef']['id'] != job['reservationId']:
        invalid('Reservation identity mismatch.')
    for key in ('executorProfileRef', 'documentCompositionRef'):
        _same(value[key], authority[key], 'Dispatch authority reference mismatch: ' + key)
    _deadline({key: value[key] for key in DEADLINE_KEYS})
    manifest = validate_composition_manifest(composition, job['composition'])
    if expected_operation == 'DOCUMENT_PAGE':
        if len(job['physicalPages']) != 1:
            invalid('Initial durable page unit is exactly one original physical page.')
        if job['route'] != NATIVE_CAPABILITIES[manifest['capability']]:
            invalid('Native text/table capability must use its exact NATIVE/LAYOUT route.')
    return freeze(value)


@contract
def dispatch_ref(dispatch):
    return freeze({'dispatchId': dispatch['dispatchId'], 'sha256': canonical_digest(dispatch)})


@contract
def build_document_dispatch(job, *, authority, composition, dispatch_id, worker_identity,
                            work_definition_sha256, plan_revision, reservation_ref, deadline):
    """Example production envelope from supplied durable IDs/reservation/deadline.

    This creates no reservation/dispatch/run in SQL and releases no permit.
    Durable insertion, profile activation and current inventory/input eligibility
    must precede actual child execution in the integration owner.
    """
    job = _job(job)
    _deadline(deadline)
    keys = ('projectId', 'requestId', 'requestVersion', 'requestFingerprint', 'workId',
            'attemptId', 'reservationId', 'assignmentGeneration', 'restoreGeneration')
    return validate_document_dispatch({'format': DISPATCH_VERSION, 'kind': 'DOCUMENT',
        'operation': 'DOCUMENT_INVENTORY' if job['format'] == INVENTORY_JOB_VERSION else 'DOCUMENT_PAGE',
        **{key: job[key] for key in keys}, 'dispatchId': dispatch_id, 'workerIdentity': worker_identity,
        'workDefinitionSha256': work_definition_sha256, 'planRevision': plan_revision,
        'compatibilityDigest': job['planCompatibilitySha256'], 'authorityRef': authority_ref(authority),
        'job': job, 'jobSha256': canonical_digest(job), 'reservationRef': reservation_ref,
        'executorProfileRef': authority['executorProfileRef'],
        'documentCompositionRef': authority['documentCompositionRef'], **deadline},
        authority=authority, composition=composition)


@contract
def child_authority_binding(authority):
    authority = _authority_shape(authority)
    if authority['reuseBasis']['kind'] == 'RETAINED_PROCESSING':
        return freeze({'authorityRef': authority_ref(authority),
            'retainedBasisRef': authority['reuseBasis']})
    return freeze({'authorityRef': authority_ref(authority),
        'accessContextSha256': canonical_digest(authority['access']),
        **authority['access'], 'materialUseRef': authority['materialUseRef']})


def _no_private_addresses(value):
    if isinstance(value, dict):
        for child in value.values():
            _no_private_addresses(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            _no_private_addresses(child)
    elif isinstance(value, str) and value not in {INPUT_FILE, OUTPUT_DIRECTORY}:
        if '://' in value or '\\' in value or value.startswith('/') or re.match(r'^[A-Za-z]:[/\\]', value):
            invalid('Private URLs/host paths cannot enter the document child context.')


@contract
def validate_document_child_payload(value, *, limits=None):
    """Validate the minimized child payload without inventing parent authority.

    This establishes local structure and internal correspondence only. Before
    input open the installed launcher/child must also verify the sealed context
    digest and permit, actual composition and original boot/deadline. Parent
    validation of full dispatch/authority remains mandatory before sealing and
    again at acceptance; a self-consistent child payload cannot grant access.
    """
    value = bounded_value(value, limits)
    exact(value, {'format', 'dispatchRef', 'permit', 'job', 'authorityBinding', 'compositionManifest',
        'inputFile', 'outputDirectory', 'deadline', 'memoryBytes', 'processLimit', 'temporaryBytes'}, 'child context')
    if (value['format'] != CHILD_CONTEXT_VERSION or value['inputFile'] != INPUT_FILE
            or value['outputDirectory'] != OUTPUT_DIRECTORY or not sha256(value['permit'])):
        invalid('Fixed sandbox-local paths and bounded private permit required.')
    _ref(value['dispatchRef'], 'dispatchId')
    if not text(value['dispatchRef']['dispatchId'], 128):
        invalid('Invalid child dispatch identity.')
    job = _job(value['job'], limits)
    manifest = validate_composition_manifest(value['compositionManifest'], job['composition'])
    if job['format'] != INVENTORY_JOB_VERSION and (len(job['physicalPages']) != 1
            or job['route'] != NATIVE_CAPABILITIES[manifest['capability']]):
        invalid('Child page job requires one physical page and its exact native capability.')
    retained = 'retainedBasisRef' in job
    binding = exact(value['authorityBinding'], {'authorityRef', 'retainedBasisRef'} if retained else
        {'authorityRef', 'accessContextSha256', 'read', 'archive', 'accessContextVersion', 'materialUseRef'},
        'child authority projection')
    _ref(binding['authorityRef'])
    if binding['authorityRef']['id'] != binding['authorityRef']['sha256']:
        invalid('Child authority identity must be its retained digest.')
    if retained:
        validate_retained_basis_ref(binding['retainedBasisRef'])
        _same(job['retainedBasisRef'], binding['retainedBasisRef'], 'Child retained PROCESS basis changed.')
    else:
        access = {key: binding[key] for key in ('read', 'archive', 'accessContextVersion')}
        _access(access)
        _same(binding['accessContextSha256'], canonical_digest(access), 'Child access digest mismatch.')
        _same(job['grantRef'], read_grant_ref(access), 'Child job changed actual READ projection.')
    refs = [ref for ref in job['dependencyRefs'] if ref['kind'] == 'DOCUMENT_AUTHORITY']
    _same(refs, [{'kind': 'DOCUMENT_AUTHORITY', **binding['authorityRef']}],
          'Child job must retain exactly its projected authority dependency.')
    if not retained and binding['materialUseRef'] is not None:
        _ref(binding['materialUseRef'], 'useId')
    _deadline(value['deadline'])
    effective = DocumentLimits.from_value(job['limits'])
    if (not integer(value['memoryBytes'], 1, effective.max_memory_bytes)
            or not integer(value['temporaryBytes'], 1, effective.max_temporary_bytes)
            or not integer(value['processLimit'], 4, 128)):
        invalid('Invalid bounded child resource controls.')
    _no_private_addresses(value)
    if len(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()) > MAX_CONTEXT_BYTES:
        invalid('Child context byte ceiling exceeded.', 'DOCUMENT_OUTPUT_LIMIT')
    return freeze(value)


@contract
def validate_document_child_context(value, *, dispatch, authority, composition, limits=None):
    """Parent-only full closure, in addition to the child's local wire checks."""
    dispatch = validate_document_dispatch(dispatch, authority=authority, composition=composition, limits=limits)
    value = validate_document_child_payload(value, limits=limits)
    _same(value['dispatchRef'], dispatch_ref(dispatch), 'Child dispatch mismatch.')
    _same(value['job'], dispatch['job'], 'Child job mismatch.')
    _same(value['authorityBinding'], child_authority_binding(authority), 'Child authority projection mismatch.')
    _same(value['compositionManifest'], composition, 'Child composition manifest mismatch.')
    _same(value['deadline'], {key: dispatch[key] for key in DEADLINE_KEYS}, 'Child must retain original deadline/boot.')
    return value


@contract
def build_document_child_context(dispatch, *, authority, composition, permit,
                                 memory_bytes, process_limit, temporary_bytes):
    """Usable child envelope; parent must durably bind run before permit release."""
    return validate_document_child_context({'format': CHILD_CONTEXT_VERSION,
        'dispatchRef': dispatch_ref(dispatch), 'permit': permit, 'job': dispatch['job'],
        'authorityBinding': child_authority_binding(authority), 'compositionManifest': composition,
        'inputFile': INPUT_FILE, 'outputDirectory': OUTPUT_DIRECTORY,
        'deadline': {key: dispatch[key] for key in DEADLINE_KEYS}, 'memoryBytes': memory_bytes,
        'processLimit': process_limit, 'temporaryBytes': temporary_bytes},
        dispatch=dispatch, authority=authority, composition=composition)


@contract
def validate_resource_receipt(value, job):
    """Retain actual attempts/overruns, including failed output; never certify stop.

    attemptedPages has exact {physicalPage,categories} entries; categories are
    DIGITAL/HEAVY/OCR, with OCR requiring HEAVY. Each ordered entry records one
    attempt, including repeats of the same physical page; do not deduplicate.
    The list position is its local attempt ordinal. Counts equal all entries.
    Overruns are derived from the original job, retained without truncation.
    An attempt outside the selected pages is an explicit UNSELECTED_PAGE overrun.
    """
    job = _job(job)
    effective = DocumentLimits.from_value(job['limits'])
    value = bounded_value(value)
    exact(value, {'format', 'attemptedPages', 'overruns'} | TELEMETRY_KEYS, 'resource receipt')
    if value['format'] != RESOURCE_RECEIPT_VERSION:
        invalid('Unsupported resource receipt version.')
    inventory = job['format'] == INVENTORY_JOB_VERSION
    # Measurements can describe illegal work. Zero inventory content allowance
    # is an overrun basis, not permission to erase the actual attempted costs.
    _telemetry({key: value[key] for key in TELEMETRY_KEYS}, effective, bounded=False)
    # Attempt cardinality is a wire bound independent of the physical page
    # count: even a document limited to one page can incur several failed calls.
    pages = sequence(value['attemptedPages'], MAX_RESOURCE_ATTEMPTS, 'actual page attempts')
    numbers, counts = set(), {'DIGITAL': 0, 'HEAVY': 0, 'OCR': 0}
    for attempt in pages:
        exact(attempt, {'physicalPage', 'categories'}, 'page attempt')
        number = attempt['physicalPage']
        categories = sequence(attempt['categories'], 3, 'attempt categories')
        # An unselected page can also exceed a tightened job page-count cap.
        # Retain that actual work under the installation wire number bound;
        # it remains an overrun and can never become eligible page evidence.
        if (not integer(number, 1, MAX_RESOURCE_PAGE_NUMBER) or not categories
                or any(category not in counts for category in categories)
                or len(set(categories)) != len(categories)
                or 'OCR' in categories and 'HEAVY' not in categories):
            invalid('Actual page attempts require bounded pages and exact measured categories.')
        numbers.add(number)
        for category in categories:
            counts[category] += 1
    for key, category in (('digitalPageAttempts', 'DIGITAL'), ('heavyPageAttempts', 'HEAVY'), ('ocrPageAttempts', 'OCR')):
        if value[key] != counts[category]:
            invalid('Resource category counts disagree with actual attempted pages.')
    overruns = []
    for key, maximum, code in (('elapsedMilliseconds', effective.max_elapsed_milliseconds, 'ELAPSED'),
            ('peakMemoryBytes', effective.max_memory_bytes, 'MEMORY'),
            ('temporaryBytes', effective.max_temporary_bytes, 'TEMPORARY')):
        if value[key] > maximum:
            overruns.append(code)
    selected = [] if inventory else job['physicalPages']
    if numbers - set(selected):
        overruns.append('UNSELECTED_PAGE')
    costs = (0, 0, 0) if inventory else ROUTE_COSTS[job['route']]
    for key, cost, code in zip(('digitalPageAttempts', 'heavyPageAttempts', 'ocrPageAttempts'),
                              costs, ('DIGITAL', 'HEAVY', 'OCR')):
        if value[key] > cost * len(selected):
            overruns.append(code)
    _same(value['overruns'], sorted(overruns), 'Measured overruns must be retained exactly, never clamped.')
    return freeze(value)


def _page_native_result(value, job, composition):
    result = validate_document_result(value, job)
    inv = result['inventory']
    uncertain_map = inv['repaired'] or inv['pageCountState'] != 'KNOWN'
    if inv['repaired'] and any(page['read'] for page in result['pages']) and not inv['diagnostics']:
        invalid('Read repaired pages require retained repair/mapping diagnostics.')
    for page in result['pages']:
        if page['read'] and uncertain_map and page['geometry'] is None:
            invalid('Read addressed pages in repaired/partial trees require original page geometry.')
        # The existing V1 validator checks each stage inputPhysicalPage against
        # the original input, or its explicit retained derivative pageMap. These
        # are structural evidence, not independent verification of an engine's
        # mapping claim. Parent must resolve/verify it before current admission.
        kinds = {stage['kind'] for stage in page['stages']}
        if kinds - {'NATIVE', 'LAYOUT'}:
            invalid('Native composition cannot attest OCR/render/unknown stages.')
        if job['route'] == 'NATIVE' and (page['tables'] or kinds - {'NATIVE'}):
            invalid('Native table/layout work requires LAYOUT route and heavy accounting.')
        if job['route'] == 'LAYOUT' and page['examined'] and not {'NATIVE', 'LAYOUT'} <= kinds:
            invalid('Native simple-table pass must retain NATIVE and LAYOUT stages.')
        layout_producers = {stage['producerId'] for stage in page['stages'] if stage['kind'] == 'LAYOUT'}
        for table in page['tables']:
            if any(cell['structureProducerId'] not in layout_producers for cell in table['cells']):
                invalid('Native table structure must retain its actual LAYOUT producer.')
        for stage in page['stages']:
            if stage['effectiveOptionsSha256'] != job['composition']['optionsSha256']:
                invalid('Actual native stage options differ from the admitted composition.')
    return result


@contract
def validate_document_completion(value, *, dispatch, authority, composition, limits=None):
    """Structural/lineage validity only; parent separately verifies stop and admission.

    result=None is an explicit failed/no-valid-output completion and requires a
    termination reason or measured overrun. resourceReceipt is retained even in
    that case. A nonnull result must pass the existing V1 result validator.
    compositionReceiptRef structurally binds the admitted manifest; it does not
    make a child-supplied receipt independent evidence of installed identity.
    """
    dispatch = validate_document_dispatch(dispatch, authority=authority, composition=composition, limits=limits)
    value = bounded_value(value, limits)
    exact(value, {'format', 'dispatchRef', 'jobSha256', 'compositionReceiptRef',
        'resultKind', 'result', 'resourceReceipt'}, 'typed document completion')
    if (value['format'] != COMPLETION_VERSION or value['resultKind'] != OPERATIONS[dispatch['operation']]):
        invalid('Typed completion and dispatch operation disagree.')
    _same(value['dispatchRef'], dispatch_ref(dispatch), 'Completion dispatch mismatch.')
    _same(value['jobSha256'], dispatch['jobSha256'], 'Completion job mismatch.')
    _same(value['compositionReceiptRef'], dispatch['documentCompositionRef'], 'Completion composition receipt mismatch.')
    job = dispatch['job']
    receipt = validate_resource_receipt(value['resourceReceipt'], job)
    if value['result'] is None:
        if receipt['terminationReason'] is None and not receipt['overruns']:
            invalid('Missing output requires an explicit measured failure/overrun.')
    else:
        if receipt['overruns']:
            invalid('Measured overruns can settle costs but cannot supply accepted extraction output.')
        result = (validate_inventory_result(value['result'], job, limits) if value['resultKind'] == 'INVENTORY'
                  else _page_native_result(value['result'], job, composition))
        _same(result['telemetry'], {key: receipt[key] for key in TELEMETRY_KEYS},
              'Completion cannot hide attempted work or measured consumption.')
        if value['resultKind'] == 'PAGE':
            expected = []
            for page in result['pages']:
                kinds = {stage['kind'] for stage in page['stages']}
                categories = (['DIGITAL'] if page['examined'] else [])
                if kinds & {'LAYOUT', 'OCR', 'RENDER'}:
                    categories.append('HEAVY')
                if 'OCR' in kinds:
                    categories.append('OCR')
                if categories:
                    expected.append({'physicalPage': page['physicalPage'], 'categories': categories})
            _same(receipt['attemptedPages'], expected, 'Resource attempts disagree with actual page stages.')
    encoded = json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()
    if len(encoded) > min(MAX_COMPLETION_BYTES, DocumentLimits.from_value(job['limits']).max_output_bytes):
        invalid('Completion output byte ceiling exceeded.', 'DOCUMENT_OUTPUT_LIMIT')
    return freeze(value)


@contract
def build_document_completion(dispatch, *, authority, composition, result, resource_receipt):
    """Envelope actual typed result and independent measurements; no success defaults."""
    return validate_document_completion({'format': COMPLETION_VERSION, 'dispatchRef': dispatch_ref(dispatch),
        'jobSha256': dispatch['jobSha256'], 'compositionReceiptRef': dispatch['documentCompositionRef'],
        'resultKind': OPERATIONS[dispatch['operation']], 'result': result, 'resourceReceipt': resource_receipt},
        dispatch=dispatch, authority=authority, composition=composition)


@contract
def checkpoint_identity(value, *, authority):
    """Stable identity of extraction inputs, not a new execution/freshness event.

    Excludes dispatch/job-attempt/output/settlement IDs. Includes original capture,
    full authority+material-use/input verification lineage, exact input/options,
    inventory/page-plan refs and dependency digests (sorted by kind/id/hash).
    Historical attachment still needs a new immutable current eligibility record.
    """
    authority = _authority_shape(authority)
    value = bounded_value(value)
    exact(value, CHECKPOINT_KEYS, 'document checkpoint')
    dependencies = sequence(value['dependencies'], 1000, 'checkpoint dependencies')
    expected = sorted(dependencies, key=lambda item: (item['kind'], item['id'], item['sha256']))
    basis = {'format': 'M02_DOCUMENT_CHECKPOINT_IDENTITY_V1',
        'captureRef': value['captureRef'], 'inputBlob': value['inputBlob'],
        'authorityRef': value['authorityRef'], 'materialUseRef': authority['materialUseRef'],
        'inputVerificationRef': authority['inputVerificationRef'], 'inventoryRef': value['inventoryRef'],
        'pagePlanRef': value['pagePlanRef'], 'physicalPage': value['physicalPage'], 'route': value['route'],
        'compositionRef': value['compositionRef'], 'dependencies': expected}
    return canonical_digest(basis)


def _inventory_reuse_authority(inventory_job, *, page_authority, page_composition,
                               inventory_authority, inventory_composition, limits):
    """Resolve original inventory execution separately from the new page pass."""
    if (inventory_authority is None) != (inventory_composition is None):
        invalid('Supply both original inventory authority and composition, or neither.')
    if inventory_authority is None:
        # Backward-compatible shorthand only when the inventory actually used
        # the same full authority/manifest. A route escalation must provide the
        # original pair; never infer it or rewrite the retained dependency.
        inventory_authority, inventory_composition = page_authority, page_composition
    original = _authority_shape(inventory_authority, limits)
    validate_composition_manifest(inventory_composition, inventory_job['composition'])
    _job_authority(inventory_job, original)
    for key in sorted(AUTHORITY_KEYS - {'documentCompositionRef', 'executorProfileRef'}):
        _same(original[key], page_authority[key], 'Inventory reuse changed original authority lineage: ' + key)
    # Each profile is still an exact existing EXECUTOR ObjectRef. Comparing its
    # activated body/allowed manifest and checking current SQL eligibility are
    # parent responsibilities. A new page pass can have a different profile and
    # native execution composition without re-executing structural inventory.


def _reconcile_inventory(page_inventory, retained_inventory):
    """Content inspection may append diagnostics, never replace structural facts.

    A changed total/reliability/repair/type/encryption/completeness requires a
    separately retained authoritative inventory successor supplied by the parent.
    This validator does not mint such a transition from page-output claims.
    """
    for key in ('pageCount', 'pageCountState', 'byteComplete', 'actualType', 'encrypted', 'repaired'):
        _same(page_inventory[key], retained_inventory[key], 'Page result changed retained inventory axis: ' + key)
    retained = list(retained_inventory['diagnostics'])
    if list(page_inventory['diagnostics'][:len(retained)]) != retained:
        invalid('Page inventory must preserve original structural diagnostics before appending content observations.')


@contract
def validate_document_checkpoint(value, *, dispatch, authority, composition, completion,
                                 inventory_result=None, inventory_job=None,
                                 inventory_authority=None, inventory_composition=None, limits=None):
    """Check retained result closure, never current checkpoint attachment eligibility.

    PAGE resolves its retained inventory_job/result under their ORIGINAL
    inventory_authority/composition. Supply that pair explicitly for text→table
    escalation. Omitting both is a shorthand for the exact page authority and
    manifest, so existing same-composition calls retain their meaning. Only the
    original execution composition/profile may differ; original capture/input,
    source/access/use/request/restore/verification lineage must stay identical.

    Partial/unknown/repaired inventory can support an explicitly mapped page;
    result geometry, stage input page and retained derivative maps are validated
    structurally. Actual mapping/repair verification and current admission remain
    parent obligations, as does resolving inputVerificationRef/pagePlanRef.
    """
    dispatch = validate_document_dispatch(dispatch, authority=authority, composition=composition, limits=limits)
    completion = validate_document_completion(completion, dispatch=dispatch, authority=authority,
        composition=composition, limits=limits)
    value = bounded_value(value, limits)
    exact(value, CHECKPOINT_KEYS, 'document checkpoint')
    if value['format'] != CHECKPOINT_VERSION or completion['result'] is None:
        invalid('Checkpoint requires a retained valid typed result.')
    _same(value['dispatchRef'], dispatch_ref(dispatch), 'Checkpoint dispatch mismatch.')
    _same(value['jobSha256'], dispatch['jobSha256'], 'Checkpoint job mismatch.')
    for key in ('captureRef', 'inputBlob'):
        _same(value[key], dispatch['job'][key], 'Checkpoint original input mismatch.')
    _same(value['authorityRef'], authority_ref(authority), 'Checkpoint authority mismatch.')
    _same(value['compositionRef'], dispatch['documentCompositionRef'], 'Checkpoint composition mismatch.')
    _same(value['dependencies'], dispatch['job']['dependencyRefs'], 'Checkpoint dependencies changed.')
    _ref(value['resultRef'])
    _same(value['resultRef']['sha256'], canonical_digest(completion['result']), 'Checkpoint result reference mismatch.')
    _ref(value['resourceSettlementRef'])
    if value['physicalPage'] is None:
        if dispatch['operation'] != 'DOCUMENT_INVENTORY' or value['route'] is not None or value['pagePlanRef'] is not None:
            invalid('Only inventory checkpoint may omit physical page/route/plan.')
        if inventory_result is not None:
            _same(inventory_result, completion['result'], 'Inventory checkpoint result changed.')
        _same(value['inventoryRef'], value['resultRef'], 'Inventory checkpoint must reference its exact inventory result.')
        _same(value['coverage'], None, 'Structural inventory cannot claim page coverage.')
    else:
        if (dispatch['operation'] != 'DOCUMENT_PAGE' or not integer(value['physicalPage'], 1)
                or [value['physicalPage']] != list(dispatch['job']['physicalPages'])
                or value['route'] != dispatch['job']['route']):
            invalid('Checkpoint must preserve the exact original physical page/route.')
        _ref(value['pagePlanRef'])
        _ref(value['inventoryRef'])
        # Resolve the retained structural inventory, not a new invented page1 job.
        if not isinstance(inventory_result, dict) or inventory_job is None:
            invalid('Page checkpoint requires retained structural inventory evidence.')
        inventory_job = validate_inventory_job(inventory_job, limits)
        _inventory_reuse_authority(inventory_job, page_authority=_authority_shape(authority, limits),
            page_composition=composition, inventory_authority=inventory_authority,
            inventory_composition=inventory_composition, limits=limits)
        inventory_result = validate_inventory_result(inventory_result, inventory_job, limits)
        if (inventory_result.get('format') != INVENTORY_RESULT_VERSION
                or canonical_digest(inventory_result) != value['inventoryRef']['sha256']
                or inventory_result.get('executionOutcome') not in {'SUCCESS', 'PARTIAL'}
                or not inventory_allows_page_work(inventory_result.get('inventory'))):
            invalid('Unusable inventory cannot unlock retained readable page work.')
        inv_bindings = inventory_result['bindings']
        for key in ('projectId', 'requestId', 'requestVersion', 'requestFingerprint', 'captureRef', 'grantRef', 'restoreGeneration'):
            _same(inv_bindings[key], dispatch['job'][key], 'Page/inventory original authority mismatch.')
        _same(inv_bindings.get('retainedBasisRef'), dispatch['job'].get('retainedBasisRef'),
            'Page/inventory retained PROCESS basis mismatch.')
        known_extent = inventory_result['inventory']['pageCount']
        if known_extent is not None and value['physicalPage'] > known_extent:
            invalid('Checkpoint page exceeds the retained structural tree.')
        _reconcile_inventory(completion['result']['inventory'], inventory_result['inventory'])
        _same(value['coverage'], completion['result']['coverage'], 'Checkpoint coverage changed.')
    if not sha256(value['checkpointId']) or value['checkpointId'] != checkpoint_identity(value, authority=authority):
        invalid('Checkpoint identity differs from immutable acquisition/use/options/dependencies.')
    return freeze(value)
