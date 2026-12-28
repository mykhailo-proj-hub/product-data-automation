"""Transactional versioned sealed-review storage; no authorization or live reads.

The caller owns transaction/isolation/retries. Canonical bytes serve exact audit;
ordinary consumers keep PostgreSQL-normalized report/target projection values.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import re
from typing import Any

from psycopg.types.json import Jsonb

from product_mvp.operator import revision_codec as codec
from product_mvp.operator.store import OperatorStoreError

EXCLUDED_KEYS = frozenset({'revisionSha256', '_photoSelectionEvents', 'mediaCollectionCompleteness', '_al30PrefixFact',
                           '_descriptionSpanRecords', '_descriptionSpanRoot', '_galleryReplay', '_sourceConflictNotes',
                           '_retainedApprovalBase', '_unresolvedImageRows', '_raisedRequiredFields'})

# Optimize only this exact legacy statement. Future caller filters retain the
# original038 path instead of being silently discarded by a run-only function.
_M04_BATCH_LEGACY_STATEMENT = '''WITH scoped_m04 AS (
        SELECT e.id,e.target_key,e.action,e.run_id,e.revision_sha256
        FROM operator_review_events e JOIN operator_review_revisions r
            ON r.run_id=e.run_id AND r.revision_sha256=e.revision_sha256
        WHERE e.run_id=%s
    ), referenced_m04_revisions AS (
        SELECT r.revision_sha256,jsonb_typeof(r.payload) AS payload_type,
            r.payload ? 'reviewTargets' AS targets_present,
            r.payload->'reviewTargets' AS review_targets
        FROM operator_review_revisions r JOIN (
            SELECT DISTINCT run_id,revision_sha256 FROM scoped_m04
        ) e USING(run_id,revision_sha256)
    ) SELECT 0 AS record_kind,id,target_key,action,revision_sha256,
             NULL::text AS payload_type,NULL::boolean AS targets_present,
             NULL::jsonb AS review_targets FROM scoped_m04
      UNION ALL
      SELECT 1 AS record_kind,NULL::bigint AS id,NULL::text AS target_key,
             NULL::text AS action,revision_sha256,payload_type,targets_present,
             review_targets FROM referenced_m04_revisions
      ORDER BY record_kind,id,revision_sha256'''
_M04_BATCH_STATEMENT = '''SELECT record_kind,id,target_key,action,revision_sha256,
    payload_type,targets_present,review_targets
    FROM public.operator_review_history_batch(%s)
    ORDER BY record_kind,id,revision_sha256'''


class RevisionStorageError(OperatorStoreError):
    """Stored revision representation failed explicit integrity validation."""


@dataclass(frozen=True)
class VerifiedRevision:
    project_id: str
    run_id: str
    revision_sha256: str
    storage_version: int
    payload: dict[str, Any]
    review_kind: str | None = None
    canonical_bytes: bytes | None = None
    storage_sha256: bytes | None = None
    capsules: tuple[codec.Capsule, ...] = ()


@dataclass(frozen=True)
class RootReadRevision:
    """Checked persisted root only: no capsule existence or graph proof."""
    project_id: str
    run_id: str
    revision_sha256: str
    storage_version: int
    payload: dict[str, Any]
    review_kind: str | None = None


SealedRevision = VerifiedRevision


def storage_schema_available(connection) -> bool:
    """No global cache: request writers freeze this capability once."""
    row = connection.execute("""SELECT to_regclass('operator_review_capsules') IS NOT NULL
        AND to_regprocedure('operator_review_storage_projection(operator_review_revisions)') IS NOT NULL""").fetchone()
    return row is not None and row[0] is True


def historical_payload_expression(connection) -> str:
    """Only a fixed SQL expression; callers retain the narrow transport shape."""
    return 'operator_review_storage_projection(r)' if storage_schema_available(connection) else 'r.payload'


def root_read_schema_available(connection) -> bool:
    """Existing cheap boundary: pre038 V1 or complete R5 (038+040+041).

    Partial R5 is unsupported; errors at required041 calls propagate and never
    select a legacy fallback for stored V2 rows.
    """
    return storage_schema_available(connection)


def _decode_root_row(row, run_id, revision_sha256, *, project_id=None):
    """Private shape-only decoder of PostgreSQL-normalized persisted payload."""
    if row is None:
        raise RevisionStorageError('REVIEW_STORAGE_REVISION_MISSING')
    if len(row) != 4:
        raise RevisionStorageError('REVIEW_STORAGE_ROOT_ROW_SHAPE')
    if project_id is not None and row[0] != project_id:
        raise RevisionStorageError('REVIEW_STORAGE_PROJECT_SCOPE')
    version = row[2]
    if type(version) is not int or version not in (1, 2):
        raise RevisionStorageError('REVIEW_STORAGE_UNKNOWN_VERSION')
    if (version == 1 and row[3] is not None or version == 2
            and (type(row[3]) is not str or not row[3])):
        raise RevisionStorageError('REVIEW_STORAGE_ROOT_KIND')
    return RootReadRevision(row[0], run_id, revision_sha256, version, row[1], row[3])


def verify_revision_root(connection, run_id, revision_sha256, *, project_id=None) -> RootReadRevision:
    """Read a persisted shape-checked root, with no cryptographic/graph proof."""
    if not root_read_schema_available(connection):
        row = connection.execute('SELECT project_id,payload FROM operator_review_revisions WHERE run_id=%s AND revision_sha256=%s',
                                 (run_id, revision_sha256)).fetchone()
        return _decode_root_row(None if row is None else (*row, 1, None),
                                run_id, revision_sha256, project_id=project_id)
    row = connection.execute("""SELECT r.project_id,public.operator_review_root_payload(r),
        r.storage_version,r.storage_review_kind
        FROM operator_review_revisions r WHERE r.run_id=%s AND r.revision_sha256=%s""",
        (run_id, revision_sha256)).fetchone()
    return _decode_root_row(row, run_id, revision_sha256, project_id=project_id)


def verify_run_revisions_full(connection, run_id, *, project_id=None) -> None:
    """Fully consume ALL stored run revisions in the caller's snapshot.

    Complete R5 uses the040-equivalent set-oriented SQL graph proof.
    Pre038 retains V1 compatibility without inventing storage metadata.
    Partial R5 deployments are unsupported; required SQL errors propagate.
    """
    if root_read_schema_available(connection):
        rows = connection.execute("""SELECT project_id,run_id,revision_sha256,verified
            FROM public.operator_review_run_storage_batch(%s) ORDER BY revision_sha256""", (run_id,)).fetchall()
        seen = set()
        for row in rows:
            if len(row) != 4 or row[1] != run_id or type(row[2]) is not str or row[3] is not True or row[2] in seen:
                raise RevisionStorageError('REVIEW_STORAGE_RUN_BATCH_RESULT')
            if project_id is not None and row[0] != project_id:
                raise RevisionStorageError('REVIEW_STORAGE_PROJECT_SCOPE')
            seen.add(row[2])
        return
    revisions = connection.execute("""SELECT revision_sha256 FROM operator_review_revisions
        WHERE run_id=%s ORDER BY revision_sha256""", (run_id,)).fetchall()
    for revision, in revisions:
        verify_revision_storage(connection, run_id, revision, project_id=project_id)


def _bytes(value):
    if not isinstance(value, (bytes, bytearray, memoryview)):
        raise RevisionStorageError('REVIEW_STORAGE_INVALID_BYTEA')
    return bytes(value)


def _ref(value, expected=None):
    if type(value) is not dict or set(value) != {'kind', 'sha256'}:
        raise RevisionStorageError('REVIEW_STORAGE_INVALID_REF')
    kind, sha = value['kind'], value['sha256']
    if type(kind) is not str or kind not in codec.KINDS or expected is not None and kind != expected:
        raise RevisionStorageError('REVIEW_STORAGE_INVALID_REF_KIND')
    if type(sha) is not str or re.fullmatch('[0-9a-f]{64}', sha) is None:
        raise RevisionStorageError('REVIEW_STORAGE_INVALID_REF_DIGEST')
    return kind, sha


def _verify_graph(root, capsules, scope):
    """Validate typed closure without expanding or serializing the V1 frame."""
    meta = root[codec.METADATA_KEY]
    manifest = {_ref(ref) for ref in meta['manifest']}
    reachable = {_ref(meta['rootRemainder'], 'root-remainder')}
    reachable.update(_ref(ref, 'authority-map') for ref in meta['authorityMaps'].values())
    actual = set()
    for capsule in capsules:
        key = capsule.kind, capsule.sha256.hex()
        if key in actual:
            raise RevisionStorageError('REVIEW_STORAGE_DUPLICATE_CAPSULE')
        actual.add(key)
        value = codec.verify_capsule(capsule, **scope, kind=key[0], sha256=key[1])
        if capsule.kind == 'root-remainder':
            if type(value) is not dict or set(value) & {*codec.REPLAY_KEYS, *meta['authorityMaps']}:
                raise RevisionStorageError('REVIEW_STORAGE_REMAINDER_OVERLAP')
        elif capsule.kind == 'authority-row':
            if type(value) is not dict or set(value) & set(codec.BASIS_KEYS):
                raise RevisionStorageError('REVIEW_STORAGE_ROW_BASIS_OVERLAP')
        elif capsule.kind == 'authority-map':
            if type(value) is not dict or set(value) != {'rows'} or type(value['rows']) is not list:
                raise RevisionStorageError('REVIEW_STORAGE_INVALID_MAP')
            rows = set()
            for row in value['rows']:
                if type(row) is not list or len(row) != 3 or type(row[0]) is not str or row[0] in rows or type(row[2]) is not list:
                    raise RevisionStorageError('REVIEW_STORAGE_INVALID_ROW_RECIPE')
                rows.add(row[0])
                reachable.add(_ref(row[1], 'authority-row'))
                basis = set()
                for part in row[2]:
                    if type(part) is not list or len(part) != 2 or type(part[0]) is not str or part[0] not in codec.BASIS_KEYS or part[0] in basis:
                        raise RevisionStorageError('REVIEW_STORAGE_INVALID_BASIS_RECIPE')
                    basis.add(part[0])
                    reachable.add(_ref(part[1], 'authority-basis-' + part[0]))
    if actual != manifest or reachable != manifest:
        raise RevisionStorageError('REVIEW_STORAGE_MANIFEST_CLOSURE')


def _load_revision(connection, run_id, revision_sha256, *, project_id=None, schema_v2=None, _sealed=None):
    """_sealed: only seal's own encoding, right after its insert in this transaction.

    The insert trigger has just run the full SQL check, and seal has compared
    every stored part with these bytes. The stored root must equal them too.
    """
    schema_v2 = storage_schema_available(connection) if schema_v2 is None else schema_v2
    if schema_v2:
        row = connection.execute("""SELECT r.project_id,r.payload,r.storage_version,r.storage_review_kind,
            r.storage_canonical,r.storage_sha256,
            CASE WHEN r.storage_version=2 THEN convert_from(r.storage_canonical,'UTF8')::jsonb=r.payload ELSE true END,
            """ + ('operator_review_storage_valid(r)' if _sealed is None else 'true') + """
            FROM operator_review_revisions r WHERE r.run_id=%s AND r.revision_sha256=%s""",
            (run_id, revision_sha256)).fetchone()
    else:
        row = connection.execute('SELECT project_id,payload FROM operator_review_revisions WHERE run_id=%s AND revision_sha256=%s',
                                 (run_id, revision_sha256)).fetchone()
    if row is None:
        return None
    if project_id is not None and row[0] != project_id:
        raise RevisionStorageError('REVIEW_STORAGE_PROJECT_SCOPE')
    if not schema_v2:
        return VerifiedRevision(row[0], run_id, revision_sha256, 1, row[1])
    version = row[2]
    if type(version) is not int or version not in (1, 2):
        raise RevisionStorageError('REVIEW_STORAGE_UNKNOWN_VERSION')
    if row[6] is not True or row[7] is not True:
        raise RevisionStorageError('REVIEW_STORAGE_ROOT_MIRROR_OR_GRAPH')
    if _sealed is not None and (version != 2 or row[3] != _sealed.capsules[0].review_kind
            or _bytes(row[4]) != _sealed.canonical_bytes or _bytes(row[5]) != _sealed.storage_sha256):
        raise RevisionStorageError('REVIEW_STORAGE_ROOT_MIRROR_OR_GRAPH')
    if version == 1:
        if any(value is not None for value in row[3:6]):
            raise RevisionStorageError('REVIEW_STORAGE_INVALID_V1')
        return VerifiedRevision(row[0], run_id, revision_sha256, 1, row[1])
    scope = {'project_id': row[0], 'run_id': run_id, 'review_kind': row[3]}
    raw, sha = _bytes(row[4]), _bytes(row[5])
    try:
        # SQL proved parsed JSONB equality. Comparing Python JSONB numbers to
        # original canonical numbers would break the legacy replay contract.
        root = codec.verify_root(None, raw, sha, **scope)
        if _sealed is not None:
            capsules = tuple(sorted(_sealed.capsules, key=lambda c: (c.kind, c.sha256)))
            # No second graph check of what encode_v2 made in this call; every full read still runs it.
            return VerifiedRevision(row[0], run_id, revision_sha256, 2, row[1], row[3], raw, sha, capsules)
        records = connection.execute('''SELECT c.project_id,c.run_id,c.review_kind,c.kind,c.sha256,c.canonical_bytes
            FROM operator_review_revision_capsules e JOIN operator_review_capsules c
              ON (c.project_id,c.run_id,c.review_kind,c.kind,c.sha256)=
                 (e.project_id,e.run_id,e.review_kind,e.kind,e.capsule_sha256)
            WHERE e.run_id=%s AND e.revision_sha256=%s ORDER BY c.kind,c.sha256''',
            (run_id, revision_sha256))
        capsules = tuple(codec.Capsule(c[0], c[1], c[2], c[3], _bytes(c[4]), _bytes(c[5])) for c in records)
        _verify_graph(root, capsules, scope)
    except codec.RevisionCodecError as error:
        raise RevisionStorageError('REVIEW_STORAGE_INTEGRITY') from error
    return VerifiedRevision(row[0], run_id, revision_sha256, 2, row[1], row[3], raw, sha, capsules)


def verify_revision_storage(connection, run_id, revision_sha256, *, project_id=None) -> VerifiedRevision:
    revision = _load_revision(connection, run_id, revision_sha256, project_id=project_id)
    if revision is None:
        raise RevisionStorageError('REVIEW_STORAGE_REVISION_MISSING')
    return revision


def read_revision(connection, run_id, revision_sha256, *, project_id=None) -> dict:
    """Legacy consumer view: PostgreSQL's own normalized projection."""
    return deepcopy(verify_revision_storage(connection, run_id, revision_sha256, project_id=project_id).payload)


