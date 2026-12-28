"""Reopen document package bytes and project retained, scoped evidence.

The locked store supplies admitted primary output and eligible row attachments.
This module verifies their immutable closure, not SQL currentness, grants, broker
MACs or installed-worker authentication. Publication must compare the complete
snapshot again under the store's locks after this bounded external I/O.
"""
from collections.abc import Mapping
from copy import deepcopy
import hashlib
import json
import math
import time

from .blobs import BlobError, BlobRef
from .contracts import fail, digest
from .document_inventory_input import (build_document_inventory_input,
    inventory_input_ref, validate_document_inventory_input)
from .document_model import (DocumentError, DocumentLimits, bounded_value,
    exact, integer, sequence, sha256, text, validate_blob_ref)
from .document_plan import PageBudget, plan_pages, route_for_page, unread_ranges
from .document_execution_model import native_structure_evidence
from .document_resource_state import counters
from .document_runtime_contract import (MAX_COMPLETION_BYTES, decode_document_json,
    validate_document_checkpoint, validate_document_completion)
from .html_model import freeze
from .profiles import DOCUMENT_PURPOSE_POLICY

SNAPSHOT_VERSION = 'M02_DOCUMENT_PACKAGE_SNAPSHOT_V1'
GROUPS = ('inputs', 'authorities', 'compositions', 'pagePlans', 'dispatches',
          'completions', 'checkpoints', 'checkpointRows', 'settlements', 'stops')
# These are the existing package envelope's budgets, not DocumentLimits for a
# single extraction. A request may contain many separately bounded completions
# and 2,000 rows sharing retained work. Inline artifacts remain independently
# validated below; this finite envelope may still require a smaller publication
# batch when its serialized content or structure exceeds the package budget.
PACKAGE_MAX_BYTES = 256_000_000
PACKAGE_MAX_NODES = 2_000_000
PACKAGE_MAX_DEPTH = 96
_SEAL = object()


class _VerifiedDocuments(Mapping):
    """A byte verifier result; a caller-supplied boolean/dict is never a proof."""
    def __init__(self, value, seal):
        if seal is not _SEAL:
            raise TypeError('Document verification results are produced by the verifier.')
        self._value = freeze(value)

    def __getitem__(self, key):
        return self._value[key]

    def __iter__(self):
        return iter(self._value)

    def __len__(self):
        return len(self._value)


def _invalid(message):
    fail('PACKAGE_DOCUMENT_CLOSURE_INVALID', message, 503)


def _same(left, right, message):
    # Python considers True == 1 == 1.0; canonical JSON does not.
    if digest(left) != digest(right):
        _invalid(message)


def _deadline(deadline):
    if deadline is not None:
        if type(deadline) not in (int, float) or not math.isfinite(deadline):
            _invalid('A finite document verification deadline is required.')
        if time.monotonic() >= deadline:
            fail('PACKAGE_FINALIZATION_TIMEOUT', 'Document finalization deadline exceeded.', 503)


def _aggregate_limit():
    fail('PACKAGE_DOCUMENT_AGGREGATE_LIMIT',
         'Document request aggregate exceeds the finite package serialization or structure budget.', 503)


def _package_value(value, deadline=None):
    """Copy finite request JSON without applying one document's text quota.

    The package envelope permits finite floats in the private snapshot; public
    projection still keeps geometry in artifact references. Streaming encoding
    enforces the byte budget without allocating another whole serialized copy.
    Both traversal and encoding periodically honor the publication deadline.
    """
    _deadline(deadline)
    nodes = 0
    active = set()

    def walk(item, depth):
        nonlocal nodes
        nodes += 1
        if nodes > PACKAGE_MAX_NODES or depth > PACKAGE_MAX_DEPTH:
            _aggregate_limit()
        if nodes % 1024 == 0:
            _deadline(deadline)
        if item is None or type(item) in (str, bool):
            return item
        if type(item) is int:
            if not -(2**63) <= item <= 2**63 - 1:
                _invalid('Document package integer is outside signed 64-bit JSON bounds.')
            return item
        if type(item) is float:
            if not math.isfinite(item):
                _invalid('Document package JSON must be finite.')
            return item
        if isinstance(item, (Mapping, list, tuple)):
            identity = id(item)
            if identity in active:
                _invalid('Document package JSON cannot contain cycles.')
            active.add(identity)
            if isinstance(item, Mapping):
                result = {}
                for key, child in item.items():
                    if type(key) is not str:
                        _invalid('Document package object keys must be strings.')
                    result[key] = walk(child, depth + 1)
            else:
                result = [walk(child, depth + 1) for child in item]
            active.remove(identity)
            return result
        _invalid('Document package requires finite JSON-compatible values.')

    result = walk(value, 0)
    size = 0
    encoder = json.JSONEncoder(ensure_ascii=False, sort_keys=True, allow_nan=False,
                              separators=(',', ':'))
    for number, chunk in enumerate(encoder.iterencode(result)):
        if number % 1024 == 0:
            _deadline(deadline)
        size += len(chunk.encode('utf-8'))
        if size > PACKAGE_MAX_BYTES:
            _aggregate_limit()
    _deadline(deadline)
    return result


