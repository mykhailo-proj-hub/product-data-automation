"""Authenticated table-route projection reader, separate from the stock renderer."""
from datetime import datetime, timezone

from fastapi.responses import JSONResponse

from product_mvp.operator.table_projection_contract import (
    AssetSelector, CellSelector, ProjectionScope, ResultSelector,
)
from product_mvp.web.operator.read_models import render_table_projection

class TableProjectionRead:
    """Optional display-only reads on the projector's caller-owned RR."""

    def __init__(self, connect, capture_for_scope, repository, *, clock=None):
        self.connect = connect
        self.capture_for_scope = capture_for_scope
        self.repository = repository
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def capture_for(self, scope):
        from product_mvp.operator.table_projection_token import SplitTableTokenCapture

        capture = self.capture_for_scope(scope)
        return capture if isinstance(capture, SplitTableTokenCapture) else None

    def scope_for(self, project_id, runtime_run_id):
        """The one scope this reader may serve, when the caller names no run."""
        return ProjectionScope(project_id, runtime_run_id) if runtime_run_id is not None else None

    def captures(self, scope, *, check=None, result=False):
        """Yield (capture, again). With again, a miss may ask for the next one: a build is under way."""
        capture = self.capture_for(scope)
        if capture is not None:
            yield capture, False

    def answer(self, settings, project_id, runtime_run_id, selector, *, check=None):
        """A part of the stored Result screen, or None: the caller then reads everything itself."""
        if getattr(settings, 'p1_table_projection_enabled', False) is not True:
            return None
        scope = self.scope_for(project_id, runtime_run_id)
        if scope is None:
            return None
        for capture, again in self.captures(scope, check=check, result=True):
            try:
                with self.connect() as connection:
                    connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
                    hit = self.read(connection, capture, scope, selector,
                                    as_of=datetime.now(timezone.utc).isoformat())
            except Exception:
                hit = None
            if hit is not None or not again:
                return hit
        return None

    def read(self, connection, capture, scope, selector, *, as_of):
        from product_mvp.operator.table_projection_store import (
            asset_token, cell_token, decode_projection, matches_token, result_token, validate_token_connection,
        )

        try:
            # Any failed optional SQL must roll back before the stock read.
            with connection.transaction():
                token = capture(connection, scope, now=self.clock())
                if (token.scope != scope or token.publication_sha256 is None
                        or token.scrub_valid_until is None or token.verified_for_publish):
                    return None
                options = {}
                if isinstance(selector, CellSelector):
                    token = cell_token(token, selector.row_id)
                    options['row_id'] = selector.row_id
                elif isinstance(selector, AssetSelector):
                    token = asset_token(token)
                    options['asset_index'] = True
                elif isinstance(selector, ResultSelector):
                    token = result_token(token)
                    options['result'] = True
                projection = self.repository.read(connection, token, now=self.clock(), **options)
                if projection is None or not matches_token(projection, token):
                    return None
                payload = decode_projection(projection, scope=scope, **options)
                if payload['projectId'] != scope.project_id:
                    return None
                if isinstance(selector, CellSelector):
                    response = payload['cells'].get(selector.field)
                elif isinstance(selector, AssetSelector):
                    record = payload['assets'].get(selector.target_key)
                    response = (payload['reviewRevision'], record) if record is not None else None
                elif isinstance(selector, ResultSelector):
                    response = payload[selector.part]
                    if selector.part == 'parts':
                        response = {'projectId': response['projectId'], 'asOf': as_of, **response}
                    elif selector.part == 'table':
                        response = render_table_projection(response, page=selector.table.page,
                            filter=selector.table.filter, q=selector.table.query, as_of=as_of)
                else:
                    page = render_table_projection(payload, page=selector.page, filter=selector.filter,
                        q=selector.query, as_of=as_of)
                    response = JSONResponse(page, headers={'Cache-Control': 'no-store'})
                validate_token_connection(connection, token, now=self.clock())
                return response
        except Exception:
            return None
