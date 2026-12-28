"""Local operator M01 acquisition: persisted source diagnostics, no launch."""
from __future__ import annotations

from typing import Any, Callable
from uuid import UUID

from fastapi import APIRouter, Depends, Cookie, Header, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field

from product_mvp.inputs.intake.store import (IntakeConflictError, IntakeNotFoundError,
    IntakeStoreError, PostgresIntakeStore, intake_view)
from product_mvp.web.operator.security import SESSION_COOKIE


class IntakeReadRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    projectId: str | None = Field(default=None, pattern=r'^[A-Za-z0-9_-]{1,64}$')
    reference: str = Field(min_length=1, max_length=2048)
    headerRow: int = Field(default=1, ge=1, le=100)
    sheetId: int | None = Field(default=None, ge=0)
    requestId: str = Field(pattern=r'^[0-9a-fA-F-]{36}$')


def create_operator_intake_router(settings_provider: Callable, *, security: Any,
                                 store_provider: Callable | None = None,
                                 capture_provider: Callable | None = None) -> APIRouter:
    router = APIRouter()

    def store():
        return store_provider() if store_provider else PostgresIntakeStore(
            settings_provider().database_url.get_secret_value())

    @router.post('/v1/operator/intake', status_code=201)
    def acquire(request: IntakeReadRequest, response: Response,
                session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
                csrf: str | None = Header(default=None, alias='X-CSRF-Token')):
        security.validate(session, csrf)
        response.headers['Cache-Control'] = 'no-store'
        try:
            request_id = str(UUID(request.requestId))
        except ValueError:
            raise HTTPException(422, 'Некоректний ідентифікатор запиту.') from None
        from product_mvp.integrations.google.capture import IntakeCaptureError, capture_google_intake
        capture = capture_provider or capture_google_intake
        body = request.model_dump(exclude={'requestId'})
        project_id = request.projectId or 'intake-' + UUID(request_id).hex
        try:
            snapshot, replayed = store().acquire(project_id, request_id, body,
                lambda: capture(settings_provider(), request.reference,
                                header_row=request.headerRow, sheet_id=request.sheetId))
            response.status_code = 200 if replayed else 201
            return {'projectId': project_id, 'replayed': replayed,
                    'snapshot': intake_view(snapshot)}
        except IntakeCaptureError as exc:
            raise HTTPException(422, {'code': exc.code, 'message': str(exc)}) from None
        except IntakeConflictError as exc:
            raise HTTPException(409, str(exc)) from None
        except IntakeStoreError as exc:
            raise HTTPException(503, str(exc)) from None
        except Exception:
            raise HTTPException(503, 'Не вдалося зберегти знімок. Перевірте підключення Google та бази даних; повторіть той самий запит.') from None

    @router.get('/v1/operator/intake/{project_id}/{snapshot_id}', dependencies=[Depends(security.require_read)])
    def read(project_id: str, snapshot_id: str, response: Response,
             offset: int = Query(default=0, ge=0), limit: int = Query(default=50, ge=1, le=100)):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'projectId': project_id,
                    'snapshot': intake_view(store().read(project_id, snapshot_id), offset=offset, limit=limit)}
        except IntakeNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except ValueError:
            raise HTTPException(422, 'Некоректне посилання на знімок.') from None
        except Exception:
            raise HTTPException(503, 'Збережений знімок зараз недоступний.') from None
    return router