def _records(snapshot, deadline):
    value = _package_value(snapshot, deadline)
    exact(value, {'format', 'requestFingerprint', *GROUPS}, 'document package snapshot')
    if value['format'] != SNAPSHOT_VERSION or not sha256(value['requestFingerprint']):
        _invalid('Invalid document package snapshot identity.')
    groups = {}
    for name in GROUPS:
        records = value[name]
        if not isinstance(records, list) or len(records) > 10_000:
            _invalid('Document snapshot requires bounded record arrays.')
        groups[name] = {}
        extras = ({'completionBlobRef', 'accessDomain'} if name == 'completions' else
                  {'inputId', 'dispatchId', 'inventoryCheckpointId', 'pagePlanId'}
                  if name == 'checkpoints' else set())
        for record in records:
            _deadline(deadline)
            exact(record, {'identity', 'body', 'sha256'} | extras, 'document snapshot record')
            # Aggregate capacity never relaxes an individual retained artifact.
            bounded_value(record['body'])
            identity = record['identity']
            if (not text(identity) or identity in groups[name] or not isinstance(record['body'], dict)
                    or record['sha256'] != digest(record['body'])):
                _invalid('Duplicate, malformed or changed document snapshot record.')
            groups[name][identity] = record
    return value, groups


def _resolve(groups, name, identity, used):
    record = groups[name].get(identity)
    if record is None:
        _invalid('Missing retained document dependency: ' + name)
    used[name].add(identity)
    return record


def _ref(record):
    return {'id': record['identity'], 'sha256': record['sha256']}


def _read(blobs, ref, domain, cap, deadline):
    _deadline(deadline)
    validate_blob_ref(ref, cap)
    if not text(domain, 256) or ref['accessDomainHash'] != hashlib.sha256(domain.encode()).hexdigest():
        _invalid('Document bytes belong to another access domain.')
    reference = BlobRef(ref['sha256'], ref['sizeBytes'], ref['accessDomainHash'])
    try:
        with blobs.open_verified(reference, access_domain=domain, byte_limit=max(1, cap),
                                 deadline_monotonic=deadline) as stream:
            raw = stream.read(cap + 1)
        if len(raw) != ref['sizeBytes'] or hashlib.sha256(raw).hexdigest() != ref['sha256']:
            _invalid('Document retained bytes changed.')
    except BlobError as error:
        code = 'PACKAGE_FINALIZATION_TIMEOUT' if error.code == 'STORAGE_DEADLINE_EXCEEDED' else error.code
        fail(code, 'Required document package bytes are unavailable or corrupt.', 503)
    _deadline(deadline)
    return raw


def _selection(record, input_id, inventory_id):
    body = record['body']
    keys = {'format', 'inputId', 'inventoryCheckpointId', 'selectionInputs', 'selection', 'version'}
    version = body.get('version')
    if type(version) is not int or version not in (1, 2):
        _invalid('Unknown retained document page-selection version.')
    exact(body, keys | ({'purposePolicy', 'pagePurposes', 'routeEvidenceRefs'} if version == 2 else set()),
          'retained page selection')
    if (record['identity'] != record['sha256'] or body['format'] != 'M02_DOCUMENT_PAGE_SELECTION_V' + str(version)
            or body['inputId'] != input_id or body['inventoryCheckpointId'] != inventory_id):
        _invalid('Page selection identity or inventory changed.')
    args = body['selectionInputs']
    exact(args, {'pageCount', 'physicalHints', 'bookmarkPages', 'indexPages', 'dependencies',
                 'completedPages', 'budget', 'route', 'limits'}, 'page selection inputs')
    exact(args['budget'], {'digital', 'heavy', 'ocr'}, 'page selection budget')
    selected = plan_pages(args['pageCount'], physical_hints=args['physicalHints'],
        bookmark_pages=args['bookmarkPages'], index_pages=args['indexPages'],
        dependencies=args['dependencies'], completed_pages=args['completedPages'],
        budget=PageBudget(**args['budget']), route=args['route'], limits=args['limits'])
    _same(selected, body['selection'], 'Retained page selection differs from its bounded inputs.')
    if version == 2:
        _selection_purposes(body)
    return body


def _goal_scope(goals, parts, policy):
    identities, rows = set(), set()
    for part in sequence(parts, 2000, 'original scoped request parts'):
        exact(part, {'rowId', 'partText'}, 'original scoped request part')
        if not text(part['rowId']) or not text(part['partText'], 100000, empty=True) or part['rowId'] in rows:
            _invalid('Duplicate or malformed retained request-part scope.')
        rows.add(part['rowId'])
    for goal in sequence(goals, 20000, 'original structural goal references'):
        exact(goal, {'rowId', 'goalId', 'field'}, 'original structural goal reference')
        identity = (goal['rowId'], goal['goalId'])
        if (not text(goal['rowId']) or not text(goal['goalId']) or goal['rowId'] not in rows
                or goal['field'] not in policy['structuralGoalFields'] or identity in identities):
            _invalid('Goal scope must retain distinct supported structural goals and request parts.')
        identities.add(identity)


