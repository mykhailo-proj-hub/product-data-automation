"""CSRF-protected command. The default route has no live write transport."""
from uuid import UUID
from fastapi import APIRouter, Depends, Cookie, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from product_mvp.web.operator.security import OperatorSessionSecurity, SESSION_COOKIE
from product_mvp.writeback.service import WritebackError
from product_mvp.integrations.google.writeback_policy import configured_policy, LEGACY, TEST_MVP


def current_final_state(settings, project_id, *, runtime_run_id=None, _with_final=None):
    """_with_final(state, connection, base) runs in this same snapshot, after the authority check."""
    import psycopg,re
    from product_mvp.operator.postgres import PostgresOperatorStore
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',project_id):raise WritebackError(422,'INVALID_WRITEBACK_REQUEST')
    with psycopg.connect(settings.database_url.get_secret_value()) as connection:
        connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
        store=PostgresOperatorStore(settings.storage_root,settings.database_url.get_secret_value(),settings=settings)
        return final_state_in(connection,settings,store,project_id,runtime_run_id=runtime_run_id,_with_final=_with_final)


def final_state_in(connection, settings, store, project_id, *, runtime_run_id=None, _with_final=None):
    """The current FINAL of the caller's own snapshot."""
    from product_mvp.operator.final_values import current_final_version
    from product_mvp.operator.store import OperatorConflictError
    from product_mvp.runtime.bridge_part_scope import require_member,BridgePartError
    try:member=require_member(connection,settings,project_id,runtime_run_id=runtime_run_id)
    except BridgePartError as error:
        raise WritebackError(409,'FINAL_VERSION_REQUIRED' if str(error)=='BRIDGE_PENDING' else str(error)) from None
    run_id=member['selection']['runtimeRunId']
    try:
        envelope=store._envelope(connection,run_id)
        store._require_current_member(connection,run_id,envelope)
    except OperatorConflictError as error:raise WritebackError(409,str(error)) from None
    result=current_final_version(connection,project_id,member['adapterRunId'])
    state={'runtimeRunId':run_id,'finalVersionRef':result,'selection':member['selection']}
    if _with_final is not None and result is not None:_with_final(state,connection,(connection,run_id,envelope))
    return state


def current_final_ref(settings, project_id, *, runtime_run_id=None):
    result = current_final_state(settings, project_id, runtime_run_id=runtime_run_id)['finalVersionRef']
    if result is None:
        raise WritebackError(409, 'FINAL_VERSION_REQUIRED')
    return result


def unavailable_target(reason):
    return {'available': False, 'finalVersionRef': None, 'spreadsheetId': None, 'sheetId': None,
        'sheetTitle': None, 'snapshotRef': None, 'reasonCode': reason}


class CurrentFinalVersionLoader:
    """Recheck the server head on every source/pre-send authority check."""
    def __init__(self, settings):
        from product_mvp.writeback.source import LocalFinalVersionLoader
        self.settings = settings
        self.source = LocalFinalVersionLoader(settings)

    def __call__(self, project_id, final_version_ref):
        from product_mvp.writeback.plan import PlanError
        from product_mvp.runtime.bridge_part_scope import runtime_identity,BridgePartError
        try:
            project,runtime,release=runtime_identity(final_version_ref)
            if project!=project_id or not release:raise BridgePartError('BRIDGE_PART_NOT_CURRENT')
            current=current_final_ref(self.settings,project_id,runtime_run_id=f'{project}-runtime-{runtime}')
        except (WritebackError,BridgePartError) as error:raise PlanError(str(error)) from None
        if current != final_version_ref:raise PlanError('FINAL_VERSION_SUPERSEDED')
        return self.source(project_id, final_version_ref)


TARGET_REASONS = frozenset({'FINAL_VERSION_REQUIRED', 'FINAL_VERSION_AMBIGUOUS', 'UNRESOLVED_FINAL_GATES',
    'WRITEBACK_SNAPSHOT_BINDING_REQUIRED', 'WRITE_TARGET_NOT_ALLOWED', 'WRITE_SCOPE_MISSING',
    'WRITEBACK_TRANSPORT_NOT_CONFIGURED', 'WRITEBACK_PROFILE_NOT_ALLOWED'})
