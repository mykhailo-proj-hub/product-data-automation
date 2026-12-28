"""Fail-closed input tokens for P1 shadow diagnostics; never command authority.

No automatic discovery, installer or runtime activation lives here. A caller must
supply a complete guarded-read namespace and dependency declaration. Metadata mode
measures raw/media stat cost only; it cannot establish an active projection hit.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
from typing import Any, Callable, Mapping

from .table_projection_input_proof import (
    NAMESPACE_FIELDS, REQUIRED_PINS, REQUIRED_COMPLETENESS, canonical_bytes,
    capture_changes, CHANGE_QUERY, _safe_path, _refuse,
)

from .table_projection_contract import (
    DTO_VERSION, CapturedTableToken, ChangeVector, ProjectionScope,
    UnprovableTableProjection,
)

TOKEN_VERSION = "p1-shadow-token-672-v1"
CURRENT_REGISTRY = {
    'adapter_row_runs': None,
    'adapter_runs': 'project_id',
    'ai_draft_requests': None,
    'api_usage': None,
    'assets': None,
    'bridge_row_bindings': None,
    'candidate_identity_decisions': None,
    'evidence': None,
    'field_candidates': None,
    'input_snapshots': 'project_id',
    'installation_restore_guard': None,
    'job_runs': None,
    'm01_dependency_events': None,
    'm01_final_version_heads': None,
    'm01_final_versions': None,
    'm01_intake_snapshots': 'project_id',
    'm01_mark_bindings': None,
    'm01_mark_descriptors': None,
    'm01_mark_events': None,
    'm01_mark_operation_heads': None,
    'm01_mark_operations': None,
    'm01_mark_plans': None,
    'm01_mark_receipts': None,
    'm01_mark_target_claims': None,
    'm01_prepared_tasks': 'project_id',
    'm01_workflow_heads': 'project_id',
    'm01_workflow_receipts': None,
    'm01_workflow_versions': 'project_id',
    'm02_acquisition_events': None,
    'm02_acquisition_heads': None,
    'm02_authority_heads': 'project_id',
    'm02_collection_heads': 'project_id',
    'm02_collection_requests': 'project_id',
    'm02_collection_rows': 'project_id',
    'm02_configuration_versions': 'project_id',
    'm02_discovery_addresses': None,
    'm02_discovery_consumptions': None,
    'm02_discovery_pending': None,
    'm02_document_authorities': None,
    'm02_document_dispatch_results': None,
    'm02_document_dispatches': None,
    'm02_document_resource_rows': None,
    'm02_execution_dispatches': None,
    'm02_http_access_heads': 'project_id',
    'm02_http_access_versions': 'project_id',
    'm02_http_admin_receipts': None,
    'm02_http_captures': 'project_id',
    'm02_http_clock_head': None,
    'm02_http_dispatch_results': 'project_id',
    'm02_http_dispatches': 'project_id',
    'm02_http_origin_circuit_events': None,
    'm02_http_never_released': 'project_id',
    'm02_http_physical_stops': 'project_id',
    'm02_http_private_inputs': 'project_id',
    'm02_http_resource_events': 'project_id',
    'm02_http_resource_heads': 'project_id',
    'm02_http_resource_reservations': 'project_id',
    'm02_http_resource_rows': 'project_id',
    'm02_http_source_heads': 'project_id',
    'm02_http_source_versions': 'project_id',
    'm02_http_work_bindings': 'project_id',
    'm02_integrity_incidents': None,
    'm02_integrity_scopes': None,
    'm02_package_heads': None,
    'm02_package_revisions': None,
    'm02_plan_versions': 'project_id',
    'm02_retained_document_inputs': None,
    'm02_retained_successors': None,
    'm02_supervisor_receipts': 'project_id',
    'm02_supervisor_runs': 'project_id',
    'm02_work_events': 'project_id',
    'm02_work_items': 'project_id',
    'operator_review_capsules': None,
    'operator_review_events': None,
    'operator_review_groups': None,
    'operator_review_queue_events': None,
    'operator_review_revision_capsules': None,
    'operator_review_revisions': None,
    'operator_row_leave_empty_events': None,
    'operator_row_not_found_events': None,
    'product_candidates': None,
    'product_rows': 'project_id',
    'project_context_versions': 'project_id',
    'project_fields': 'project_id',
    'projects': 'id',
    'row_state_events': None,
    'rule_sets': None,
    'runtime_accessories_collections': None,
    'runtime_pdf_fallbacks': None,
    'source_snapshots': None,
    'validation_issues': None,
    'writeback_plans': None,
    'writeback_receipts': None,
}
LEGACY_ABSENT = frozenset({
    'm02_http_never_released', 'm02_http_origin_circuit_events',
    'm02_retained_document_inputs', 'm02_retained_successors',
})
PROFILES = {'current92': frozenset(CURRENT_REGISTRY),
            'legacy89': frozenset(CURRENT_REGISTRY) - LEGACY_ABSENT}
JOURNAL_BODY_TEMPLATE = """
DECLARE
 transaction_id bigint := pg_catalog.txid_current();
 scope_column text;
 expected_scope text;
