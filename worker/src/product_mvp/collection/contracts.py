"""Versioned M02 contracts. Hashes identify content; they never grant access."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, TypedDict
from uuid import UUID

from product_mvp.inputs.intake.store import digest

SERIALIZATION = 'M02_CANONICAL_JSON_V1'
SLUG_POLICY = 'SITEMAP_SELECTION_V3'
EXPECTED_KEYS = frozenset({'activeTaskId', 'producerGeneration', 'restoreGeneration',
    'snapshotId', 'snapshotHash', 'appliedContextVersion', 'selectionVersion',
    'selectionDigest', 'columnPolicyHash', 'rulesHash', 'markRevision',
    'collectionHeadRevision', 'configurationRevision', 'grantRevision'})


class CollectionError(ValueError):
    def __init__(self, code: str, message: str, status: int = 422, **details):
        super().__init__(message)
        self.code, self.status, self.details = code, status, details

    def payload(self):
        return {'code': self.code, 'message': str(self), **self.details}


def fail(code, message, status=422, **details):
    raise CollectionError(code, message, status, **details)


def bounded_json(value, *, maximum=256_000_000):
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
        if len(encoded.encode()) > maximum:
            raise ValueError()
        return json.loads(encoded)
    except (ValueError, TypeError, RecursionError):
        fail('INVALID_JSON', 'Expected finite bounded JSON.')


def project(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', value):
        fail('INVALID_PROJECT', 'Invalid project identifier.')
    return value


def sha256(value):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{64}', value) is not None


def strict_integer(value, minimum=0, maximum=2**63-1):
    return type(value) is int and minimum <= value <= maximum


def command(body):
    body = bounded_json(body, maximum=32_000)
    if not isinstance(body, dict) or set(body) != {'commandId', 'preparedTask', 'expected'}:
        fail('INVALID_COMMAND', 'Supply commandId, preparedTask and complete expected basis only.')
    try:
        if not isinstance(body['commandId'], str):
            raise ValueError()
        body['commandId'] = str(UUID(body['commandId']))
    except (ValueError, TypeError):
        fail('INVALID_COMMAND', 'commandId must be a UUID.')
    task = body['preparedTask']
    if (not isinstance(task, dict) or set(task) != {'taskId', 'taskRevision', 'manifestSha256'}
            or not isinstance(task['taskId'], str) or not 1 <= len(task['taskId']) <= 100
            or not strict_integer(task['taskRevision'], 1) or not sha256(task['manifestSha256'])):
        fail('INVALID_COMMAND', 'Invalid prepared task reference.')
    expected = body['expected']
    if not isinstance(expected, dict) or set(expected) != EXPECTED_KEYS:
        fail('EXPECTED_BASIS_REQUIRED', 'Echo all fourteen expected fields from GET.')
    for key in ('producerGeneration', 'markRevision', 'selectionVersion', 'collectionHeadRevision', 'configurationRevision', 'grantRevision'):
        if not strict_integer(expected[key]):
            fail('INVALID_COMMAND', 'Expected revisions must be strict nonnegative integers.', path='expected.' + key)
    for key in ('snapshotId', 'snapshotHash', 'selectionDigest', 'columnPolicyHash', 'rulesHash'):
        if not sha256(expected[key]):
            fail('INVALID_COMMAND', 'Expected SHA-256 reference.', path='expected.' + key)
    for key in ('activeTaskId', 'restoreGeneration', 'appliedContextVersion'):
        if not isinstance(expected[key], str) or not 1 <= len(expected[key]) <= 128:
            fail('INVALID_COMMAND', 'Expected a versioned object identity.', path='expected.' + key)
    return body


@dataclass(frozen=True)
class ObjectRef:
    kind: str
    id: str
    version: str | int
    sha256: str
    serialization: str = SERIALIZATION

    def __post_init__(self):
        valid_version = strict_integer(self.version, 1) or (isinstance(self.version, str) and 1 <= len(self.version) <= 128)
        if (not isinstance(self.kind, str) or not 1 <= len(self.kind) <= 64
                or not isinstance(self.id, str) or not 1 <= len(self.id) <= 512
                or not sha256(self.sha256) or not valid_version or self.serialization != SERIALIZATION):
            fail('INVALID_OBJECT_REF', 'Object reference requires kind, identity, version and digest.')


class PreparedTaskRef(TypedDict):
    projectId: str
    taskId: str
    taskRevision: int
    workflowRevision: int
    manifestSha256: str
    snapshotId: str
    snapshotHash: str
    producerGeneration: int
    restoreGeneration: str


class Goal(TypedDict):
    goalId: str
    columnIndex: int
    field: str
    inputRole: str
    allowedOperation: str
    materialClasses: list[str]
    reasonRef: dict[str, Any]


class CollectionRow(TypedDict):
    rowId: str
    ordinal: int
    snapshotId: str
    sourceSpreadsheetId: str
    sourceSheetId: int
    sourceRow: int
    partText: str
    cellRefs: list[dict]
    contextVersion: str
    protectedValues: list[dict]
    goals: list[Goal]


class CollectionRequestV1(TypedDict):
    projectId: str
    requestId: str
    requestVersion: int
    fingerprint: str


class InputBindings(TypedDict):
    appliedContext: dict
    applicationReceipt: str
    selection: dict
    columnPolicy: dict
    rules: dict
    snapshot: dict
    markBinding: dict | None


class AdmissionReceiptV1(TypedDict):
    receiptId: str
    commandId: str
    commandHash: str
    disposition: str
    defects: list[dict]


class GateResult(TypedDict):
    aggregateCurrent: bool
    operationScopes: list[dict]
    restoreState: str
    currentRestoreGeneration: str
    configRevision: int
    grantRevision: int
    allowed: bool
    reasonCodes: list[str]
    checkedAt: str
