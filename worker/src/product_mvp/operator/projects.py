"""Server-owned operator project discovery and snapshot readiness."""
from __future__ import annotations
import re
from typing import Any
import psycopg
from product_mvp.config import Settings
from product_mvp.runtime.contracts import RuntimeServiceError
from product_mvp.runtime.service import (SAFE_ID, UnsupportedBridgeContext, load_bridge_context,
    require_runtime_enabled, project_collection_mode)

def _project_readiness(settings: Settings, context: Any) -> tuple[bool, str | None, int]:
    """Mirror preparation's latest safe snapshot and INPUT_VALIDATED scope.

Readiness is advisory: start_runtime_run revalidates everything transactionally.
An already stored context cannot be reused against a different rule set.
"""
    try:
        with psycopg.connect(settings.database_url.get_secret_value()) as connection:
            record = connection.execute(
                """WITH latest AS (
                    SELECT snapshot.id, snapshot.rule_set_id
                    FROM input_snapshots snapshot
                    JOIN job_runs import_run ON import_run.id = snapshot.import_job_run_id
                    WHERE snapshot.project_id = %s AND snapshot.decision = 'SAFE_TO_SNAPSHOT'
                      AND import_run.status = 'SUCCEEDED'
                    ORDER BY snapshot.created_at DESC, snapshot.id DESC LIMIT 1
                )
                SELECT latest.id, latest.rule_set_id,
                    (SELECT count(*) FROM product_rows
                     WHERE project_id = %s AND input_snapshot_id = latest.id
                       AND status = 'INPUT_VALIDATED'),
                    (SELECT rule_set_id FROM project_context_versions
                     WHERE project_id = %s AND context_sha256 = %s)
                FROM latest""",
                (context.payload.project_id, context.payload.project_id,
                 context.payload.project_id, context.approval.context_sha256),
            ).fetchone()
        if record is None:
            return False, "NO_SAFE_SNAPSHOT", 0
        count = record[2]
        if type(count) is not int or count < 0:
            raise ValueError("Invalid validated row count")
        if record[3] is not None and record[3] != record[1]:
            return False, "CONTEXT_RULE_SET_MISMATCH", count
        return count > 0, None if count > 0 else "NO_VALIDATED_ROWS", count
    except Exception:
        # No exception text, paths, DB credentials or optimistic cached readiness.
        return False, "READINESS_UNAVAILABLE", 0


def configured_operator_projects(settings: Settings) -> list[dict[str, Any]]:
    require_runtime_enabled(settings)
    return _configured_project_listing(settings)[0]


def _configured_project_listing(settings: Settings) -> tuple[list[dict[str, Any]], bool]:
    try:
        root = settings.project_config_root.resolve()
        if not root.is_dir():
            raise ValueError("Project configuration unavailable")
        paths = sorted(root.glob("*.json"), key=lambda path: path.name)
    except Exception:
        raise RuntimeServiceError(503, "Project configuration unavailable") from None
    projects = []
    incomplete = False
    for path in paths:
        project_id = path.stem
        if not SAFE_ID.fullmatch(project_id):
            continue
        try:
            context = load_bridge_context(settings, project_id)
        except UnsupportedBridgeContext:
            continue  # An intact context of another manufacturer is not a missing legacy project.
        except Exception:
            # Only approved, intact, supported server-owned contexts are listed.
            incomplete = True
            continue
        ready, reason, count = _project_readiness(settings, context)
        mode = None
        try:
            mode = project_collection_mode(settings, project_id)
        except RuntimeServiceError:
            ready, reason = False, reason or "COLLECTION_MODE_UNAVAILABLE"
        if mode == "M01":
            ready, reason = False, "M01_PROJECT_REQUIRES_COLLECTION_START"
        projects.append({
            "projectId": project_id,
            **({"collectionMode": mode} if mode is not None else {}),
            "manufacturer": context.payload.identity.manufacturer,
            "contextSummary": f"Погоджений контекст {context.version}; {len(context.payload.fields)} полів; без AI та запису в оригінал",
            "ready": ready, "reasonCode": reason,
            "maxRows": min(30, count) if ready else 0,
            "validatedRowCount": count,
        })
    return projects, incomplete


def _can_open_input_draft(snapshot: dict[str, Any]) -> bool:
    """Offer the same mapping form as intake. Only M01 can mark the result ready."""
    if snapshot.get('structuralReady') is True:
        return True
    issues = snapshot.get('issues')
    width = snapshot['counts'].get('physicalColumns')
    if (snapshot.get('structuralReady') is not False or not isinstance(issues, list)
            or type(width) is not int or width < 1):
        return False
    needs_mapping = False
    for issue in issues:
        if not isinstance(issue, dict):
            return False
        if issue.get('severity') in ('WARNING', 'ROW_BLOCKER'):
            continue
        column = issue.get('columnIndex')
        if (issue.get('severity') != 'BLOCKER' or issue.get('code') != 'HEADER_REQUIRES_MAPPING'
                or type(column) is not int or not 1 <= column <= width):
            return False
        needs_mapping = True
    return needs_mapping


