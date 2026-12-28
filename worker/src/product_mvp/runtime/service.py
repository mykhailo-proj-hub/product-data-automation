"""Authenticated, durable n8n launcher for the deterministic Merrill runtime.

The context's SHA is an integrity binding, not a signature or new approval.
Requests select only a server-owned project identifier and bounded run scope.
"""
from __future__ import annotations

import re
from typing import Any

import psycopg

from product_mvp.config import Settings
from product_mvp.runtime.contracts import RuntimeStartRequest, RuntimeServiceError
from product_mvp.inputs.context import ContextValidationError, SourceTier, load_project_context
from product_mvp.runtime.setup import RuntimeSetupConflict, prepare_runtime

ORCHESTRATOR = "n8n-v1"
ADAPTER_VERSION = "merrill-v1"
SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
STATUSES = {"QUEUED", "RUNNING", "WAITING_FOR_APPROVAL", "SUCCEEDED", "STOPPED", "FAILED"}


def _response(project_id: str, run_id: int, status: str, replayed: bool) -> dict[str, Any]:
    if not SAFE_ID.fullmatch(project_id) or status not in STATUSES:
        raise ValueError("Invalid stored runtime metadata")
    return {
        "projectId": project_id, "adapterRunId": run_id,
        "runId": f"{project_id}-runtime-{run_id}", "status": status,
        "replayed": replayed, "statusUrl": f"/v1/runtime/runs/{run_id}",
        "reviewUrl": "/operator", "aiUsed": False,
        "automaticApproval": False, "originalGoogleSheetModified": False,
        "reasonCode": {"WAITING_FOR_APPROVAL": "OPERATOR_REVIEW_REQUIRED",
                       "STOPPED": "RUNTIME_STOPPED", "FAILED": "RUNTIME_FAILED"}.get(status),
    }


class UnsupportedBridgeContext(ValueError):
    """An intact approved context that the legacy launcher does not serve."""


def load_bridge_context(settings: Settings, project_id: str):
    if not SAFE_ID.fullmatch(project_id):
        raise ValueError("Invalid project")
    root = settings.project_config_root.resolve()
    path = (root / f"{project_id}.json").resolve()
    # A safe basename also cannot escape through a server-side symlink.
    if path.parent != root:
        raise ValueError("Invalid project context location")
    context = load_project_context(path)
    context.database_record()  # Existing approved runtime readiness validation.
    if context.payload.project_id != project_id:
        raise ValueError("Project context mismatch")
    if context.payload.identity.manufacturer.casefold() != "merrill":
        raise UnsupportedBridgeContext("Unsupported manufacturer")
    official = [tier for tier in context.payload.source_policy.tiers
                if tier.tier is SourceTier.OFFICIAL and tier.enabled]
    if (len(official) != 1 or not official[0].domains
            or not set(official[0].domains) <= {"merrillmfg.com", "www.merrillmfg.com"}):
        raise UnsupportedBridgeContext("Unsupported official source scope")
    return context


def require_runtime_enabled(settings: Settings) -> None:
    """Shared launch switch; authorization remains the caller's responsibility."""
    if not settings.runtime_bridge_enabled or not settings.runtime_bridge_live_enabled:
        raise RuntimeServiceError(503, "Runtime bridge unavailable")


def project_collection_mode(settings: Settings, project_id: str) -> str:
    """Read persisted M01 presence; unavailable/ambiguous authority never means legacy."""
    try:
        with psycopg.connect(settings.database_url.get_secret_value()) as connection:
            record = connection.execute(
                """SELECT EXISTS(SELECT 1 FROM m01_workflow_heads WHERE project_id=%s)
                    OR EXISTS(SELECT 1 FROM m01_prepared_tasks WHERE project_id=%s)
                    OR EXISTS(SELECT 1 FROM m01_intake_snapshots WHERE project_id=%s)""",
                (project_id, project_id, project_id),
            ).fetchone()
        if record is None or len(record) != 1 or type(record[0]) is not bool:
            raise ValueError("Invalid collection mode")
        return "M01" if record[0] else "LEGACY"
    except Exception:
        raise RuntimeServiceError(503, {"reasonCode": "COLLECTION_MODE_UNAVAILABLE",
                                      "message": "Project collection mode unavailable"}) from None

def start_runtime_run(settings: Settings, request: RuntimeStartRequest) -> dict[str, Any]:
    """Start/replay server-owned runtime scope after transport authorization."""
    require_runtime_enabled(settings)
    mode = project_collection_mode(settings, request.projectId)
    if mode == "M01":
        raise RuntimeServiceError(409, {"reasonCode": "M01_PROJECT_REQUIRES_COLLECTION_START",
                                      "message": "Start this project through collection admission"})
    if mode != "LEGACY":
        raise RuntimeServiceError(503, {"reasonCode": "COLLECTION_MODE_UNAVAILABLE",
                                      "message": "Project collection mode unavailable"})
    try:
        context = load_bridge_context(settings, request.projectId)
    except (ContextValidationError, ValueError):
        raise RuntimeServiceError(422, {"reasonCode": "PROJECT_CONTEXT_UNAVAILABLE",
                                  "message": "Approved project context unavailable"}) from None
    except Exception:
        raise RuntimeServiceError(503, "Runtime configuration unavailable") from None
    try:
        prepared = prepare_runtime(
            settings.database_url.get_secret_value(), context=context,
            adapter_version=ADAPTER_VERSION, row_limit=request.maxRows,
            run_label=request.runLabel, orchestrator=ORCHESTRATOR,
        )
        return _response(prepared.project_id, prepared.adapter_run_id,
                         prepared.adapter_run_status, prepared.idempotent_replay)
    except RuntimeSetupConflict:
        raise RuntimeServiceError(409, "Runtime label binding conflict") from None
    except Exception:
        raise RuntimeServiceError(503, "Runtime preparation unavailable") from None


