"""Best-effort background builds, independent of command/job state.

The host supplies guarded stock reads, authorized scope discovery and scheduling.
Nothing starts on import, boot, GET, or a source-command transaction.
"""
from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import logging

from product_mvp.operator.table_projection_contract import UnprovableTableProjection
from product_mvp.operator.table_projection_input_proof import capture_changes
from product_mvp.operator.table_projection_store import (
    asset_token, cell_token, decode_projection, make_asset_index, make_cell_packs, make_projection,
    make_result, matches_token, result_token, validate_token_connection,
)

logger = logging.getLogger(__name__)


def _require_verified(connection, token, *, now):
    validate_token_connection(connection, token, now=now)
    if token.verified_for_publish is not True:
        raise UnprovableTableProjection('TABLE_PROJECTION_FILES_NOT_VERIFIED')


def _build_candidates(connection, scope, capture, build_stock, *, now, cells):
    """Construct only in the caller's guarded, single RR snapshot.

    verify_files must establish actual byte/manifest proof, never metadata-only
    provenance. A changed file invalidates the detached candidate, not its token.
    """
    before = capture(connection, scope, now=now, verify_files=True)
    _require_verified(connection, before, now=now)
    if before.scope != scope:
        raise UnprovableTableProjection('TABLE_PROJECTION_SCOPE_CHANGED')
    report = build_stock(connection, scope)
    packs = None
    index = None
    errors = []
    if cells:
        try:
            packs = make_cell_packs(report, before)
        except Exception as error:
            errors.append(('CELL', type(error).__name__))
        try:
            index = make_asset_index(report, before)
        except Exception as error:
            errors.append(('ASSET', type(error).__name__))
    candidate = make_projection(report, before)
    after = capture(connection, scope, now=now, verify_files=True)
    _require_verified(connection, after, now=now)
    if (after.scope != scope or after.snapshot != before.snapshot
            or after.changes != before.changes or not matches_token(candidate, after)):
        raise UnprovableTableProjection('TABLE_PROJECTION_INPUT_CHANGED')
    return candidate, packs, index, errors, report


def build_candidate(connection, scope, capture, build_stock, *, now):
    return _build_candidates(connection, scope, capture, build_stock, now=now, cells=False)[0]


def _publish_candidates(connection, scope, projection, capture, repository, *, now, packs, index=None):
    """Short independent RR publication; never restamp a stale candidate."""
    rechecked = capture(connection, scope, now=now, verify_files=True)
    _require_verified(connection, rechecked, now=now)
    if rechecked.scope != scope or not matches_token(projection, rechecked):
        return False, []
    decode_projection(projection)
    if not repository.publish(connection, projection, rechecked, now=now):
        return False, []
    errors = []
    if packs is not None:
        try:
            with connection.transaction():
                for row_id, pack in packs.items():
                    if not repository.publish(connection, pack, cell_token(rechecked, row_id),
                                              now=now, row_id=row_id):
                        raise UnprovableTableProjection('CELL_PROJECTION_PUBLICATION_REFUSED')
        except Exception as error:
            errors.append(('CELL', type(error).__name__))
    if index is not None:
        try:
            with connection.transaction():
                if not repository.publish(connection, index, asset_token(rechecked), now=now, asset_index=True):
                    raise UnprovableTableProjection('ASSET_PROJECTION_PUBLICATION_REFUSED')
        except Exception as error:
            errors.append(('ASSET', type(error).__name__))
    return True, errors


def publish_candidate(connection, scope, projection, capture, repository, *, now):
    return _publish_candidates(connection, scope, projection, capture, repository, now=now, packs=None)[0]


