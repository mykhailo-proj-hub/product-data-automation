"""Local operator workflow API. Session protects CSRF, actor is LOCAL_OPERATOR."""
from __future__ import annotations

from typing import Any, Callable, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Cookie, Header, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from product_mvp.inputs.intake.workflow import WorkflowError
from product_mvp.inputs.intake.workflow_store import ACTIVE_ROWS_MAX_PAGE, ACTIVE_ROWS_PAGE, PostgresWorkflowStore
from product_mvp.web.operator.security import SESSION_COOKIE

SHA = r'^[0-9a-f]{64}$'


class StrictBody(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class Expected(StrictBody):
    workflowRevision: int = Field(ge=1)
    snapshotId: str = Field(pattern=SHA)
    snapshotDigest: str = Field(pattern=SHA)
    draftVersion: str = Field(pattern=SHA)
    appliedContextVersion: str | None = Field(pattern=SHA)
    selectionVersion: int = Field(ge=1)
    selectionDigest: str = Field(pattern=SHA)
    rulesHash: str = Field(pattern=SHA)
    policyHash: str = Field(pattern=SHA)
    activeTaskId: str | None = Field(max_length=100)
    producerGeneration: int = Field(ge=0)
    restoreGeneration: str = Field(min_length=1, max_length=200)
    markRevision: int = Field(ge=0)


class Request(StrictBody):
    requestId: str = Field(min_length=36, max_length=36)

    @field_validator('requestId')
    @classmethod
    def uuid_value(cls, value):
        return str(UUID(value))


class Initialize(Request):
    snapshotId: str = Field(pattern=SHA)


class Command(Request):
    expected: Expected


class Edit(Command):
    changes: dict[str, Any] = Field(min_length=1, max_length=15)


class Recheck(Command):
    snapshotId: str = Field(pattern=SHA)


class SelectionCommand(StrictBody):
    action: Literal['KEEP_SELECTED', 'KEEP_ALL_VARIANTS', 'KEEP_ORIGINALS', 'INPUT_EXCLUDE']
    scopeRowIds: list[str] = Field(min_length=1, max_length=2000)
    keepRowIds: list[str] | None = Field(default=None, min_length=1, max_length=2000)
    groupFingerprint: str | None = Field(default=None, min_length=1, max_length=200)

    @model_validator(mode='after')
    def action_fields(self):
        supplied = self.model_fields_set
        if self.action == 'KEEP_SELECTED' and (self.keepRowIds is None or self.groupFingerprint is None):
            raise ValueError('KEEP_SELECTED requires keepRowIds and groupFingerprint')
        if self.action != 'KEEP_SELECTED' and 'keepRowIds' in supplied:
            raise ValueError('Only KEEP_SELECTED accepts keepRowIds')
        if self.action == 'INPUT_EXCLUDE' and 'groupFingerprint' in supplied:
            raise ValueError('INPUT_EXCLUDE does not accept groupFingerprint')
        if self.action != 'INPUT_EXCLUDE' and self.groupFingerprint is None:
            raise ValueError('Duplicate actions require groupFingerprint')
        return self


class Preview(Command):
    command: SelectionCommand


class ApplySelection(Preview):
    previewDigest: str = Field(pattern=SHA)


def create_operator_intake_workflow_router(settings_provider: Callable, *, security: Any,
                                         store_provider: Callable | None = None) -> APIRouter:
    router = APIRouter()
    base = '/v1/operator/intake/{project_id}/workflow'

    def store():
        if store_provider:
            return store_provider()
        settings = settings_provider()
        from product_mvp.inputs.context_resolver import owned_policy_basis
        return PostgresWorkflowStore(settings.database_url.get_secret_value(),
            owned_policy_provider=lambda project, payload: owned_policy_basis(settings, project, payload))

    def run(method, project_id, response, body=None):
        response.headers['Cache-Control'] = 'no-store'
        try:
            function = getattr(store(), method)
            if body is None:
                return function(project_id)
            # Omit unset optional selection fields; explicit null is rejected by
            # action validation. Required expected nulls remain in the envelope.
            data = body.model_dump()
            if hasattr(body, 'command'):
                data['command'] = body.command.model_dump(exclude_unset=True)
            return function(project_id, data)
        except WorkflowError as error:
            raise HTTPException(error.status, error.payload()) from None
        except Exception:
            raise HTTPException(503, {'code': 'WORKFLOW_UNAVAILABLE',
                'message': 'Workflow storage is unavailable; retry the same request.'}) from None

    @router.get(base, dependencies=[Depends(security.require_read)])
    def read(project_id: str, response: Response):
        return run('read_workflow', project_id, response)

    @router.get(base + '/active', dependencies=[Depends(security.require_read)])
    def active(project_id: str, response: Response, offset: int = Query(0, ge=0),
               limit: int = Query(ACTIVE_ROWS_PAGE, ge=1, le=ACTIVE_ROWS_MAX_PAGE)):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return store().read_active_task(project_id, offset=offset, limit=limit)
        except WorkflowError as error:
            raise HTTPException(error.status, error.payload()) from None
        except Exception:
            raise HTTPException(503, {'code': 'WORKFLOW_UNAVAILABLE',
                'message': 'Workflow storage is unavailable; retry the same request.'}) from None

    def register(path, model, method):
        # FastAPI reads this concrete annotation when each route is registered.
        def endpoint(project_id: str, request, response: Response,
                     session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
                     csrf: str | None = Header(default=None, alias='X-CSRF-Token')):
            security.validate(session, csrf)
            return run(method, project_id, response, request)
        endpoint.__annotations__['request'] = model
        endpoint.__name__ = 'workflow_' + method
        router.add_api_route(base + path, endpoint, methods=['POST'])

    for path, model, method in [('/initialize', Initialize, 'initialize_workflow'),
        ('/context/draft', Edit, 'edit_context'), ('/context/apply', Command, 'apply_context'),
        ('/selection/preview', Preview, 'preview_selection'),
        ('/selection/apply', ApplySelection, 'apply_selection'), ('/recheck', Recheck, 'recheck_workflow'),
        ('/activate', Command, 'activate_prepared_task')]:
        register(path, model, method)
    return router