BEGIN
 SELECT value->>0 INTO expected_scope FROM pg_catalog.jsonb_each(%s::jsonb)
 WHERE key=TG_TABLE_NAME;
 IF TG_TABLE_SCHEMA <> 'public' OR TG_WHEN <> 'AFTER' OR TG_LEVEL <> 'STATEMENT'
    OR TG_NARGS <> 1 OR expected_scope IS NULL OR TG_ARGV[0] <> expected_scope THEN
   RAISE EXCEPTION 'P1 journal trigger declaration is invalid';
 END IF;
 scope_column := NULLIF(expected_scope,'');
 IF TG_OP='TRUNCATE' OR scope_column IS NULL THEN
   INSERT INTO p1_shadow.read_change_log(txid,project_id,table_name)
   VALUES(transaction_id,NULL,TG_TABLE_NAME)
   ON CONFLICT(txid,project_id,table_name) DO NOTHING;
 ELSIF TG_OP='INSERT' THEN
   INSERT INTO p1_shadow.read_change_log(txid,project_id,table_name)
   SELECT DISTINCT transaction_id,NULLIF(to_jsonb(t)->>scope_column,''),TG_TABLE_NAME
   FROM inserted_rows t WHERE true ON CONFLICT(txid,project_id,table_name) DO NOTHING;
 ELSIF TG_OP='DELETE' THEN
   INSERT INTO p1_shadow.read_change_log(txid,project_id,table_name)
   SELECT DISTINCT transaction_id,NULLIF(to_jsonb(t)->>scope_column,''),TG_TABLE_NAME
   FROM deleted_rows t WHERE true ON CONFLICT(txid,project_id,table_name) DO NOTHING;
 ELSIF TG_OP='UPDATE' THEN
   INSERT INTO p1_shadow.read_change_log(txid,project_id,table_name)
   SELECT transaction_id,scope.project_id,TG_TABLE_NAME FROM (
     SELECT NULLIF(to_jsonb(t)->>scope_column,'') AS project_id FROM deleted_rows t
     UNION SELECT NULLIF(to_jsonb(t)->>scope_column,'') FROM inserted_rows t
   ) scope WHERE true ON CONFLICT(txid,project_id,table_name) DO NOTHING;
 ELSE
   RAISE EXCEPTION 'Unsupported P1 journal operation %%',TG_OP;
 END IF;
 RETURN NULL;
END;
"""


def journal_function_body(profile: str) -> str:
    """Exact trusted trigger body; alternate implementations require review."""
    if profile not in PROFILES:
        _refuse("Unknown exact P1 profile")
    declaration = json.dumps({name: [CURRENT_REGISTRY[name] or ""] for name in sorted(PROFILES[profile])})
    literal = "'" + declaration.replace("'", "''") + "'"
    return JOURNAL_BODY_TEMPLATE.replace("%s", literal).replace("%%", "%")


_SHA = re.compile(r'[0-9a-f]{64}')




def _digest(value: Any) -> bytes:
    return sha256(canonical_bytes(value)).digest()




def _aware(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        _refuse('P1 requires an aware clock')
    return value.astimezone(timezone.utc)


@dataclass(frozen=True, slots=True)
class FileDependency:
    path: Path
    kind: str = 'small'  # small/config/context/policy always read and SHA every time
    expected_sha256: str | None = None
    optional: bool = False


@dataclass(frozen=True, slots=True)
class FileManifest:
    path: Path
    members: tuple[str, ...]
    glob: str = '*'
    optional: bool = False


@dataclass(frozen=True, slots=True)
class RetainedCapture:
    root: Path
    manifest_ref: str
    max_bytes: int


@dataclass(frozen=True, slots=True)
class TimeBoundary:
    dependency_id: str
    at: datetime
    clock: str = 'wall'


@dataclass(frozen=True, slots=True)
class TokenDeclarations:
    namespace: Callable[[object, ProjectionScope], Mapping[str, Any]]
    pins: Mapping[str, str]
    files: tuple[FileDependency, ...] = ()
    manifests: tuple[FileManifest, ...] = ()
    captures: tuple[RetainedCapture, ...] = ()
    # This is an explicit assertion by the guarded read adapter, never inferred
    # from a warmed trace. Missing/unknown dependencies force stock fallback.
    completeness: frozenset[str] = frozenset()
    read_relations: frozenset[str] = frozenset()
    profile: str = 'current92'
    raw_media_mode: str = 'content'
    extra_boundaries: Callable[[object, ProjectionScope], tuple[TimeBoundary, ...]] | None = None




def _file_bytes(path: Path) -> tuple[bytes, tuple[int, ...]]:
    path = _safe_path(path)
    before = path.stat()
    if not stat.S_ISREG(before.st_mode):
        _refuse('P1 declared file is not a regular file')
    raw = path.read_bytes()
    after = _safe_path(path).stat()
    identity = lambda value: (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)
    if identity(before) != identity(after) or len(raw) != after.st_size:
        _refuse('P1 file changed during verification')
    return raw, identity(after)


def capture_files(declarations: TokenDeclarations, *, verify_files: bool) -> tuple[dict[str, Any], bool]:
    """Hash all small files; stat mode for raw/media is never publication proof."""
    if declarations.raw_media_mode not in {'content', 'metadata'}:
        _refuse('Unknown raw/media capture mode')
    files: dict[str, Any] = {}
    proof = declarations.raw_media_mode == 'content' or verify_files
    for dependency in declarations.files:
        path = _safe_path(dependency.path)
        name = str(path)
        if name in files or dependency.kind not in {'small', 'raw', 'media'}:
            _refuse('Duplicate or unknown file declaration')
        expected = dependency.expected_sha256
        if expected is not None and not _SHA.fullmatch(expected):
            _refuse('Malformed declared file SHA')
        try:
            info = path.stat()
            if not stat.S_ISREG(info.st_mode):
                _refuse('Declared dependency is not a regular file')
            if dependency.kind == 'small' or proof:
                raw, identity = _file_bytes(path)
                actual = sha256(raw).hexdigest()
                if expected is not None and actual != expected:
                    _refuse('P1 file digest differs from declaration')
                files[name] = {'kind': dependency.kind, 'sha256': actual, 'size': len(raw)}
            else:
                # Diagnostic metadata keys cannot be passed off as byte proof.
                files[name] = {'kind': dependency.kind, 'unprovedMetadata': [
                    info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns],
                    'declaredSha256': expected}
        except FileNotFoundError:
            if not dependency.optional:
                _refuse('P1 required file is missing')
            files[name] = {'absent': True, 'kind': dependency.kind}
    directories = {}
    for manifest in declarations.manifests:
        path = _safe_path(manifest.path)
        name = str(path)
        if name in directories or len(set(manifest.members)) != len(manifest.members):
            _refuse('Duplicate directory/member declaration')
        if not path.exists():
            if not manifest.optional or manifest.members:
                _refuse('P1 required directory manifest is missing')
            directories[name] = {'absent': True, 'glob': manifest.glob}
            continue
        if not path.is_dir() or '/' in manifest.glob or '\\' in manifest.glob:
            _refuse('P1 directory manifest requires a single-level pattern')
        members = sorted(item.name for item in path.glob(manifest.glob))
        if members != sorted(manifest.members):
            _refuse('P1 directory listing differs from declaration')
        for member in members:
            candidate = _safe_path(path / member)
            if str(candidate) not in files or not candidate.is_file():
                _refuse('P1 manifest member lacks a declared file')
        directories[name] = {'glob': manifest.glob, 'members': members}
    captures = []
    if declarations.captures:
        from product_mvp.evidence.archive import SourceArchive
        for capture in declarations.captures:
            root = _safe_path(capture.root)
            # Validate manifest structure/relative body path even in stat mode.
            manifest_path = root / capture.manifest_ref
            if not re.fullmatch(r'captures/[0-9a-f]{2}/[0-9a-f]{64}\.json', capture.manifest_ref):
                _refuse('P1 invalid retained manifest reference')
            raw, _ = _file_bytes(manifest_path)
            manifest = json.loads(raw)
            source = manifest.get('source_sha256') if isinstance(manifest, dict) else None
            if (sha256(raw).hexdigest() != manifest_path.stem or
                not isinstance(source, str) or not _SHA.fullmatch(source) or
                manifest.get('blob_path') != f'blobs/{source[:2]}/{source}.bin' or
                type(manifest.get('size_bytes')) is not int or manifest['size_bytes'] < 0):
                _refuse('P1 retained manifest structure/digest is invalid')
            blob_path = _safe_path(root / manifest['blob_path'])
            if str(manifest_path.absolute()) not in files or str(blob_path) not in files:
                _refuse('P1 retained capture files are not completely declared')
            if proof:
                document = SourceArchive(root).read(capture.manifest_ref, max_bytes=capture.max_bytes)
                if document.sha256 != source:
                    _refuse('P1 retained body proof differs from manifest')
            captures.append({'root': str(root), 'manifest': capture.manifest_ref, 'source': source})
    # Every declared raw/media body must be linked to a verified manifest.
    archive_bodies = {str(_safe_path(Path(item['root']) / f"blobs/{item['source'][:2]}/{item['source']}.bin"))
                      for item in captures}
    if any(str(_safe_path(item.path)) not in archive_bodies for item in declarations.files
           if item.kind in {'raw', 'media'}):
        _refuse('P1 raw/media dependency lacks retained manifest proof')
    return {'files': files, 'directories': directories, 'captures': captures}, proof






CATALOG_QUERY = """
SELECT c.relname,c.relkind,c.relowner::regrole::text,c.relacl::text,
 c.relrowsecurity,c.relforcerowsecurity,
 (SELECT jsonb_agg(jsonb_build_array(a.attname,format_type(a.atttypid,a.atttypmod),
   a.attnotnull,a.attgenerated,a.attidentity) ORDER BY a.attnum)
  FROM pg_catalog.pg_attribute a WHERE a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped),
 (SELECT jsonb_agg(jsonb_build_array(t.tgname,t.tgtype,t.tgenabled,t.tgoldtable,t.tgnewtable,
   pg_catalog.pg_get_triggerdef(t.oid),encode(t.tgargs,'hex')) ORDER BY t.tgname)
  FROM pg_catalog.pg_trigger t WHERE t.tgrelid=c.oid AND NOT t.tgisinternal),
 (SELECT jsonb_agg(pg_catalog.pg_get_constraintdef(k.oid) ORDER BY k.conname)
  FROM pg_catalog.pg_constraint k WHERE k.conrelid=c.oid),
 (SELECT jsonb_agg(pg_catalog.pg_get_indexdef(i.indexrelid) ORDER BY i.indexrelid)
  FROM pg_catalog.pg_index i WHERE i.indrelid=c.oid),
 (SELECT jsonb_agg(jsonb_build_array(p.polname,p.polcmd,p.polpermissive,p.polroles,
   pg_catalog.pg_get_expr(p.polqual,p.polrelid),pg_catalog.pg_get_expr(p.polwithcheck,p.polrelid)) ORDER BY p.polname)
  FROM pg_catalog.pg_policy p WHERE p.polrelid=c.oid)
FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
WHERE n.nspname='public' AND c.relname=ANY(%s) ORDER BY c.relname
"""


def capture_schema(connection: object, profile: str) -> dict[str, Any]:
    expected = PROFILES.get(profile)
    if expected is None:
        _refuse('Unknown exact P1 schema profile')
    rows = connection.execute(CATALOG_QUERY, (list(CURRENT_REGISTRY),)).fetchall()
    actual = {row[0]: row for row in rows}
    if set(actual) != expected:
        _refuse('P1 schema does not match exact declared profile including pinned absences')
    for name, row in actual.items():
        columns, triggers = row[6], row[7] or []
        if row[1] != 'r' or (CURRENT_REGISTRY[name] is not None and
                            CURRENT_REGISTRY[name] not in {col[0] for col in columns}):
            _refuse('P1 source shape/scope is incompatible')
        selected = [trigger for trigger in triggers if trigger[0].startswith('p1_read_change_')]
        expected_triggers = {
            'p1_read_change_insert': (4, None, 'inserted_rows'),
            'p1_read_change_update': (16, 'deleted_rows', 'inserted_rows'),
            'p1_read_change_delete': (8, 'deleted_rows', None),
            'p1_read_change_truncate': (32, None, None),
        }
        if len(selected) != 4:
            _refuse('P1 statement journal triggers are incomplete')
        for trigger in selected:
            operation = expected_triggers.get(trigger[0])
            argument = (CURRENT_REGISTRY[name] or '').encode().hex() + '00'
            if (operation != (trigger[1], trigger[3], trigger[4]) or trigger[2] != 'O' or
                'p1_shadow.log_source_statement(' not in trigger[5] or trigger[6] != argument):
                _refuse('P1 statement journal trigger differs from declaration')
    unsafe = connection.execute("""
      SELECT EXISTS(SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n
        ON n.oid=c.relnamespace WHERE n.nspname='public' AND c.relname=ANY(%s)
        AND (pg_catalog.pg_has_role(session_user,c.relowner,'MEMBER') OR
             pg_catalog.has_table_privilege(session_user,c.oid,'TRIGGER,TRUNCATE'))),
        pg_catalog.has_schema_privilege(session_user,'p1_shadow','CREATE'),
        pg_catalog.has_parameter_privilege(session_user,'session_replication_role','SET')
    """, (list(expected),)).fetchone()
    if any(unsafe):
        _refuse('P1 source DDL/TRUNCATE or trigger bypass privilege is unbounded')
    # Include executable definitions, ACLs, RLS, roles, memberships/default ACLs.
    security = connection.execute("""
      SELECT
       (SELECT jsonb_agg(jsonb_build_array(n.nspname,p.proname,
         pg_get_function_identity_arguments(p.oid),pg_get_functiondef(p.oid),p.proacl::text,
         p.proowner::regrole::text) ORDER BY n.nspname,p.oid)
        FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname IN ('public','p1_shadow') AND p.prokind='f'),
       (SELECT jsonb_agg(to_jsonb(r) ORDER BY r.rolname) FROM pg_catalog.pg_roles r),
       (SELECT jsonb_agg(to_jsonb(m) ORDER BY m.roleid,m.member,m.grantor) FROM pg_catalog.pg_auth_members m),
       (SELECT jsonb_agg(to_jsonb(d) ORDER BY d.oid) FROM pg_catalog.pg_default_acl d),
       (SELECT jsonb_agg(jsonb_build_array(c.relname,c.relowner::regrole::text,c.relacl::text,
          pg_catalog.pg_get_expr(a.adbin,a.adrelid)) ORDER BY c.relname,a.adnum)
        FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        LEFT JOIN pg_catalog.pg_attrdef a ON a.adrelid=c.oid WHERE n.nspname='p1_shadow'),
       current_user,session_user,current_setting('server_version_num'),
       (SELECT jsonb_agg(to_jsonb(a) ORDER BY a.oid) FROM pg_catalog.pg_parameter_acl a),
       (SELECT jsonb_agg(jsonb_build_array(d.datname,d.datdba::regrole::text,d.datacl::text) ORDER BY d.datname) FROM pg_catalog.pg_database d),
       (SELECT jsonb_agg(jsonb_build_array(n.nspname,n.nspowner::regrole::text,n.nspacl::text)
                        ORDER BY n.nspname) FROM pg_catalog.pg_namespace n
                        WHERE n.nspname IN ('public','p1_shadow'))
    """).fetchone()
    protected = connection.execute("""
      SELECT p.prosecdef,p.proconfig,r.rolsuper,r.rolcanlogin,r.rolcreaterole,
             r.rolcreatedb,r.rolreplication,r.rolbypassrls,
             pg_catalog.pg_has_role(session_user,r.oid,'MEMBER'),
             pg_catalog.has_table_privilege(session_user,'p1_shadow.read_change_log','INSERT,UPDATE,DELETE,TRUNCATE'),
             EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl,pg_catalog.acldefault('f',p.proowner))) a WHERE a.grantee=0 AND a.privilege_type='EXECUTE'),p.prosrc,
             (SELECT l.lanname FROM pg_catalog.pg_language l WHERE l.oid=p.prolang),
             pg_catalog.has_table_privilege(r.oid,'p1_shadow.read_change_log','UPDATE,DELETE,TRUNCATE'),
             pg_catalog.has_schema_privilege(r.oid,'p1_shadow','CREATE'),
             EXISTS(SELECT 1 FROM pg_catalog.pg_auth_members m WHERE m.member=r.oid)
      FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
      JOIN pg_catalog.pg_roles r ON r.oid=p.proowner
      WHERE n.nspname='p1_shadow' AND p.proname='log_source_statement' AND p.pronargs=0
    """).fetchall()
    if (len(protected) != 1 or not protected[0][0] or
        protected[0][1] != ['search_path=pg_catalog, pg_temp'] or any(protected[0][2:10]) or
        protected[0][10] or protected[0][11] != journal_function_body(profile) or
        protected[0][12] != 'plpgsql' or any(protected[0][13:])):
        _refuse('P1 journal definer/reader privileges are not protected')
    return {'profile': profile, 'absent': sorted(set(CURRENT_REGISTRY)-expected),
            'relations': rows, 'security': security}


def capture_time(connection: object, scope: ProjectionScope, now: datetime,
                 extra: tuple[TimeBoundary, ...] = ()) -> tuple[dict[str, Any], datetime | None]:
    tx_now, wall_now = connection.execute(
        'SELECT transaction_timestamp(),clock_timestamp()').fetchone()
    tx_now, wall_now, now = map(_aware, (tx_now, wall_now, now))
    if wall_now < tx_now:
        _refuse('P1 clock moved backward during transaction')
    clock_heads = connection.execute(
        'SELECT last_wall_sample FROM public.m02_http_clock_head WHERE singleton').fetchall()
    if any(_aware(row[0]) > wall_now for row in clock_heads):
        _refuse('P1 wall clock precedes durable clock sample')
    wall_now = max(wall_now, now)
    boundaries = list(extra)
    for grant, version, starts, ends in connection.execute("""
        SELECT grant_id,version,body->>'validFrom',body->>'validUntil'
        FROM public.m02_http_access_versions WHERE project_id=%s
    """, (scope.project_id,)).fetchall():
        if (not isinstance(starts, str) or not isinstance(ends, str) or
            _aware(datetime.fromisoformat(starts.replace('Z', '+00:00'))) >=
            _aware(datetime.fromisoformat(ends.replace('Z', '+00:00')))):
            _refuse('P1 grant validity interval is invalid')
        for label, value in (('validFrom', starts), ('validUntil', ends)):
            if not isinstance(value, str):
                _refuse('P1 grant validity is incomplete')
            boundaries.append(TimeBoundary(f'grant/{grant}/{version}/{label}',
                _aware(datetime.fromisoformat(value.replace('Z', '+00:00'))), 'transaction'))
    for operation, end in connection.execute("""
        SELECT operation_id,lease_expires_at FROM public.m01_mark_operation_heads
        WHERE project_id=%s AND lease_expires_at IS NOT NULL
    """, (scope.project_id,)).fetchall():
        boundaries.append(TimeBoundary(f'mark/{operation}/lease', _aware(end)))
    regions, future = [], []
    seen = set()
    for boundary in boundaries:
        if (boundary.clock not in {'transaction', 'wall'} or not boundary.dependency_id or
            boundary.dependency_id in seen):
            _refuse('P1 unknown/duplicate time dependency')
        seen.add(boundary.dependency_id)
        at = _aware(boundary.at)
        clock = tx_now if boundary.clock == 'transaction' else wall_now
        regions.append([boundary.dependency_id, at.isoformat(), boundary.clock, clock >= at])
        # Publication/serving must stop at the earlier future boundary even when
        # a long RR retains its grant region. validFrom inclusive, validUntil exclusive.
        if at > clock:
            if at <= wall_now:
                _refuse('P1 RR grant boundary crossed before publication')
            future.append(at)
    return {'regions': sorted(regions)}, min(future, default=None)


class TableTokenCapture:
    """Capture a complete token on the caller-owned, already started RR."""

    def __init__(self, declarations: TokenDeclarations):
        self.declarations = declarations
        self._last_now: datetime | None = None

    def __call__(self, connection: object, scope: ProjectionScope, *, now: datetime,
                 verify_files: bool = False) -> CapturedTableToken:
        try:
            return self._capture(connection, scope, now=_aware(now), verify_files=verify_files)
        except UnprovableTableProjection:
            raise
        except Exception as exc:
            raise UnprovableTableProjection('P1 input proof failed') from exc

    def _capture(self, connection: object, scope: ProjectionScope, *, now: datetime,
                 verify_files: bool) -> CapturedTableToken:
        declaration = self.declarations
        if self._last_now is not None and now < self._last_now:
            _refuse('P1 request clock moved backward')
        if (not REQUIRED_COMPLETENESS <= declaration.completeness or
            not REQUIRED_PINS <= declaration.pins.keys() or
            any(not isinstance(value, str) or not _SHA.fullmatch(value)
                for value in declaration.pins.values()) or
            not declaration.read_relations or
            not declaration.read_relations <= PROFILES.get(declaration.profile, frozenset())):
            _refuse('P1 dependency/code/policy declaration is incomplete')
        isolation, snapshot, started_at, started_wall = connection.execute(
            "SELECT current_setting('transaction_isolation'),pg_current_snapshot()::text,transaction_timestamp(),clock_timestamp()").fetchone()
        status = getattr(getattr(connection, 'info', None), 'transaction_status', None)
        if isolation != 'repeatable read' or status != 2:
            _refuse('P1 capture requires caller-owned Repeatable Read')
        namespace = dict(declaration.namespace(connection, scope))
        if (not NAMESPACE_FIELDS <= namespace.keys() or
            namespace['project_id'] != scope.project_id or
            namespace['requested_runtime_id'] != scope.requested_runtime_id or
            any(namespace[key] in (None, '') for key in NAMESPACE_FIELDS -
                {'requested_runtime_id', 'task_identity'})):
            _refuse('P1 authorized selection namespace is incomplete')
        schema = capture_schema(connection, declaration.profile)
        changes = capture_changes(connection, scope.project_id)
        extra = declaration.extra_boundaries(connection, scope) if declaration.extra_boundaries else ()
        time_region, expiry = capture_time(connection, scope, now, extra)
        file_vector, byte_proof = capture_files(declaration, verify_files=verify_files)
        identity = canonical_bytes({'version': TOKEN_VERSION, 'dtoVersion': DTO_VERSION,
            'namespace': namespace, 'pins': dict(declaration.pins),
            'registry': CURRENT_REGISTRY, 'profile': declaration.profile,
            'readRelations': sorted(declaration.read_relations)})
        vector = {'identity': identity.decode('utf-8'), 'schema': schema,
                  'changes': [changes.project_count, changes.project_max_id,
                              changes.global_count, changes.global_max_id],
                  'files': file_vector, 'time': time_region}
        end_snapshot, end_started, end_wall = connection.execute(
            'SELECT pg_current_snapshot()::text,transaction_timestamp(),clock_timestamp()').fetchone()
        end_wall = _aware(end_wall)
        if end_snapshot != snapshot or end_started != started_at or end_wall < _aware(started_wall):
            _refuse('P1 capture did not retain one RR snapshot/clock')
        if expiry is not None and max(now, end_wall) >= expiry:
            _refuse('P1 time boundary crossed during capture')
        self._last_now = max(now, self._last_now or now)
        return CapturedTableToken(scope, sha256(identity).digest(), _digest(vector), identity,
                                  changes, expiry, snapshot, connection,
                                  verified_for_publish=verify_files and byte_proof)


# 675 split protocol remains an unserved shadow diagnostic. It substitutes no
# stock reads and cannot supply command, FINAL or export authority.
SPLIT_TOKEN_VERSION = 'p1-shadow-split-675-v1'
DDL_LOGGER_BODY = """
BEGIN
    INSERT INTO p1_shadow.read_change_log(txid,project_id,table_name)
    VALUES (pg_catalog.txid_current(),NULL,'__ddl__:' || TG_TAG)
    ON CONFLICT (txid,project_id,table_name) DO NOTHING;