def _selection_purposes(plan):
    """Validate retained scope, not the absent locked original request/profile."""
    _same(plan['purposePolicy'], DOCUMENT_PURPOSE_POLICY, 'Unsupported document collection purpose policy.')
    args = plan['selectionInputs']
    if args['route'] not in ('NATIVE', 'LAYOUT'):
        _invalid('Purpose policy supports only the retained native and layout routes.')
    selected = {entry['physicalPage'] for entry in plan['selection']['selected']}
    purposes = {}
    for purpose in sequence(plan['pagePurposes'], 100, 'selected page purposes'):
        exact(purpose, {'physicalPage', 'purpose', 'goalRefs', 'rowParts', 'evidenceRefs'}, 'selected page purpose')
        page = purpose['physicalPage']
        if not integer(page, 1, 1000000) or page not in selected or page in purposes:
            _invalid('Page purpose must match one exact selected physical page.')
        if purpose['purpose'] not in ('TECHNICAL_CONTENT', 'DOCUMENT_SEARCH'):
            _invalid('Unknown document collection purpose.')
        _goal_scope(purpose['goalRefs'], purpose['rowParts'], plan['purposePolicy'])
        refs = sequence(purpose['evidenceRefs'], 1000, 'page-purpose evidence references')
        if args['route'] == 'NATIVE':
            for ref in refs:
                exact(ref, {'kind', 'ordinal', 'sha256'}, 'original source page hint')
                if ref['kind'] != 'M01_SOURCE_URL' or not integer(ref['ordinal']) or not sha256(ref['sha256']):
                    _invalid('Malformed original source page-hint reference.')
            technical = bool(refs and purpose['goalRefs'])
            if technical and page not in args['physicalHints']:
                _invalid('Original source page hint is absent from the retained physical selection inputs.')
            _same(purpose['purpose'], 'TECHNICAL_CONTENT' if technical else 'DOCUMENT_SEARCH',
                  'Initial purpose does not follow the retained source-hint structural-goal policy.')
        else:
            if purpose['purpose'] != 'TECHNICAL_CONTENT' or not purpose['goalRefs'] or len(refs) != 1:
                _invalid('LAYOUT collection requires one native technical-scope checkpoint reference.')
            exact(refs[0], {'id', 'sha256'}, 'native technical-scope checkpoint reference')
        purposes[page] = purpose
    if set(purposes) != selected:
        _invalid('Every selected page must retain exactly one collection purpose.')
    evidence = sequence(plan['routeEvidenceRefs'], 1000, 'native routing evidence')
    if args['route'] == 'NATIVE' and evidence:
        _invalid('Initial native selection cannot assert a completed native routing predecessor.')
    if args['route'] == 'LAYOUT':
        if args['bookmarkPages'] or args['indexPages'] or args['dependencies']:
            _invalid('LAYOUT scope cannot append unobserved bookmark, index or dependency search candidates.')
        pages = []
        for item in evidence:
            exact(item, {'kind', 'checkpointRef', 'physicalPage', 'selectionPurpose', 'goalRefs',
                         'signals', 'purposePolicySha256'}, 'native routing observation')
            exact(item['checkpointRef'], {'id', 'sha256'}, 'observed native checkpoint reference')
            if (item['kind'] != 'NATIVE_TEXT_RELATIONS_UNASSESSED' or item['selectionPurpose'] != 'TECHNICAL_CONTENT'
                    or not integer(item['physicalPage'], 1, 1000000) or item['physicalPage'] in pages
                    or not text(item['checkpointRef']['id']) or not sha256(item['checkpointRef']['sha256'])
                    or item['purposePolicySha256'] != digest(plan['purposePolicy'])):
                _invalid('Unsupported or changed native structure-routing observation.')
            for signal in sequence(item['signals'], 200000, 'observed native promotion signals'):
                exact(signal, {'kind', 'tokenRefs', 'rawText'}, 'observed native promotion signal')
                refs = sequence(signal['tokenRefs'], 1, 'native promotion token reference')
                if (signal['kind'] not in plan['purposePolicy']['nativePromotionSignals'] or len(refs) != 1
                        or not text(refs[0]) or not text(signal['rawText'], 100000)):
                    _invalid('Native promotion requires an allowed concrete retained token signal.')
            pages.append(item['physicalPage'])
        if not pages or args['completedPages']:
            _invalid('LAYOUT plan requires observed native predecessors and fresh charged selection.')
        _same(args['physicalHints'], pages, 'LAYOUT selection must address only the observed native pages.')
        if selected - set(pages):
            _invalid('An unobserved search page cannot receive a LAYOUT selection.')


