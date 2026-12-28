"""Optional TABLE host. The foreground never waits for the builder."""
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import logging
import multiprocessing
from threading import Thread
from time import monotonic, sleep

import psycopg
from psycopg.conninfo import conninfo_to_dict

from product_mvp.operator.description_nodes import parsed_pages, remember_pages
from product_mvp.operator.postgres import PostgresOperatorStore
from product_mvp.operator.table_projection_contract import ProjectionScope
from product_mvp.operator.table_projection_declarations import declare
from product_mvp.operator.table_projection_refresh import ProjectionRefresher
from product_mvp.operator.table_projection_scrub import ArchiveScrubber
from product_mvp.operator.table_projection_store import PostgresProjectionRepository
from product_mvp.operator.table_projection_token import SplitTableTokenCapture, capture_split_startup
from product_mvp.web.operator.read_models import create_table_projection_stock_reader
from product_mvp.web.operator.result_projection import OneReadStore, create_result_builder
from product_mvp.web.operator.table_projection_read import TableProjectionRead

log = logging.getLogger(__name__)
BUILD_WAIT_SECONDS = 60


class BuildSignals:
    """What the web process and the builder tell each other."""
    def __init__(self, context):
        self.table, self.result = context.Event(), context.Event()  # A reader waits for the next build.
        self.failed = context.Event()  # Do not wait: the builder cannot build now.
        self.result_build = context.Event()  # The table is out, the Result screen is being built.
        self.swept = context.Event()  # The current builder finished at least one sweep.
        self.generation = context.Value('Q', 0)  # A new builder declared its files again.
        self.pages = context.SimpleQueue()  # Pages the builder parsed, so that a decision need not.
        self.table.set()
        self.result.set()


def _target(secret):
    params = conninfo_to_dict(secret.get_secret_value())
    return {k: v for k, v in params.items() if k not in ('user', 'password', 'passfile')}


def _connect(settings, role):
    url = getattr(settings, 'p1_' + role + '_url')
    if _target(url) != _target(settings.database_url):
        raise ValueError('P1 database mismatch')
    conn = psycopg.connect(url.get_secret_value(), connect_timeout=2)
    if conn.info.user != 'p1_shadow_' + role:
        conn.close()
        raise ValueError('P1 role mismatch')
    return conn


def _capture(settings, scope):
    with _connect(settings, 'projector') as conn:
        conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
        declaration = declare(settings, scope, conn)
        startup = capture_split_startup(conn, scope, declaration, now=datetime.now(timezone.utc))
    return SplitTableTokenCapture(declaration, startup=startup)


def _serve(settings, scope, stop, ready, signals=None):
    def projector():
        return _connect(settings, 'projector')

    def stock():
        return OneReadStore(settings.storage_root, settings.database_url.get_secret_value(),
                            settings=settings)

    sent = 0

    def on_table():
        nonlocal sent
        ready.set()
        if signals is not None:
            signals.failed.clear()
            signals.table.clear()
            pages = parsed_pages()
            if len(pages) != sent:
                signals.pages.put(pages)
                sent = len(pages)

    def on_published_table():
        on_table()
        if signals is not None:
            signals.result_build.set()

    def wanted():
        return signals is not None and (signals.table.is_set() or signals.result.is_set())

    capture = _capture(settings, scope)
    if signals is not None:
        signals.generation.value += 1
    refresh = ProjectionRefresher(projector, capture,
                                 create_table_projection_stock_reader(lambda: settings, stock),
                                 PostgresProjectionRepository(),
                                 create_result_builder(lambda: settings, stock), on_published_table)
    scrub = ArchiveScrubber(lambda: _connect(settings, 'scrubber'), lambda _: ())
    with projector() as listener:
        listener.autocommit = True
        listener.execute('LISTEN p1_review_commit')
        next_scrub = 0
        served = False
        while not stop.is_set():
            if monotonic() >= next_scrub:
                if scrub.scrub_scope(scope, capture.declarations) != 'published':
                    raise RuntimeError('P1 lease unavailable')
                next_scrub = monotonic() + 60
            if not served:
                served = True
                # Answers from before a restart are exact as long as the token is. Serve them
                # first; the sweep below still builds everything once more and warms this process.
                if refresh.stored(scope):
                    on_table()
                    if signals is not None:
                        signals.result.clear()
            work = refresh.sweep([scope], limit=2)
            if not work:
                work = refresh.sweep([scope], limit=2)
            result = work[0][1]
            if signals is not None:
                signals.result_build.clear()
                if result == 'changed':
                    stop.wait(2)  # Someone keeps writing: do not rebuild back to back.
            if result in ('current', 'published'):
                on_table()
                if signals is not None:
                    signals.result.clear()
                    signals.swept.set()
            elif result == 'unavailable':
                raise RuntimeError('P1 refresh unavailable')
            # Notifications are delivered only after COMMIT. The bounded sweep
            # also covers missed notifications and non-review dependency changes.
            deadline = min(next_scrub, monotonic() + 30)
            while not stop.is_set() and monotonic() < deadline and not wanted():
                if next(listener.notifies(timeout=.2, stop_after=1), None) is not None:
                    refresh.wake_after_commit(scope)
                    break


