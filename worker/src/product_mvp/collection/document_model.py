"""Strict, inert document worker values. No I/O, grants or business decisions.

These schemas describe evidence supplied by an adapter; validation is neither
engine execution nor independent evaluation of the adapter's claims.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
import hashlib
import json
import math
import re

from .html_model import freeze

JOB_VERSION = 'M02_DOCUMENT_JOB_V1'
RESULT_VERSION = 'M02_DOCUMENT_RESULT_V1'
ROUTES = frozenset({'NATIVE', 'LAYOUT', 'OCR', 'RASTER_ONLY_OCR', 'RENDER'})
CONTENT_STATES = frozenset({'TEXT', 'SOURCE_EMPTY', 'DASH', 'MARK_X', 'ABSENT', 'UNRECOGNIZED', 'UNKNOWN'})


class DocumentError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def invalid(message, code='DOCUMENT_CONTRACT_INVALID'):
    raise DocumentError(code, message)


def integer(value, minimum=0, maximum=2**63 - 1):
    return type(value) is int and minimum <= value <= maximum


def finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def contract(function):
    """Keep malformed JSON failures at a stable typed public boundary."""
    from functools import wraps
    @wraps(function)
    def checked(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except DocumentError:
            raise
        except (TypeError, KeyError, IndexError, AttributeError, OverflowError, UnicodeError, RecursionError) as error:
            raise DocumentError('DOCUMENT_CONTRACT_INVALID', 'Malformed document value.') from error
    return checked


def text(value, maximum=512, *, empty=False):
    return (isinstance(value, str) and (empty or bool(value)) and len(value) <= maximum
            and not any(ord(char) < 32 for char in value))


def sha256(value):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{64}', value) is not None


def exact(value, keys, label):
    if not isinstance(value, Mapping) or set(value) != set(keys):
        invalid(f'{label} requires exactly {", ".join(sorted(keys))}.')
    return value


def sequence(value, maximum, label):
    if not isinstance(value, (list, tuple)) or len(value) > maximum:
        invalid(f'{label} must be a bounded array.')
    return value


@dataclass(frozen=True)
class DocumentLimits:
    """Installation ceilings, tighten-only. Page quotas are separate reservations."""
    max_input_bytes: int = 50 * 1024 * 1024
    max_output_bytes: int = 60 * 1024 * 1024
    max_pages: int = 100
    max_page_count: int = 1_000_000
    max_tokens: int = 100_000
    max_tables: int = 1_000
    max_cells: int = 20_000
    max_grid_slots: int = 200_000
    max_observations: int = 20_000
    max_gaps: int = 20_000
    max_text_chars: int = 10 * 1024 * 1024
    max_string_chars: int = 100_000
    max_objects: int = 1_000_000
    max_depth: int = 32
    max_transforms: int = 1_000
    max_derivatives: int = 1_000
    max_pixels: int = 40_000_000
    max_raster_bytes: int = 1024 * 1024 * 1024
    max_memory_bytes: int = 4 * 1024**3
    max_temporary_bytes: int = 4 * 1024**3
    max_elapsed_milliseconds: int = 300_000

    def __post_init__(self):
        for item in fields(self):
            if not integer(getattr(self, item.name), 1, item.default):
                invalid(f'{item.name} must be a positive integer no larger than {item.default}.')

    def to_payload(self):
        return asdict(self)

    @classmethod
    def from_value(cls, value=None):
        if value is None:
            return cls()
        if isinstance(value, cls):
            return value
        exact(value, {f.name for f in fields(cls)}, 'limits')
        return cls(**value)


@contract
def bounded_value(value, limits=None):
    """Check depth/objects/text before copying or serializing untrusted JSON."""
    limits = DocumentLimits.from_value(limits)
    count = chars = 0
    active = set()

    def walk(item, depth):
        nonlocal count, chars
        count += 1
        if depth > limits.max_depth or count > limits.max_objects:
            invalid('Document JSON nesting/object ceiling exceeded.', 'DOCUMENT_OUTPUT_LIMIT')
        if isinstance(item, str):
            chars += len(item)
            if len(item) > limits.max_string_chars or chars > limits.max_text_chars:
                invalid('Document text ceiling exceeded.', 'DOCUMENT_OUTPUT_LIMIT')
            return item
        if item is None or type(item) is bool or type(item) is int:
            if type(item) is int and not -(2**63) <= item <= 2**63 - 1:
                invalid('JSON integer outside signed 64-bit range.')
            return item
        if type(item) is float:
            if not math.isfinite(item):
                invalid('Document JSON must be finite.')
            return item
        if isinstance(item, (Mapping, list, tuple)):
            identity = id(item)
            if identity in active:
                invalid('Document JSON cannot contain cycles.')
            active.add(identity)
            if isinstance(item, Mapping):
                result = {}
                for key, child in item.items():
                    if not isinstance(key, str):
                        invalid('JSON keys must be strings.')
                    walk(key, depth + 1)
                    result[key] = walk(child, depth + 1)
            else:
                result = [walk(child, depth + 1) for child in item]
            active.remove(identity)
            return result
        invalid('Only plain JSON-compatible document values are accepted.')

    result = walk(value, 0)
    encoded = json.dumps(result, sort_keys=True, ensure_ascii=False, allow_nan=False,
                         separators=(',', ':')).encode('utf-8')
    if len(encoded) > limits.max_output_bytes:
        invalid('Document output byte ceiling exceeded.', 'DOCUMENT_OUTPUT_LIMIT')
    return result


def canonical_digest(value):
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                         separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def validate_blob_ref(value, maximum):
    exact(value, {'format', 'sha256', 'sizeBytes', 'accessDomainHash', 'storageKey'}, 'blob reference')
    if (value['format'] != 'M02_BLOB_REF_V1' or not sha256(value['sha256'])
            or not sha256(value['accessDomainHash']) or not integer(value['sizeBytes'], 0, maximum)):
        invalid('Invalid immutable blob reference.')
    expected = f"objects/{value['accessDomainHash']}/{value['sha256'][:2]}/{value['sha256']}.bin"
    if value['storageKey'] != expected:
        invalid('Blob key must be derived from its verified partition and digest.')


BINDING_KEYS = frozenset({'projectId', 'requestId', 'requestVersion', 'requestFingerprint',
    'planCompatibilitySha256', 'workId', 'attemptId', 'assignmentGeneration',
    'restoreGeneration', 'grantRef', 'captureRef', 'reservationId'})
JOB_KEYS = BINDING_KEYS | {'format', 'inputBlob', 'physicalPages', 'route', 'reasonCode',
                         'dependencyRefs', 'composition', 'limits'}


@contract
def validate_document_job(value, limits=None):
    installation = DocumentLimits.from_value(limits)
    value = bounded_value(value, installation)
    retained = 'retainedBasisRef' in value
    exact(value, JOB_KEYS | ({'retainedBasisRef'} if retained else set()), 'document job')
    if value['format'] != JOB_VERSION:
        invalid('Unsupported document job version.')
    for key in ('projectId', 'requestId', 'workId', 'attemptId', 'restoreGeneration', 'reservationId', 'reasonCode'):
        if not text(value[key], 128):
            invalid(f'Invalid job {key}.')
    for key in ('requestVersion', 'assignmentGeneration'):
        if not integer(value[key], 1):
            invalid(f'Invalid job {key}.')
    for key in ('requestFingerprint', 'planCompatibilitySha256'):
        if not sha256(value[key]):
            invalid(f'Invalid job {key}.')
    if retained:
        validate_retained_basis_ref(value['retainedBasisRef'])
        if value['grantRef'] is not None:
            invalid('Retained PROCESS jobs require JSON null grantRef.')
    else:
        exact(value['grantRef'], {'grantId', 'revision', 'sha256'}, 'grant reference')
        if (not text(value['grantRef']['grantId']) or not integer(value['grantRef']['revision'], 1)
                or not sha256(value['grantRef']['sha256'])):
            invalid('Invalid grant reference.')
    exact(value['captureRef'], {'captureId', 'sha256'}, 'capture reference')
    if not text(value['captureRef']['captureId']) or not sha256(value['captureRef']['sha256']):
        invalid('Invalid original capture reference.')
    effective = DocumentLimits.from_value(value['limits'])
    if any(getattr(effective, f.name) > getattr(installation, f.name) for f in fields(effective)):
        invalid('Job limits cannot exceed installation limits.')
    validate_blob_ref(value['inputBlob'], effective.max_input_bytes)
    if value['inputBlob']['sizeBytes'] == 0:
        invalid('Document input cannot be empty.')
    pages = sequence(value['physicalPages'], effective.max_pages, 'physicalPages')
    if not pages or any(not integer(p, 1, effective.max_page_count) for p in pages) or len(set(pages)) != len(pages):
        invalid('Explicit unique physical pages are required.')
    if value['route'] not in ROUTES:
        invalid('Unsupported document route.')
    for ref in sequence(value['dependencyRefs'], 1000, 'dependencyRefs'):
        exact(ref, {'kind', 'id', 'sha256'}, 'dependency reference')
        if not text(ref['kind'], 64) or not text(ref['id']) or not sha256(ref['sha256']):
            invalid('Invalid immutable dependency reference.')
    composition = exact(value['composition'], {'id', 'version', 'sha256', 'modelsSha256',
        'optionsSha256', 'languages', 'device', 'threads'}, 'composition')
    if (not text(composition['id']) or not text(composition['version'], 128)
            or not text(composition['device'], 64) or not integer(composition['threads'], 1, 64)
            or any(not sha256(composition[k]) for k in ('sha256', 'modelsSha256', 'optionsSha256'))):
        invalid('Exact document composition is required.')
    langs = sequence(composition['languages'], 16, 'languages')
    if not langs or len(set(langs)) != len(langs) or any(not text(lang, 32) for lang in langs):
        invalid('Explicit unique document languages are required.')
    return freeze(value)


def validate_retained_basis_ref(value):
    exact(value, {'kind', 'inputId', 'sha256'}, 'retained PROCESS basis reference')
    if (value['kind'] != 'RETAINED_PROCESSING' or not sha256(value['inputId'])
            or not sha256(value['sha256'])):
        invalid('Exact retained PROCESS basis reference required.')
    return value


def job_bindings(job):
    keys = BINDING_KEYS | ({'retainedBasisRef'} if 'retainedBasisRef' in job else set())
    return {key: job[key] for key in sorted(keys)}