def _verify(blobs, snapshot, deadline):
    value, groups = _records(snapshot, deadline)
    used = {name: set() for name in GROUPS}
    verified, inputs, blob_refs = {}, set(), {}
    validated_plans = {}

    def resolve(name, identity):
        return _resolve(groups, name, identity, used)

    def attached_rows(checkpoint_id=None, input_id=None):
        return {row['body']['rowId'] for row in groups['checkpointRows'].values()
            if (checkpoint_id is None or row['body']['checkpointId'] == checkpoint_id)
            and (input_id is None or groups['checkpoints'][row['body']['checkpointId']]['inputId'] == input_id)}

    def verify_plan(identity, stack=()):
        _deadline(deadline)
        if identity in validated_plans:
            return validated_plans[identity]
        record = resolve('pagePlans', identity)
        candidate = record['body']
        inventory = verify(candidate['inventoryCheckpointId'], stack)
        if inventory['dispatch']['operation'] != 'DOCUMENT_INVENTORY':
            _invalid('Page selection must resolve its original structural inventory checkpoint.')
        plan = _selection(record, inventory['inputId'], inventory['checkpoint']['checkpointId'])
        _same(plan['selectionInputs']['pageCount'], inventory['completion']['result']['inventory']['pageCount'],
              'Page selection changed the original inventory extent.')
        if plan['version'] == 2:
            eligible_rows = attached_rows(input_id=inventory['inputId'])
            for purpose in plan['pagePurposes']:
                if {part['rowId'] for part in purpose['rowParts']} - eligible_rows:
                    _invalid('Retained page purpose contains a row outside eligible input attachments.')
            for observation in plan['routeEvidenceRefs']:
                native = verify(observation['checkpointRef']['id'], stack)
                _same(observation['checkpointRef'], native['checkpointRef'], 'Native routing checkpoint reference changed.')
                if (native['inputId'] != inventory['inputId'] or native['checkpoint']['route'] != 'NATIVE'
                        or native['dispatch']['operation'] != 'DOCUMENT_PAGE'
                        or native['checkpoint']['physicalPage'] != observation['physicalPage']):
                    _invalid('Native routing predecessor must retain the exact input/page/native execution.')
                _same(native['checkpoint']['inventoryRef'], inventory['checkpoint']['resultRef'],
                      'Native routing predecessor changed original structural inventory.')
                original = native['pagePlan']
                if original is None or original['version'] != 2:
                    _invalid('Native routing predecessor lacks retained original versioned purpose.')
                _same(original['purposePolicy'], plan['purposePolicy'], 'Native routing purpose policy changed.')
                purpose = next(item for item in original['pagePurposes']
                               if item['physicalPage'] == observation['physicalPage'])
                _goal_scope(observation['goalRefs'], purpose['rowParts'], plan['purposePolicy'])
                if {goal['rowId'] for goal in observation['goalRefs']} - attached_rows(
                        checkpoint_id=native['checkpoint']['checkpointId']):
                    _invalid('Native routing goals lack exact eligible predecessor row attachments.')
                page = next(item for item in native['completion']['result']['pages']
                            if item['physicalPage'] == observation['physicalPage'])
                expected = native_structure_evidence(native['checkpointRef'], page, purpose, plan['purposePolicy'])
                if expected is None:
                    _invalid('Ordinary search/index output has no supported technical collection promotion.')
                _same(observation, expected, 'Native routing signals do not match actual retained token content and scope.')
                route = route_for_page(page['representation'], page['textLayer'], structural_gaps=[observation['kind']])
                if route['route'] != 'LAYOUT':
                    _invalid('Actual native representation/text-layer diagnostics require another explicit route.')
                selected = next((item for item in plan['pagePurposes']
                                 if item['physicalPage'] == observation['physicalPage']), None)
                if selected is not None:
                    _same(selected['goalRefs'], purpose['goalRefs'], 'Promoted structural goal scope changed.')
                    _same(selected['rowParts'], purpose['rowParts'], 'Promoted original request-part scope changed.')
                    _same(selected['evidenceRefs'], [native['checkpointRef']], 'Promoted purpose changed its native predecessor.')
        validated_plans[identity] = plan
        return plan

    def verify(identity, stack=()):
        _deadline(deadline)
        if identity in verified:
            return verified[identity]
        if identity in stack:
            _invalid('Cyclic document checkpoint closure.')
        record = resolve('checkpoints', identity)
        checkpoint = record['body']
        if checkpoint.get('checkpointId') != identity:
            _invalid('Checkpoint identity changed.')
        dispatch_record = resolve('dispatches', record['dispatchId'])
        dispatch = dispatch_record['body']
        if dispatch.get('dispatchId') != dispatch_record['identity']:
            _invalid('Dispatch identity changed.')
        authority_record = resolve('authorities', checkpoint['authorityRef']['id'])
        authority = authority_record['body']
        _same(checkpoint['authorityRef'], _ref(authority_record), 'Authority digest changed.')
        if authority_record['identity'] != authority_record['sha256']:
            _invalid('Authority identity is not its retained digest.')
        composition_record = resolve('compositions', checkpoint['compositionRef']['sha256'])
        composition = composition_record['body']
        if composition_record['identity'] != composition_record['sha256']:
            _invalid('Composition identity changed.')
        completion_record = resolve('completions', dispatch['dispatchId'])
        completion = completion_record['body']
        domain = completion_record['accessDomain']
        limits = DocumentLimits.from_value(dispatch['job']['limits'])
        raw = _read(blobs, completion_record['completionBlobRef'], domain,
                    min(MAX_COMPLETION_BYTES, limits.max_output_bytes), deadline)
        _same(decode_document_json(raw), completion, 'Completion bytes differ from retained envelope.')
        if raw != json.dumps(completion, ensure_ascii=False, sort_keys=True,
                             separators=(',', ':'), allow_nan=False).encode('utf-8'):
            _invalid('Retained completion bytes must preserve exact canonical body identity.')
        validate_document_completion(completion, dispatch=dispatch, authority=authority, composition=composition)
        blob_refs[digest(completion_record['completionBlobRef'])] = completion_record['completionBlobRef']
        if completion['resultKind'] == 'PAGE' and completion['result'] is not None:
            for derivative in completion['result']['derivatives']:
                ref = derivative['blob']
                if digest(ref) not in blob_refs:
                    _read(blobs, ref, domain, limits.max_output_bytes, deadline)
                    blob_refs[digest(ref)] = ref
        input_record = resolve('inputs', record['inputId'])
        source = input_record['body']
        exact(source, {'format', 'projectId', 'inputId', 'requestId', 'requestVersion', 'requestFingerprint',
            'sourceWorkId', 'captureRef', 'materialUseRef', 'inputBlob', 'verificationId',
            'originalCapturedAt', 'accessDomain', 'reuseBasis', 'sourceSnapshotSha256',
            'representationKey', 'currentCachePolicy'}, 'document input')
        if (source['format'] != 'M02_DOCUMENT_INPUT_V1' or source['inputId'] != input_record['identity']
                or source['requestFingerprint'] != value['requestFingerprint']
                or not sha256(source['sourceSnapshotSha256'])):
            _invalid('Input request or source snapshot changed.')
        basis = {key: source[key] for key in
                 ('requestFingerprint', 'sourceWorkId', 'captureRef', 'materialUseRef', 'inputBlob')}
        if digest(basis) != source['inputId']:
            _invalid('Document input identity does not bind original material.')
        for key in ('projectId', 'requestId', 'requestVersion', 'requestFingerprint', 'sourceWorkId',
                    'captureRef', 'materialUseRef', 'inputBlob', 'originalCapturedAt', 'reuseBasis'):
            _same(source[key], authority[key], 'Document input/authority mismatch: ' + key)
        if source['verificationId'] != authority['inputVerificationRef']['id']:
            _invalid('Input verification identity changed.')
        if domain != source['accessDomain']:
            _invalid('Completion and original input access partition differ.')
        if source['inputId'] not in inputs:
            _read(blobs, source['inputBlob'], domain, limits.max_input_bytes, deadline)
            inputs.add(source['inputId'])
            blob_refs[digest(source['inputBlob'])] = source['inputBlob']
        inventory = None
        page_plan = None
        args = {}
        if dispatch['operation'] == 'DOCUMENT_PAGE':
            if not text(record['inventoryCheckpointId']) or not text(record['pagePlanId']):
                _invalid('Page evidence lacks retained inventory and selected plan.')
            inventory = verify(record['inventoryCheckpointId'], stack + (identity,))
            if inventory['dispatch']['operation'] != 'DOCUMENT_INVENTORY' or inventory['inputId'] != source['inputId']:
                _invalid('Page references another input or a noninventory checkpoint.')
            _same(checkpoint['inventoryRef'], inventory['checkpoint']['resultRef'],
                  'Page inventory reference differs from the resolved original result reference.')
            args = dict(inventory_job=inventory['dispatch']['job'], inventory_result=inventory['completion']['result'],
                        inventory_authority=inventory['authority'], inventory_composition=inventory['composition'])
            bundle = build_document_inventory_input(args['inventory_job'], args['inventory_result'])
            validate_document_inventory_input(bundle, page_job=dispatch['job'])
            page_plan_record = resolve('pagePlans', record['pagePlanId'])
            page_plan = verify_plan(record['pagePlanId'], stack + (identity,))
            # Plan-local validity does not authorize this PAGE's use of it.
            # Check caller-owned identities on every acceptance, even when the
            # plan was already validated for another PAGE and returned cached.
            _same(page_plan['inputId'], source['inputId'], 'PAGE selected plan belongs to another original input.')
            _same(page_plan['inventoryCheckpointId'], inventory['checkpoint']['checkpointId'],
                  'PAGE selected plan belongs to another original inventory checkpoint.')
            _same(checkpoint['pagePlanRef'], _ref(page_plan_record), 'Checkpoint selected plan changed.')
            _same(page_plan['selectionInputs']['pageCount'], args['inventory_result']['inventory']['pageCount'],
                  'Selected plan changed original inventory extent.')
            if not any(type(item['physicalPage']) is int and item['physicalPage'] == checkpoint['physicalPage']
                       and item['route'] == checkpoint['route'] for item in page_plan['selection']['selected']):
                _invalid('Checkpoint page/route was not selected by the retained plan.')
            for page in page_plan['selectionInputs']['completedPages']:
                candidates = [item['identity'] for item in groups['checkpoints'].values()
                    if item['inputId'] == source['inputId']
                    and item['inventoryCheckpointId'] == record['inventoryCheckpointId']
                    and type(item['body'].get('physicalPage')) is int
                    and item['body']['physicalPage'] == page
                    and item['body'].get('route') == checkpoint['route']
                    and digest(item['body'].get('compositionRef')) == digest(checkpoint['compositionRef'])]
                if len(candidates) != 1:
                    _invalid('Reused planned page lacks one exact compatible retained checkpoint.')
                verify(candidates[0], stack + (identity,))
        elif record['inventoryCheckpointId'] is not None or record['pagePlanId'] is not None:
            _invalid('Structural inventory cannot claim page-plan dependencies.')
        validate_document_checkpoint(checkpoint, dispatch=dispatch, authority=authority,
            composition=composition, completion=completion, **args)
        settlement_record = resolve('settlements', checkpoint['resourceSettlementRef']['id'])
        settlement = settlement_record['body']
        _same(checkpoint['resourceSettlementRef'], _ref(settlement_record), 'Checkpoint settlement changed.')
        exact(settlement, {'format', 'projectId', 'reservationId', 'sequence', 'previousSha256', 'kind', 'data'},
              'document settlement')
        if (settlement['format'] != 'M02_DOCUMENT_RESOURCE_EVENT_V1' or settlement['kind'] != 'SETTLEMENT'
                or not integer(settlement['sequence'], 1) or not sha256(settlement['previousSha256'])
                or settlement_record['identity'] != dispatch['reservationId'] + ':' + str(settlement['sequence'])
                or settlement['reservationId'] != dispatch['reservationId']
                or settlement['projectId'] != dispatch['projectId']):
            _invalid('Settlement belongs to another execution.')
        data = settlement['data']
        exact(data, {'actual', 'evidenceRefs', 'stopRef', 'completionRef', 'accountingRef'}, 'settlement data')
        _same(data['completionRef'], _ref(completion_record), 'Settlement completion envelope changed.')
        actual = counters(data['actual'])
        receipt = completion['resourceReceipt']
        for key in ('digitalPageAttempts', 'heavyPageAttempts', 'ocrPageAttempts'):
            _same(actual[key], receipt[key], 'Settlement changed attempted page costs.')
        if (actual['activeMilliseconds'] < receipt['elapsedMilliseconds']
                or actual['peakMemoryBytes'] < receipt['peakMemoryBytes']
                or actual['temporaryBytes'] < receipt['temporaryBytes']):
            _invalid('Settlement hides measured document resource consumption.')
        if (not isinstance(data['evidenceRefs'], list) or not data['evidenceRefs']
                or any(not text(ref) for ref in data['evidenceRefs'])):
            _invalid('Settlement lacks retained accounting evidence.')
        exact(data['accountingRef'], {'id', 'sha256'}, 'parent accounting reference')
        if not text(data['accountingRef']['id']) or not sha256(data['accountingRef']['sha256']):
            _invalid('Malformed parent accounting reference.')
        stop_record = resolve('stops', dispatch['reservationId'])
        _same(data['stopRef'], _ref(stop_record), 'Settlement exact physical stop changed.')
        stop = stop_record['body']
        exact(stop, {'format', 'projectId', 'reservationId', 'dispatchId', 'runId', 'eventSequence',
            'installationId', 'brokerReceiptSha256', 'childReceiptId', 'isolationReceiptId', 'proof',
            'observedClock'}, 'physical stop')
        exact(stop['observedClock'], {'bootId', 'monotonicMilliseconds'}, 'original parent stop clock')
        if (stop['format'] != 'M02_DOCUMENT_PHYSICAL_STOP_V1'
                or any(stop[key] != dispatch[key] for key in ('projectId', 'reservationId', 'dispatchId'))
                or not integer(stop['eventSequence'], 1) or stop['eventSequence'] >= settlement['sequence']
                or stop['observedClock']['bootId'] != dispatch['hostBootId']
                or not integer(stop['observedClock']['monotonicMilliseconds'])
                or not sha256(stop['brokerReceiptSha256']) or not isinstance(stop['proof'], dict) or not stop['proof']
                or any(not text(stop[key]) for key in ('runId', 'installationId', 'childReceiptId', 'isolationReceiptId'))):
            _invalid('Physical stop lacks exact retained execution closure.')
        verified[identity] = {'checkpoint': checkpoint, 'checkpointRef': _ref(record),
            'dispatch': dispatch, 'authority': authority, 'composition': composition, 'completion': completion,
            'completionRef': _ref(completion_record), 'inputId': source['inputId'], 'pagePlan': page_plan,
            'completionBlobRef': completion_record['completionBlobRef'],
            'inventoryBundleRef': inventory_input_ref(bundle) if inventory else None}
        return verified[identity]

    materials, projected = [], {}
    for record in groups['checkpointRows'].values():
        row = record['body']
        exact(row, {'format', 'projectId', 'requestId', 'requestVersion', 'workId', 'rowId',
                    'checkpointId', 'authorityId'}, 'checkpoint row attachment')
        if (row['format'] != 'M02_DOCUMENT_CHECKPOINT_ROW_V1' or record['identity'] != record['sha256']
                or not text(row['rowId'])):
            _invalid('Invalid immutable checkpoint row attachment.')
        evidence = verify(row['checkpointId'])
        for key in ('projectId', 'requestId', 'requestVersion', 'workId'):
            _same(row[key], evidence['dispatch'][key], 'Checkpoint attachment changed exact work/request.')
        if row['authorityId'] != evidence['checkpoint']['authorityRef']['id']:
            _invalid('Checkpoint attachment changed authority.')
        used['checkpointRows'].add(record['identity'])
        # Shared rows reuse the expensive checkpoint projection until the finite
        # aggregate walk checks expansion, rather than multiplying context/gap
        # lists before that check. Row identity and attachment stay separate.
        if row['checkpointId'] not in projected:
            projected[row['checkpointId']] = _projection(evidence, None, None)
        materials.append(dict(projected[row['checkpointId']], checkpointRowRef=_ref(record), rowId=row['rowId']))
    # Plans with no completed PAGE retain selection/deferred provenance only.
    # Anchor them to an inventory already reached through eligible row evidence;
    # an unrelated plan must not make otherwise orphan output publishable.
    for record in groups['pagePlans'].values():
        if record['body']['inventoryCheckpointId'] not in verified:
            _invalid('Unattached page selection lacks eligible original inventory closure.')
        verify_plan(record['identity'])
    selection_gaps = []
    for identity, plan in validated_plans.items():
        if plan['version'] != 2 or plan['selectionInputs']['route'] != 'LAYOUT':
            continue
        deferred = {entry['physicalPage'] for entry in plan['selection']['deferred']}
        for observation in plan['routeEvidenceRefs']:
            if observation['physicalPage'] not in deferred:
                continue
            native = verified[observation['checkpointRef']['id']]
            for row_id in sorted({goal['rowId'] for goal in observation['goalRefs']}):
                selection_gaps.append({'code': 'DOCUMENT_STRUCTURE_RESOURCE_LIMIT', 'scope': 'DOCUMENT_PAGE',
                    'captureId': native['authority']['captureRef']['captureId'], 'rowId': row_id,
                    'physicalPage': observation['physicalPage'], 'pagePlanRef': _ref(groups['pagePlans'][identity]),
                    'goalRefs': [goal for goal in observation['goalRefs'] if goal['rowId'] == row_id]})
    if any(used[name] != set(groups[name]) for name in GROUPS):
        _invalid('Document snapshot contains orphan or unpublished historical evidence.')
    _deadline(deadline)
    return _VerifiedDocuments(_package_value({'format': 'M02_VERIFIED_DOCUMENT_PACKAGE_V1', 'snapshotSha256': digest(value),
        'checkpointIds': sorted(verified), 'materials': materials,
        'pagePlans': {identity: groups['pagePlans'][identity]['body'] for identity in sorted(used['pagePlans'])},
        'selectionGaps': selection_gaps,
        'blobRefs': [blob_refs[key] for key in sorted(blob_refs)]}, deadline), _SEAL)


