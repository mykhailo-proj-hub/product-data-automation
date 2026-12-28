"""CSRF-protected explicit group review and durable deferral routes."""
from fastapi import APIRouter, Cookie, Header, HTTPException

from product_mvp.operator.store import OperatorConflictError, OperatorStoreError
from product_mvp.web.operator.schemas import ReviewGroupRequest, ReviewQueueRequest
from product_mvp.web.operator.security import SESSION_COOKIE


def create_operator_workflow_router(settings_provider, store_provider, *, security):
    router = APIRouter()

    def invoke(method, run_id, request):
        if request.reviewer.strip().upper() == 'AI_AGENT':
            raise HTTPException(status_code=403, detail='Browser reviews use the human operator principal')
        try:
            return getattr(store_provider(), method)(run_id=run_id, **request.model_dump())
        except OperatorConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except OperatorStoreError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=503, detail='Review workflow unavailable; retry the same request key') from exc

    @router.post('/v1/operator/runs/{run_id}/review-groups', status_code=201)
    def review_group(run_id: str, request: ReviewGroupRequest,
                     session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
                     x_csrf_token: str | None = Header(default=None)):
        security.validate(session, x_csrf_token)
        return invoke('append_review_group', run_id, request)

    @router.post('/v1/operator/runs/{run_id}/review-queue', status_code=201)
    def review_queue(run_id: str, request: ReviewQueueRequest,
                     session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
                     x_csrf_token: str | None = Header(default=None)):
        security.validate(session, x_csrf_token)
        return invoke('append_queue_event', run_id, request)

    return router