END;
"""


@dataclass(frozen=True, slots=True)
class SplitStartupProof:
    schema_sha256: bytes
    controls_sha256: bytes
    archive_sha256: bytes
    inventory_sha256: bytes


def _scrub_module():
    # The scrubber imports canonical token helpers; lazy import prevents a cycle.
    from . import table_projection_scrub
    return table_projection_scrub


def small_file_declarations(declarations: TokenDeclarations) -> TokenDeclarations:
    """Exclude exact archive objects, retaining all config/context/policy files."""
    from dataclasses import replace
    normalize = lambda path: os.path.normcase(os.path.normpath(str(Path(path).absolute())))
    archive_manifests = {normalize(Path(capture.root) / capture.manifest_ref)
                         for capture in declarations.captures}
    files = tuple(item for item in declarations.files if item.kind == 'small' and
                  normalize(item.path) not in archive_manifests)
    return replace(declarations, files=files, captures=())


def capture_scrub_failures(connection: object, project_id: str) -> ChangeVector:
    row = connection.execute("""
        SELECT count(*) FILTER (WHERE project_id=%s),
               COALESCE(max(id) FILTER (WHERE project_id=%s),0),
               count(*) FILTER (WHERE project_id IS NULL),
               COALESCE(max(id) FILTER (WHERE project_id IS NULL),0)
        FROM p1_shadow.archive_scrub_failures WHERE project_id=%s OR project_id IS NULL
    """, (project_id, project_id, project_id)).fetchone()
    return ChangeVector(*map(int, row))


SHADOW_RELATIONS = frozenset({'read_change_log', 'table_projection',
    'archive_scrub_failures', 'archive_scrub_receipts'})


SCRUB_RECORDER_BODY = """
    INSERT INTO p1_shadow.archive_scrub_failures(project_id,root,manifest_ref,reason)
    VALUES ($1,$2,$3,$4)
    ON CONFLICT (project_id,root,manifest_ref,reason) DO NOTHING;