class ProjectionRefresher:
    """Bounded project/runtime sweep with optional post-COMMIT memory wakeups.

    Each scope is recaptured, comparing count AND maximum journal IDs, DTO
    version, files and the entire token. No max-ID consumption cursor exists:
    a lower sequence ID committed later is visible in the next scope sweep.
    The scope catalogue cursor is only fairness state, never journal coverage.
    A fresh host process simply sweeps again. All failures remain best effort.
    """
    def __init__(self, connect, capture, build_stock, repository, build_result=None, on_table=None, *, clock=None):
        self.connect = connect
        self.capture = capture
        self.build_stock = build_stock
        self.repository = repository
        self.build_result = build_result
        self.on_table = on_table
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._scopes = None
        self._wakeups = deque()
        self._woken = set()
        self._cell_tokens = {}

    def wake_after_commit(self, scope):
        """Call only after successful COMMIT; performs no database write."""
        if scope not in self._woken:
            self._wakeups.append(scope)
            self._woken.add(scope)

    def stored(self, scope):
        """Is the published table still exact? Same proof as a sweep, no build."""
        try:
            with self.connect() as connection:
                connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
                now = self.clock()
                token = self.capture(connection, scope, now=now, verify_files=True)
                _require_verified(connection, token, now=now)
                return token.scope == scope and self.repository.read(connection, token, now=now) is not None
        except Exception:
            return False

    def _refresh_result(self, connection, scope, table, report):
        """The Result screen of the table's own snapshot; a failure leaves the table published."""
        def check():
            with self.connect() as fresh:
                fresh.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
                if capture_changes(fresh, scope.project_id) != before.changes:
                    raise UnprovableTableProjection('TABLE_PROJECTION_INPUT_CHANGED')

        try:
            before = self.capture(connection, scope, now=self.clock(), verify_files=True)
            _require_verified(connection, before, now=self.clock())
            if not matches_token(table, before):
                raise UnprovableTableProjection('TABLE_PROJECTION_INPUT_CHANGED')
            check()
            candidate = make_result(self.build_result(connection, scope, report, check), before)
            with self.connect() as fresh:
                fresh.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
                now = self.clock()
                token = result_token(self.capture(fresh, scope, now=now, verify_files=True))
                if (token.scope != scope or not matches_token(candidate, token)
                        or not self.repository.publish(fresh, candidate, token, now=now, result=True)):
                    raise UnprovableTableProjection('RESULT_PROJECTION_PUBLICATION_REFUSED')
        except Exception as error:
            logger.warning('RESULT projection attempt failed: %s', type(error).__name__)

    def _publish(self, scope, candidate, packs, index, build_errors, cells):
        # Building and publication use separate caller-owned transactions.
        # Only p1_shadow.table_projection can be written by this worker.
        with self.connect() as connection:
            connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
            published, publish_errors = _publish_candidates(connection, scope, candidate, self.capture,
                self.repository, now=self.clock(), packs=packs, index=index)
        if published and cells:
            # Record the attempt even if an optional pack failed for this publication.
            self._cell_tokens[scope] = candidate.publication_sha256
            for kind, error in build_errors + publish_errors:
                logger.warning('%s projection attempt failed: %s', kind, error)
        return published

    def refresh(self, scope):
        try:
            with self.connect() as connection:
                connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
                now = self.clock()
                token = self.capture(connection, scope, now=now, verify_files=True)
                _require_verified(connection, token, now=now)
                if token.scope != scope:
                    raise UnprovableTableProjection('TABLE_PROJECTION_SCOPE_CHANGED')
                cells = (token.publication_sha256 is not None
                         and self._cell_tokens.get(scope) != token.publication_sha256)
                if self.repository.read(connection, token, now=now) is not None and not cells:
                    return 'current'
                candidate, packs, index, build_errors, report = _build_candidates(
                    connection, scope, self.capture, self.build_stock, now=self.clock(), cells=cells)
                if self.build_result is not None:
                    # The table is served first; the Result screen then reuses this open snapshot.
                    if not self._publish(scope, candidate, packs, index, build_errors, cells):
                        return 'changed'
                    if self.on_table is not None:
                        self.on_table()
                    self._refresh_result(connection, scope, candidate, report)
                    return 'published'
            return 'published' if self._publish(scope, candidate, packs, index, build_errors, cells) else 'changed'
        except Exception:
            return 'unavailable'

    def sweep(self, scopes, *, limit=50):
        """Process at most limit authorized project/runtime scopes per call.

        Pass a fresh iterable each invocation. The current sweep retains only
        its iterator; when exhausted the next invocation discovers new scopes.
        Pending wakeups take at most half a nontrivial batch so sweeps progress
        even with a steady command stream. No source job or command is changed.
        """
        if type(limit) is not int or limit < 1:
            raise ValueError('positive sweep limit required')
        if self._scopes is None:
            self._scopes = iter(scopes)
        work = []
        wake_limit = max(1, limit // 2) if limit > 1 else 0
        while self._wakeups and len(work) < wake_limit:
            scope = self._wakeups.popleft()
            self._woken.remove(scope)
            work.append(scope)
        examined = 0
        while len(work) < limit and examined < limit:
            try:
                scope = next(self._scopes)
                examined += 1
            except StopIteration:
                self._scopes = None
                break
            if scope not in work:
                work.append(scope)
        # No catalogue is required for an explicitly authorized committed wake.
        while self._wakeups and len(work) < limit:
            scope = self._wakeups.popleft()
            self._woken.remove(scope)
            if scope not in work:
                work.append(scope)
        return [(scope, self.refresh(scope)) for scope in work]