TARGET_KEYS = ('spreadsheetId', 'sheetId', 'sheetTitle', 'snapshotRef')


def _load_refusal(error):
    from product_mvp.export.local import ExportBlocked
    if isinstance(error, ExportBlocked):
        return 'UNRESOLVED_FINAL_GATES'
    code = str(error)
    return (code if code in TARGET_REASONS else
        'WRITEBACK_SNAPSHOT_BINDING_REQUIRED' if code.startswith('WRITEBACK_SNAPSHOT_') else 'UNRESOLVED_FINAL_GATES')


def stored_target(connection, settings, store, project_id, runtime_run_id, plans):
    """What the write plan screen needs from FINAL. Permission to write is checked live on every read."""
    from product_mvp.export.local import ExportBlocked
    from product_mvp.writeback.plan import PlanError
    from product_mvp.writeback.source import LocalFinalVersionLoader
    preparation = final_state_in(connection, settings, store, project_id, runtime_run_id=runtime_run_id)
    head = preparation['finalVersionRef']
    refusal, stored = 'FINAL_VERSION_REQUIRED', None
    if head is not None:
        plan = plans[head]
        try:
            if isinstance(plan, ExportBlocked):
                raise plan
            final, snapshot = LocalFinalVersionLoader(settings)(project_id, head, connection=connection,
                _loaded_plan=(settings, head, connection, plan))
            refusal, stored = None, {**{key: snapshot[key] for key in TARGET_KEYS},
                **({'zipOnlyFields': final['zipOnlyFields']} if final.get('zipOnlyFields') else {})}
        except (PlanError, ExportBlocked) as error:
            refusal = _load_refusal(error)
    return {'preparation': preparation, 'refusal': refusal, 'final': stored}


def writeback_target(settings, project_id, *, service_provider, current_final_provider=current_final_ref, runtime_run_id=None,
                     _stored=None):
    from product_mvp.writeback.source import LocalFinalVersionLoader
    from product_mvp.writeback.plan import PlanError
    from product_mvp.export.local import ExportBlocked
    from product_mvp.integrations.google.auth import require_write_scopes, GoogleWriteScopeMissing
    preparation = loaded = None
    def load(state, connection, base):
        nonlocal preparation, loaded
        preparation = state  # Before loading: a refused FINAL still answers with its preparation.
        loaded = LocalFinalVersionLoader(settings, _reuse_load_state_base=True)(
            project_id, state['finalVersionRef'], connection=connection, _base=base)
    def closed(code):
        return unavailable_target(code) | ({'preparation': preparation,**({'selection':preparation['selection']} if preparation.get('selection') else {})} if preparation else {})
    try:
        if _stored is not None:
            # Display of an unchanged state; the write command always loads FINAL again.
            preparation = _stored['preparation']
            if _stored['refusal'] is not None:
                return closed(_stored['refusal'])
            final_id, loaded = preparation['finalVersionRef'], (_stored['final'], _stored['final'])
        elif current_final_provider is current_final_ref:
            preparation = current_final_state(settings, project_id, runtime_run_id=runtime_run_id, _with_final=load)
            final_id = preparation['finalVersionRef']
        else:
            final_id = current_final_provider(settings, project_id)
        if final_id is None:
            return closed('FINAL_VERSION_REQUIRED')
        final, snapshot = loaded or LocalFinalVersionLoader(settings, _reuse_load_state_base=True)(project_id, final_id)
        policy = configured_policy(settings)
        if snapshot['spreadsheetId'] not in policy.targets:
            return closed('WRITE_TARGET_NOT_ALLOWED')
        if service_provider is None:
            return closed('WRITEBACK_TRANSPORT_NOT_CONFIGURED')
        if preparation is not None and _stored is None:
            if current_final_state(settings,project_id,runtime_run_id=preparation['runtimeRunId'])!=preparation:
                return closed('FINAL_VERSION_SUPERSEDED')
        service = service_provider()
        if policy.profile != getattr(service, 'profile', LEGACY):
            return closed('WRITE_SCOPE_MISSING')
        if policy.profile == LEGACY:
            require_write_scopes(service.credentials)
        else:
            service.require_access(snapshot['spreadsheetId'])
        return {'available': True, 'finalVersionRef': final_id,
            **{key: snapshot[key] for key in TARGET_KEYS},
            'reasonCode': None, **({'zipOnlyFields': final['zipOnlyFields']} if final.get('zipOnlyFields') else {}),
            **({'preparation': preparation,'selection':preparation['selection']} if preparation else {})}
    except WritebackError as error:
        if error.code in TARGET_REASONS:
            return closed(error.code)
        raise
    except GoogleWriteScopeMissing:
        return closed('WRITE_SCOPE_MISSING')
    except PlanError as error:
        return closed(_load_refusal(error))
    except ExportBlocked as error:
        return closed(_load_refusal(error))