"""
SPLIT_FUNCTION_LANGUAGES = {
    'log_source_statement': 'plpgsql', 'log_ddl': 'plpgsql', 'record_archive_scrub_failure': 'sql',
}


SPLIT_CONTROLS_QUERY = """
SELECT
 (SELECT jsonb_agg(jsonb_build_array(c.oid,c.relname,c.relkind,t.oid,t.tgname,t.tgtype,
    t.tgenabled,t.tgfoid,t.tgoldtable,t.tgnewtable,encode(t.tgargs,'hex'))
    ORDER BY c.relname,t.tgname)
  FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
  LEFT JOIN pg_catalog.pg_trigger t ON t.tgrelid=c.oid AND NOT t.tgisinternal
     AND t.tgname LIKE 'p1_read_change_%%'
  WHERE n.nspname='public' AND c.relname=ANY(%s)),
 (SELECT jsonb_agg(jsonb_build_array(e.oid,e.evtname,e.evtevent,e.evtenabled,e.evttags,
    e.evtfoid,e.evtowner) ORDER BY e.evtname)
  FROM pg_catalog.pg_event_trigger e
  WHERE e.evtname IN ('p1_shadow674_ddl_end','p1_shadow674_sql_drop')),
 (SELECT jsonb_agg(jsonb_build_array(p.oid,p.proname,p.prosecdef,p.proconfig,p.proowner,
    p.proacl::text,r.rolsuper,r.rolcanlogin,r.rolcreaterole,r.rolcreatedb,
    r.rolreplication,r.rolbypassrls,
    encode(pg_catalog.sha256(pg_catalog.convert_to(pg_catalog.jsonb_build_array(
      pg_catalog.pg_get_functiondef(p.oid),p.proowner::regrole::text,p.proacl::text)::text,'UTF8')),'hex'),
    l.lanname,pg_catalog.pg_has_role(session_user,r.oid,'MEMBER'),
    EXISTS(SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl,pg_catalog.acldefault('f',p.proowner))) a
           WHERE a.grantee=0 AND a.privilege_type='EXECUTE'),
    pg_catalog.has_schema_privilege(r.oid,'p1_shadow','CREATE'),
    (pg_catalog.has_table_privilege(r.oid,'p1_shadow.read_change_log','UPDATE,DELETE,TRUNCATE') OR
     pg_catalog.has_table_privilege(r.oid,'p1_shadow.archive_scrub_failures','UPDATE,DELETE,TRUNCATE')),
    EXISTS(SELECT 1 FROM pg_catalog.pg_auth_members m WHERE m.member=r.oid),
    CASE p.proname WHEN 'log_ddl' THEN
      pg_catalog.regexp_replace(p.prosrc,'[[:space:]]+','','g')=
      pg_catalog.regexp_replace(%s,'[[:space:]]+','','g')
      WHEN 'record_archive_scrub_failure' THEN
        pg_catalog.regexp_replace(p.prosrc,'[[:space:]]+','','g')=
        pg_catalog.regexp_replace(%s,'[[:space:]]+','','g')
      ELSE p.prosrc=%s END)
    ORDER BY p.proname)
  FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
  JOIN pg_catalog.pg_roles r ON r.oid=p.proowner JOIN pg_catalog.pg_language l ON l.oid=p.prolang
  WHERE n.nspname='p1_shadow' AND ((p.proname IN ('log_source_statement','log_ddl') AND p.pronargs=0)
    OR p.oid=pg_catalog.to_regprocedure('p1_shadow.record_archive_scrub_failure(text,text,text,text)'))),
 pg_catalog.jsonb_build_array(current_database(),current_user,session_user,current_setting('server_version_num')),
 (SELECT jsonb_agg(jsonb_build_array(c.oid,c.relname,c.relkind,c.relowner::regrole::text,
    c.relacl::text,c.relrowsecurity,c.relforcerowsecurity,
    (SELECT jsonb_agg(jsonb_build_array(p.polname,p.polcmd,p.polpermissive,p.polroles,
       pg_catalog.pg_get_expr(p.polqual,p.polrelid),pg_catalog.pg_get_expr(p.polwithcheck,p.polrelid))
       ORDER BY p.polname) FROM pg_catalog.pg_policy p WHERE p.polrelid=c.oid)) ORDER BY c.relname)
  FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
  WHERE n.nspname='p1_shadow' AND c.relname=ANY(%s))
