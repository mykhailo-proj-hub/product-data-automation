from __future__ import annotations

from typing import Any

import psycopg

from product_mvp.config import Settings


REQUIRED_SCHEMA_VERSION = 53  # The newest file in db/migrations; test_maintenance_1130 keeps them equal.


class DatabaseRestoreGuardUnavailable(RuntimeError):
    """Shared restore authority cannot be established; mutations must stop."""


def read_installation_guard(connection, *, lock: bool = False) -> dict[str, str]:
    """Shared by owners; SHARE permits independent writes but fences restore.

    Merely reading this row never reconciles a restore or changes its status.
    Callers may return existing receipts as history while quarantined; every new
    mutation must additionally require status READY within this transaction.
    """
    try:
        row = connection.execute('''SELECT restore_generation,reconciliation_status
            FROM installation_restore_guard WHERE singleton=true'''+(' FOR SHARE' if lock else '')).fetchone()
        if (not row or not isinstance(row[0], str) or not row[0]
                or row[1] not in {'READY','QUARANTINED','RECONCILING'}):
            raise ValueError()
        return {'restoreGeneration':row[0], 'status':row[1]}
    except Exception:
        raise DatabaseRestoreGuardUnavailable('Shared restore authority is unavailable') from None


class DatabaseSchemaOutdated(RuntimeError):
    """Raised when the worker is newer than the applied database schema."""


def require_current_schema(schema_version: int) -> None:
    if schema_version < REQUIRED_SCHEMA_VERSION:
        raise DatabaseSchemaOutdated(
            f"Database schema {schema_version} is older than required "
            f"{REQUIRED_SCHEMA_VERSION}"
        )


def _dsn(settings: Settings) -> str:
    return settings.database_url.get_secret_value()


def database_probe(settings: Settings) -> dict[str, Any]:
    with psycopg.connect(_dsn(settings), connect_timeout=3, autocommit=True) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_database(), current_user")
            database_name, database_user = cursor.fetchone()
            cursor.execute("SELECT COALESCE(MAX(version), 0) FROM schema_versions")
            schema_version = cursor.fetchone()[0]

    require_current_schema(schema_version)

    return {
        "database": database_name,
        "database_user": database_user,
        "schema_version": schema_version,
    }