def create_writeback_service(settings):
    """Production assembly stays disabled before even loading the token file."""
    if not settings.writeback_transport_enabled:
        raise WritebackError(503, 'WRITEBACK_TRANSPORT_NOT_CONFIGURED')
    try:
        policy = configured_policy(settings)
    except ValueError:
        raise WritebackError(503, 'WRITEBACK_TRANSPORT_NOT_CONFIGURED') from None
    if policy.profile != TEST_MVP:
        raise WritebackError(412, 'WRITEBACK_PROFILE_NOT_ALLOWED')
    from product_mvp.integrations.google.auth import load_google_credentials, GOOGLE_TEST_MVP_SCOPES, GoogleWriteScopeMissing
    from product_mvp.integrations.google.writeback_transport import GoogleWritebackTransport
    from product_mvp.writeback.service import WritebackService
    from product_mvp.writeback.store import PostgresWritebackStore
    try:
        credentials = load_google_credentials(policy.token_file, refresh=False,
            timeout_seconds=settings.google_request_timeout_seconds, required_scopes=GOOGLE_TEST_MVP_SCOPES)
        sheets = GoogleWritebackTransport(credentials, timeout_seconds=settings.google_request_timeout_seconds,
            max_grid_read_cells=settings.google_grid_read_max_cells,
            profile=policy.profile, allowed_targets=policy.targets)
    except GoogleWriteScopeMissing:
        raise WritebackError(412, 'WRITE_SCOPE_MISSING') from None
    except Exception:
        raise WritebackError(503, 'WRITEBACK_TRANSPORT_NOT_CONFIGURED') from None
    return WritebackService(allowed_targets=policy.targets, credentials=credentials,
        sheets=sheets, store=PostgresWritebackStore(settings.database_url.get_secret_value()),
        source_loader=CurrentFinalVersionLoader(settings), profile=policy.profile)


class WritebackRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    requestId: str = Field(min_length=36, max_length=36)
    finalVersionRef: str = Field(min_length=1, max_length=240)
    spreadsheetId: str = Field(min_length=1, max_length=200)
    sheetId: int = Field(ge=0)