def read_projection(connection, run_id, revision_sha256, *, project_id=None,
                    fields=('report', 'reviewTargets')) -> dict:
    payload = read_revision(connection, run_id, revision_sha256, project_id=project_id)
    return {name: payload[name] for name in fields if name in payload}


def expand_audit_revision(connection, run_id, revision_sha256, *, project_id=None) -> dict:
    """Explicit exact audit only; never replace normalized historical replay."""
    revision = verify_revision_storage(connection, run_id, revision_sha256, project_id=project_id)
    if revision.storage_version == 1:
        return deepcopy(revision.payload)
    try:
        return codec.decode_exact(revision.canonical_bytes, revision.capsules,
            project_id=revision.project_id, run_id=run_id, review_kind=revision.review_kind)
    except codec.RevisionCodecError as error:
        raise RevisionStorageError('REVIEW_STORAGE_INTEGRITY') from error


def _review_kind(envelope):
    if envelope['report'].get('reportKind') == 'FINAL_REVIEW':
        return 'FINAL'
    targets = envelope.get('reviewTargets')
    if isinstance(targets, dict) and len(targets) == 1:
        target = next(iter(targets.values()))
        if isinstance(target, dict) and target.get('kind') in {'SOURCE_APPLICABILITY', 'SOURCE_FACT', 'SOURCE_FACT_SPAN', 'CORRECTION'}:
            return target['kind']
    return 'BASE'


