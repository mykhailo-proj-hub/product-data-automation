"""Same-origin operator launch adapter over the existing deterministic runtime.

The browser never receives or supplies the n8n integration credential. Session
and CSRF validation for mutations is owned by the operator router and injected
here. Reads require the issued cookie.
"""
from __future__ import annotations

from typing import Any, Callable, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Body, Cookie, Header, HTTPException, Response, Query
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from product_mvp.config import Settings
from product_mvp.runtime.contracts import RuntimeStartRequest
from product_mvp.web.runtime import (recent_runtime_runs, require_runtime_enabled,
    runtime_run_status, start_runtime_run, call_runtime)
from product_mvp.operator.projects import configured_operator_projects, project_listing_summary

from product_mvp.web.operator.security import OperatorSessionSecurity, SESSION_COOKIE


class OperatorLaunchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    projectId: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    maxRows: int = Field(default=1, ge=1, le=30)
    requestId: str = Field(
        min_length=36, max_length=36,
        pattern=r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$",
    )


def _operator_response(result: dict[str, Any]) -> dict[str, Any]:
    # The same persisted run can be launched by either transport; this URL is
    # the operator adapter, not a claim that n8n executed the browser request.
    return {**result, "statusUrl": f"/v1/operator/runtime/{result['adapterRunId']}"}


def create_operator_launch_router(
    settings_provider: Callable[[], Settings], *, security: OperatorSessionSecurity,
) -> APIRouter:
    router = APIRouter()

    def settings() -> Settings:
        try:
            configured = settings_provider()
        except Exception:
            raise HTTPException(503, "Runtime configuration unavailable") from None
        require_runtime_enabled(configured)
        return configured

    @router.get("/v1/operator/projects", dependencies=[Depends(security.require_read)])
    def projects(view: Literal['summary'] | None = Query(default=None)):
        if view is None:
            return call_runtime(configured_operator_projects, settings())
        try:
            configured = settings_provider()
        except Exception:
            raise HTTPException(503, 'Project configuration unavailable') from None
        return call_runtime(project_listing_summary, configured)

    @router.post("/v1/operator/launch", status_code=202)
    def launch(
        response: Response, body: Any = Body(...),
        product_mvp_operator_session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
        x_csrf_token: str | None = Header(default=None),
    ):
        security.validate(product_mvp_operator_session, x_csrf_token)
        configured = settings()
        try:
            request = OperatorLaunchRequest.model_validate(body)
            runtime_request = RuntimeStartRequest(
                projectId=request.projectId, maxRows=request.maxRows,
                runLabel=f"operator-{UUID(request.requestId).hex}",
            )
        except (ValidationError, ValueError):
            raise HTTPException(422, "Invalid operator launch request") from None
        result = start_runtime_run(configured, runtime_request)
        response.status_code = 200 if result["replayed"] else 202
        return _operator_response(result)

    @router.get("/v1/operator/runtime/{adapter_run_id}", dependencies=[Depends(security.require_read)])
    def status(adapter_run_id: str):
        return _operator_response(runtime_run_status(settings(), adapter_run_id))

    @router.get("/v1/operator/activity", dependencies=[Depends(security.require_read)])
    def activity():
        try:
            configured = settings_provider()
            return [_operator_response(run) for run in recent_runtime_runs(configured)]
        except Exception:
            raise HTTPException(503, {'code': 'ACTIVITY_UNAVAILABLE',
                'message': 'Не вдалося прочитати збережену історію. Сховище історії або його налаштування недоступні. Спробуйте оновити сторінку.'}) from None

    return router