def create_operator_writeback_router(settings_provider, *, security: OperatorSessionSecurity, service_provider=None,
        current_final_provider=current_final_ref, target_provider=None, table_projection=None):
    router = APIRouter()

    @router.get('/v1/operator/projects/{projectId}/writeback-target', dependencies=[Depends(security.require_csrf_read)])
    def target(projectId: str, response: Response, request: Request, runtimeRunId: str | None = None):
        response.headers['Cache-Control'] = 'private, no-store'
        settings = settings_provider()
        try:
            if target_provider:
                return target_provider(settings, projectId)
            stored = None
            if table_projection is not None and current_final_provider is current_final_ref:
                from product_mvp.operator.table_projection_contract import ResultSelector
                from product_mvp.web.operator.read_models import _check_reader
                stored = table_projection.answer(settings, projectId, runtimeRunId, ResultSelector('target'),
                                                 check=lambda: _check_reader(request))
            return writeback_target(settings, projectId, service_provider=service_provider,
                current_final_provider=current_final_provider,runtime_run_id=runtimeRunId,
                **({'_stored': stored} if stored is not None else {}))
        except HTTPException:
            raise
        except WritebackError as error:
            raise HTTPException(error.status_code, error.code,headers={'Cache-Control':'private, no-store'}) from None
        except Exception:
            raise HTTPException(503, 'WRITEBACK_TARGET_UNAVAILABLE') from None

    @router.get('/v1/operator/projects/{projectId}/writeback-unresolved', dependencies=[Depends(security.require_csrf_read)])
    def unresolved(projectId: str, response: Response):
        """A closed tab loses the request number; the server never does."""
        import psycopg
        from product_mvp.writeback.plan import PlanError
        from product_mvp.writeback.store import read_unresolved_request
        response.headers['Cache-Control'] = 'private, no-store'
        try:
            with psycopg.connect(settings_provider().database_url.get_secret_value(), connect_timeout=5) as connection:
                connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
                return {'unresolved': read_unresolved_request(connection, projectId)}
        except PlanError as error:
            raise HTTPException(409, str(error), headers={'Cache-Control': 'private, no-store'}) from None
        except Exception:
            raise HTTPException(503, 'WRITEBACK_UNRESOLVED_UNAVAILABLE') from None

    @router.post('/v1/operator/projects/{projectId}/writeback-unresolved/close')
    def close(projectId: str, request: WritebackRequest, response: Response,
              session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
              x_csrf_token: str | None = Header(default=None)):
        """Not bound to the current FINAL: it sends nothing and only records what the sheet shows."""
        security.validate(session, x_csrf_token)
        response.headers['Cache-Control'] = 'private, no-store'
        policy = configured_policy(settings_provider())
        if request.spreadsheetId not in policy.targets:
            raise HTTPException(403, 'WRITE_TARGET_NOT_ALLOWED')
        if policy.profile != TEST_MVP:
            raise HTTPException(412, 'WRITEBACK_PROFILE_NOT_ALLOWED')
        if service_provider is None:
            raise HTTPException(503, 'WRITEBACK_TRANSPORT_NOT_CONFIGURED')
        try:
            service = service_provider()
            if policy.profile != getattr(service, 'profile', LEGACY):
                raise WritebackError(412, 'WRITE_SCOPE_MISSING')
            return service.close_unresolved(projectId, request.model_dump())
        except WritebackError as error:
            raise HTTPException(error.status_code, error.code, headers={'Cache-Control': 'private, no-store'}) from None
        except Exception:
            raise HTTPException(503, 'WRITEBACK_UNAVAILABLE_RETRY_SAME_REQUEST') from None

    @router.post('/operator/projects/{projectId}/writeback')
    @router.post('/v1/operator/projects/{projectId}/writeback')
    def writeback(projectId: str, request: WritebackRequest, response: Response,
                  session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
                  x_csrf_token: str | None = Header(default=None)):
        security.validate(session, x_csrf_token)
        response.headers['Cache-Control'] = 'private, no-store'
        settings = settings_provider()
        policy = configured_policy(settings)
        if request.spreadsheetId not in policy.targets:
            raise HTTPException(403, 'WRITE_TARGET_NOT_ALLOWED')
        if policy.profile != TEST_MVP:
            raise HTTPException(412, 'WRITEBACK_PROFILE_NOT_ALLOWED')
        try:
            UUID(request.requestId)
        except ValueError:
            raise HTTPException(422, 'INVALID_WRITEBACK_REQUEST') from None
        if service_provider is None:
            raise HTTPException(503, 'WRITEBACK_TRANSPORT_NOT_CONFIGURED')
        try:
            if current_final_provider is current_final_ref:
                from product_mvp.runtime.bridge_part_scope import runtime_identity,BridgePartError
                try:project,runtime,release=runtime_identity(request.finalVersionRef)
                except BridgePartError as error:raise WritebackError(409,str(error)) from None
                if project!=projectId or not release:raise WritebackError(409,'BRIDGE_PART_NOT_CURRENT')
                current=current_final_ref(settings,projectId,runtime_run_id=f'{project}-runtime-{runtime}')
            else:current = current_final_provider(settings, projectId)
            if current is None:
                raise WritebackError(409, 'FINAL_VERSION_REQUIRED')
            if request.finalVersionRef != current:
                raise WritebackError(409, 'FINAL_VERSION_SUPERSEDED')
            service = service_provider()
            if policy.profile != getattr(service, 'profile', LEGACY):
                raise WritebackError(412, 'WRITE_SCOPE_MISSING')
            return service.execute(projectId, request.model_dump())
        except WritebackError as error:
            raise HTTPException(error.status_code, error.code,headers={'Cache-Control':'private, no-store'}) from None
        except Exception:
            raise HTTPException(503, 'WRITEBACK_UNAVAILABLE_RETRY_SAME_REQUEST') from None
    return router