def _status_response(project_id: str, run_id: int, status: str, counts: Any) -> dict[str, Any]:
    result = _response(project_id, run_id, status, False)
    if (not isinstance(counts, dict)
            or any(key not in {"QUEUED", "RUNNING", "SUCCEEDED", "FAILED", "CANCELLED"}
                   or type(value) is not int or not 0 <= value <= 30
                   for key, value in counts.items())
            or sum(counts.values()) > 30):
        raise ValueError("Invalid stored row counts")
    result["rowCounts"] = counts
    return result


_ROW_COUNTS_SQL = """(SELECT coalesce(jsonb_object_agg(counts.status, counts.total), '{}'::jsonb)
    FROM (SELECT status, count(*) AS total FROM adapter_row_runs
          WHERE adapter_run_id = run.id GROUP BY status) counts)"""


def runtime_run_status(settings: Settings, adapter_run_id: str) -> dict[str, Any]:
    require_runtime_enabled(settings)
    if not re.fullmatch(r"[1-9][0-9]{0,17}", adapter_run_id):
        raise RuntimeServiceError(400, "Invalid runtime identifier")
    try:
        with psycopg.connect(settings.database_url.get_secret_value()) as connection:
            record = connection.execute(
                f"""SELECT project_id, status, {_ROW_COUNTS_SQL}
                   FROM adapter_runs run WHERE id = %s AND scope->>'orchestrator' IN (%s, %s)""",
                (int(adapter_run_id), ORCHESTRATOR, 'm02-bridge-v1'),
            ).fetchone()
        if record is None:
            raise RuntimeServiceError(404, "Runtime run not found")
        return _status_response(str(record[0]), int(adapter_run_id), str(record[1]), record[2])
    except RuntimeServiceError:
        raise
    except Exception:
        raise RuntimeServiceError(503, "Runtime status unavailable") from None


def lookup_runtime_run(settings: Settings, request: RuntimeStartRequest) -> dict[str, Any]:
    """Read saved scope only; recovery neither starts work nor approves context."""
    require_runtime_enabled(settings)
    try:
        with psycopg.connect(settings.database_url.get_secret_value()) as connection:
            records = connection.execute(
                """SELECT id, status, scope FROM adapter_runs
                   WHERE project_id = %s AND scope->>'runLabel' = %s
                     AND scope->>'orchestrator' = %s ORDER BY id LIMIT 2""",
                (request.projectId, request.runLabel, ORCHESTRATOR),
            ).fetchall()
            if not records:
                raise RuntimeServiceError(404, "Runtime run not found")
            if len(records) != 1:
                raise RuntimeServiceError(409, "Runtime label binding conflict")
            run_id, status, scope = records[0]
            if type(run_id) is not int or run_id <= 0:
                raise ValueError("Invalid stored runtime identifier")
            if (not isinstance(scope, dict) or type(scope.get("rowLimit")) is not int
                    or scope["rowLimit"] != request.maxRows):
                raise RuntimeServiceError(409, "Runtime scope binding conflict")
            saved_ids = scope.get("productRowIds")
            rows = connection.execute(
                "SELECT product_row_id FROM adapter_row_runs WHERE adapter_run_id = %s ORDER BY product_row_id",
                (run_id,),
            ).fetchall()
            actual_ids = [row[0] for row in rows]
            if (not isinstance(saved_ids, list) or len(saved_ids) != request.maxRows
                    or len(actual_ids) != request.maxRows
                    or any(type(value) is not int or value <= 0 for value in saved_ids + actual_ids)
                    or len(set(saved_ids)) != request.maxRows
                    or sorted(actual_ids) != sorted(saved_ids)):
                raise RuntimeServiceError(409, "Runtime row scope binding conflict")
        return {**_response(request.projectId, run_id, status, True), "readOnlyRecovery": True}
    except RuntimeServiceError:
        raise
    except Exception:
        raise RuntimeServiceError(503, "Runtime recovery unavailable") from None


def recent_runtime_runs(settings: Settings) -> list[dict[str, Any]]:
    """Persisted progress for reload recovery; no product facts or credentials."""
    try:
        with psycopg.connect(settings.database_url.get_secret_value()) as connection:
            records = connection.execute(
                f"""SELECT run.id, run.project_id, run.status, {_ROW_COUNTS_SQL}
                    FROM adapter_runs run WHERE scope->>'orchestrator' IN (%s, %s)
                    ORDER BY run.created_at DESC, run.id DESC LIMIT 50""",
                (ORCHESTRATOR, 'm02-bridge-v1'),
            ).fetchall()
        return [_status_response(str(row[1]), int(row[0]), str(row[2]), row[3]) for row in records]
    except Exception:
        raise RuntimeServiceError(503, "Runtime activity unavailable") from None