def _projection(evidence, row_ref, row_id):
    checkpoint, result, authority = evidence['checkpoint'], evidence['completion']['result'], evidence['authority']
    inventory = result['inventory']
    structural = evidence['dispatch']['operation'] == 'DOCUMENT_INVENTORY'
    coverage = ({'selectedPages': [], 'examinedPages': [], 'readPages': [],
                 'unreadRanges': unread_ranges(inventory['pageCount'], []),
                 'unreadCountUnknown': inventory['pageCountState'] != 'KNOWN'} if structural else result['coverage'])
    pages = [] if structural else result['pages']
    return {'captureId': authority['captureRef']['captureId'], 'rowId': row_id,
        'checkpointRef': evidence['checkpointRef'], 'checkpointRowRef': row_ref,
        'resultRef': checkpoint['resultRef'], 'completionRef': evidence['completionRef'],
        'completionBlobRef': evidence['completionBlobRef'],
        'inventoryRef': checkpoint['inventoryRef'], 'inventoryBundleRef': evidence['inventoryBundleRef'],
        'originalCapturedAt': authority['originalCapturedAt'], 'inputId': evidence['inputId'],
        'operation': evidence['dispatch']['operation'], 'physicalPage': checkpoint['physicalPage'],
        'route': checkpoint['route'], 'pageCount': inventory['pageCount'], 'pageCountState': inventory['pageCountState'],
        'coverage': coverage, 'pagePlanRef': checkpoint['pagePlanRef'], 'dependencies': checkpoint['dependencies'],
        'contextDependencies': [dependency for page in pages for observation in page['observations']
                                for dependency in observation['dependencies']],
        'pageSummaries': [{key: page[key] for key in ('physicalPage', 'printedLabel', 'representation',
            'textLayer', 'outcome', 'examined', 'read')} for page in pages],
        'gaps': [gap for page in pages for gap in page['gaps']] +
            [{'code': code, 'scope': 'INVENTORY'} for code in inventory['diagnostics']],
        'executionOutcome': result['executionOutcome'], 'applicability': 'NOT_EVALUATED',
        'approvalStatus': 'NOT_EVALUATED'}