def _builder(settings, scope, stop, ready, signals):
    while not stop.is_set():
        try:
            _serve(settings, scope, stop, ready, signals)
        except Exception as error:
            worked = signals.swept.is_set()
            signals.swept.clear()
            signals.result_build.clear()
            ready.clear()
            log.warning('P1 inactive (%s), using stock', type(error).__name__)
            if worked:
                # Usually a new file, such as a FINAL version: declare the files again at once.
                signals.table.set()
                signals.result.set()
                stop.wait(1)
            else:
                signals.failed.set()
                stop.wait(30)


class ProjectionHost(TableProjectionRead):
    def __init__(self):
        self.active = None
        self.signals = None
        self.scope = None
        self.worker = None
        self.unreadable = False
        self.generation = 0
        super().__init__(lambda: _connect(self.active[0], 'projector'), self.lookup,
                         PostgresProjectionRepository())

    def lookup(self, scope):
        state = self.active
        if self.signals is not None and self.generation != self.signals.generation.value:
            return None
        if state and state[1] == scope and state[3].is_set():
            return state[2]
        return None

    def scope_for(self, project_id, runtime_run_id):
        scope = self.scope
        if scope is None or project_id != scope.project_id or runtime_run_id not in (None, scope.requested_runtime_id):
            return None
        return scope

    def _no_build(self):
        """Nobody will publish an answer: waiting would only delay the full read."""
        return (self.signals.failed.is_set() or self.unreadable
                or self.worker is not None and not self.worker.is_alive())

    def captures(self, scope, *, check=None, result=False):
        """While a build is under way, wait for it instead of building the same answer twice."""
        signals = self.signals
        if signals is None or scope != self.scope:
            yield from super().captures(scope)
            return
        wanted = signals.result if result else signals.table
        deadline = monotonic() + BUILD_WAIT_SECONDS
        # A build which began before the caller's own change ends the first wait too early: ask twice.
        for again in (True, True, False):
            capture = self.capture_for(scope)
            if capture is not None:
                # A table reader does not queue behind a Result build.
                yield capture, again and not self._no_build() and (result or not signals.result_build.is_set())
            wanted.set()
            while (wanted.is_set() or self.capture_for(scope) is None) and monotonic() < deadline:
                if self._no_build():
                    break
                if check is not None:
                    check()
                sleep(.1)

    def _observe(self, settings, scope, stop, ready, signals):
        while not stop.is_set():
            try:
                while not signals.pages.empty():
                    remember_pages(signals.pages.get())
            except Exception as error:  # Only a decision's first parse gets slower.
                log.warning('P1 pages not taken over (%s)', type(error).__name__)
            generation = signals.generation.value
            if not ready.wait(.2):
                self.active = None
                continue
            if self.active is None or self.generation != generation:
                self.active = None
                try:
                    capture = _capture(settings, scope)
                    self.active = settings, scope, capture, ready
                    self.generation = generation
                    self.unreadable = False
                except Exception as error:
                    self.unreadable = True
                    log.warning('P1 reader inactive (%s)', type(error).__name__)
                    stop.wait(1)
            stop.wait(.2)

    def start(self, settings):
        scope = ProjectionScope(settings.p1_project_id,
                                f'{settings.p1_project_id}-runtime-{settings.p1_run_id}')
        ctx = multiprocessing.get_context('spawn')
        stop, ready = ctx.Event(), ctx.Event()
        signals = BuildSignals(ctx)
        args = settings, scope, stop, ready, signals
        self.scope, self.signals = scope, signals
        worker = ctx.Process(target=_builder, args=args, daemon=True)
        observer = Thread(target=self._observe, args=args, daemon=True)
        self.worker = worker
        worker.start()
        observer.start()

        def close():
            stop.set()
            observer.join(2)
            worker.join(3)
            if worker.is_alive():
                worker.terminate()
                worker.join(2)
            self.active = self.signals = self.scope = self.worker = None
        return close

    @asynccontextmanager
    async def running(self, settings):
        close = None
        if (settings.p1_table_projection_enabled and settings.p1_projector_url
                and settings.p1_scrubber_url and settings.p1_project_id and settings.p1_run_id):
            try:
                close = self.start(settings)
            except Exception as error:
                log.warning('P1 startup unavailable (%s)', type(error).__name__)
        try:
            yield
        finally:
            if close:
                close()