"""


# Shared-object DDL does not emit a database event-trigger record. The live
# seal must therefore include changes to those catalogs as well as local DDL.
SHARED_SECURITY_QUERY = """
/* P1_SHARED_SECURITY */
SELECT pg_catalog.jsonb_build_array(
 (SELECT pg_catalog.jsonb_agg(pg_catalog.to_jsonb(r) ORDER BY r.oid)
  FROM pg_catalog.pg_roles r),
 (SELECT pg_catalog.jsonb_agg(pg_catalog.to_jsonb(m) ORDER BY m.roleid,m.member,m.grantor)
  FROM pg_catalog.pg_auth_members m),
 (SELECT pg_catalog.jsonb_agg(pg_catalog.to_jsonb(a) ORDER BY a.oid)
  FROM pg_catalog.pg_parameter_acl a),
 (SELECT pg_catalog.jsonb_build_array(d.oid,d.datdba,d.datacl::text)
  FROM pg_catalog.pg_database d WHERE d.datname=current_database())
), EXISTS (
 SELECT 1 FROM pg_catalog.pg_auth_members m
 WHERE m.member=session_user::regrole
)
"""

def capture_split_controls(connection: object, profile: str) -> dict[str, Any]:
    """Exact live hooks and same-OID function/owner/ACL seals; no broad schema scan."""
    expected = PROFILES.get(profile)
    if expected is None:
        _refuse('Unknown exact split schema profile')
    sources, events, functions, identity, shadows = connection.execute(SPLIT_CONTROLS_QUERY,
        (list(CURRENT_REGISTRY), DDL_LOGGER_BODY, SCRUB_RECORDER_BODY, journal_function_body(profile),
         sorted(SHADOW_RELATIONS))).fetchone()
    if (len(shadows or []) != len(SHADOW_RELATIONS) or
        {row[1] for row in shadows} != SHADOW_RELATIONS or
        any(row[2] != 'r' or row[5] or row[6] for row in shadows)):
        _refuse('P1 split shadow relation coverage/RLS is unprovable')
    functions = functions or []
    by_name = {row[1]: row for row in functions}
    if len(functions) != len(SPLIT_FUNCTION_LANGUAGES) or set(by_name) != SPLIT_FUNCTION_LANGUAGES.keys():
        _refuse('P1 split journal or scrub recorder functions are incomplete')
    for function in functions:
        if (function[2] is not True or function[3] != ['search_path=pg_catalog, pg_temp'] or
            any(function[6:12]) or function[13] != SPLIT_FUNCTION_LANGUAGES[function[1]] or any(function[14:19]) or
            function[19] is not True or not _SHA.fullmatch(function[12])):
            _refuse('P1 split journal or scrub recorder body/owner/ACL is not protected')
    source_oid = by_name['log_source_statement'][0]
    wanted_events = {'p1_shadow674_ddl_end': 'ddl_command_end', 'p1_shadow674_sql_drop': 'sql_drop'}
    if len(events or []) != 2 or {event[1] for event in events} != set(wanted_events):
        _refuse('P1 split DDL hooks are missing')
    for event in events:
        if (event[2] != wanted_events[event[1]] or event[3] != 'O' or event[4] is not None or
            event[5] != by_name['log_ddl'][0]):
            _refuse('P1 split DDL hook differs from startup declaration')
    operations = {
        'p1_read_change_insert': (4, None, 'inserted_rows'),
        'p1_read_change_update': (16, 'deleted_rows', 'inserted_rows'),
        'p1_read_change_delete': (8, 'deleted_rows', None),
        'p1_read_change_truncate': (32, None, None),
    }
    actual = {}
    for row in sources or []:
        if row[1] not in expected or row[2] != 'r' or row[4] not in operations:
            _refuse('P1 split source relation/hook is unknown or absent')
        pair = (row[1], row[4])
        if pair in actual or (row[5], row[8], row[9]) != operations[row[4]] or row[6] != 'O' or row[7] != source_oid:
            _refuse('P1 split source hook type/transition/OID changed')
        if row[10] != (CURRENT_REGISTRY[row[1]] or '').encode().hex() + '00':
            _refuse('P1 split source hook scope arguments changed')
        actual[pair] = row
    if set(actual) != {(name, operation) for name in expected for operation in operations}:
        _refuse('P1 split source hook coverage is incomplete')
    shared_security, has_membership = connection.execute(SHARED_SECURITY_QUERY).fetchone()
    if (not isinstance(shared_security, list) or len(shared_security) != 4
            or has_membership is not False):
        _refuse('P1 split projector role fence is unprovable')
    return {'sources': sources, 'events': events, 'functions': functions, 'identity': identity,
            'shadows': shadows, 'sharedSecurity': _digest(shared_security).hex()}


def _split_begin(connection: object):
    isolation, snapshot, started_at, started_wall = connection.execute(
        "SELECT current_setting('transaction_isolation'),pg_current_snapshot()::text,transaction_timestamp(),clock_timestamp()").fetchone()
    if (isolation != 'repeatable read' or
        getattr(getattr(connection, 'info', None), 'transaction_status', None) != 2):
        _refuse('P1 split capture requires one caller-owned RR')
    return snapshot, started_at, _aware(started_wall)


def _split_end(connection: object, beginning, *, now: datetime, expiry: datetime | None):
    snapshot, started_at, started_wall = beginning
    end_snapshot, end_started, end_wall = connection.execute(
        'SELECT pg_current_snapshot()::text,transaction_timestamp(),clock_timestamp()').fetchone()
    end_wall = _aware(end_wall)
    if (end_snapshot != snapshot or end_started != started_at or end_wall < started_wall or
        (expiry is not None and max(now, end_wall) >= expiry)):
        _refuse('P1 split snapshot, clock or lease changed during capture')


def _split_namespace(connection: object, scope: ProjectionScope, declaration: TokenDeclarations):
    if (not REQUIRED_COMPLETENESS <= declaration.completeness or
        not REQUIRED_PINS <= declaration.pins.keys() or
        any(not isinstance(value, str) or not _SHA.fullmatch(value) for value in declaration.pins.values()) or
        not declaration.read_relations or
        not declaration.read_relations <= PROFILES.get(declaration.profile, frozenset())):
        _refuse('P1 split dependency/code/policy declaration is incomplete')
    namespace = dict(declaration.namespace(connection, scope))
    if (not NAMESPACE_FIELDS <= namespace.keys() or namespace['project_id'] != scope.project_id or
        namespace['requested_runtime_id'] != scope.requested_runtime_id or
        any(namespace[key] in (None, '') for key in NAMESPACE_FIELDS - {'requested_runtime_id', 'task_identity'})):
        _refuse('P1 split authorized namespace is incomplete')
    return namespace


def _split_failures(connection, scope):
    failures = capture_scrub_failures(connection, scope.project_id)
    if failures != ChangeVector(0, 0, 0, 0):
        _refuse('P1 split sticky archive scrub failure')
    return failures


def _split_receipt(connection, scope, declarations, startup_archive, *, now):
    failures = _split_failures(connection, scope)
    receipt = _scrub_module().read_scrub_receipt(connection, scope, declarations, now=now)
    if (receipt is None or not isinstance(receipt.evidence_sha256, bytes) or
        len(receipt.evidence_sha256) != 32 or receipt.evidence_sha256 != startup_archive or
        _aware(receipt.valid_until) <= now):
        _refuse('P1 split archive scrub receipt is missing, expired or mismatched')
    return receipt, failures


def capture_split_startup(connection: object, scope: ProjectionScope,
                          declarations: TokenDeclarations, *, now: datetime) -> SplitStartupProof:
    """Explicit full startup proof; no automatic initialization on a hot read."""
    try:
        now = _aware(now)
        beginning = _split_begin(connection)
        _split_namespace(connection, scope, declarations)
        schema = _digest(capture_schema(connection, declarations.profile))
        controls = _digest(capture_split_controls(connection, declarations.profile))
        scrub = _scrub_module()
        inventory = scrub.archive_inventory_sha256(declarations)
        _split_failures(connection, scope)
        archive = scrub.verify_archive_material(declarations)
        capture_files(small_file_declarations(declarations), verify_files=True)
        _split_end(connection, beginning, now=now, expiry=None)
        return SplitStartupProof(schema, controls, archive, inventory)
    except UnprovableTableProjection:
        raise
    except Exception as exc:
        raise UnprovableTableProjection('P1 split startup proof failed') from exc


class SplitTableTokenCapture(TableTokenCapture):
    """Cheap leased shadow reads; fresh full RR+byte proof before every publish.

    The cheap fingerprint names the original startup archive/schema evidence.
    Full verification must reproduce it; an old candidate is never restamped.
    Startup and full proof do not depend on positive scrub leases. A cheap
    display capture always needs a live lease, and sticky failures block both.
    """

    def __init__(self, declarations: TokenDeclarations, *, startup: SplitStartupProof):
        super().__init__(declarations)
        if not isinstance(startup, SplitStartupProof) or any(
            not isinstance(value, bytes) or len(value) != 32 for value in (
                startup.schema_sha256, startup.controls_sha256, startup.archive_sha256,
                startup.inventory_sha256)):
            _refuse('P1 split startup fingerprints are incomplete')
        self.startup = startup

    def _capture(self, connection: object, scope: ProjectionScope, *, now: datetime,
                 verify_files: bool) -> CapturedTableToken:
        if self._last_now is not None and now < self._last_now:
            _refuse('P1 split clock moved backward')
        declarations, startup = self.declarations, self.startup
        beginning = _split_begin(connection)
        namespace = _split_namespace(connection, scope, declarations)
        scrub = _scrub_module()
        if scrub.archive_inventory_sha256(declarations) != startup.inventory_sha256:
            _refuse('P1 split archive declaration changed after startup')
        controls = _digest(capture_split_controls(connection, declarations.profile))
        if controls != startup.controls_sha256:
            _refuse('P1 split source/DDL logger seals changed after startup')
        if verify_files:
            failures = _split_failures(connection, scope)
            if _digest(capture_schema(connection, declarations.profile)) != startup.schema_sha256:
                _refuse('P1 split full schema/ACL proof differs from startup')
            archive_evidence = scrub.verify_archive_material(declarations)
            if archive_evidence != startup.archive_sha256:
                _refuse('P1 split full archive byte proof differs from startup')
            scrub_valid_until = None
        else:
            receipt, failures = _split_receipt(connection, scope, declarations, startup.archive_sha256, now=now)
            archive_evidence = receipt.evidence_sha256
            scrub_valid_until = _aware(receipt.valid_until)
        changes = capture_changes(connection, scope.project_id)
        extra = declarations.extra_boundaries(connection, scope) if declarations.extra_boundaries else ()
        region, expiry = capture_time(connection, scope, now, extra)
        small_files, _ = capture_files(small_file_declarations(declarations), verify_files=True)
        startup_material = {'schema': startup.schema_sha256.hex(), 'controls': startup.controls_sha256.hex(),
            'archive': startup.archive_sha256.hex(), 'inventory': startup.inventory_sha256.hex()}
        identity = canonical_bytes({'version': SPLIT_TOKEN_VERSION, 'dtoVersion': DTO_VERSION,
            'namespace': namespace, 'pins': dict(declarations.pins), 'profile': declarations.profile,
            'registry': CURRENT_REGISTRY, 'readRelations': sorted(declarations.read_relations),
            'startup': startup_material})
        vector = {'identity': identity.decode('utf-8'), 'controls': controls.hex(),
            'changes': [changes.project_count, changes.project_max_id, changes.global_count, changes.global_max_id],
            'scrubFailures': [failures.project_count, failures.project_max_id, failures.global_count, failures.global_max_id],
            'archive': archive_evidence.hex(), 'smallFiles': small_files, 'time': region}
        token_sha256 = _digest(vector)
        publication = _digest({'version': 'p1-publication-675-v1', 'startup': startup_material,
            'identitySha256': sha256(identity).hexdigest(), 'tokenSha256': token_sha256.hex()})
        deadline = min((value for value in (expiry, scrub_valid_until) if value is not None), default=None)
        _split_end(connection, beginning, now=now, expiry=deadline)
        self._last_now = max(now, self._last_now or now)
        return CapturedTableToken(scope, sha256(identity).digest(), token_sha256, identity,
            changes, expiry, beginning[0], connection, verified_for_publish=verify_files,
            scrub_valid_until=scrub_valid_until, publication_sha256=publication)
