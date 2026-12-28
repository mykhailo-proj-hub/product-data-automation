"""Report-only explicit row command; no alias through cell decisions."""
from fastapi import APIRouter, Body, Cookie, Header, HTTPException, Response
from product_mvp.web.operator.security import SESSION_COOKIE
from product_mvp.operator.row_leave_empty import append, LeaveEmptyError


def create_operator_row_leave_empty_router(settings_provider, store_provider, *, security):
    router=APIRouter()

    @router.post('/v1/operator/projects/{project_id}/rows/{row_id}/leave-empty')
    def mark(project_id: str, row_id: str, response: Response, body: dict = Body(...),
             session: str | None = Cookie(default=None,alias=SESSION_COOKIE),
             csrf: str | None = Header(default=None,alias='X-CSRF-Token')):
        security.validate(session,csrf)
        response.headers['Cache-Control']='no-store'
        try:
            return append(store_provider(),project_id,row_id,body,session,actor_kind='HUMAN')
        except LeaveEmptyError as error:
            raise HTTPException(error.status,{'code':error.code,**({'reason':error.reason} if error.reason else {})},
                                headers={'Cache-Control':'no-store'}) from None
        except Exception:
            raise HTTPException(503,{'code':'ROW_LEAVE_EMPTY_UNAVAILABLE'},headers={'Cache-Control':'no-store'}) from None

    return router
