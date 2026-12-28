"""Dependency declaration for an explicitly provisioned, immutable archive root."""
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path

from psycopg import sql

from product_mvp.operator.table_projection_token import (
    CURRENT_REGISTRY, FileDependency, RetainedCapture, TimeBoundary, TokenDeclarations,
)


def _stamp(value):
    return sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def _inventory(settings):
    root = settings.storage_root
    roots = (root, settings.collection_storage_root, settings.project_config_root)
    if not all(folder.is_absolute() and folder.is_dir() for folder in roots):
        raise ValueError('Missing P1 roots')
    files = {settings.rules_xlsx_path, settings.column_selection_csv_path}
    for folder in roots:
        if folder != root and folder.is_relative_to(root):
            continue
        for path in folder.rglob('*'):
            if path.is_symlink() or 'secrets' in path.parts:
                raise ValueError('Unbounded P1 inventory')
            if path.is_file():
                files.add(path)
    return sorted(files)


def _boundaries(connection, scope):
    events = connection.execute(
        'SELECT command_id,body FROM m02_http_admin_receipts WHERE project_id=%s',
        (scope.project_id,))
    return tuple(TimeBoundary(f'{key}/{name}', datetime.fromisoformat(body[name]))
                 for key, body in events for name in ('installedAt', 'validUntil') if body.get(name))


def _tables(connection):
    return sorted(name for name, in connection.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname='public'") if name not in CURRENT_REGISTRY)


def declare(settings, scope, connection):
    files = _inventory(settings)
    deps, archives = [], []
    for path in files:
        kind = next((part for part in path.parts if part in ('raw', 'media')), None)
        if kind and path.parent.parent.name == 'blobs':
            deps.append(FileDependency(path, kind=kind, expected_sha256=path.stem))
        else:
            deps.append(FileDependency(path))
            if kind and path.parent.parent.name == 'captures':
                archive = path.parents[2]
                archives.append(RetainedCapture(archive, path.relative_to(archive).as_posix(), 32*1024*1024))

    # Additional public tables outside the sealed 92 have no statement hooks.
    # Include their complete content, even when a newer schema adds a relation.
    tables = _tables(connection)
    extra = sql.SQL(' UNION ALL ').join(sql.SQL("""
        SELECT count(*),sha256(convert_to(string_agg(h,'' ORDER BY h),'UTF8'))
        FROM (SELECT encode(sha256(convert_to(to_jsonb(t)::text,'UTF8')),'hex') h FROM public.{} t) s
    """).format(sql.Identifier(name)) for name in tables)
    installation = _stamp([settings.p1_project_id, str(settings.storage_root),
                           connection.info.host, connection.info.port, connection.info.dbname])
    src = Path(__file__).resolve().parents[1]
    pins = dict(code=_stamp([(str(f.relative_to(src)), sha256(f.read_bytes()).hexdigest())
                             for f in sorted(src.rglob('*.py'))]),
                definitions=_stamp(CURRENT_REGISTRY), settings=_stamp(settings.model_dump(mode='json')),
                policy=_stamp([sha256(f.read_bytes()).hexdigest() for f in
                               (settings.rules_xlsx_path, settings.column_selection_csv_path)]),
                installation=installation)

    def namespace(db, selector):
        if selector != scope or files != _inventory(settings) or tables != _tables(db):
            raise ValueError('P1 scope or dependency inventory changed')
        row = db.execute("""
            SELECT r.id,r.input_snapshot_id,c.context_sha256,r.adapter_version,r.status,r.scope,
                   h.active_request_id::text,h.active_request_version,w.revision,w.active_task_id
            FROM adapter_runs r JOIN project_context_versions c ON c.id=r.project_context_version_id
            JOIN m02_collection_heads h ON h.project_id=r.project_id
            JOIN m01_workflow_heads w ON w.project_id=r.project_id
            WHERE r.project_id=%s AND r.id=%s
        """, (scope.project_id, settings.p1_run_id)).fetchone()
        ident, snap, context, version, status, bound, req, rev, flow, task = row
        restore, = db.execute('SELECT restore_generation FROM installation_restore_guard').fetchone()
        return dict(installation_id=installation, restore_generation=restore, project_id=scope.project_id,
                    request_id=req, request_version=rev, requested_runtime_id=scope.requested_runtime_id,
                    selected_runtime_id=scope.requested_runtime_id, snapshot_id=str(snap), task_identity=task,
                    adapter_identity=dict(id=ident, version=version, status=status, scope=bound),
                    stage_policy_identity=dict(contextSha256=context, workflowRevision=flow),
                    extra=_stamp([tables, db.execute(extra).fetchall() if tables else []]))

    return TokenDeclarations(namespace, pins, files=tuple(deps), captures=tuple(archives),
                             completeness=frozenset({'namespace','files','time','read_set'}),
                             read_relations=frozenset(CURRENT_REGISTRY), extra_boundaries=_boundaries)
