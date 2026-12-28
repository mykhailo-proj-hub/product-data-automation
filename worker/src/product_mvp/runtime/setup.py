from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from dataclasses import dataclass
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from product_mvp.fields.measurements.projection import CURRENT, PIN
from product_mvp.inputs.context import ProjectContextDocument, canonical_json, load_project_context


class RuntimeSetupError(RuntimeError):
    pass


class RuntimeSetupConflict(RuntimeSetupError):
    """A bridge request cannot be bound unambiguously to the original run."""


@dataclass(frozen=True, slots=True)
class PreparedRuntime:
    project_id: str
    input_snapshot_id: int
    project_context_version_id: int
    adapter_run_id: int
    adapter_run_status: str
    adapter_row_run_ids: tuple[int, ...]
    idempotent_replay: bool


def _sha256(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def prepare_runtime(
    database_url: str,
    *,
    context: ProjectContextDocument,
    adapter_version: str,
    row_limit: int,
    run_label: str,
    orchestrator: str | None = None,
    connection=None,
    input_snapshot_id: int | None = None,
    product_row_ids: tuple[int, ...] | None = None,
    frozen_scope: dict | None = None,
    bridge_part: dict | None = None,
) -> PreparedRuntime:
    # SERIALIZABLE snapshots can be taken before waiting for the project lock.
    # Retry the whole transaction, including the original-label lookup.
    for attempt in range(3):
        try:
            exact = ({'connection': connection, 'input_snapshot_id': input_snapshot_id,
                'product_row_ids': product_row_ids, 'frozen_scope': frozen_scope}
                if any(v is not None for v in (connection, input_snapshot_id, product_row_ids, frozen_scope)) else {})
            if bridge_part is not None:
                exact['bridge_part'] = bridge_part
            return _prepare_runtime_once(
                database_url, context=context, adapter_version=adapter_version,
                row_limit=row_limit, run_label=run_label, orchestrator=orchestrator, **exact,
            )
        except RuntimeSetupError as exc:
            if connection is not None:
                # The owner must roll back/retry the complete frozen read and
                # materialization; retrying this substep may reuse an aborted TX.
                raise
            retryable = isinstance(exc.__cause__, psycopg.errors.SerializationFailure)
            # A concurrent committed INSERT may surface as unique_violation
            # instead of serialization_failure with an older SERIALIZABLE view.
            if orchestrator is not None and isinstance(exc.__cause__, psycopg.errors.UniqueViolation):
                retryable = True
            if not retryable or attempt == 2:
                raise
    raise RuntimeSetupError("Runtime preparation transaction failed")


def _prepare_runtime_once(
    database_url: str,
    *,
    context: ProjectContextDocument,
    adapter_version: str,
    row_limit: int,
    run_label: str,
    orchestrator: str | None,
    connection=None,
    input_snapshot_id: int | None = None,
    product_row_ids: tuple[int, ...] | None = None,
    frozen_scope: dict | None = None,
    bridge_part: dict | None = None,
) -> PreparedRuntime:
    """Create an approved, restart-safe adapter run without network requests."""

    if not adapter_version.strip():
        raise RuntimeSetupError("adapter_version is required")
    if not 1 <= row_limit <= 30:
        raise RuntimeSetupError("row_limit must be between 1 and 30")
    if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", run_label) is None:
        raise RuntimeSetupError("run_label must be a safe identifier")
    if orchestrator not in (None, "n8n-v1", "m02-bridge-v1"):
        raise RuntimeSetupError("Unsupported runtime orchestrator")
    exact_scope = orchestrator == 'm02-bridge-v1'
    exact_values = (connection, input_snapshot_id, product_row_ids, frozen_scope)
    if ((exact_scope and not all(v is not None for v in exact_values))
            or (not exact_scope and (bridge_part is not None or any(v is not None for v in exact_values)))):
        raise RuntimeSetupError('Bridge requires an exact caller-owned frozen row scope')
    if exact_scope and (type(input_snapshot_id) is not int or input_snapshot_id < 1
            or not isinstance(product_row_ids, tuple) or len(product_row_ids) != row_limit
            or len(set(product_row_ids)) != row_limit
            or any(type(v) is not int or v < 1 for v in product_row_ids)
            or not isinstance(frozen_scope, dict) or set(frozen_scope) != {'preparedTaskRef', 'packageRef', 'planRef', 'inputBindingsRef'}):
        raise RuntimeSetupError('Invalid exact bridge row scope')
    selected_snapshot_id, selected_row_ids = input_snapshot_id, product_row_ids

    project_id = context.payload.project_id
    record = context.database_record()
    try:
        caller_owned = connection is not None
        with (nullcontext(connection) if caller_owned else psycopg.connect(database_url)) as connection:
            with connection.cursor() as cursor:
                if not caller_owned:
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (project_id,),
                )
                if bridge_part is not None:
                    from product_mvp.runtime.bridge_parts import validate_bridge_part, bridge_run_label
                    cursor.execute('''SELECT id,source_row_number,input_snapshot->'m01'->>'rowId'
                        FROM product_rows WHERE project_id=%s AND input_snapshot_id=%s
                        ORDER BY source_row_number''', (project_id, selected_snapshot_id))
                    full = cursor.fetchall()
                    try:
                        part = validate_bridge_part(bridge_part,
                            [{'rowId': row[2], 'sourceRow': row[1]} for row in full], frozen_scope)
                    except (ValueError, TypeError, KeyError) as exc:
                        raise RuntimeSetupConflict('Runtime bridge part binding differs') from exc
                    selected = tuple(int(row[0]) for row in full
                        if {'rowId': row[2], 'sourceRow': row[1]} in part['rows'])
                    if (selected != selected_row_ids or run_label not in {
                            bridge_run_label(frozen_scope, part),bridge_run_label(frozen_scope, part, legacy=True)}):
                        raise RuntimeSetupConflict('Runtime bridge part membership differs')
                if orchestrator is not None:
                    cursor.execute(
                        """
                        SELECT run.id, run.status, run.input_snapshot_id,
                               run.project_context_version_id, run.adapter_version,
                               run.scope, context.context_sha256
                        FROM adapter_runs AS run
                        JOIN project_context_versions AS context
                          ON context.id = run.project_context_version_id
                        WHERE run.project_id = %s
                          AND run.scope->>'runLabel' = %s
                          AND run.scope->>'orchestrator' = %s
                        ORDER BY run.id
                        """,
                        (project_id, run_label, orchestrator),
                    )
                    previous = cursor.fetchall()
                    if len(previous) > 1:
                        raise RuntimeSetupConflict("Runtime label is ambiguous")
                    if previous:
                        old = previous[0]
                        scope = old[5]
                        if (old[4] != adapter_version
                                or old[6] != record["context_sha256"]
                                or scope.get("rowLimit") != row_limit):
                            raise RuntimeSetupConflict("Runtime label binding differs")
                        if exact_scope and (int(old[2]) != selected_snapshot_id
                                or scope.get('frozenBridge') != frozen_scope
                                or scope.get('productRowIds') != list(selected_row_ids)
                                or scope.get('bridgePart') != bridge_part
                                or (bridge_part is None and 'bridgePart' in scope)):
                            raise RuntimeSetupConflict('Runtime frozen bridge binding differs')
                        cursor.execute(
                            "SELECT id, product_row_id FROM adapter_row_runs WHERE adapter_run_id = %s ORDER BY product_row_id",
                            (int(old[0]),),
                        )
                        old_rows = cursor.fetchall()
                        if (len(old_rows) != row_limit
                                or sorted(int(item[1]) for item in old_rows)
                                != sorted(scope.get("productRowIds", []))):
                            raise RuntimeSetupConflict("Runtime row scope differs")
                        # Return all states unchanged; never restart a review/terminal run.
                        return PreparedRuntime(
                            project_id, int(old[2]), int(old[3]), int(old[0]), str(old[1]),
                            tuple(int(item[0]) for item in old_rows), True,
                        )
                if bridge_part is not None and run_label != bridge_run_label(frozen_scope, bridge_part):
                    raise RuntimeSetupConflict('Legacy bridge label requires existing exact replay')
                if exact_scope:
                    cursor.execute('''SELECT snapshot.id,snapshot.rule_set_id FROM input_snapshots snapshot
                        JOIN job_runs import_run ON import_run.id=snapshot.import_job_run_id
                        WHERE snapshot.project_id=%s AND snapshot.id=%s
                          AND snapshot.source_kind='GOOGLE_SHEETS' AND snapshot.decision='SAFE_TO_SNAPSHOT'
                          AND import_run.status='SUCCEEDED' ''', (project_id, selected_snapshot_id))
                else:
                    cursor.execute(
                    """
                    SELECT snapshot.id, snapshot.rule_set_id
                    FROM input_snapshots AS snapshot
                    JOIN job_runs AS import_run ON import_run.id = snapshot.import_job_run_id
                    WHERE snapshot.project_id = %s
                      AND snapshot.decision = 'SAFE_TO_SNAPSHOT'
                      AND import_run.status = 'SUCCEEDED'
                    ORDER BY snapshot.created_at DESC, snapshot.id DESC
                    LIMIT 1
                    """,
                    (project_id,),
                )
                snapshot = cursor.fetchone()
                if snapshot is None:
                    raise RuntimeSetupError("No safe sealed input snapshot is available")
                input_snapshot_id = int(snapshot[0])
                rule_set_id = int(snapshot[1])

                cursor.execute(
                    """
                    SELECT id, rule_set_id
                    FROM project_context_versions
                    WHERE project_id = %s AND context_sha256 = %s
                    """,
                    (project_id, record["context_sha256"]),
                )
                stored_context = cursor.fetchone()
                if stored_context is None:
                    cursor.execute(
                        """
                        INSERT INTO project_context_versions (
                            project_id, rule_set_id, schema_version,
                            context_version, context_sha256, context_payload,
                            approved_by, approved_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                        RETURNING id
                        """,
                        (
                            project_id,
                            rule_set_id,
                            record["schema_version"],
                            record["context_version"],
                            record["context_sha256"],
                            Jsonb(record["context_payload"]),
                            record["approved_by"],
                            record["approved_at"],
                        ),
                    )
                    created_context = cursor.fetchone()
                    if created_context is None:
                        raise RuntimeSetupError("Project Context insert returned no ID")
                    context_id = int(created_context[0])
                else:
                    context_id = int(stored_context[0])
                    if int(stored_context[1]) != rule_set_id:
                        raise RuntimeSetupError(
                            "Approved Project Context belongs to another rule set"
                        )

                if exact_scope:
                    cursor.execute('''SELECT id FROM product_rows WHERE project_id=%s
                        AND input_snapshot_id=%s AND id=ANY(%s) ORDER BY source_row_number''',
                        (project_id, input_snapshot_id, list(selected_row_ids)))
                else:
                    cursor.execute(
                    """
                    SELECT id
                    FROM product_rows
                    WHERE project_id = %s
                      AND input_snapshot_id = %s
                      AND status = 'INPUT_VALIDATED'
                    ORDER BY source_row_number
                    LIMIT %s
                    """,
                    (project_id, input_snapshot_id, row_limit),
                )
                product_row_ids = tuple(int(item[0]) for item in cursor.fetchall())
                if exact_scope and product_row_ids != selected_row_ids:
                    raise RuntimeSetupConflict('Exact bridge product row membership differs')
                if len(product_row_ids) != row_limit:
                    raise RuntimeSetupError(
                        f"Expected {row_limit} validated runtime rows, found {len(product_row_ids)}"
                    )

                run_scope = {
                    "mode": "PILOT",
                    "runLabel": run_label,
                    "rowLimit": row_limit,
                    "productRowIds": list(product_row_ids),
                    "partNumberValuesIncluded": False,
                    "originalWritebackEnabled": False,
                }
                if orchestrator is not None:
                    run_scope["orchestrator"] = orchestrator
                if exact_scope:
                    run_scope['frozenBridge'] = frozen_scope
                    if bridge_part is not None:
                        run_scope['bridgePart'] = bridge_part
                run_key = _sha256(
                    {
                        "projectId": project_id,
                        "inputSnapshotId": input_snapshot_id,
                        "contextSha256": record["context_sha256"],
                        "adapterVersion": adapter_version,
                        "scope": run_scope,
                    }
                )
                cursor.execute(
                    "SELECT id, status FROM adapter_runs WHERE idempotency_key = %s",
                    (run_key,),
                )
                stored_run = cursor.fetchone()
                idempotent_replay = stored_run is not None
                if stored_run is None:
                    cursor.execute(
                        """
                        INSERT INTO adapter_runs (
                            project_id, input_snapshot_id,
                            project_context_version_id, adapter_version,
                            scope, idempotency_key, approved_by, approved_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                        RETURNING id, status
                        """,
                        (
                            project_id,
                            input_snapshot_id,
                            context_id,
                            adapter_version,
                            # Pin execution only on creation. Repeating the same logical
                            # request must still find its original, immutable run.
                            Jsonb({**run_scope, PIN: CURRENT}),
                            run_key,
                            record["approved_by"],
                            record["approved_at"],
                        ),
                    )
                    stored_run = cursor.fetchone()
                    if stored_run is None:
                        raise RuntimeSetupError("Adapter run insert returned no ID")
                adapter_run_id = int(stored_run[0])
                run_status = str(stored_run[1])
                if run_status == "QUEUED":
                    cursor.execute(
                        """
                        UPDATE adapter_runs
                        SET status = 'RUNNING', current_stage = 'DISCOVERY'
                        WHERE id = %s
                        RETURNING status
                        """,
                        (adapter_run_id,),
                    )
                    updated = cursor.fetchone()
                    if updated is None:
                        raise RuntimeSetupError("Adapter run could not be started")
                    run_status = str(updated[0])
                if run_status != "RUNNING":
                    raise RuntimeSetupError(
                        f"Idempotent adapter run is not resumable from {run_status}"
                    )

                for product_row_id in product_row_ids:
                    row_key = _sha256(
                        {
                            "adapterRunId": adapter_run_id,
                            "productRowId": product_row_id,
                        }
                    )
                    cursor.execute(
                        """
                        INSERT INTO adapter_row_runs (
                            adapter_run_id, product_row_id, idempotency_key
                        )
                        VALUES (%s, %s, %s)
                        ON CONFLICT (adapter_run_id, product_row_id) DO NOTHING
                        """,
                        (adapter_run_id, product_row_id, row_key),
                    )
                cursor.execute(
                    """
                    SELECT id
                    FROM adapter_row_runs
                    WHERE adapter_run_id = %s
                    ORDER BY product_row_id
                    """,
                    (adapter_run_id,),
                )
                row_run_ids = tuple(int(item[0]) for item in cursor.fetchall())
                if len(row_run_ids) != row_limit:
                    raise RuntimeSetupError("Adapter row run count differs from approved scope")
    except RuntimeSetupError:
        raise
    except psycopg.Error as exc:
        raise RuntimeSetupError("Runtime preparation transaction failed") from exc

    return PreparedRuntime(
        project_id=project_id,
        input_snapshot_id=input_snapshot_id,
        project_context_version_id=context_id,
        adapter_run_id=adapter_run_id,
        adapter_run_status=run_status,
        adapter_row_run_ids=row_run_ids,
        idempotent_replay=idempotent_replay,
    )


