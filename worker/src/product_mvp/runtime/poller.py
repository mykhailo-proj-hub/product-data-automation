"""Background DB poller and lifecycle for bounded runtime work."""
from __future__ import annotations
import logging
import threading
from contextlib import asynccontextmanager
from typing import Callable
import psycopg
from product_mvp.config import Settings
from product_mvp.runtime.service import load_bridge_context, ORCHESTRATOR, ADAPTER_VERSION
from product_mvp.runtime.execute import execute_runtime, merrill_runtime_adapter
from product_mvp.evidence.archive import SourceArchive

logger = logging.getLogger(__name__)

class RuntimeBridgePoller:
    """DB is the queue: process-memory notifications are not needed for recovery."""
    def __init__(self, settings: Settings):
        self.settings = settings
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        self.thread = threading.Thread(target=self._loop, name="product-runtime-bridge", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=5)

    def _loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.tick()
            except Exception:
                # Never log exception text, connection URLs, product data or tokens.
                logger.warning("Runtime bridge polling unavailable")
            self.stop_event.wait(2)

    def tick(self) -> None:
        settings = self.settings
        if not settings.runtime_bridge_enabled or not settings.runtime_bridge_live_enabled:
            return
        with psycopg.connect(settings.database_url.get_secret_value()) as connection:
            runs = connection.execute(
                "SELECT id FROM adapter_runs WHERE status = 'RUNNING' AND scope->>'orchestrator' = %s ORDER BY id LIMIT 100",
                (ORCHESTRATOR,),
            ).fetchall()
        for (run_id,) in runs:
            if self.stop_event.is_set():
                break
            try:
                self.process_run(int(run_id))
            except Exception:
                logger.warning("Runtime bridge execution unavailable")

    def process_run(self, run_id: int) -> bool:
        settings = self.settings
        database_url = settings.database_url.get_secret_value()
        # Dedicated autocommit session holds this lock across execute_runtime's
        # independent transactions and network calls. Session loss releases it.
        with psycopg.connect(database_url, autocommit=True) as guard:
            key = f"product-runtime-bridge:{run_id}"
            acquired = guard.execute(
                "SELECT pg_try_advisory_lock(hashtextextended(%s, 0))", (key,),
            ).fetchone()
            if not acquired or not acquired[0]:
                return False
            try:
                run = guard.execute(
                    """SELECT run.project_id, run.adapter_version, context.context_sha256, run.scope
                       FROM adapter_runs run JOIN project_context_versions context
                         ON context.id = run.project_context_version_id
                       WHERE run.id = %s AND run.status = 'RUNNING'
                         AND run.scope->>'orchestrator' = %s""",
                    (run_id, ORCHESTRATOR),
                ).fetchone()
                if run is None:
                    return False
                try:
                    context = load_bridge_context(settings, str(run[0]))
                    rows = guard.execute(
                        """SELECT product_row_id, status, attempt, max_attempts,
                                  lease_expires_at <= clock_timestamp()
                           FROM adapter_row_runs WHERE adapter_run_id = %s ORDER BY product_row_id""",
                        (run_id,),
                    ).fetchall()
                    scope = run[3]
                    if (run[1] != ADAPTER_VERSION
                            or run[2] != context.approval.context_sha256
                            or type(scope.get("rowLimit")) is not int
                            or not 1 <= scope["rowLimit"] <= 30
                            or len(rows) != scope["rowLimit"]
                            or sorted(int(row[0]) for row in rows) != sorted(scope.get("productRowIds", []))
                            or any(row[1] == "RUNNING" and row[4] and row[2] >= row[3] for row in rows)):
                        raise ValueError("Runtime context binding differs")
                except Exception:
                    guard.execute(
                        "UPDATE adapter_runs SET status = 'STOPPED' WHERE id = %s AND status = 'RUNNING' AND scope->>'orchestrator' = %s",
                        (run_id, ORCHESTRATOR),
                    )
                    logger.warning("Runtime bridge stopped an invalid context binding")
                    return False
                try:
                    with merrill_runtime_adapter(context, settings.storage_root) as adapter:
                        execute_runtime(
                            database_url, adapter_run_id=run_id, adapter=adapter,
                            archive=SourceArchive(settings.storage_root / "raw" / "merrill-runtime"),
                            asset_archive=SourceArchive(settings.storage_root / "media" / "merrill-runtime"),
                            storage_root=settings.storage_root, worker_name="n8n-runtime-bridge",
                            max_rows=1,
                        )
                except Exception:
                    # Row-level failures/retries are owned by execute_runtime. An
                    # escaping setup/report/DB failure must not spin indefinitely.
                    guard.execute(
                        "UPDATE adapter_runs SET status = 'STOPPED' WHERE id = %s AND status = 'RUNNING' AND scope->>'orchestrator' = %s",
                        (run_id, ORCHESTRATOR),
                    )
                    logger.warning("Runtime bridge stopped after execution failure")
                    return False
                return True
            finally:
                guard.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (key,))


def runtime_bridge_lifespan(settings_factory: Callable[[], Settings]):
    @asynccontextmanager
    async def lifespan(app):
        poller = None
        m02_poller = None
        settings = settings_factory()
        if settings.runtime_bridge_enabled and settings.runtime_bridge_live_enabled:
            poller = RuntimeBridgePoller(settings)
            poller.start()
        if getattr(settings, 'collection_runtime_mode', 'DISABLED') in {'HTTP_HTML_V1', 'HTTP_DOCUMENT_V2'}:
            from product_mvp.runtime.m02_bridge_poller import M02BridgePoller
            m02_poller = M02BridgePoller(settings)
            m02_poller.start()
        try:
            yield
        finally:
            if poller is not None:
                poller.stop()
            if m02_poller is not None:
                m02_poller.stop()
    return lifespan
