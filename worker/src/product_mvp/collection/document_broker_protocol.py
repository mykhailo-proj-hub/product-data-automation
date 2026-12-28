"""Stdlib-only authenticated mailbox and document launch/output wire protocol.

Authentication is channel provenance, never process-stop or SQL authority proof.
This module deliberately imports no application runtime or database dependency.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import uuid

REQUEST_FORMAT = 'M02_BROKER_REQUEST_V1'
RECEIPT_FORMAT = 'M02_BROKER_RECEIPT_V1'
LAUNCH_FORMAT = 'M02_DOCUMENT_LAUNCH_V1'
LAUNCH_INPUT_FORMAT = 'M02_DOCUMENT_LAUNCH_INPUT_V1'
OUTPUT_FORMAT = 'M02_DOCUMENT_OUTPUT_V1'
LAUNCH_METADATA_FILE = '/run/m02-launch.json'
MAX_CONTROL_BYTES = 1024 * 1024
MAX_CHUNK_BYTES = 256 * 1024
MAX_INPUT_BYTES = 50 * 1024 * 1024
MAX_INVENTORY_INPUT_BYTES = 10 * 1024 * 1024
MAX_INVENTORY_JOB_BYTES = 1024 * 1024
MAX_INVENTORY_RESULT_BYTES = 8 * 1024 * 1024
INVENTORY_INPUT_FILE = '/input/inventory.json'
MAX_OUTPUT_BYTES = 8 * 1024 * 1024
MAX_DIAGNOSTIC_BYTES = 65536
MAX_FRAME_BYTES = 360 * 1024
MAX_FRAMED_BYTES = 12 * 1024 * 1024
ZERO_SHA256 = '0' * 64
DEADLINE_KEYS = {'attemptDeadlineAt', 'attemptDeadlineMonotonicMilliseconds', 'hostBootId'}
CONTEXT_KEYS = {'format', 'dispatchRef', 'permit', 'job', 'authorityBinding',
    'compositionManifest', 'inputFile', 'outputDirectory', 'deadline',
    'memoryBytes', 'processLimit', 'temporaryBytes'}
LAUNCH_KEYS = {'format', 'runId', 'dispatchSha256', 'jobSha256', 'permitSha256',
    'contextTemplateSha256', 'compositionSha256', 'authorityBindingSha256',
    'deadline', 'maxOutputBytes', 'maxDiagnosticBytes', 'inputArtifacts'}
SANDBOX_POLICY = {
    'format': 'M02_DOCUMENT_SANDBOX_POLICY_V1', 'network': 'NONE',
    'dockerSocket': 'ABSENT', 'credentials': 'ABSENT', 'identity': 'NONROOT',
    'capabilities': 'DROP_ALL', 'noNewPrivileges': True, 'rootFilesystem': 'READ_ONLY',
    'mounts': {'code': {'target': '/opt/m02-code', 'mode': 'READ_ONLY'},
        'document': {'target': '/input/document.pdf', 'mode': 'READ_ONLY', 'required': True},
        'inventory': {'target': INVENTORY_INPUT_FILE, 'mode': 'READ_ONLY',
            'requiredFor': 'DOCUMENT_PAGE', 'forbiddenFor': 'DOCUMENT_INVENTORY'},
        'launchMetadata': {'target': LAUNCH_METADATA_FILE, 'mode': 'READ_ONLY'},
        'scratch': {'target': '/work', 'kind': 'TMPFS', 'mode': 'READ_WRITE'}},
    'invocation': 'FIXED_DOCUMENT_WORKER_WITH_SEALED_STDIN_V1',
    'watchdog': 'INDEPENDENT_PROCESS_WITH_ORIGINAL_DEADLINE_V1',
    'ceilings': {'memoryBytes': 4294967296, 'processLimit': 128,
        'temporaryBytes': 268435456, 'jobMilliseconds': 300000},
    'restart': 'NO', 'autoRemove': False}
REQUEST_KEYS = {'format', 'installationId', 'parentId', 'commandId', 'verb',
    'runId', 'dispatchSha256', 'body', 'bodySha256', 'mac'}
RECEIPT_KEYS = {'format', 'installationId', 'brokerId', 'journalSequence',
    'commandId', 'runId', 'dispatchSha256', 'state', 'body',
    'previousReceiptSha256', 'sha256', 'mac', 'requestSha256'}
BODY_KEYS = {
    'PREPARE': {'childContextTemplate', 'permitSha256', 'inputSha256',
        'inputSizeBytes', 'operation', 'parentObservedMonotonicMilliseconds', 'inventoryInput'},
    'UPLOAD_CHUNK': {'index', 'data', 'sha256', 'totalSizeBytes', 'inputSha256', 'artifact'},
    'SEAL_INPUT': set(),
    'RELEASE': {'permit', 'createdReceiptSha256', 'childBoundReceiptSha256'},
    'STATUS': {'outputIndex'},
    'STOP': {'reason'},
    'ACK_RETAINED': {'checkpointSha256', 'blobSha256', 'stopReceiptSha256', 'sqlReceiptSha256'},
    'ACK_NEVER_STARTED': {'stopReceiptSha256', 'sqlReceiptSha256',
        'cleanupReceiptSha256', 'previousHoldReceiptSha256'},
}


class ProtocolError(ValueError):
    pass


def exact(value, keys):
    if not isinstance(value, dict) or set(value) != set(keys):
        raise ProtocolError('Unexpected protocol fields.')
    return value


def integer(value, minimum=0, maximum=2**63 - 1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ProtocolError('Protocol integer out of bounds.')
    return value


def sha256(value):
    if not isinstance(value, str) or not re.fullmatch('[0-9a-f]{64}', value):
        raise ProtocolError('Canonical SHA256 required.')
    return value


def identity(value):
    try:
        if str(uuid.UUID(value)) != value:
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise ProtocolError('Canonical UUID required.') from None
    return value


def _bounded(value, depth=0):
    if depth > 32:
        raise ProtocolError('Protocol nesting exceeded.')
    if isinstance(value, dict):
        if len(value) > 4096 or any(not isinstance(key, str) or len(key) > 512 for key in value):
            raise ProtocolError('Protocol object bound exceeded.')
        for item in value.values():
            _bounded(item, depth + 1)
    elif isinstance(value, (list, tuple)):
        if len(value) > 100000:
            raise ProtocolError('Protocol array bound exceeded.')
        for item in value:
            _bounded(item, depth + 1)
    elif value is not None and type(value) not in (bool, int, str, float):
        raise ProtocolError('Non-JSON protocol value.')


def canonical_bytes(value):
    _bounded(value)
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False,
            separators=(',', ':'), allow_nan=False).encode('utf-8')
    except (ValueError, UnicodeError, RecursionError):
        raise ProtocolError('Invalid canonical JSON.') from None


def digest(value):
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def decode_json(raw, maximum=MAX_CONTROL_BYTES):
    if not isinstance(raw, bytes) or len(raw) > maximum:
        raise ProtocolError('Protocol byte bound exceeded.')
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ProtocolError('Duplicate JSON key.')
            result[key] = value
        return result
    def nonfinite(_):
        raise ProtocolError('Nonfinite JSON number.')
    try:
        value = json.loads(raw.decode('utf-8'), object_pairs_hook=pairs, parse_constant=nonfinite)
        _bounded(value)
        canonical_bytes(value)
        return value
    except (UnicodeError, RecursionError, ValueError) as error:
        if isinstance(error, ProtocolError):
            raise
        raise ProtocolError('Malformed protocol JSON.') from None


def _mac(value, key):
    if not isinstance(key, bytes) or len(key) != 32:
        raise ProtocolError('Installation 256-bit key required.')
    return hmac.new(key, canonical_bytes(value), hashlib.sha256).hexdigest()


def chunk_bytes(body):
    try:
        data = base64.b64decode(body['data'], validate=True)
    except (ValueError, TypeError):
        raise ProtocolError('Invalid base64 chunk.') from None
    if not data or len(data) > MAX_CHUNK_BYTES or base64.b64encode(data).decode('ascii') != body['data']:
        raise ProtocolError('Noncanonical or oversized chunk.')
    if hashlib.sha256(data).hexdigest() != sha256(body['sha256']):
        raise ProtocolError('Chunk digest mismatch.')
    return data


def validate_body(verb, body):
    if verb not in BODY_KEYS:
        raise ProtocolError('Unsupported broker command.')
    if verb == 'STOP' and isinstance(body, dict) and 'neverStartedCleanup' in body:
        exact(body, {'reason', 'neverStartedCleanup'})
        exact(body['neverStartedCleanup'], {'stopReceiptSha256', 'sqlReceiptSha256'})
        for value in body['neverStartedCleanup'].values():
            sha256(value)
    else:
        exact(body, BODY_KEYS[verb])
    if verb == 'PREPARE':
        template = exact(body['childContextTemplate'], CONTEXT_KEYS - {'permit'})
        if template['format'] != 'M02_DOCUMENT_CHILD_CONTEXT_V1' or template['inputFile'] != '/input/document.pdf' or template['outputDirectory'] != '/work/output':
            raise ProtocolError('Fixed child context and paths required.')
        exact(template['deadline'], DEADLINE_KEYS)
        integer(template['deadline']['attemptDeadlineMonotonicMilliseconds'], 1)
        integer(body['parentObservedMonotonicMilliseconds'], 1)
        for key in ('permitSha256', 'inputSha256'):
            sha256(body[key])
        integer(body['inputSizeBytes'], 1, MAX_INPUT_BYTES)
        if body['operation'] not in ('DOCUMENT_INVENTORY', 'DOCUMENT_PAGE'):
            raise ProtocolError('Unsupported document operation.')
        artifacts = {'DOCUMENT': {'sha256': body['inputSha256'], 'sizeBytes': body['inputSizeBytes']},
            'INVENTORY': body['inventoryInput']}
        validate_input_artifacts(artifacts, job=template['job'])
        expected_operation = ('DOCUMENT_INVENTORY' if template['job']['format'] == 'M02_DOCUMENT_INVENTORY_JOB_V1' else 'DOCUMENT_PAGE')
        if body['operation'] != expected_operation:
            raise ProtocolError('Operation and document job disagree.')
        integer(template['memoryBytes'], 1, 4 * 1024**3)
        integer(template['processLimit'], 4, 128)
        integer(template['temporaryBytes'], 1, 256 * 1024**2)
    elif verb == 'UPLOAD_CHUNK':
        if body['artifact'] not in ('DOCUMENT', 'INVENTORY'):
            raise ProtocolError('Unsupported fixed input artifact.')
        integer(body['index'], 0, MAX_INPUT_BYTES // MAX_CHUNK_BYTES)
        integer(body['totalSizeBytes'], 1, MAX_INPUT_BYTES if body['artifact'] == 'DOCUMENT' else MAX_INVENTORY_INPUT_BYTES)
        sha256(body['inputSha256'])
        chunk_bytes(body)
    elif verb == 'RELEASE':
        for key in BODY_KEYS[verb]:
            sha256(body[key])
    elif verb == 'STATUS':
        if body['outputIndex'] is not None:
            integer(body['outputIndex'], 0, MAX_OUTPUT_BYTES // MAX_CHUNK_BYTES)
    elif verb == 'STOP':
        if not isinstance(body['reason'], str) or not 1 <= len(body['reason']) <= 128:
            raise ProtocolError('Bounded stop reason required.')
    elif verb == 'ACK_RETAINED':
        for value in body.values():
            sha256(value)
    elif verb == 'ACK_NEVER_STARTED':
        for key, value in body.items():
            if key != 'previousHoldReceiptSha256' or value is not None:
                sha256(value)
    return body


def make_request(*, installation_id, parent_id, command_id, verb, run_id,
                 dispatch_sha256, body, key):
    value = {'format': REQUEST_FORMAT, 'installationId': installation_id,
        'parentId': parent_id, 'commandId': command_id, 'verb': verb, 'runId': run_id,
        'dispatchSha256': dispatch_sha256, 'body': body, 'bodySha256': digest(body)}
    value['mac'] = _mac(value, key)
    verify_request(canonical_bytes(value), key)
    return value


def verify_request(raw, key):
    value = exact(decode_json(raw), REQUEST_KEYS)
    if value['format'] != REQUEST_FORMAT:
        raise ProtocolError('Unsupported request version.')
    for field in ('installationId', 'parentId', 'commandId', 'runId'):
        identity(value[field])
    sha256(value['dispatchSha256'])
    if digest(value['body']) != sha256(value['bodySha256']):
        raise ProtocolError('Request body digest mismatch.')
    expected = _mac({key: item for key, item in value.items() if key != 'mac'}, key)
    if not hmac.compare_digest(expected, sha256(value['mac'])):
        raise ProtocolError('Request authentication failed.')
    try:
        validate_body(value['verb'], value['body'])
    except (KeyError, TypeError, IndexError, AttributeError):
        raise ProtocolError('Malformed typed command body.') from None
    return value


def make_receipt(request, *, broker_id, sequence, previous_sha256, state, body, key):
    value = {'format': RECEIPT_FORMAT, 'installationId': request['installationId'],
        'brokerId': broker_id, 'journalSequence': sequence, 'commandId': request['commandId'],
        'runId': request['runId'], 'dispatchSha256': request['dispatchSha256'],
        'state': state, 'body': body, 'previousReceiptSha256': previous_sha256,
        'requestSha256': digest(request)}
    value['sha256'] = digest(value)
    value['mac'] = _mac(value, key)
    return value


def verify_receipt(raw, key, *, request=None, previous_sha256=None, sequence=None):
    value = exact(decode_json(raw), RECEIPT_KEYS)
    if value['format'] != RECEIPT_FORMAT:
        raise ProtocolError('Unsupported receipt version.')
    for field in ('installationId', 'brokerId', 'commandId', 'runId'):
        identity(value[field])
    integer(value['journalSequence'], 1)
    sha256(value['dispatchSha256'])
    sha256(value['requestSha256'])
    sha256(value['previousReceiptSha256'])
    if not isinstance(value['state'], str) or not 1 <= len(value['state']) <= 64 or not isinstance(value['body'], dict):
        raise ProtocolError('Invalid receipt body/state.')
    unsigned = {key: item for key, item in value.items() if key != 'mac'}
    if not hmac.compare_digest(_mac(unsigned, key), sha256(value['mac'])):
        raise ProtocolError('Receipt authentication failed.')
    if digest({key: item for key, item in unsigned.items() if key != 'sha256'}) != sha256(value['sha256']):
        raise ProtocolError('Receipt digest mismatch.')
    if request is not None and any(value[field] != request[field] for field in ('installationId', 'commandId', 'runId', 'dispatchSha256')):
        raise ProtocolError('Receipt request binding mismatch.')
    if request is not None and value['requestSha256'] != digest(request):
        raise ProtocolError('Receipt authenticates different original request bytes.')
    if previous_sha256 is not None and value['previousReceiptSha256'] != previous_sha256:
        raise ProtocolError('Receipt chain mismatch.')
    if sequence is not None and value['journalSequence'] != sequence:
        raise ProtocolError('Receipt sequence mismatch.')
    return value


def make_launch_metadata(run_id, dispatch_sha256, template, permit_sha256, *, max_output_bytes, input_artifacts):
    return validate_launch_metadata({'format': LAUNCH_FORMAT, 'runId': run_id,
        'dispatchSha256': dispatch_sha256, 'jobSha256': digest(template['job']),
        'permitSha256': permit_sha256, 'contextTemplateSha256': digest(template),
        'compositionSha256': digest(template['compositionManifest']),
        'authorityBindingSha256': digest(template['authorityBinding']),
        'deadline': template['deadline'], 'maxOutputBytes': max_output_bytes,
        'maxDiagnosticBytes': MAX_DIAGNOSTIC_BYTES, 'inputArtifacts': input_artifacts})


def validate_input_artifacts(value, *, job=None):
    exact(value, {'DOCUMENT', 'INVENTORY'})
    document = exact(value['DOCUMENT'], {'sha256', 'sizeBytes'})
    sha256(document['sha256'])
    integer(document['sizeBytes'], 1, MAX_INPUT_BYTES)
    inventory = value['INVENTORY']
    if inventory is not None:
        exact(inventory, {'sha256', 'sizeBytes', 'bundleSha256'})
        sha256(inventory['sha256'])
        sha256(inventory['bundleSha256'])
        integer(inventory['sizeBytes'], 1, MAX_INVENTORY_INPUT_BYTES)
    if job is not None:
        if not isinstance(job, dict) or job.get('format') not in ('M02_DOCUMENT_INVENTORY_JOB_V1', 'M02_DOCUMENT_JOB_V1'):
            raise ProtocolError('Typed document job required.')
        blob = job.get('inputBlob')
        if not isinstance(blob, dict) or document != {'sha256': blob.get('sha256'), 'sizeBytes': blob.get('sizeBytes')}:
            raise ProtocolError('Sealed document descriptor differs from admitted input.')
        integer(blob['sizeBytes'], 1, MAX_INPUT_BYTES)
        sha256(blob['sha256'])
        dependencies = job.get('dependencyRefs')
        if not isinstance(dependencies, (list, tuple)) or len(dependencies) > 1000:
            raise ProtocolError('Bounded job dependency references required.')
        for entry in dependencies:
            exact(entry, {'kind', 'id', 'sha256'})
            if not isinstance(entry['kind'], str) or not 1 <= len(entry['kind']) <= 64 or not isinstance(entry['id'], str) or not 1 <= len(entry['id']) <= 512:
                raise ProtocolError('Bounded dependency identity required.')
            sha256(entry['sha256'])
        refs = [entry for entry in dependencies if isinstance(entry, dict) and entry.get('kind') == 'DOCUMENT_INVENTORY']
        if job['format'] == 'M02_DOCUMENT_INVENTORY_JOB_V1':
            if inventory is not None or refs:
                raise ProtocolError('Structural job forbids retained inventory artifact/dependency.')
        elif (inventory is None or len(refs) != 1 or refs[0] != {'kind': 'DOCUMENT_INVENTORY',
                'id': inventory['bundleSha256'], 'sha256': inventory['bundleSha256']}):
            raise ProtocolError('PAGE requires exactly one retained inventory bundle dependency.')
    return value


def decode_inventory_artifact(raw, descriptor, *, page_job):
    """Finite host transport checks; child additionally uses typed shared helper."""
    if not isinstance(raw, bytes) or len(raw) != descriptor['sizeBytes'] or hashlib.sha256(raw).hexdigest() != descriptor['sha256']:
        raise ProtocolError('Retained inventory raw hash/size mismatch.')
    bundle = exact(decode_json(raw, MAX_INVENTORY_INPUT_BYTES), {'format', 'job', 'result'})
    if bundle['format'] != 'M02_DOCUMENT_INVENTORY_INPUT_V1' or digest(bundle) != descriptor['bundleSha256']:
        raise ProtocolError('Retained inventory canonical bundle binding mismatch.')
    original, result = bundle['job'], bundle['result']
    if (not isinstance(original, dict) or original.get('format') != 'M02_DOCUMENT_INVENTORY_JOB_V1'
            or not isinstance(result, dict) or result.get('format') != 'M02_DOCUMENT_INVENTORY_RESULT_V1'
            or len(canonical_bytes(original)) > MAX_INVENTORY_JOB_BYTES
            or len(canonical_bytes(result)) > MAX_INVENTORY_RESULT_BYTES
            or result.get('jobSha256') != digest(original)):
        raise ProtocolError('Original inventory job/result binding or component ceiling failed.')
    for key in ('inputBlob', 'captureRef', 'projectId', 'requestId', 'requestVersion',
            'requestFingerprint', 'grantRef', 'restoreGeneration'):
        if key not in original or key not in page_job or original[key] != page_job[key]:
            raise ProtocolError('Retained inventory differs from current input/source/access binding.')
    retained = 'retainedBasisRef' in original or 'retainedBasisRef' in page_job
    if retained:
        for job in (original, page_job):
            ref = exact(job.get('retainedBasisRef'), {'kind', 'inputId', 'sha256'})
            if ref['kind'] != 'RETAINED_PROCESSING' or job.get('grantRef') is not None:
                raise ProtocolError('Retained PROCESS inventory requires exact basis and JSON null grant.')
            sha256(ref['inputId'])
            sha256(ref['sha256'])
        if original['retainedBasisRef'] != page_job['retainedBasisRef']:
            raise ProtocolError('Retained inventory PROCESS basis differs from page job.')
    for key in ('inputBlob', 'captureRef') + (() if retained else ('grantRef',)):
        if not isinstance(original[key], dict) or not original[key]:
            raise ProtocolError('Typed retained inventory references required.')
    for key in ('projectId', 'requestId', 'restoreGeneration'):
        if not isinstance(original[key], str) or not 1 <= len(original[key]) <= 128:
            raise ProtocolError('Typed retained inventory binding required.')
    integer(original['requestVersion'], 1)
    sha256(original['requestFingerprint'])
    validate_input_artifacts({'DOCUMENT': {'sha256': page_job['inputBlob']['sha256'],
        'sizeBytes': page_job['inputBlob']['sizeBytes']}, 'INVENTORY': descriptor}, job=page_job)
    return bundle


def validate_launch_metadata(value):
    exact(value, LAUNCH_KEYS)
    if value['format'] != LAUNCH_FORMAT:
        raise ProtocolError('Unsupported sealed launch version.')
    identity(value['runId'])
    for field in LAUNCH_KEYS - {'format', 'runId', 'deadline', 'maxOutputBytes', 'maxDiagnosticBytes', 'inputArtifacts'}:
        sha256(value[field])
    validate_input_artifacts(value['inputArtifacts'])
    exact(value['deadline'], DEADLINE_KEYS)
    integer(value['deadline']['attemptDeadlineMonotonicMilliseconds'], 1)
    if not isinstance(value['deadline']['hostBootId'], str) or not 1 <= len(value['deadline']['hostBootId']) <= 128:
        raise ProtocolError('Original boot identity required.')
    if not isinstance(value['deadline']['attemptDeadlineAt'], str) or len(value['deadline']['attemptDeadlineAt']) > 64:
        raise ProtocolError('Original UTC deadline required.')
    integer(value['maxOutputBytes'], 1, MAX_OUTPUT_BYTES)
    if value['maxDiagnosticBytes'] != MAX_DIAGNOSTIC_BYTES:
        raise ProtocolError('Fixed diagnostic ceiling required.')
    return value


def validate_launch_input(raw, metadata):
    """Verify sealed transport binding; caller also validates child-local schema,
    actual installed composition, Linux boot and both original deadlines.
    """
    metadata = validate_launch_metadata(metadata)
    value = exact(decode_json(raw), {'format', 'context'})
    if value['format'] != LAUNCH_INPUT_FORMAT:
        raise ProtocolError('Unsupported launch input.')
    context = exact(value['context'], CONTEXT_KEYS)
    exact(context['dispatchRef'], {'dispatchId', 'sha256'})
    validate_input_artifacts(metadata['inputArtifacts'], job=context['job'])
    template = {key: item for key, item in context.items() if key != 'permit'}
    if (hashlib.sha256(sha256(context['permit']).encode('ascii')).hexdigest() != metadata['permitSha256']
            or digest(template) != metadata['contextTemplateSha256']
            or digest(context['job']) != metadata['jobSha256']
            or digest(context['compositionManifest']) != metadata['compositionSha256']
            or digest(context['authorityBinding']) != metadata['authorityBindingSha256']
            or context['deadline'] != metadata['deadline']
            or context['dispatchRef']['sha256'] != metadata['dispatchSha256']):
        raise ProtocolError('Sealed launch binding mismatch.')
    return context


def encode_completion_frames(payload, *, run_id, dispatch_sha256, job_sha256,
                             max_output_bytes=MAX_OUTPUT_BYTES):
    """Yield LF-terminated canonical JSON bytes; payload is exact completion bytes."""
    identity(run_id)
    sha256(dispatch_sha256)
    sha256(job_sha256)
    integer(max_output_bytes, 1, MAX_OUTPUT_BYTES)
    if not isinstance(payload, bytes) or not 1 <= len(payload) <= max_output_bytes:
        raise ProtocolError('Completion byte ceiling exceeded.')
    yield canonical_bytes({'format': OUTPUT_FORMAT, 'runId': run_id,
        'dispatchSha256': dispatch_sha256, 'jobSha256': job_sha256}) + b'\n'
    for index, offset in enumerate(range(0, len(payload), MAX_CHUNK_BYTES)):
        data = payload[offset:offset + MAX_CHUNK_BYTES]
        yield canonical_bytes({'index': index, 'data': base64.b64encode(data).decode('ascii'),
            'sha256': hashlib.sha256(data).hexdigest()}) + b'\n'
    yield canonical_bytes({'lengthBytes': len(payload), 'sha256': hashlib.sha256(payload).hexdigest()}) + b'\n'


def decode_completion_frames(stream, *, run_id, dispatch_sha256, job_sha256,
                             max_output_bytes=MAX_OUTPUT_BYTES):
    integer(max_output_bytes, 1, MAX_OUTPUT_BYTES)
    total_wire = 0
    def line():
        nonlocal total_wire
        raw = stream.readline(MAX_FRAME_BYTES + 1)
        total_wire += len(raw)
        if not raw or len(raw) > MAX_FRAME_BYTES or not raw.endswith(b'\n') or total_wire > MAX_FRAMED_BYTES:
            raise ProtocolError('Incomplete or oversized output frame.')
        return decode_json(raw, MAX_FRAME_BYTES)
    header = exact(line(), {'format', 'runId', 'dispatchSha256', 'jobSha256'})
    if header != {'format': OUTPUT_FORMAT, 'runId': run_id,
            'dispatchSha256': dispatch_sha256, 'jobSha256': job_sha256}:
        raise ProtocolError('Output identity mismatch.')
    result, index = bytearray(), 0
    while True:
        frame = line()
        if not isinstance(frame, dict):
            raise ProtocolError('Expected an output frame object.')
        if set(frame) == {'lengthBytes', 'sha256'}:
            integer(frame['lengthBytes'], 1, max_output_bytes)
            if frame['lengthBytes'] != len(result) or sha256(frame['sha256']) != hashlib.sha256(result).hexdigest():
                raise ProtocolError('Output final digest/length mismatch.')
            if stream.read(1):
                raise ProtocolError('Unexpected data after completion.')
            return bytes(result)
        exact(frame, {'index', 'data', 'sha256'})
        if integer(frame['index']) != index:
            raise ProtocolError('Noncontiguous output chunk.')
        data = chunk_bytes(frame)
        if len(result) + len(data) > max_output_bytes:
            raise ProtocolError('Completion byte ceiling exceeded.')
        result.extend(data)
        index += 1