class RevisionWriter:
    """One synchronous request/transaction; discard on rollback or retry.

    Only successful persisted verification is memoized within this writer.
    """
    def __init__(self, connection, run_id, *, writer_version=2):
        if type(writer_version) is not int or writer_version not in (1, 2):
            raise RevisionStorageError('REVIEW_STORAGE_UNKNOWN_WRITER_VERSION')
        self.connection, self.run_id = connection, run_id
        self.schema_v2 = storage_schema_available(connection)
        self.writer_version = writer_version if self.schema_v2 else 1
        self._verified: dict[str, VerifiedRevision] = {}

    def seal(self, envelope, *, project_id=None) -> SealedRevision:
        connection, run_id = self.connection, self.run_id
        project_id = envelope['report']['projectId'] if project_id is None else project_id
        if envelope['report']['projectId'] != project_id:
            raise RevisionStorageError('REVIEW_STORAGE_PROJECT_SCOPE')
        revision_sha = envelope['revisionSha256']
        connection.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 11))', (run_id,))
        cached = self._verified.get(revision_sha)
        if cached is not None:
            if cached.project_id != project_id:
                raise RevisionStorageError('REVIEW_STORAGE_PROJECT_SCOPE')
            return deepcopy(cached)
        existing = _load_revision(connection, run_id, revision_sha, project_id=project_id, schema_v2=self.schema_v2)
        if existing is not None:
            self._verified[revision_sha] = deepcopy(existing)
            return existing
        payload = {key: value for key, value in envelope.items() if key not in EXCLUDED_KEYS}
        encoded = None
        if self.writer_version == 1:
            connection.execute('''INSERT INTO operator_review_revisions(run_id,revision_sha256,project_id,payload)
                VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING''',
                (run_id, revision_sha, project_id, Jsonb(payload)))
        else:
            review_kind = _review_kind(envelope)
            try:
                encoded = codec.encode_v2(payload, project_id=project_id, run_id=run_id, review_kind=review_kind)
            except codec.RevisionCodecError as error:
                raise RevisionStorageError('REVIEW_STORAGE_UNSUPPORTED_PAYLOAD') from error
            read_part = '''SELECT canonical_bytes FROM operator_review_capsules
                WHERE project_id=%s AND run_id=%s AND review_kind=%s AND kind=%s AND sha256=%s'''
            for capsule in sorted(encoded.capsules, key=lambda c: (c.kind, c.sha256)):
                key = project_id, run_id, review_kind, capsule.kind, capsule.sha256
                stored = connection.execute(read_part, key).fetchone()
                if stored is None:  # The insert trigger parses every attempted part, even a stored one.
                    connection.execute('''INSERT INTO operator_review_capsules
                        (project_id,run_id,review_kind,kind,sha256,canonical_bytes) VALUES (%s,%s,%s,%s,%s,%s)
                        ON CONFLICT DO NOTHING''', (*key, capsule.canonical_bytes))
                    stored = connection.execute(read_part, key).fetchone()
                if stored is None or _bytes(stored[0]) != capsule.canonical_bytes:
                    raise RevisionStorageError('REVIEW_STORAGE_CAPSULE_HASH_CONFLICT')
            for capsule in sorted(encoded.capsules, key=lambda c: (c.kind, c.sha256)):
                connection.execute('''INSERT INTO operator_review_revision_capsules
                    (project_id,run_id,revision_sha256,review_kind,kind,capsule_sha256) VALUES (%s,%s,%s,%s,%s,%s)''',
                    (project_id, run_id, revision_sha, review_kind, capsule.kind, capsule.sha256))
            connection.execute('''INSERT INTO operator_review_revisions
                (run_id,revision_sha256,project_id,payload,storage_version,storage_review_kind,storage_canonical,storage_sha256)
                VALUES (%s,%s,%s,%s,2,%s,%s,%s) ON CONFLICT DO NOTHING''',
                (run_id, revision_sha, project_id, Jsonb(encoded.payload), review_kind,
                 encoded.canonical_bytes, encoded.storage_sha256))
        stored = _load_revision(connection, run_id, revision_sha, project_id=project_id, schema_v2=self.schema_v2,
                                _sealed=encoded)
        if stored is None:
            # Do not open a hidden transaction or replace a concurrent winner.
            raise RevisionStorageError('REVIEW_STORAGE_SEAL_NOT_VISIBLE')
        self._verified[revision_sha] = deepcopy(stored)
        return stored