def verify_document_materials(blobs, snapshot, *, deadline_monotonic=None):
    """Verify complete bounded byte/contract closure outside SQL locks."""
    try:
        return _verify(blobs, snapshot, deadline_monotonic)
    except DocumentError as error:
        fail('PACKAGE_DOCUMENT_CLOSURE_INVALID', str(error), 503)
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError) as error:
        # CollectionError is a ValueError and must retain its stable code.
        if hasattr(error, 'code'):
            raise
        fail('PACKAGE_DOCUMENT_CLOSURE_INVALID', 'Malformed retained document closure.', 503)


def project_document_evidence(snapshot, verified):
    """Project only a verifier-produced result bound to this exact snapshot."""
    if not isinstance(verified, _VerifiedDocuments) or verified['snapshotSha256'] != digest(snapshot):
        _invalid('Document projection requires this exact byte-verified snapshot.')
    by_capture, by_row = {}, {}
    for material in _package_value(verified['materials']):
        by_capture.setdefault(material['captureId'], []).append(material)
        by_row.setdefault(material['rowId'], []).append(material)
    return _package_value({'snapshotSha256': verified['snapshotSha256'], 'byCaptureId': by_capture,
        'byRowId': by_row, 'pagePlans': verified['pagePlans'], 'selectionGaps': verified['selectionGaps'],
        'blobRefs': verified['blobRefs']})