def _m01_summary(record, project_name=None) -> dict[str, Any]:
    """Project only verified persisted input and its applied context, never draft hints."""
    from product_mvp.inputs.intake.store import snapshot_content_hash, digest
    from product_mvp.inputs.intake.context_card import AppliedContextCard
    project_id, snapshot_id, expected_hash, snapshot, payload, payload_hash, revision = record
    if (not isinstance(project_id, str) or not SAFE_ID.fullmatch(project_id)
            or not isinstance(snapshot, dict) or snapshot.get('snapshotId') != snapshot_id
            or snapshot_content_hash(snapshot) != expected_hash):
        raise ValueError('Unverified M01 input')
    rows = snapshot.get('rows')
    count = snapshot.get('counts', {}).get('productRows')
    if (not isinstance(rows, list) or type(count) is not int or not 0 <= count <= 2000
            or count != len(rows) or snapshot.get('coherence', {}).get('verified') is not True):
        raise ValueError('Invalid M01 input count')
    manufacturer = None
    if revision is not None:
        if (not isinstance(payload, dict) or digest(payload) != payload_hash
                or payload.get('format') != 'M01_WORKFLOW_V1'):
            raise ValueError('Unverified M01 workflow')
        applied = payload.get('appliedContext')
        if applied is not None:
            card = AppliedContextCard.from_payload(applied)
            if card.draft.project_id != project_id:
                raise ValueError('M01 context belongs to another project')
            if (card.draft.input_basis == expected_hash and payload.get('snapshotDigest') == expected_hash
                    and payload.get('snapshotId') == snapshot_id):
                manufacturer = applied['manufacturer']
    row = {'projectId': project_id, 'projectName': project_name or project_id,
           'collectionMode': 'M01', 'manufacturer': manufacturer,
           'validatedRowCount': count, 'ready': False, 'maxRows': 0,
           'reasonCode': 'M01_PROJECT_REQUIRES_COLLECTION_START'}
    # Resume the gap between intake and initialization, never replace an existing workflow.
    if (revision is None and count > 0 and _can_open_input_draft(snapshot)
            and isinstance(snapshot_id, str) and re.fullmatch(r'[0-9a-f]{64}', snapshot_id)):
        row['pendingSnapshotId'] = snapshot_id
    return row


def _m01_projects(settings: Settings):
    projects, authority, incomplete = {}, set(), False
    with psycopg.connect(settings.database_url.get_secret_value()) as connection:
        connection.execute('SET TRANSACTION READ ONLY')
        records = connection.execute('''
            WITH candidates AS (
                SELECT project_id FROM m01_intake_snapshots
                UNION SELECT project_id FROM m01_workflow_heads
            )
            SELECT p.project_id,s.snapshot_id,s.content_sha256,s.payload,
                   v.payload,v.payload_sha256,h.revision,project.name
            FROM candidates p
            LEFT JOIN projects project ON project.id=p.project_id
            LEFT JOIN LATERAL (
                SELECT s.snapshot_id,s.content_sha256,s.payload FROM m01_intake_snapshots s
                LEFT JOIN LATERAL (
                    SELECT max(created_at) AS last_read FROM m01_intake_requests
                    WHERE project_id=s.project_id AND snapshot_id=s.snapshot_id
                ) r ON true
                WHERE s.project_id=p.project_id
                ORDER BY COALESCE(r.last_read,s.stored_at) DESC,s.stored_at DESC,s.snapshot_id DESC LIMIT 1
            ) s ON true
            LEFT JOIN m01_workflow_heads h ON h.project_id=p.project_id
            LEFT JOIN m01_workflow_versions v ON v.project_id=h.project_id AND v.revision=h.revision
            ORDER BY p.project_id''')
        for record in records:
            authority.add(record[0])
            try:
                projects[record[0]] = _m01_summary(record[:7], record[7])
            except (ValueError, TypeError, KeyError, AttributeError):
                incomplete = True
    return projects, authority, incomplete


def _legacy_project_names(settings: Settings, project_ids):
    if not project_ids:
        return {}
    with psycopg.connect(settings.database_url.get_secret_value()) as connection:
        connection.execute('SET TRANSACTION READ ONLY')
        return dict(connection.execute('SELECT id,name FROM projects WHERE id = ANY(%s)', (project_ids,)))


def project_listing_summary(settings: Settings) -> dict[str, Any]:
    """Opt-in union. Explicitly incomplete sources never become a legacy fallback."""
    try:
        legacy, incomplete = _configured_project_listing(settings)
    except RuntimeServiceError:
        legacy, incomplete = [], True
    try:
        m01, authority, m01_incomplete = _m01_projects(settings)
        incomplete = incomplete or m01_incomplete
    except Exception:
        m01, authority, incomplete = {}, set(), True
    # A switched-off old launch offers no project of its own; one it hides is an incomplete list.
    if not (settings.runtime_bridge_enabled and settings.runtime_bridge_live_enabled):
        incomplete = incomplete or any(row.get('projectId') not in authority for row in legacy)
        legacy = []
    projects = {}
    for row in legacy:
        project_id = row.get('projectId')
        if project_id in authority:
            continue
        if row.get('collectionMode') != 'LEGACY':
            incomplete = True
            continue
        projects[project_id] = row
    try:
        names = _legacy_project_names(settings, [key for key, row in projects.items() if not row.get('projectName')])
    except Exception:
        names = {}
    for project_id, name in names.items():
        if name:
            projects[project_id] = {**projects[project_id], 'projectName': name}
    projects.update(m01)
    return {'projects': [projects[key] for key in sorted(projects)], 'listingIncomplete': incomplete}
