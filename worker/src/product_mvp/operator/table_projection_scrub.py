"""Explicit off-request archive scrub host; importing this module starts nothing.

A guarded host supplies scopes, declarations, connections and scheduling. Positive
receipts bind exact guarded namespace, inventory and verified evidence only;
projection publication independently verifies all bytes again. Journal generation
continues to govern projection tokens, independently of archive scrub leases.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from itertools import islice
import os
from pathlib import Path
import re

from product_mvp.evidence.archive import ArchiveIntegrityError, SourceArchive
from .table_projection_contract import UnprovableTableProjection
from .table_projection_input_proof import NAMESPACE_FIELDS, canonical_bytes, _safe_path

SCRUB_INTERVAL = timedelta(seconds=60)
SCRUB_LEASE = timedelta(seconds=120)
_MANIFEST = re.compile(r'captures/[0-9a-f]{2}/[0-9a-f]{64}\.json')
_SHA = re.compile(r'[0-9a-f]{64}')


@dataclass(frozen=True, slots=True)
class ScrubReceipt:
    evidence_sha256: bytes
    valid_until: datetime


@dataclass(frozen=True, slots=True)
class ArchiveFailure:
    root: str
    manifest_ref: str
    reason: str


class ArchiveScrubFailure(UnprovableTableProjection):
    def __init__(self, failures):
        super().__init__('P1 archive scrub witnessed a failure')
        self.failures = tuple(failures)


def _require(condition, reason='P1 archive scrub proof is incomplete'):
    if not condition:
        raise UnprovableTableProjection(reason)


def _aware(value):
    _require(isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None,
        'P1 archive scrub requires an aware clock')
    return value.astimezone(timezone.utc)


def _path(value):
    # Normalize spelling only. Hot receipt reads must not inspect archive files.
    return os.path.normcase(os.path.normpath(str(Path(value).absolute())))


def archive_inventory(declarations):
    """Canonical exact archive declaration; no stat, resolve or file reads."""
    captures, manifests, seen = [], set(), set()
    for item in declarations.captures:
        _require(isinstance(item.manifest_ref, str) and _MANIFEST.fullmatch(item.manifest_ref)
            and type(item.max_bytes) is int and item.max_bytes > 0)
        root = _path(item.root)
        pair = (root, item.manifest_ref)
        _require(pair not in seen, 'P1 duplicate archive capture')
        seen.add(pair)
        manifests.add(_path(Path(root) / item.manifest_ref))
        captures.append({'root': root, 'manifest': item.manifest_ref, 'maxBytes': item.max_bytes})
    files, declared, file_names = [], {}, set()
    for item in declarations.files:
        name = _path(item.path)
        _require(name not in file_names and item.kind in {'small', 'raw', 'media'})
        file_names.add(name)
        if item.kind in {'raw', 'media'} or name in manifests:
            _require(type(item.optional) is bool and item.optional is False)
            _require(item.expected_sha256 is None or (isinstance(item.expected_sha256, str)
                and _SHA.fullmatch(item.expected_sha256)))
            declared[name] = item
            files.append({'path': name, 'kind': item.kind,
                'expectedSha256': item.expected_sha256, 'optional': item.optional})
    _require(manifests <= declared.keys(), 'P1 capture manifest lacks file declaration')
    _require(all(declared[name].kind == 'small' for name in manifests))
    return {'version': 'p1-archive-inventory-675-v1',
        'captures': sorted(captures, key=lambda item: (item['root'], item['manifest'])),
        'files': sorted(files, key=lambda item: item['path'])}


def archive_inventory_sha256(declarations):
    return sha256(canonical_bytes(archive_inventory(declarations))).digest()


def _archive_path(path):
    try:
        return _safe_path(path)
    except UnprovableTableProjection as error:
        raise ArchiveIntegrityError('Unsafe archive path') from error


def verify_archive_material(declarations):
    """Fresh SourceArchive proof of every capture, shared with full publication.

    Hashes are independent of clocks, namespace and journal generation. A lease
    can therefore compare exactly with startup and later full byte verification.
    """
    inventory = archive_inventory(declarations)
    declared = {item['path']: item for item in inventory['files']}
    evidence, bodies, failures, incomplete = [], set(), [], []
    for item in inventory['captures']:
        try:
            root = _archive_path(Path(item['root']))
            _archive_path(root / item['manifest'])
            document = SourceArchive(root).read(item['manifest'], max_bytes=item['maxBytes'])
            _require(isinstance(document.sha256, str) and _SHA.fullmatch(document.sha256))
            body_path = _path(root / f"blobs/{document.sha256[:2]}/{document.sha256}.bin")
            _archive_path(Path(body_path))
            _require(body_path in declared and declared[body_path]['kind'] in {'raw', 'media'},
                'P1 verified archive body lacks declaration')
            manifest_path = _path(root / item['manifest'])
            for path, actual in ((body_path, document.sha256),
                    (manifest_path, Path(item['manifest']).stem)):
                expected = declared[path]['expectedSha256']
                _require(expected is None or expected == actual,
                    'P1 verified archive SHA differs from declaration')
            bodies.add(body_path)
            evidence.append({**item, 'sourceSha256': document.sha256})
        except (ArchiveIntegrityError, ValueError, TypeError, KeyError, RecursionError):
            failures.append(ArchiveFailure(item['root'], item['manifest'], 'ARCHIVE_INTEGRITY_FAILED'))
        except OSError:
            failures.append(ArchiveFailure(item['root'], item['manifest'], 'ARCHIVE_READ_FAILED'))
        except UnprovableTableProjection as error:
            incomplete.append(error)
    if failures:
        raise ArchiveScrubFailure(failures)
    if incomplete:
        raise incomplete[0]
    _require(all(item['path'] in bodies for item in inventory['files'] if item['kind'] in {'raw', 'media'}),
        'P1 raw/media declaration lacks verified archive capture')
    return sha256(canonical_bytes({'inventory': inventory, 'evidence': evidence})).digest()


def _state(connection, now):
    _aware(now)
    row = connection.execute("""/* P1_SCRUB_STATE */ SELECT
        current_setting('transaction_isolation'),pg_current_snapshot()::text,clock_timestamp()""").fetchone()
    _require(row is not None and row[0] == 'repeatable read' and bool(row[1])
        and getattr(getattr(connection, 'info', None), 'transaction_status', None) == 2,
        'P1 archive scrub requires caller-owned Repeatable Read')
    return row[1], _aware(row[2])


def _identity_material(connection, scope, declarations):
    namespace = dict(declarations.namespace(connection, scope))
    _require(NAMESPACE_FIELDS <= namespace.keys()
        and namespace['project_id'] == scope.project_id
        and namespace['requested_runtime_id'] == scope.requested_runtime_id
        and all(namespace[key] not in (None, '') for key in NAMESPACE_FIELDS -
            {'requested_runtime_id', 'task_identity'}), 'P1 scrub authorized namespace is incomplete')
    inventory_sha = archive_inventory_sha256(declarations)
    key = sha256(canonical_bytes({'namespace': namespace, 'inventorySha256': inventory_sha.hex()})).digest()
    return key, inventory_sha, canonical_bytes(namespace)


def _identity(connection, scope, declarations):
    return _identity_material(connection, scope, declarations)[:2]


def read_scrub_receipt(connection, scope, declarations, *, now):
    """Read an exact current lease without opening any archive or manifest."""
    snapshot, wall = _state(connection, now)
    key, inventory_sha = _identity(connection, scope, declarations)
    row = connection.execute("""/* P1_SCRUB_RECEIPT_READ */ SELECT
        project_id,inventory_sha256,evidence_sha256,started_at,expires_at,
        EXISTS(SELECT 1 FROM p1_shadow.archive_scrub_failures
               WHERE project_id=%s OR project_id IS NULL)
        FROM p1_shadow.archive_scrub_receipts WHERE scope_key=%s""", (scope.project_id, key)).fetchone()
    _require(row is not None, 'P1 fresh archive scrub receipt is absent')
    _require(row[0] == scope.project_id and isinstance(row[1], (bytes, bytearray, memoryview))
        and bytes(row[1]) == inventory_sha
        and isinstance(row[2], (bytes, bytearray, memoryview)) and len(row[2]) == 32
        and row[5] is False,
        'P1 archive scrub receipt scope/inventory is stale or blocked')
    started, expires = _aware(row[3]), _aware(row[4])
    end_snapshot, end_wall = _state(connection, now)
    _require(end_snapshot == snapshot and end_wall >= wall
        and expires == started + SCRUB_LEASE
        and started <= min(_aware(now), wall) and max(_aware(now), end_wall) < expires,
        'P1 archive scrub lease expired or clock moved backward')
    return ScrubReceipt(bytes(row[2]), expires)


@dataclass(frozen=True, slots=True)
class _GuardedBinding:
    scope: object
    scope_key: bytes
    inventory_sha256: bytes
    namespace: bytes


def _guarded_binding(connection, scope, declarations):
    key, inventory_sha, namespace = _identity_material(connection, scope, declarations)
    return _GuardedBinding(scope, key, inventory_sha, namespace)


@dataclass(frozen=True, slots=True)
class _Candidate:
    binding: _GuardedBinding
    evidence_sha256: bytes
    started_at: datetime


class ArchiveScrubber:
    """Explicit injectable host. Only tick()/run() execute work; no boot hooks.

    scope_source(connection) must perform the existing guards and return bounded
    (ProjectionScope, TokenDeclarations) pairs built inside that discovery RR,
    including the complete archive inventory for its exact guarded namespace.
    Returning declarations frozen in an earlier transaction is unsupported. A
    binding of namespace and inventory is carried through both later RRs.
    A new discovery RR is used every cycle. Unrelated journal commits do not
    invalidate archive byte proof. The scrubber role may record failures only
    through the narrow function. A 120-second lease overlaps the 60-second cadence.
    """
    def __init__(self, connect, scope_source, *, clock=None, limit=50):
        _require(type(limit) is int and limit > 0)
        self.connect = connect
        self.scope_source = scope_source
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.limit = limit
        self.next_due = None
        self._last_tick = None

    def _record_failures(self, scope, failures):
        with self.connect() as connection:
            for failure in failures:
                connection.execute('SELECT p1_shadow.record_archive_scrub_failure(%s,%s,%s,%s)',
                    (scope.project_id, failure.root, failure.manifest_ref, failure.reason))

    def scrub_scope(self, scope, declarations, *, started_at=None, _discovery=None):
        """Full scrub followed by a short fresh-RR conditional publication.

        tick() supplies the exact guarded discovery binding. A direct call is
        retained for explicitly sealed fixture declarations; its initial RR
        establishes that binding and must not reuse stale host discovery output.
        """
        try:
            with self.connect() as connection:
                connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
                now = self.clock()
                snapshot, wall = _state(connection, now)
                start = _aware(started_at) if started_at is not None else wall
                _require(start <= wall and max(wall, _aware(now)) < start + SCRUB_LEASE)
                binding = _guarded_binding(connection, scope, declarations)
                _require(_discovery is None or binding == _discovery,
                    'P1 archive scrub input changed after guarded discovery')
                evidence_sha = verify_archive_material(declarations)
                _require(_guarded_binding(connection, scope, declarations) == binding,
                    'P1 archive scrub input changed during verification')
                end_snapshot, end_wall = _state(connection, self.clock())
                _require(end_snapshot == snapshot and end_wall >= wall
                    and max(end_wall, _aware(self.clock())) < start + SCRUB_LEASE,
                    'P1 archive scrub completed after its lease')
                candidate = _Candidate(binding, evidence_sha, start)
            with self.connect() as connection:
                connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
                _, wall = _state(connection, self.clock())
                _require(wall >= candidate.started_at and max(wall, _aware(self.clock())) < candidate.started_at + SCRUB_LEASE)
                _require(_guarded_binding(connection, scope, declarations) == candidate.binding
                    and (_discovery is None or candidate.binding == _discovery),
                    'P1 archive scrub input changed before receipt publication')
                expires = candidate.started_at + SCRUB_LEASE
                # Bind the same candidate on insert and update; reading EXCLUDED
                # would require exposing the receipt's evidence columns to scrub.
                values = (scope.project_id, candidate.binding.inventory_sha256,
                          candidate.evidence_sha256, candidate.started_at, expires)
                result = connection.execute("""/* P1_SCRUB_RECEIPT_PUBLISH */
                    INSERT INTO p1_shadow.archive_scrub_receipts AS stored
                    (scope_key,project_id,inventory_sha256,evidence_sha256,started_at,expires_at)
                    SELECT %s,%s,%s,%s,%s,%s
                    WHERE clock_timestamp()>=%s AND clock_timestamp()<%s
                      AND NOT EXISTS(SELECT 1 FROM p1_shadow.archive_scrub_failures
                                     WHERE project_id=%s OR project_id IS NULL)
                    ON CONFLICT(scope_key) DO UPDATE SET
                        project_id=%s,inventory_sha256=%s,evidence_sha256=%s,started_at=%s,
                        expires_at=%s
                    WHERE stored.started_at<%s
                      AND clock_timestamp()<%s RETURNING scope_key""",
                    (candidate.binding.scope_key, *values, candidate.started_at, expires,
                     scope.project_id, *values, candidate.started_at, expires)).fetchone()
                return 'published' if result is not None else 'blocked'
        except ArchiveScrubFailure as failure:
            try:
                self._record_failures(scope, failure.failures)
            except Exception:
                return 'unavailable'
            return 'failed'
        except Exception:
            return 'unavailable'

    def tick(self):
        now = _aware(self.clock())
        if self._last_tick is not None and now < self._last_tick:
            return []
        self._last_tick = now
        if self.next_due is not None and now < self.next_due:
            return []
        self.next_due = now + SCRUB_INTERVAL
        with self.connect() as connection:
            connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            snapshot, started = _state(connection, now)
            scopes = [(scope, declarations, _guarded_binding(connection, scope, declarations))
                for scope, declarations in islice(self.scope_source(connection), self.limit)]
            end_snapshot, end_wall = _state(connection, self.clock())
            _require(end_snapshot == snapshot and end_wall >= started,
                'P1 guarded scrub discovery lost its RR snapshot/clock')
        return [(scope, self.scrub_scope(scope, declarations, started_at=started, _discovery=binding))
            for scope, declarations, binding in scopes]

    def run(self, *, stop, wait):
        """Explicit host entry point; caller owns waiting and process lifecycle."""
        while not stop():
            self.tick()
            delay = max(0.0, (self.next_due - _aware(self.clock())).total_seconds())
            wait(delay)