def integrate_document_manifest(result, request, snapshot, verified):
    """Optional V3 seam; preserve old V1/V2 exactly when documents are absent."""
    if snapshot is None:
        return result
    projection = project_document_evidence(snapshot, verified)
    _same(snapshot['requestFingerprint'], request['fingerprint'], 'Manifest document request changed.')
    if not projection['byRowId']:
        return result
    result = deepcopy(result)
    material_map = {material['captureId']: material for material in result['materials']}
    row_map = {row['rowId']: row for row in result['rows']}
    if set(projection['byCaptureId']) - set(material_map) or set(projection['byRowId']) - set(row_map):
        _invalid('Document projection contains a foreign manifest row or capture.')
    for capture_id, evidence in projection['byCaptureId'].items():
        material = material_map[capture_id]
        material['documentEvidenceRefs'] = [item['checkpointRowRef'] for item in evidence]
        material['documentEvidence'] = evidence
        read = sorted({page for item in evidence for page in item['coverage']['readPages']})
        material['readStatus'] = 'READ_IN_SCOPE' if read else 'UNREAD'
        totals = {item['pageCount'] for item in evidence}
        if len(totals) != 1:
            _invalid('A document material contains conflicting retained inventory totals.')
        total = totals.pop()
        unknown = any(item['pageCountState'] != 'KNOWN' for item in evidence)
        material['documentCoverage'] = {'readPages': read, 'unreadRanges': unread_ranges(total, read),
            'unreadCountUnknown': unknown, 'wholeDocumentRead': not unknown and total is not None and len(read) == total}
    for row_id, evidence in projection['byRowId'].items():
        row = row_map[row_id]
        if any(item['captureId'] not in row['captureIds'] for item in evidence):
            _invalid('Document attachment is outside the manifest row material binding.')
        row['documentEvidenceRefs'] = [item['checkpointRowRef'] for item in evidence]
        read_captures = {item['captureId'] for item in evidence if item['coverage']['readPages']}
        row['gaps'] = [gap for gap in row['gaps'] if not (gap.get('code') == 'MATERIAL_READER_PENDING'
                       and gap.get('captureId') in read_captures)]
        for capture_id in sorted(read_captures):
            # Scope is calculated from this row's attachments, never another row's pages.
            items = [item for item in evidence if item['captureId'] == capture_id]
            read = sorted({page for item in items for page in item['coverage']['readPages']})
            total = items[0]['pageCount']
            unread = unread_ranges(total, read)
            unknown = any(item['pageCountState'] != 'KNOWN' for item in items)
            if unread or unknown:
                row['gaps'].append({'code': 'DOCUMENT_UNREAD_SCOPE', 'scope': 'CAPTURE',
                    'captureId': capture_id, 'unreadRanges': unread, 'unreadCountUnknown': unknown})
    result['format'] = 'M02_PACKAGE_CONTENT_V3'
    result['documentSnapshotSha256'] = projection['snapshotSha256']
    result['documentPagePlans'] = projection['pagePlans']
    for gap in projection['selectionGaps']:
        row = row_map.get(gap['rowId'])
        if row is None or gap['captureId'] not in row['captureIds']:
            _invalid('Deferred document scope is outside the manifest row/capture binding.')
        row['gaps'].append(gap)
    result['approvalStatus'] = 'NOT_EVALUATED'
    return _package_value(result)