def seal_revision(connection, run_id, envelope, *, project_id=None, writer_version=2) -> SealedRevision:
    return RevisionWriter(connection, run_id, writer_version=writer_version).seal(envelope, project_id=project_id)


def m04_history_statement(connection, legacy_statement: str) -> str:
    """Exact tagged root-shape read on full R5; original V1 SQL pre038."""
    if not root_read_schema_available(connection):
        return legacy_statement
    if legacy_statement == _M04_BATCH_LEGACY_STATEMENT:
        return _M04_BATCH_STATEMENT.replace('operator_review_history_batch', 'operator_review_history_root_batch')
    # A caller's additional predicates remain in place; never send changed SQL
    # to a run-only batch function. This helper has the same shape-only boundary.
    replacements = {
        "jsonb_typeof(r.payload) AS payload_type": "p.payload_type",
        "r.payload ? 'reviewTargets' AS targets_present": "p.targets_present",
        "r.payload->'reviewTargets' AS review_targets": "p.review_targets",
        ') e USING(run_id,revision_sha256)':
            ') e USING(run_id,revision_sha256) CROSS JOIN LATERAL public.operator_review_root_target_map(r) p',
    }
    for before, after in replacements.items():
        if legacy_statement.count(before) != 1:
            raise RevisionStorageError('REVIEW_STORAGE_M04_STATEMENT_SHAPE')
        legacy_statement = legacy_statement.replace(before, after)
    return legacy_statement


def verify_command_revisions_full(connection, run_id, *, project_id=None) -> None:
    """Command-only full history of owning base plus selected release.

    This proves the given connection's visible history, not a source-loader
    snapshot, future changes, eligibility or DB/filesystem atomicity.
    """
    from product_mvp.runtime.report_store import RELEASE_REFERENCE as RELEASE
    release = RELEASE.fullmatch(run_id)
    base = release[1] if release else run_id
    verify_run_revisions_full(connection, base, project_id=project_id)
    if release:
        verify_run_revisions_full(connection, run_id, project_id=project_id)
