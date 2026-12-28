"""Bounded retained inventory input for a native PAGE child.

The parent resolves original authority/composition and current eligibility before
sealing this dependency. Child validation checks retained structure and original
input correspondence; it does not grant access or establish repair correctness.
"""
import json

from .document_model import (bounded_value, canonical_digest, contract, exact,
    freeze, invalid, validate_document_job)
from .document_runtime_contract import (MAX_CONTEXT_BYTES, MAX_COMPLETION_BYTES,
    decode_document_json, inventory_allows_page_work, validate_inventory_job,
    validate_inventory_result)

INVENTORY_INPUT_VERSION = 'M02_DOCUMENT_INVENTORY_INPUT_V1'
INVENTORY_INPUT_FILE = '/input/inventory.json'
MAX_INVENTORY_INPUT_BYTES = 10 * 1024 * 1024
MAX_INVENTORY_JOB_BYTES = MAX_CONTEXT_BYTES
MAX_INVENTORY_RESULT_BYTES = MAX_COMPLETION_BYTES


def _size(value):
    return len(json.dumps(value, sort_keys=True, ensure_ascii=False,
        separators=(',', ':'), allow_nan=False).encode('utf-8'))


def _bundle(value):
    value = bounded_value(value)
    exact(value, {'format', 'job', 'result'}, 'retained inventory input')
    if value['format'] != INVENTORY_INPUT_VERSION:
        invalid('Unsupported retained inventory input version.')
    job = validate_inventory_job(value['job'])
    result = validate_inventory_result(value['result'], job)
    if (_size(job) > MAX_INVENTORY_JOB_BYTES or _size(result) > MAX_INVENTORY_RESULT_BYTES
            or _size(value) > MAX_INVENTORY_INPUT_BYTES):
        invalid('Retained inventory input exceeds its wire ceiling.', 'DOCUMENT_OUTPUT_LIMIT')
    return freeze(value)


@contract
def build_document_inventory_input(job, result):
    """Retain the original inventory job/result, without rewriting either one."""
    return _bundle({'format': INVENTORY_INPUT_VERSION, 'job': job, 'result': result})


@contract
def inventory_input_ref(bundle):
    """Bundle dependency differs from checkpoint.inventoryRef (result-only hash)."""
    digest = canonical_digest(_bundle(bundle))
    return freeze({'kind': 'DOCUMENT_INVENTORY', 'id': digest, 'sha256': digest})


@contract
def validate_document_inventory_input(value, *, page_job):
    """Require the exact retained bundle before PAGE work, never re-inventory.

    Legacy V1 job readers remain unchanged. Actual PAGE launch requires this
    additional dependency; the sealed launcher separately binds the uploaded
    bytes, and parent acceptance resolves full original authority and manifests.
    """
    bundle = _bundle(value)
    page_job = validate_document_job(page_job)
    if len(page_job['physicalPages']) != 1:
        invalid('Native PAGE launch requires one original physical page.')
    refs = [ref for ref in page_job['dependencyRefs'] if ref['kind'] == 'DOCUMENT_INVENTORY']
    if canonical_digest(refs) != canonical_digest([inventory_input_ref(bundle)]):
        invalid('PAGE job must bind exactly its retained inventory input.', 'DOCUMENT_LINEAGE_MISMATCH')
    job, result = bundle['job'], bundle['result']
    for key in ('projectId', 'requestId', 'requestVersion', 'requestFingerprint',
                'captureRef', 'inputBlob', 'grantRef', 'restoreGeneration'):
        if canonical_digest(job[key]) != canonical_digest(page_job[key]):
            invalid('Retained inventory changed original PAGE lineage: ' + key,
                    'DOCUMENT_LINEAGE_MISMATCH')
    if canonical_digest(job.get('retainedBasisRef')) != canonical_digest(page_job.get('retainedBasisRef')):
        invalid('Retained inventory changed original PAGE PROCESS basis.', 'DOCUMENT_LINEAGE_MISMATCH')
    if any(ref['kind'] == 'DOCUMENT_INVENTORY' for ref in job['dependencyRefs']):
        invalid('Structural inventory cannot depend on another inventory input.')
    inventory = result['inventory']
    if result['executionOutcome'] not in {'SUCCESS', 'PARTIAL'} or not inventory_allows_page_work(inventory):
        invalid('Unusable retained inventory cannot unlock PAGE work.')
    if inventory['pageCount'] is not None and page_job['physicalPages'][0] > inventory['pageCount']:
        invalid('PAGE target exceeds the retained original structural extent.')
    return bundle


@contract
def decode_inventory_input(raw, *, page_job):
    """Caller first bounds its file read to MAX_INVENTORY_INPUT_BYTES + 1."""
    value = decode_document_json(raw, maximum_bytes=MAX_INVENTORY_INPUT_BYTES)
    return validate_document_inventory_input(value, page_job=page_job)
