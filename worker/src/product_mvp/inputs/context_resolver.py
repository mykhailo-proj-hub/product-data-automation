"""Read-only policy authority for exact frozen M01 tasks and legacy projects.

An applied input card narrows an existing approved runtime policy. This records
the chain of those decisions and never approves collected product facts.
"""
from __future__ import annotations

import hashlib
from datetime import datetime
from pathlib import Path
import re
from uuid import UUID

from .context import ProjectContextDocument, canonical_json, load_project_context
from .intake.context_card import AppliedContextCard
from .context_policy import ContextResolutionError, _fail, _narrow_payload, verify_owned_policy
from .intake.store import digest

SAFE_ID = re.compile(r'^[A-Za-z0-9_-]{1,64}$')


def _file_path(settings, project_id):
    if not isinstance(project_id, str) or not SAFE_ID.fullmatch(project_id):
        _fail('PROJECT_CONTEXT_UNAVAILABLE')
    root = Path(settings.project_config_root).absolute()
    path = root / (project_id + '.json')
    if (any(p.is_symlink() or (hasattr(p, 'is_junction') and p.is_junction()) for p in (path, *path.parents))
            or not path.resolve().is_relative_to(root.resolve())):
        _fail('PROJECT_CONTEXT_UNAVAILABLE')
    return path


def _file_context(settings, project_id):
    context = load_project_context(_file_path(settings, project_id))
    if context.payload.project_id != project_id:
        _fail('PROJECT_CONTEXT_UNAVAILABLE')
    return context


def _application_time(connection, project_id, frozen, task_revision):
    """Resolve only the frozen application UUID, including explicit source reuse."""
    try:
        request_id = str(UUID(frozen['applicationReceipt']))
    except (ValueError, TypeError, KeyError, AttributeError):
        _fail('M01_RUNTIME_CONTEXT_REQUIRED')
    row = connection.execute('''SELECT r.command_kind,r.created_at,r.receipt,r.command_sha256,
            v.payload,v.payload_sha256
        FROM m01_workflow_receipts r
        JOIN m01_workflow_versions v ON v.project_id=r.project_id
            AND v.revision=(r.receipt->>'workflowRevision')::bigint
        WHERE r.project_id=%s AND r.request_id=%s''', (project_id, request_id)).fetchone()
    if not row:
        _fail('M01_RUNTIME_CONTEXT_REQUIRED')
    kind, when, receipt, command_hash, payload, payload_hash = row
    revision = receipt.get('workflowRevision')
    if (kind not in {'context/apply', 'activate'} or not isinstance(when, datetime)
            or when.tzinfo is None or when.utcoffset() is None
            or receipt.get('format') != 'M01_WORKFLOW_RECEIPT_V1'
            or receipt.get('projectId') != project_id or receipt.get('requestId') != request_id
            or receipt.get('commandKind') != kind or receipt.get('commandSha256') != command_hash
            or not isinstance(command_hash, str) or not re.fullmatch(r'[0-9a-f]{64}', command_hash)
            or receipt.get('actorScope') != 'LOCAL_OPERATOR'
            or type(revision) is not int or not 1 <= revision <= task_revision
            or digest(payload) != payload_hash or payload.get('contextDraft', {}).get('projectId') != project_id
            or payload.get('contextApplicationReceipt') != request_id
            or payload.get('appliedContext') != frozen['payload']):
        _fail('M01_RUNTIME_CONTEXT_REQUIRED')
    return when


def _prepared_comment_urls(manifest):
    """Read only classified Comment cells of the exact trusted frozen task.

    Discovery policy filters comments against card URLs, so it cannot expose
    every attempted host. Retain the same readable-cell and URL syntax here.
    """
    from .intake.cells import CellSnapshot, classify_cell
    columns = {c['columnIndex'] for c in manifest['columnPolicy']['bindings']
               if c['canonicalField'] == 'Comment'}
    urls = []
    for row in manifest['rows']:
        for cell in row['cellRefs']:
            if cell['columnIndex'] not in columns:
                continue
            classified = classify_cell(CellSnapshot.detached(cell['rowNumber'], cell['columnIndex'], cell['cell']))
            value = classified.value if classified.readable else None
            if isinstance(value, str):
                urls.extend(re.findall(r'https?://[^\s<>"\\]+', value))
    return urls


def owned_policy_basis(settings, project_id, payload):
    """Pre-freeze policy only: no active-task resolution/application receipt IO."""
    from .policy import build_registry
    base_id = getattr(settings, 'm01_runtime_base_context', '')
    if not base_id:
        _fail('M01_RUNTIME_BASE_CONTEXT_REQUIRED')
    base = _file_context(settings, base_id)
    card = AppliedContextCard.from_payload(payload['appliedContext'])
    _narrow_payload(base, project_id, {'version': card.applied_version}, card)
    basis = {'format': 'M01_OWNED_POLICY_V1',
        'baseContext': base.model_dump(by_alias=True, mode='json'),
        'registry': build_registry(settings.rules_xlsx_path, settings.column_selection_csv_path, strict=True)}
    return {**basis, 'sha256': digest(basis)}