def parser() -> argparse.ArgumentParser:
    command = argparse.ArgumentParser(
        description="Prepare an approved restart-safe adapter runtime without network access."
    )
    command.add_argument("--project-id", required=True)
    command.add_argument("--project-config")
    command.add_argument("--adapter-version", default="merrill-v1")
    command.add_argument("--row-limit", type=int, default=3)
    command.add_argument("--run-label", default="identity-pilot-v1")
    return command


def main() -> None:
    args = parser().parse_args()
    if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", args.project_id) is None:
        raise SystemExit("Invalid project_id")
    database_url = os.environ.get("DATABASE_URL", "").strip()
    if not database_url:
        raise SystemExit("DATABASE_URL is required")
    project_config = Path(
        args.project_config or f"/app/config/projects/{args.project_id}.json"
    )
    context = load_project_context(project_config)
    if context.payload.project_id != args.project_id:
        raise SystemExit("Project Context projectId does not match --project-id")
    result = prepare_runtime(
        database_url,
        context=context,
        adapter_version=args.adapter_version,
        row_limit=args.row_limit,
        run_label=args.run_label,
    )
    print(
        json.dumps(
            {
                "projectId": result.project_id,
                "inputSnapshotId": result.input_snapshot_id,
                "projectContextVersionId": result.project_context_version_id,
                "adapterRunId": result.adapter_run_id,
                "adapterRunStatus": result.adapter_run_status,
                "rowRunCount": len(result.adapter_row_run_ids),
                "idempotentReplay": result.idempotent_replay,
                "partNumberValuesPrinted": False,
                "networkRequestsMade": False,
                "originalGoogleSheetModified": False,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
