"""Authenticated HTTP adapter for deterministic runtime services."""
from __future__ import annotations
import hmac
import re
from typing import Any, Callable
from fastapi import APIRouter, Body, Depends, Header, HTTPException, Request, Response
from pydantic import ValidationError
from product_mvp.config import Settings
from product_mvp.runtime.contracts import RuntimeStartRequest, RuntimeServiceError
from product_mvp.runtime.service import SAFE_ID
import product_mvp.runtime.service as service


def call_runtime(operation, *args, **kwargs):
    try:
        return operation(*args, **kwargs)
    except RuntimeServiceError as exc:
        raise HTTPException(exc.status_code, exc.detail) from None

def require_runtime_enabled(settings):
    return call_runtime(service.require_runtime_enabled, settings)

def start_runtime_run(settings, request):
    return call_runtime(service.start_runtime_run, settings, request)

def runtime_run_status(settings, adapter_run_id):
    return call_runtime(service.runtime_run_status, settings, adapter_run_id)

def lookup_runtime_run(settings, request):
    return call_runtime(service.lookup_runtime_run, settings, request)

def recent_runtime_runs(settings):
    return call_runtime(service.recent_runtime_runs, settings)

def create_runtime_router(settings_factory: Callable[[], Settings]) -> APIRouter:
    router = APIRouter()

    def authorized(x_product_runtime_key: str | None = Header(default=None)) -> Settings:
        settings = settings_factory()
        require_runtime_enabled(settings)
        try:
            token = settings.runtime_bridge_token_file.read_bytes().strip()
            if not 32 <= len(token) <= 4096:
                raise ValueError("Invalid credential")
        except (OSError, ValueError):
            raise HTTPException(503, "Runtime bridge unavailable") from None
        supplied = (x_product_runtime_key or "").encode("utf-8")
        if not hmac.compare_digest(supplied, token):
            raise HTTPException(401, "Runtime authentication required")
        return settings

    @router.post("/v1/runtime/runs", status_code=202)
    def start(response: Response, body: Any = Body(...), settings: Settings = Depends(authorized)):
        try:
            request = RuntimeStartRequest.model_validate(body)
        except ValidationError:
            raise HTTPException(422, "Invalid runtime request") from None
        result = start_runtime_run(settings, request)
        response.status_code = 200 if result["replayed"] else 202
        return result

    @router.get("/v1/runtime/runs/lookup")
    def lookup(http_request: Request, projectId: str, runLabel: str, maxRows: str = "1",
               settings: Settings = Depends(authorized)):
        try:
            # Query values are text: accept only canonical bounded integer syntax,
            # then apply the same strict request model as the launch endpoint.
            query = http_request.query_params
            if (set(query) - {"projectId", "runLabel", "maxRows"}
                    or any(len(query.getlist(key)) != 1 for key in query)
                    or not SAFE_ID.fullmatch(projectId) or not SAFE_ID.fullmatch(runLabel)
                    or not re.fullmatch(r"[1-9][0-9]?", maxRows)):
                raise ValueError("Invalid row limit")
            request = RuntimeStartRequest.model_validate(
                {"projectId": projectId, "runLabel": runLabel, "maxRows": int(maxRows)},
            )
        except (ValidationError, ValueError):
            raise HTTPException(422, "Invalid runtime recovery request") from None
        return lookup_runtime_run(settings, request)

    @router.get("/v1/runtime/runs/{adapter_run_id}")
    def status(adapter_run_id: str, settings: Settings = Depends(authorized)):
        return runtime_run_status(settings, adapter_run_id)

    return router
