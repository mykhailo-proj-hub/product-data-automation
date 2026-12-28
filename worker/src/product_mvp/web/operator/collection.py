"""Session/CSRF-protected M02 admission/status; no executor/configuration API."""
from fastapi import APIRouter, Depends, Body, Cookie, Header, HTTPException, Response
from product_mvp.web.operator.security import SESSION_COOKIE
from product_mvp.collection.contracts import CollectionError
from product_mvp.inputs.intake.workflow import WorkflowError
from product_mvp.collection.runtime import create_collection_store


def create_operator_collection_router(settings_provider, *, security, store_provider=None):
    router = APIRouter()

    def store():
        return store_provider() if store_provider else create_collection_store(settings_provider())

    def runtime_mode():
        if store_provider:
            return None  # Explicit test injection owns its synthetic authority.
        mode = getattr(settings_provider(), 'collection_runtime_mode', None) or 'DISABLED'
        if mode not in {'DISABLED', 'HTTP_HTML_V1', 'HTTP_DOCUMENT_V2'}:
            raise HTTPException(503, {'code': 'UNSUPPORTED_EXECUTOR', 'message': 'Unsupported collection runtime mode.'})
        return mode

    def disabled_projection(result):
        if 'capabilities' in result:
            result['capabilities'].update(canAdmit=False, canExecute=False, productionExecution=False,
                reasonCodes=['COLLECTION_RUNTIME_DISABLED'])
        for key in ('currentGate', 'currentStatus'):
            if key not in result:
                continue
            projection = result[key]
            projection['productionDispatch'] = False
            if key == 'currentGate':
                projection.update(allowed=False, admissionAllowed=False)
            projection['reasonCodes'] = list(dict.fromkeys([*projection.get('reasonCodes', []),
                'COLLECTION_RUNTIME_DISABLED']))
        return result

    def invoke(method, *args):
        try: return getattr(store(), method)(*args)
        except (CollectionError, WorkflowError) as error:
            raise HTTPException(error.status, error.payload()) from None
        except Exception:
            raise HTTPException(503, {'code': 'COLLECTION_UNAVAILABLE',
                'message': 'Collection storage is unavailable. Retry the same command identity.'}) from None

    def bridge_projection(result, project_id, request):
        if store_provider or not (request or result.get('preparedTask')):
            return result
        import psycopg
        from product_mvp.runtime.m02_bridge_poller import read_bridge_failure
        settings = settings_provider()
        try:
            with psycopg.connect(settings.database_url.get_secret_value()) as connection:
                connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
                if request:
                    failure = read_bridge_failure(connection, settings, project_id, request['requestId'], request['requestVersion'])
                    if failure:
                        result['bridgeFailure'] = failure
                task = result.get('preparedTask')
                if getattr(settings, 'collection_runtime_mode', None) != 'DISABLED':
                    if task is None and request:
                        ref = request.get('preparedTaskRef')
                        keys = ('taskId', 'taskRevision', 'manifestSha256')
                        if isinstance(ref, dict) and all(key in ref for key in keys):
                            task = {key: ref[key] for key in keys}
                    from product_mvp.collection.runtime_base import read_runtime_base_mismatch
                    mismatch = read_runtime_base_mismatch(connection, settings, project_id, task, request)
                    if mismatch:
                        result['runtimeBaseMismatch'] = mismatch
                        capabilities = result.get('capabilities')
                        if capabilities is not None:
                            capabilities['canAdmit'] = False
                            capabilities['reasonCodes'] = list(dict.fromkeys([
                                *capabilities.get('reasonCodes', []), mismatch['reasonCode']]))
                if task:
                    count = connection.execute('''SELECT jsonb_array_length(manifest->'rows'),manifest_sha256
                        FROM m01_prepared_tasks WHERE project_id=%s AND task_id=%s''',
                        (project_id, task['taskId'])).fetchone()
                    if not count or count[1] != task['manifestSha256'] or type(count[0]) is not int:
                        raise ValueError('Exact scope unavailable')
                    result['bridgeScopeRowCount'] = count[0]
        except Exception:
            raise HTTPException(503, {'code': 'COLLECTION_UNAVAILABLE', 'message': 'Bridge state is unavailable.'}) from None
        return result

    @router.get('/v1/operator/projects/{project_id}/collection', dependencies=[Depends(security.require_csrf_read)])
    def read_project(project_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        disabled = runtime_mode() == 'DISABLED'
        result = invoke('read_project', project_id)
        bridge_projection(result, project_id, result.get('activeRequest'))
        if disabled:
            disabled_projection(result)
        return result

    @router.post('/v1/operator/projects/{project_id}/collection/admissions')
    def admit(project_id: str, response: Response, body: dict = Body(...),
              session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
              csrf: str | None = Header(default=None, alias='X-CSRF-Token')):
        security.validate(session, csrf); response.headers['Cache-Control'] = 'no-store'
        if runtime_mode() == 'DISABLED':
            raise HTTPException(503, {'code': 'COLLECTION_RUNTIME_DISABLED', 'message': 'Collection runtime is disabled.'})
        return invoke('admit_prepared', project_id, body, 'LOCAL_OPERATOR')

    @router.get('/v1/operator/projects/{project_id}/collection/requests/{request_id}/{request_version}', dependencies=[Depends(security.require_csrf_read)])
    def read_request(project_id: str, request_id: str, request_version: int, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        disabled = runtime_mode() == 'DISABLED'
        result = invoke('get_request', project_id, request_id, request_version)
        bridge_projection(result, project_id, result.get('request'))
        return disabled_projection(result) if disabled else result
    return router
