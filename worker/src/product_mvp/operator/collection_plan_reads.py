"""One statement of typed collection metadata; caller owns isolation and guards."""

WORK_PLAN_STATEMENT = '''WITH scoped_work AS ( /* AUTHORITY_WORK_PLAN_ROWS */
    SELECT project_id,request_id,request_version,work_id,body,state,reason,
        attempt_count,assignment_generation,plan_revision
    FROM m02_work_items
    WHERE project_id=%s AND request_id=%s AND request_version=%s
)
SELECT 0 AS record_kind,work_id,body,state,reason,attempt_count,
    assignment_generation,plan_revision,NULL::text AS body_sha256
FROM scoped_work
UNION ALL
SELECT 1 AS record_kind,NULL::text AS work_id,p.body,NULL::text AS state,
    NULL::text AS reason,NULL::integer AS attempt_count,
    NULL::bigint AS assignment_generation,p.plan_revision,p.body_sha256
FROM m02_plan_versions p JOIN (
    SELECT DISTINCT project_id,request_id,request_version,plan_revision FROM scoped_work
) w ON p.project_id=w.project_id AND p.request_id=w.request_id
    AND p.request_version=w.request_version AND p.plan_revision=w.plan_revision
{plan_filter}
ORDER BY record_kind,work_id,plan_revision'''


def _split_rows(rows):
    from product_mvp.operator.row_errors import NotFoundError
    records,plans=[],[]
    for row in rows:
        if len(row)!=9 or type(row[0]) is not int:
            raise NotFoundError('ROW_NOT_FOUND_UNAVAILABLE',status=503)
        kind,wid,body,state,reason,attempt,generation,revision,body_sha=row
        if kind==0:
            records.append([wid,body,state,reason,attempt,generation,revision])
        elif kind==1:
            plans.append([revision,body,body_sha])
        else:
            raise NotFoundError('ROW_NOT_FOUND_UNAVAILABLE',status=503)
    return records,plans


def _request_key(params):
    if (len(params)!=3 or type(params[0]) is not str or not params[0]
            or type(params[1]) is not str or not params[1]
            or type(params[2]) is not int or params[2]<1):
        return None
    return tuple(params)


def _snapshot_token(connection):
    row=connection.execute("""/* COLLECTION_PLAN_READ_SCOPE */
        SELECT current_setting('transaction_isolation'),txid_current_snapshot()::text""").fetchone()
    if (row is None or len(row)!=2 or row[0] not in ('repeatable read','serializable')
            or type(row[1]) is not str):
        return None
    return tuple(row)


class CompletionPlanReadScope:
    """Raw immutable plans retained only during one guarded cabinet projection.

    Completion must first validate a complete production scope. Retained nested
    objects stay read-only and prevent identity reuse; authority still rehashes
    and validates them. Nothing is attached to an envelope or saved as audit.
    Each guarded call gets a fresh scope, including the export recheck. Public
    store reads, FINAL/load_state reads and commands do not create this scope.
    """
    def __init__(self):
        self._active=False
        self.reset()

    def __enter__(self):
        self.reset()
        self._active=True
        return self

    def __exit__(self,*_):
        self._active=False
        self.reset()

    def reset(self):
        self._entry=None
        self._retained=None

    def capture_retained(self, connection, project, request, selection, inputs):
        if not self._active or not isinstance(inputs, tuple) or len(inputs) != 4:
            return
        token = _snapshot_token(connection)
        if token is not None:
            self._retained = (connection, token, project, request, selection, inputs)

    def retained_for(self, connection, settings, project, *, runtime_run_id=None, adapter_run_id=None):
        if not self._active or self._retained is None:
            return None
        owner, token, retained_project, request, selection, inputs = self._retained
        if owner is not connection or project != retained_project or _snapshot_token(connection) != token:
            return None
        member = selection['selected']
        if ((runtime_run_id is not None and runtime_run_id != member['selection']['runtimeRunId'])
                or (adapter_run_id is not None and
                    (type(adapter_run_id) is not int or adapter_run_id != member['adapterRunId']))):
            return None

        # RR pins DB evidence, not the project-policy file used by context resolution.
        from product_mvp.inputs.context_resolver import resolve_project_context
        try:
            context = resolve_project_context(connection, settings, project,
                prepared_task_id=member['frozenBridge']['preparedTaskRef']['taskId'])
            if context.approval.context_sha256 != selection['catalogue']['contextSha256']:
                return None
        except (ValueError, KeyError, TypeError):
            return None
        return selection, request, inputs

    def capture(self,connection,params,plans,referenced_revisions):
        self.reset()
        key=_request_key(params)
        if not self._active or key is None:
            return
        token=_snapshot_token(connection)
        if token is not None:
            raw=tuple((rev,*plans[rev]) for rev in sorted(set(referenced_revisions)))
            self._entry=(connection,key,token,raw)

    def plans_for(self,connection,params):
        if not self._active or self._entry is None:
            return None
        retained,key,token,plans=self._entry
        if retained is not connection or key!=_request_key(params):
            return None
        if _snapshot_token(connection)!=token:
            self.reset()
            return None
        return plans


def read_work_plans(connection,params,*,plan_scope=None):
    """One typed statement also works under READ COMMITTED with a fresh read.

    Only an explicit matching completion scope may omit immutable plan bodies.
    Every authority guard still runs over the returned raw plan rows. If work
    gained a revision in this transaction, fetch its complete current scope.
    """
    retained=plan_scope.plans_for(connection,params) if plan_scope is not None else None
    statement=WORK_PLAN_STATEMENT.format(plan_filter='WHERE FALSE' if retained is not None else '')
    records,plans=_split_rows(connection.execute(statement,params).fetchall())
    if retained is not None:
        if plans:
            from product_mvp.operator.row_errors import NotFoundError
            raise NotFoundError('ROW_NOT_FOUND_UNAVAILABLE',status=503)
        needed={row[6] for row in records}
        available={row[0]:row for row in retained}
        if needed<=available.keys():
            plans=[list(available[rev]) for rev in sorted(needed)]
        else:
            records,plans=_split_rows(connection.execute(
                WORK_PLAN_STATEMENT.format(plan_filter=''),params).fetchall())
    return records,plans
