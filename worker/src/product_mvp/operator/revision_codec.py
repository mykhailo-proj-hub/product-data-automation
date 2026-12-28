"""Lossless storage codec for sealed reviews; semantic revision hashes are untouched.

Callers pass the *already filtered* V1 writer payload. This module does not
validate approval policy, current authority or semantic revision identity.
Canonical UTF-8 bytes, rather than a database JSON renderer, are authoritative.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
import math
from collections.abc import Callable, Mapping, Sequence
from typing import Any

FORMAT = 'SEALED_REVIEW_V2'
CAPSULE_FORMAT = 'SEALED_REVIEW_CAPSULE_V2'
METADATA_KEY = '_revisionStorage'
AUTHORITY_FIELDS = ('_emptySourceAuthority', '_rowNotFoundAuthority', '_rowLeaveEmptyAuthority')
BASIS_KEYS = ('request', 'plan', 'work', 'bindings', 'events')
REPLAY_KEYS = ('report', 'reviewTargets')
KINDS = frozenset({'root-remainder', 'authority-row', 'authority-map',
                   *(f'authority-basis-{key}' for key in BASIS_KEYS)})


class RevisionCodecError(ValueError):
    """Explicit invalid V2 storage or unsupported JSON value."""


class JSONDomainError(RevisionCodecError):
    pass


class RevisionIntegrityError(RevisionCodecError):
    pass


@dataclass(frozen=True)
class Capsule:
    project_id: str
    run_id: str
    review_kind: str
    kind: str
    sha256: bytes
    canonical_bytes: bytes


@dataclass(frozen=True)
class EncodedRevision:
    payload: dict[str, Any]
    canonical_bytes: bytes
    storage_sha256: bytes
    capsules: tuple[Capsule, ...]


def canonical_bytes(value: Any) -> bytes:
    """Canonical JSON, preserving null/bool/int/float and rejecting coercions."""
    active: set[int] = set()

    def validate(node):
        typ = type(node)
        if isinstance(node, (str, int)) or node is None:
            return
        if isinstance(node, float):
            if not math.isfinite(node):
                raise JSONDomainError('Non-finite JSON number')
            return
        if not isinstance(node, (dict, list, tuple)):
            raise JSONDomainError(f'Unsupported JSON type: {typ.__name__}')
        identity = id(node)
        if identity in active:
            raise JSONDomainError('Cyclic JSON input')
        active.add(identity)
        try:
            if isinstance(node, dict):
                for key, child in node.items():
                    if not isinstance(key, str):
                        raise JSONDomainError('JSON object keys must be strings')
                    validate(child)
            else:
                for child in node:
                    validate(child)
        finally:
            active.remove(identity)

    try:
        validate(value)
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                          allow_nan=False).encode('utf-8')
    except JSONDomainError:
        raise
    except (ValueError, UnicodeError, RecursionError, OverflowError) as error:
        raise JSONDomainError('Unsupported JSON encoding') from error


def _parse(raw: bytes) -> Any:
    if type(raw) is not bytes:
        raise RevisionIntegrityError('Canonical storage must be bytes')

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise RevisionIntegrityError('Duplicate JSON key')
            result[key] = value
        return result

    def constant(value):
        raise RevisionIntegrityError('Non-finite stored JSON number')

    try:
        value = json.loads(raw.decode('utf-8'), object_pairs_hook=pairs, parse_constant=constant)
        if canonical_bytes(value) != raw:
            raise RevisionIntegrityError('Non-canonical storage bytes')
        return value
    except RevisionIntegrityError:
        raise
    except (ValueError, UnicodeError, RecursionError, JSONDomainError) as error:
        raise RevisionIntegrityError('Invalid canonical storage JSON') from error


def _scope(project_id, run_id, review_kind):
    if any(type(value) is not str or not value for value in (project_id, run_id, review_kind)):
        raise RevisionIntegrityError('Invalid revision scope')
    return {'projectId': project_id, 'runId': run_id, 'reviewKind': review_kind}


def _ref(value, expected_kind=None):
    if type(value) is not dict or set(value) != {'kind', 'sha256'}:
        raise RevisionIntegrityError('Invalid capsule reference')
    kind, sha = value['kind'], value['sha256']
    if type(kind) is not str or kind not in KINDS or (expected_kind is not None and kind != expected_kind):
        raise RevisionIntegrityError('Wrong capsule kind')
    if type(sha) is not str or len(sha) != 64 or any(c not in '0123456789abcdef' for c in sha):
        raise RevisionIntegrityError('Invalid capsule digest')
    return kind, sha


def verify_capsule(capsule: Capsule, *, project_id: str, run_id: str,
                   review_kind: str, kind: str, sha256: str | None = None) -> Any:
    """Verify recorded bytes and typed scope, returning a newly parsed value."""
    scope = _scope(project_id, run_id, review_kind)
    if not isinstance(capsule, Capsule) or kind not in KINDS:
        raise RevisionIntegrityError('Invalid capsule record')
    if (capsule.project_id, capsule.run_id, capsule.review_kind, capsule.kind) != (project_id, run_id, review_kind, kind):
        raise RevisionIntegrityError('Foreign capsule scope or kind')
    if type(capsule.canonical_bytes) is not bytes:
        raise RevisionIntegrityError('Canonical capsule storage must be bytes')
    if type(capsule.sha256) is not bytes or len(capsule.sha256) != 32:
        raise RevisionIntegrityError('Invalid capsule stored digest')
    if hashlib.sha256(capsule.canonical_bytes).digest() != capsule.sha256:
        raise RevisionIntegrityError('Capsule bytes/digest mismatch')
    if sha256 is not None and capsule.sha256.hex() != sha256:
        raise RevisionIntegrityError('Capsule reference/digest mismatch')
    body = _parse(capsule.canonical_bytes)
    if type(body) is not dict or set(body) != {'format', *scope, 'kind', 'value'}:
        raise RevisionIntegrityError('Invalid capsule body')
    if body['format'] != CAPSULE_FORMAT or body['kind'] != kind or any(body[k] != v for k, v in scope.items()):
        raise RevisionIntegrityError('Capsule body domain mismatch')
    return body['value']


def verify_root(payload: dict | None, recorded_bytes: bytes, storage_sha256: bytes, *,
                project_id: str, run_id: str, review_kind: str) -> dict:
    """Check exact root JSON against recorded bytes; use returned bytes-parsed root.

    Pass payload=None only after the database has verified its parsed mirror.
    Database adapters that normalize numeric JSON renderings must compare their
    JSONB using database parsed equality, then decode the authoritative bytes.
    """
    if type(recorded_bytes) is not bytes:
        raise RevisionIntegrityError('Canonical root storage must be bytes')
    if type(storage_sha256) is not bytes or len(storage_sha256) != 32 or hashlib.sha256(recorded_bytes).digest() != storage_sha256:
        raise RevisionIntegrityError('Root bytes/digest mismatch')
    root = _parse(recorded_bytes)
    if payload is not None and canonical_bytes(payload) != recorded_bytes:
        raise RevisionIntegrityError('Root payload/bytes mismatch')
    _metadata(root, _scope(project_id, run_id, review_kind))
    return root


def _metadata(payload, scope):
    if type(payload) is not dict or not set(payload) <= {*REPLAY_KEYS, METADATA_KEY}:
        raise RevisionIntegrityError('Invalid V2 root')
    meta = payload.get(METADATA_KEY)
    if type(meta) is not dict or set(meta) != {'format', *scope, 'rootRemainder', 'authorityMaps', 'manifest'}:
        raise RevisionIntegrityError('Invalid V2 metadata')
    if meta['format'] != FORMAT or any(meta[k] != v for k, v in scope.items()):
        raise RevisionIntegrityError('Foreign or unsupported V2 root')
    if type(meta['authorityMaps']) is not dict or not set(meta['authorityMaps']) <= set(AUTHORITY_FIELDS):
        raise RevisionIntegrityError('Invalid authority map references')
    if type(meta['manifest']) is not list:
        raise RevisionIntegrityError('Invalid capsule manifest')
    refs = [_ref(ref) for ref in meta['manifest']]
    if len(set(refs)) != len(refs):
        raise RevisionIntegrityError('Duplicate capsule manifest entry')
    _ref(meta['rootRemainder'], 'root-remainder')
    for ref in meta['authorityMaps'].values():
        _ref(ref, 'authority-map')
    return meta, set(refs)


def encode_v2(payload: dict[str, Any], *, project_id: str, run_id: str,
              review_kind: str) -> EncodedRevision:
    """Freeze a filtered V1 payload without serializing its full authority maps.

    Memoization is confined to this call, keyed by kind and identity of original
    immutable-during-call input values. Content sharing always compares bytes.
    No authority eligibility or existing application hash is recomputed here.
    """
    scope = _scope(project_id, run_id, review_kind)
    if type(payload) is not dict or any(type(key) is not str for key in payload):
        raise JSONDomainError('Sealed payload must be a JSON object')
    records: dict[tuple[str, str], Capsule] = {}
    memo: dict[tuple[str, int], tuple[Any, dict]] = {}

    def add(kind, value, *, identity=None):
        cache_key = (kind, id(identity)) if identity is not None else None
        if cache_key in memo:
            return dict(memo[cache_key][1])
        raw = canonical_bytes({'format': CAPSULE_FORMAT, **scope, 'kind': kind, 'value': value})
        sha = hashlib.sha256(raw).digest()
        key = kind, sha.hex()
        existing = records.get(key)
        if existing is not None and existing.canonical_bytes != raw:
            raise RevisionIntegrityError('Capsule digest collision')
        records[key] = existing or Capsule(project_id, run_id, review_kind, kind, sha, raw)
        ref = {'kind': kind, 'sha256': sha.hex()}
        if cache_key is not None:
            memo[cache_key] = (identity, ref)
        return dict(ref)

    maps, remainder = {}, {}
    for key, value in payload.items():
        if key in REPLAY_KEYS:
            continue
        if key not in AUTHORITY_FIELDS or type(value) is not dict or any(
                type(row_id) is not str or type(row) is not dict for row_id, row in value.items()):
            remainder[key] = value
            continue
        map_memo = ('authority-map', id(value))
        if map_memo in memo:
            maps[key] = dict(memo[map_memo][1])
            continue
        rows = []
        for row_id in sorted(value):
            row = value[row_id]
            rest = {k: v for k, v in row.items() if k not in BASIS_KEYS}
            rest_ref = add('authority-row', rest)
            basis = [[name, add(f'authority-basis-{name}', row[name], identity=row[name])]
                     for name in BASIS_KEYS if name in row]
            rows.append([row_id, rest_ref, basis])
        maps[key] = add('authority-map', {'rows': rows}, identity=value)
    root_ref = add('root-remainder', remainder)
    compact = {key: deepcopy(payload[key]) for key in REPLAY_KEYS if key in payload}
    compact[METADATA_KEY] = {'format': FORMAT, **scope, 'rootRemainder': root_ref,
                            'authorityMaps': maps,
                            'manifest': [{'kind': kind, 'sha256': sha} for kind, sha in sorted(records)]}
    raw = canonical_bytes(compact)
    return EncodedRevision(compact, raw, hashlib.sha256(raw).digest(), tuple(records.values()))


def decode_exact(payload: dict[str, Any] | bytes,
                 capsules: Mapping | Sequence[Capsule] | Callable[[str, str], Capsule], *,
                 project_id: str, run_id: str, review_kind: str) -> dict[str, Any]:
    """Expand V2 to detached original V1 JSON, with closed typed capsule edges.

    Mapping keys may be (kind, hex digest) or hex digest. A callable receives
    (kind, hex digest). Database readers should pass authoritative root bytes.
    """
    if type(payload) is bytes:
        payload = _parse(payload)
    else:
        canonical_bytes(payload)
    meta, manifest = _metadata(payload, _scope(project_id, run_id, review_kind))
    if not callable(capsules) and not isinstance(capsules, Mapping):
        indexed = {}
        for capsule in capsules:
            if not isinstance(capsule, Capsule):
                raise RevisionIntegrityError('Invalid capsule record')
            if type(capsule.sha256) is not bytes or len(capsule.sha256) != 32:
                raise RevisionIntegrityError('Invalid capsule stored digest')
            key = (capsule.kind, capsule.sha256.hex())
            if key in indexed and indexed[key] != capsule:
                raise RevisionIntegrityError('Conflicting capsule records')
            indexed[key] = capsule
        capsules = indexed
    used, cache = set(), {}

    def load(ref, expected_kind):
        key = _ref(ref, expected_kind)
        if key not in manifest:
            raise RevisionIntegrityError('Capsule reference missing from manifest')
        used.add(key)
        if key not in cache:
            try:
                capsule = capsules(*key) if callable(capsules) else capsules.get(key, capsules.get(key[1]))
            except (KeyError, LookupError) as error:
                raise RevisionIntegrityError('Missing capsule') from error
            if capsule is None:
                raise RevisionIntegrityError('Missing capsule')
            cache[key] = verify_capsule(capsule, project_id=project_id, run_id=run_id,
                                        review_kind=review_kind, kind=key[0], sha256=key[1])
        # A shared stored value must never alias two independently mutable rows.
        return deepcopy(cache[key])

    result = load(meta['rootRemainder'], 'root-remainder')
    if type(result) is not dict or set(result) & {*REPLAY_KEYS, *meta['authorityMaps']}:
        raise RevisionIntegrityError('Invalid root remainder')
    for name, ref in meta['authorityMaps'].items():
        recipe = load(ref, 'authority-map')
        if type(recipe) is not dict or set(recipe) != {'rows'} or type(recipe['rows']) is not list:
            raise RevisionIntegrityError('Invalid authority map recipe')
        authority = {}
        for item in recipe['rows']:
            if type(item) is not list or len(item) != 3:
                raise RevisionIntegrityError('Invalid authority row recipe')
            row_id, row_ref, basis = item
            if type(row_id) is not str or row_id in authority or type(basis) is not list:
                raise RevisionIntegrityError('Duplicate or invalid authority row')
            row = load(row_ref, 'authority-row')
            if type(row) is not dict or set(row) & set(BASIS_KEYS):
                raise RevisionIntegrityError('Invalid authority row remainder')
            for part in basis:
                if type(part) is not list or len(part) != 2 or type(part[0]) is not str or part[0] not in BASIS_KEYS or part[0] in row:
                    raise RevisionIntegrityError('Duplicate or invalid authority basis')
                row[part[0]] = load(part[1], f'authority-basis-{part[0]}')
            authority[row_id] = row
        result[name] = authority
    for name in REPLAY_KEYS:
        if name in payload:
            result[name] = deepcopy(payload[name])
    if used != manifest:
        raise RevisionIntegrityError('Unused capsule manifest entries')
    return result



