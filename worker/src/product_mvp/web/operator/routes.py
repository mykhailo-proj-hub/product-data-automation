from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, Cookie, Header, HTTPException, Response

from product_mvp.config import Settings
from product_mvp.operator.store import (
    JsonOperatorStore,
    OperatorConflictError,
    OperatorStoreError,
)


from product_mvp.web.operator.schemas import FinalVersionRequest, OperatorDecisionRequest
from product_mvp.web.operator.security import OperatorSessionSecurity, SESSION_COOKIE, SESSION_SECONDS, operator_security


def create_operator_router(
    settings_provider: Callable[[], Settings],
    *,
    security: OperatorSessionSecurity | None = None,
    store_provider: Callable[[], Any] | None = None,
    table_projection: Any | None = None,
) -> APIRouter:
    router = APIRouter()
    session_security = security or operator_security

    def store():
        if store_provider is not None:
            return store_provider()
        from product_mvp.operator.postgres import PostgresOperatorStore
        settings = settings_provider()
        return PostgresOperatorStore(settings.storage_root, settings.database_url.get_secret_value(), settings=settings)

    from product_mvp.web.operator.writeback import create_operator_writeback_router, create_writeback_service
    from product_mvp.web.operator.read_models import create_operator_read_models_router
    from product_mvp.web.operator.launch import create_operator_launch_router
    from product_mvp.web.operator.media import create_operator_media_router
    from product_mvp.web.operator.brand_rules import create_operator_text_brand_rules_router
    from product_mvp.web.operator.exports import create_operator_export_router
    from product_mvp.web.operator.evidence_preview import create_operator_evidence_preview_router
    from product_mvp.web.operator.workflow import create_operator_workflow_router
    from product_mvp.web.operator.intake import create_operator_intake_router
    from product_mvp.web.operator.intake_workflow import create_operator_intake_workflow_router
    from product_mvp.web.operator.intake_marks import create_operator_intake_marks_router
    from product_mvp.web.operator.collection import create_operator_collection_router
    from product_mvp.web.operator.row_not_found import create_operator_row_not_found_router
    read_options = {'table_projection': table_projection} if table_projection is not None else {}
    router.include_router(create_operator_writeback_router(settings_provider, security=session_security,
        service_provider=lambda: create_writeback_service(settings_provider()), **read_options))
    router.include_router(create_operator_read_models_router(settings_provider, store, security=session_security,
        **read_options))
    router.include_router(create_operator_row_not_found_router(settings_provider, store, security=session_security))
    from product_mvp.web.operator.row_leave_empty import create_operator_row_leave_empty_router
    router.include_router(create_operator_row_leave_empty_router(settings_provider, store, security=session_security))
    router.include_router(create_operator_launch_router(settings_provider, security=session_security))
    router.include_router(create_operator_media_router(settings_provider, store, security=session_security, **read_options))
    router.include_router(create_operator_text_brand_rules_router(settings_provider, store, security=session_security))
    router.include_router(create_operator_export_router(settings_provider, security=session_security))
    router.include_router(create_operator_evidence_preview_router(settings_provider, store, security=session_security))
    router.include_router(create_operator_workflow_router(settings_provider, store, security=session_security))
    # Static /{project}/workflow must precede the raw /{project}/{snapshot} GET.
    router.include_router(create_operator_intake_workflow_router(settings_provider, security=session_security))
    router.include_router(create_operator_intake_marks_router(settings_provider, security=session_security))
    router.include_router(create_operator_collection_router(settings_provider, security=session_security))
    router.include_router(create_operator_intake_router(settings_provider, security=session_security))

    @router.get("/v1/operator/session")
    def operator_session(response: Response,
                         session: str | None = Cookie(default=None, alias=SESSION_COOKIE)) -> dict[str, str]:
        response.headers["Cache-Control"] = "no-store"
        if not session_security.valid(session):
            session, csrf = session_security.issue()
            response.set_cookie(
                SESSION_COOKIE,
                session,
                max_age=SESSION_SECONDS,
                httponly=True,
                samesite="strict",
                secure=False,
                path="/",
            )
        else:
            csrf = session_security.csrf_for(session)
        return {"csrfToken": csrf}

    @router.get("/v1/operator/runs", dependencies=[Depends(session_security.require_read)])
    def list_operator_runs() -> list[dict[str, Any]]:
        return store().list_runs()

    @router.get("/v1/operator/runs/{run_id}", dependencies=[Depends(session_security.require_read)])
    def read_operator_run(run_id: str) -> dict[str, Any]:
        try:
            return store().read_run(run_id)
        except OperatorStoreError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=503, detail="Review database unavailable; no local fallback") from exc

    @router.post('/v1/operator/runs/{run_id}/final-values', status_code=201)
    def create_final_values(run_id: str, request: FinalVersionRequest,
                            product_mvp_operator_session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
                            x_csrf_token: str | None = Header(default=None)):
        session_security.validate(product_mvp_operator_session, x_csrf_token)
        try:
            return store().create_final_version(run_id, request.source, request.choices)
        except OperatorConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except OperatorStoreError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=503, detail='Final version unavailable; no approval was granted') from exc

    @router.post("/v1/operator/runs/{run_id}/decisions", status_code=201)
    def create_operator_decision(
        run_id: str,
        request: OperatorDecisionRequest,
        product_mvp_operator_session: str | None = Cookie(
            default=None,
            alias=SESSION_COOKIE,
        ),
        x_csrf_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        session_security.validate(product_mvp_operator_session, x_csrf_token)
        if request.reviewer.strip().upper() == 'AI_AGENT':
            raise HTTPException(status_code=403, detail='Browser reviews use the human operator principal')
        try:
            return store().append_decision(
                run_id=run_id,
                **request.model_dump(),
            )
        except OperatorConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except OperatorStoreError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=503, detail="Review database unavailable; retry the same request key") from exc

    return router
