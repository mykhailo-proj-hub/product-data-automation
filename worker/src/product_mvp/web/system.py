from __future__ import annotations

import re

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field

from product_mvp import __version__
from product_mvp.web.operator.security import operator_security
from product_mvp.config import get_settings
from product_mvp.db import database_probe
from product_mvp.domain import workflow_contract
from product_mvp.integrations.google.sheets import (
    GoogleSheetsApiReader,
    GoogleSheetsAuthorizationError,
    GoogleSheetsError,
    GoogleSheetsReadError,
    default_report_path,
    inspect_with_local_policy,
    write_inspection_report,
)
from product_mvp.inputs.snapshot import SnapshotPersistenceError
from product_mvp.inputs.store import latest_snapshot_summary
from product_mvp.web.operator.security import SESSION_COOKIE


router = APIRouter()


def require_operator_session(
    request: Request,
    session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> None:
    """Same session check as the operator routes; refuses when the app shares no security."""
    security = getattr(request.app.state, "operator_security", None)
    if security is None:
        raise HTTPException(status_code=403, detail="Operator session required")
    security.validate(session, csrf)


class GoogleSchemaInspectionRequest(BaseModel):
    source: str = Field(min_length=20, max_length=500)
    sheet_id: int | None = Field(default=None, ge=0)
    header_row: int | None = Field(default=None, ge=1, le=10_000)
    column_mappings: dict[str, str] = Field(default_factory=dict)


@router.get("/health/live")
def live() -> dict[str, object]:
    return {"status": "ok", "service": "product-mvp-worker", "version": __version__}


@router.get("/health/ready")
def ready() -> dict[str, object]:
    settings = get_settings()
    try:
        database = database_probe(settings)
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail={"status": "not_ready", "reason": type(exc).__name__},
        ) from exc

    return {
        "status": "ready",
        "database": database,
        "integrations": {
            "google": "enabled" if settings.google_enabled else "disabled",
            "openai": "enabled" if settings.ai_enabled else "disabled",
        },
    }


@router.get("/v1/workflow")
def workflow() -> dict[str, object]:
    return workflow_contract()


@router.get('/v1/ai/status')
def ai_status():
    from product_mvp.ai.ledger import PostgresAiLedger
    settings=get_settings()
    try:
        budget=PostgresAiLedger(settings.database_url.get_secret_value()).summary()
    except Exception:
        raise HTTPException(status_code=503,detail='AI accounting unavailable') from None
    return {'enabled':settings.ai_enabled,'budget':budget,'hardStopUsd':str(settings.openai_budget_hard_stop_usd),
            'automaticRetries':False,'automaticApproval':False,'readyForExport':False}


@router.get("/v1/config/safety")
def safety_config() -> dict[str, object]:
    return get_settings().public_safety_config()


@router.get('/v1/exports/{run_id}/check', dependencies=[Depends(operator_security.require_read)])
def local_export_check(run_id: str):
    from product_mvp.evidence.pdf_read_scope import pdf_read_scope
    with pdf_read_scope():
        return _local_export_check(run_id)


def _local_export_check(run_id: str):
    from product_mvp.export.local import load_state, package_entries, ExportBlocked
    from product_mvp.export.preview import preview
    try:
        settings = get_settings()
        plan = load_state(settings, run_id)
        if plan['status'] == 'ELIGIBLE':
            package_entries(plan, settings.storage_root)
        source_report = None
        if plan.get('files'):
            try:
                from product_mvp.operator.postgres import PostgresOperatorStore
                source_report = PostgresOperatorStore(settings.storage_root,
                    settings.database_url.get_secret_value(), settings=settings).read_run(plan['runId'])
            except Exception:
                # Source thumbnails are optional; the exact text projection and
                # ordinary export validation remain available without them.
                source_report = None
        return {**{k: plan[k] for k in ('runId', 'status', 'planToken', 'issues', 'boxQtyExceptions', 'readyForExport')},
                'checkedRunId': plan.get('finalReview', {}).get('runId', plan['runId']),
                'leftEmptyRowCount': len(plan.get('leftEmptyRows', [])),
                **({'information': plan['information']} if plan.get('information') else {}),
                'preview': preview(plan, source_report)}
    except ExportBlocked as exc:
        cells = [{'code': str(exc), 'field': c['field'], 'sourceRow': c['sourceRow']} for c in getattr(exc, 'cells', ())]
        return {'runId': run_id, 'checkedRunId': run_id, 'status': 'BLOCKED', 'code': str(exc), 'readyForExport': False,
                **({'issues': cells} if cells else {})}
    except Exception:
        raise HTTPException(status_code=503, detail='Export validation unavailable') from None


@router.get("/v1/google/status")
def google_status() -> dict[str, object]:
    settings = get_settings()
    return {
        "enabled": settings.google_enabled,
        "token_present": settings.google_token_file.is_file(),
        "access": "read_only",
        "account_locked": bool(settings.google_expected_email.strip()),
        "original_writeback_enabled": False,
    }


@router.get("/v1/projects/{project_id}/snapshots/latest", dependencies=[Depends(operator_security.require_read)])
def latest_project_snapshot(project_id: str) -> dict[str, object]:
    if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", project_id) is None:
        raise HTTPException(status_code=400, detail="Invalid project_id")
    settings = get_settings()
    try:
        summary = latest_snapshot_summary(
            settings.database_url.get_secret_value(),
            project_id,
        )
    except SnapshotPersistenceError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if summary is None:
        raise HTTPException(status_code=404, detail="Snapshot not found")
    return summary


@router.post("/v1/google/schema/inspect", dependencies=[Depends(require_operator_session)])
def inspect_google_schema(
    request: GoogleSchemaInspectionRequest,
) -> dict[str, object]:
    settings = get_settings()
    if not settings.google_enabled:
        raise HTTPException(status_code=503, detail="Google integration is disabled")
    try:
        with GoogleSheetsApiReader.from_credentials(
            token_file=settings.google_token_file,
            expected_email=settings.google_expected_email,
            timeout_seconds=settings.google_request_timeout_seconds,
        ) as reader:
            report = inspect_with_local_policy(
                source=request.source,
                reader=reader,
                selection_path=settings.column_selection_csv_path,
                selected_sheet_id=request.sheet_id,
                selected_header_row=request.header_row,
                project_mappings=request.column_mappings,
                max_header_rows=settings.google_header_scan_max_rows,
                sample_data_rows=settings.google_header_sample_data_rows,
                max_columns=settings.google_schema_max_columns,
                max_part_rows=settings.google_part_scan_max_rows,
                max_grid_cells=settings.google_grid_read_max_cells,
            )
        output = default_report_path(settings.storage_root, report)
        write_inspection_report(output, report)
    except GoogleSheetsAuthorizationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except GoogleSheetsReadError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except (GoogleSheetsError, ValueError) as exc:
        raise HTTPException(
            status_code=400,
            detail={"error": type(exc).__name__, "message": str(exc)},
        ) from exc
    return {**report, "reportPath": str(output)}