def _derive(base, project_id, frozen, card, when, *, source_policy=None, comment_urls=()):
    payload = _narrow_payload(base, project_id, frozen, card,
        source_policy=source_policy, comment_urls=comment_urls)
    # Keep all other approved field/source policies. A card supplies no authority
    # to broaden them; prepared operation scopes separately constrain each cell.
    material = {'schemaVersion': base.schema_version,
        'version': f"m01:{frozen['version']}:base:{base.approval.context_sha256}", 'payload': payload}
    provisional = base.model_copy(update={'version': material['version'],
        'payload': type(base.payload).model_validate(payload)})
    material = provisional.canonical_material()
    material['approval'] = {'status': 'APPROVED',
        'approvedBy': f"m01-applied:{frozen['version']}+base:{base.approval.context_sha256}",
        'approvedAt': when,
        'contextSha256': hashlib.sha256(canonical_json(material).encode('utf-8')).hexdigest()}
    return ProjectContextDocument.model_validate(material)


def _file_state(settings, project_id):
    """Current bytes of an installed context; an unusable file is a state of its own."""
    try:
        return hashlib.sha256(_file_path(settings, project_id).read_bytes()).hexdigest()
    except (OSError, ValueError):
        return None


def resolve_project_context(connection, settings, project_id, *, prepared_task_id=None):
    """Caller owns transaction; optional task ID always means that exact task.

    Without an explicit task, use only the locked active head. No latest-task or
    Part-number inference and no fallback to a file when M01 authority fails.
    """
    from .prepared import once_per_snapshot
    # The snapshot freezes the database, not these files: read them every time.
    base_id = getattr(settings, 'm01_runtime_base_context', '')
    installed = tuple(_file_state(settings, name) for name in (base_id, project_id))
    return once_per_snapshot(connection, ('project context', base_id, installed, project_id, prepared_task_id),
        lambda: _resolve_project_context(connection, settings, project_id, prepared_task_id))


def _resolve_project_context(connection, settings, project_id, prepared_task_id):
    if not isinstance(project_id, str) or not SAFE_ID.fullmatch(project_id):
        _fail('PROJECT_CONTEXT_UNAVAILABLE')
    try:
        mode = connection.execute('''SELECT EXISTS(SELECT 1 FROM m01_workflow_heads WHERE project_id=%s)
            OR EXISTS(SELECT 1 FROM m01_prepared_tasks WHERE project_id=%s)
            OR EXISTS(SELECT 1 FROM m01_intake_snapshots WHERE project_id=%s)''',
            (project_id, project_id, project_id)).fetchone()
        if mode is None or len(mode) != 1 or type(mode[0]) is not bool:
            _fail('COLLECTION_MODE_UNAVAILABLE')
        if mode[0] is False:
            return _file_context(settings, project_id)
        base_id = getattr(settings, 'm01_runtime_base_context', '')
        if not base_id:
            _fail('M01_RUNTIME_BASE_CONTEXT_REQUIRED')
        base = _file_context(settings, base_id)
        from .prepared import resolve_prepared_readonly
        resolved = resolve_prepared_readonly(connection, project_id, prepared_task_id)
        task, head = resolved['task'], resolved['head']
        manifest = task['manifest']
        frozen = manifest['appliedContext']
        card = AppliedContextCard.from_payload(frozen['payload'])
        if (not task.get('admissible') or task['taskId'] != head['activeTaskId']
                or (prepared_task_id is not None and task['taskId'] != prepared_task_id)
                or manifest['projectId'] != project_id or manifest['taskId'] != task['taskId']
                or digest(manifest) != task['manifestSha256']
                or frozen['version'] != card.applied_version or not frozen['applicationReceipt']
                or resolved['payload']['appliedContext'] != frozen['payload']
                or resolved['payload']['contextApplicationReceipt'] != frozen['applicationReceipt']):
            _fail('M01_RUNTIME_CONTEXT_REQUIRED')
        when = _application_time(connection, project_id, frozen, manifest['workflowRevision'])
        if not isinstance(when, datetime) or when.tzinfo is None or when.utcoffset() is None:
            _fail('M01_RUNTIME_CONTEXT_REQUIRED')
        return _derive(base, project_id, frozen, card, when,
            source_policy=manifest['sourcePolicy'], comment_urls=_prepared_comment_urls(manifest))
    except ContextResolutionError:
        raise
    except Exception:
        _fail('PROJECT_CONTEXT_UNAVAILABLE')
