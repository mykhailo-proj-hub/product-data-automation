"""Strict session/CSRF Comment commands; no client-provided provider evidence."""
from __future__ import annotations

from typing import Callable, Any

from fastapi import APIRouter, Depends, Cookie, Header, HTTPException, Response
from pydantic import Field

from product_mvp.inputs.intake.marks import MarkError
from product_mvp.inputs.intake.workflow import WorkflowError
from product_mvp.inputs.intake.mark_service import create_mark_service
from product_mvp.inputs.intake.workflow_store import PostgresWorkflowStore
from product_mvp.web.operator.intake_workflow import Command
from product_mvp.web.operator.security import SESSION_COOKIE


class ExecuteMarks(Command):
    planIds: list[str] = Field(min_length=1, max_length=2000)


class ReconcileMarks(Command):
    operationIds: list[str] = Field(min_length=1, max_length=2000)


def create_operator_intake_marks_router(settings_provider: Callable, *, security: Any,
                                       service_provider: Callable | None = None) -> APIRouter:
    router = APIRouter()
    base = '/v1/operator/intake/{project_id}/workflow/marks'

    def service():
        return service_provider() if service_provider else create_mark_service(PostgresWorkflowStore(
            settings_provider().database_url.get_secret_value()))

    def invoke(method, project_id, response, data):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return getattr(service(), method)(project_id, data)
        except WorkflowError as error:
            raise HTTPException(error.status, error.payload()) from None
        except MarkError as error:
            raise HTTPException(error.status, {'code': error.code, 'message': str(error)}) from None
        except Exception:
            raise HTTPException(503, {'code': 'MARK_STORAGE_UNAVAILABLE',
                'message': 'Comment ledger unavailable; retry the same request.'}) from None

    def register(path, model, method):
        def endpoint(project_id: str, request, response: Response,
                     session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
                     csrf: str | None = Header(default=None, alias='X-CSRF-Token')):
            security.validate(session, csrf)
            return invoke(method, project_id, response, request.model_dump())
        endpoint.__annotations__['request'] = model
        endpoint.__name__ = method
        router.add_api_route(base + path, endpoint, methods=['POST'])

    register('/plan', Command, 'plan_marks')
    register('/execute', ExecuteMarks, 'execute_marks')
    register('/reconcile', ReconcileMarks, 'reconcile_marks')

    @router.get(base + '/operations/{operation_id}', dependencies=[Depends(security.require_read)])
    def read(project_id: str, operation_id: str, response: Response):
        return invoke('read_mark_operation', project_id, response, operation_id)

    return router
