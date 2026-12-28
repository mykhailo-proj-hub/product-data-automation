"""Same-origin explicit export action; no field approvals are created here."""
from __future__ import annotations

import re
import zlib
from collections.abc import Callable
from typing import Annotated
from urllib.parse import quote
from zipfile import BadZipFile, LargeZipFile

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Path, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from product_mvp.export import local, package_service
from product_mvp.web.operator.security import OperatorSessionSecurity, SESSION_COOKIE


class ExportPackageRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    expected_plan_token: str = Field(pattern=r'^[0-9a-f]{64}$')
    confirmed: bool

    @field_validator('confirmed')
    @classmethod
    def explicit_confirmation(cls, value):
        if value is not True:
            raise ValueError('Explicit confirmation required')
        return value


RunId = Annotated[str, Path(pattern=r'^[A-Za-z0-9_-]+-runtime-[1-9][0-9]*(?:-release-[0-9a-f]{64})?$', max_length=240)]
PlanToken = Annotated[str, Path(pattern=r'^[0-9a-f]{64}$')]
PRIVATE_HEADERS = {'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'}


def create_operator_export_router(settings_provider: Callable, *, security: OperatorSessionSecurity):
    router = APIRouter()

    def execute(action, run_id, token):
        try:
            return action(settings_provider(), run_id, token)
        except package_service.PackageMissing:
            raise HTTPException(404, 'EXPORT_PACKAGE_NOT_FOUND', headers=PRIVATE_HEADERS) from None
        except local.ExportBlocked as exc:
            # Export failures are machine codes; never disclose arbitrary data,
            # source content, filesystem paths or connection details.
            code = str(exc)
            if not re.fullmatch(r'[A-Z][A-Z0-9_]{0,100}', code):
                code = 'EXPORT_VALIDATION_FAILED'
            raise HTTPException(409, code, headers=PRIVATE_HEADERS) from None
        except (BadZipFile, LargeZipFile, EOFError, zlib.error):
            raise HTTPException(409, 'PACKAGE_CONTENTS_CHANGED', headers=PRIVATE_HEADERS) from None
        except Exception:
            raise HTTPException(503, 'Export package unavailable; recheck current export readiness', headers=PRIVATE_HEADERS) from None

    @router.post('/v1/operator/runs/{run_id}/export-packages', status_code=201)
    def create(run_id: RunId, request: ExportPackageRequest, response: Response,
               session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
               x_csrf_token: str | None = Header(default=None)):
        security.validate(session, x_csrf_token)
        result = execute(package_service.create_package, run_id, request.expected_plan_token)
        response.headers.update(PRIVATE_HEADERS)
        return result.metadata()

    @router.get('/v1/operator/runs/{run_id}/export-packages/{plan_token}/download',
                dependencies=[Depends(security.require_read)])
    def download(run_id: RunId, plan_token: PlanToken):
        result = execute(package_service.download_package, run_id, plan_token)
        return Response(content=result.body, media_type='application/zip', headers={
            **PRIVATE_HEADERS, 'Content-Disposition': f'attachment; filename="{result.filename}"'})

    @router.get('/v1/operator/runs/{run_id}/export-packages/{plan_token}/photos',
                dependencies=[Depends(security.require_read)])
    def photos(run_id: RunId, plan_token: PlanToken):
        filename, body = execute(package_service.download_photos, run_id, plan_token)
        return Response(content=body, media_type='application/zip', headers={
            **PRIVATE_HEADERS, 'Content-Disposition': f"attachment; filename*=UTF-8''{quote(filename, safe='')}"})

    return router
