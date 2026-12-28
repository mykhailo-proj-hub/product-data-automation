from __future__ import annotations

import hashlib
import json
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import psycopg

from product_mvp.inputs.snapshot import (
    SnapshotPersistenceError,
    SnapshotPlan,
)


@dataclass(frozen=True, slots=True)
class SnapshotPersistenceResult:
    snapshot_id: int
    run_id: int
    created_at: str
    idempotent_replay: bool
    inserted_row_count: int


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _canonical_sha256(value: object) -> str:
    serialized = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _snapshot_integrity(
    cursor: psycopg.Cursor[Any],
    snapshot_id: int,
) -> dict[str, Any]:
    cursor.execute(
        """
        SELECT snapshot.project_id, snapshot.imported_row_count,
               snapshot.schema_payload, snapshot.schema_sha256,
               snapshot.dataset_sha256, snapshot.scope,
               snapshot.idempotency_key, snapshot.source_sheet_id,
               snapshot.source_sheet_title, snapshot.header_row,
               snapshot.mapping_version, run.status,
               snapshot.part_number_count,
               snapshot.duplicate_part_number_count,
               snapshot.decision, snapshot.import_mode, snapshot.source_kind
        FROM input_snapshots AS snapshot
        JOIN job_runs AS run ON run.id = snapshot.import_job_run_id
        WHERE snapshot.id = %s
        """,
        (snapshot_id,),
    )
    snapshot = cursor.fetchone()
    if snapshot is None:
        raise SnapshotPersistenceError("Snapshot not found during verification")
    if len(snapshot) > 16 and snapshot[16] == 'GOOGLE_SHEETS':
        from product_mvp.inputs.prepared import verify_prepared_snapshot
        return verify_prepared_snapshot(cursor, snapshot_id)

    project_id = str(snapshot[0])
    expected_rows = int(snapshot[1])
    schema_payload = snapshot[2]
    stored_schema_sha256 = str(snapshot[3])
    stored_dataset_sha256 = str(snapshot[4])
    scope = snapshot[5]
    snapshot_key = str(snapshot[6])
    source_sheet_id = int(snapshot[7])
    source_sheet_title = str(snapshot[8])
    header_row = int(snapshot[9])
    mapping_version = str(snapshot[10])
    job_status_mismatch_count = int(str(snapshot[11]) != "SUCCEEDED")
    metadata_part_number_count = int(snapshot[12])
    metadata_duplicate_part_number_count = int(snapshot[13])
    decision = str(snapshot[14])
    import_mode = str(snapshot[15])
    live_input = import_mode == "LIVE_INPUT"
    part_number_metadata_mismatch_count = int(
        metadata_part_number_count != expected_rows
        or metadata_duplicate_part_number_count != 0
    )

    schema_root_keys = {
        "format",
        "sourceSheetId",
        "sourceSheetTitle",
        "headerRow",
        "mappingVersion",
        "columns",
    }
    column_keys = {
        "columnIndex",
        "rawHeader",
        "canonicalField",
        "selectionMode",
        "automationMode",
        "canPropose",
        "aiWriteAllowed",
        "humanWriteAllowed",
        "requiresReview",
        "immutable",
    }
    schema_structure_mismatch_count = 0
    columns: list[dict[str, Any]] = []
    if not isinstance(schema_payload, dict) or set(schema_payload) != schema_root_keys:
        schema_structure_mismatch_count += 1
    else:
        raw_columns = schema_payload.get("columns")
        if not isinstance(raw_columns, list) or not raw_columns:
            schema_structure_mismatch_count += 1
        else:
            columns = [item for item in raw_columns if isinstance(item, dict)]
            if len(columns) != len(raw_columns):
                schema_structure_mismatch_count += 1
        if (
            schema_payload.get("format") != "POSITIONAL_SCHEMA_V1"
            or schema_payload.get("sourceSheetId") != source_sheet_id
            or schema_payload.get("sourceSheetTitle") != source_sheet_title
            or schema_payload.get("headerRow") != header_row
            or schema_payload.get("mappingVersion") != mapping_version
        ):
            schema_structure_mismatch_count += 1

    column_definition_mismatch_count = 0
    part_positions: list[int] = []
    for position, column in enumerate(columns, start=1):
        if set(column) != column_keys:
            column_definition_mismatch_count += 1
        if (
            type(column.get("columnIndex")) is not int
            or column.get("columnIndex") != position
            or not isinstance(column.get("rawHeader"), str)
            or column.get("rawHeader") == ""
            or column.get("selectionMode") not in ("yes", "service", "unmapped")
            or not isinstance(column.get("automationMode"), str)
            or type(column.get("canPropose")) is not bool
            or type(column.get("aiWriteAllowed")) is not bool
            or type(column.get("humanWriteAllowed")) is not bool
            or type(column.get("requiresReview")) is not bool
            or type(column.get("immutable")) is not bool
        ):
            column_definition_mismatch_count += 1
        if column.get("rawHeader") == "Part #":
            part_positions.append(position)
    if len(part_positions) != 1:
        column_definition_mismatch_count += 1
    part_position = part_positions[0] if len(part_positions) == 1 else None
    expected_fields = len(columns)
    schema_hash_mismatch_count = int(
        not isinstance(schema_payload, dict)
        or _canonical_sha256(schema_payload) != stored_schema_sha256
    )

    cursor.execute(
        """
        SELECT column_index, raw_header, canonical_field,
               selection_mode, automation_mode, can_propose,
               ai_write_allowed, human_write_allowed,
               requires_review, immutable
        FROM project_fields
        WHERE input_snapshot_id = %s
        ORDER BY column_index
        """,
        (snapshot_id,),
    )
    field_rows = cursor.fetchall()
    field_definition_mismatch_count = abs(len(field_rows) - expected_fields)
    for position, (column, field) in enumerate(
        zip(columns, field_rows, strict=False), start=1
    ):
        expected_field = (
            position,
            column.get("rawHeader"),
            column.get("canonicalField"),
            column.get("selectionMode"),
            column.get("automationMode"),
            column.get("canPropose"),
            column.get("aiWriteAllowed"),
            column.get("humanWriteAllowed"),
            column.get("requiresReview"),
            column.get("immutable"),
        )
        if tuple(field) != expected_field:
            field_definition_mismatch_count += 1

    persisted_field_count = len(field_rows)
    yes_field_count = sum(str(field[3]) == "yes" for field in field_rows)
    service_field_count = sum(str(field[3]) == "service" for field in field_rows)
    unmapped_field_count = sum(str(field[3]) == "unmapped" for field in field_rows)

    scope_structure_mismatch_count = 0
    source_row_numbers: list[int] = []
    expected_scope_keys = {
        "sourceRowNumbers",
        "selectionStrategy",
        "configuredPilotRowLimit",
        "completedValuesUsedAsInput",
    }
    if not isinstance(scope, dict) or set(scope) != expected_scope_keys:
        scope_structure_mismatch_count += 1
    else:
        raw_source_rows = scope.get("sourceRowNumbers")
        if (
            not isinstance(raw_source_rows, list)
            or any(type(value) is not int or value <= header_row for value in raw_source_rows)
            or len(set(raw_source_rows)) != len(raw_source_rows)
            or len(raw_source_rows) != expected_rows
            or not isinstance(scope.get("selectionStrategy"), str)
            or scope.get("selectionStrategy") == ""
            or type(scope.get("configuredPilotRowLimit")) is not int
            or scope.get("configuredPilotRowLimit") < expected_rows
            or type(scope.get("completedValuesUsedAsInput")) is not bool
            or scope.get("completedValuesUsedAsInput") is not live_input
            or import_mode not in {"LIVE_INPUT", "HISTORICAL_PART_NUMBERS_ONLY"}
        ):
            scope_structure_mismatch_count += 1
        else:
            source_row_numbers = list(raw_source_rows)

    cursor.execute(
        """
        SELECT source_row_number, part_number, part_number_sha256,
               schema_sha256, input_snapshot, allowed_field_positions,
               idempotency_key, status
        FROM product_rows
        WHERE input_snapshot_id = %s
        ORDER BY source_row_number
        """,
        (snapshot_id,),
    )
    row_records = cursor.fetchall()
    persisted_row_count = len(row_records)
    rows_by_source = {int(row[0]): row for row in row_records}
    persisted_part_numbers = [str(row[1]) for row in row_records]
    actual_duplicate_part_number_count = len(persisted_part_numbers) - len(
        set(persisted_part_numbers)
    )
    source_row_scope_mismatch_count = (
        len(set(rows_by_source).symmetric_difference(source_row_numbers))
        if source_row_numbers
        else persisted_row_count + expected_rows
    )
    expected_allowed_positions = [
        int(column["columnIndex"])
        for column in columns
        if column.get("selectionMode") == "yes"
        and column.get("rawHeader") != "Part #"
        and type(column.get("columnIndex")) is int
    ]
    cell_keys = {"columnIndex", "rawHeader", "value", "valueType"}
    row_root_keys = {"Part #", "format", "cells"}
    cursor.execute(
        """
        SELECT count(*)
        FROM product_rows AS row
        WHERE row.input_snapshot_id = %s
          AND EXISTS (
              SELECT 1
              FROM row_state_events AS event
              WHERE event.product_row_id = row.id
                AND event.to_state = 'INPUT_VALIDATED'
          )
        """,
        (snapshot_id,),
    )
    input_validated_count = int(cursor.fetchone()[0])
    part_number_mismatch_count = 0
    wrong_cell_count = 0
    completed_input_leakage_count = 0
    part_cell_mismatch_count = 0
    part_number_hash_mismatch_count = 0
    row_idempotency_mismatch_count = 0
    allowed_positions_mismatch_count = 0
    row_schema_hash_mismatch_count = 0
    row_envelopes: list[dict[str, Any]] = []

    ordered_source_rows = source_row_numbers if source_row_numbers else sorted(rows_by_source)
    for source_row_number in ordered_source_rows:
        row = rows_by_source.get(source_row_number)
        if row is None:
            continue
        part_number = str(row[1])
        part_number_sha256 = hashlib.sha256(part_number.encode("utf-8")).hexdigest()
        input_snapshot = row[4]
        if str(row[2]) != part_number_sha256:
            part_number_hash_mismatch_count += 1
        if str(row[3]) != stored_schema_sha256:
            row_schema_hash_mismatch_count += 1
        if row[5] != expected_allowed_positions:
            allowed_positions_mismatch_count += 1
        expected_row_key = _canonical_sha256(
            {
                "format": "INPUT_ROW_IDEMPOTENCY_V1",
                "snapshotKey": snapshot_key,
                "sourceRowNumber": source_row_number,
                "partNumberSha256": part_number_sha256,
            }
        )
        if str(row[6]) != expected_row_key:
            row_idempotency_mismatch_count += 1

        if not isinstance(input_snapshot, dict):
            part_number_mismatch_count += 1
            wrong_cell_count += 1
            continue
        row_envelopes.append(
            {
                "sourceRowNumber": source_row_number,
                "inputSnapshot": input_snapshot,
            }
        )
        if input_snapshot.get("Part #") != part_number:
            part_number_mismatch_count += 1
        cells = input_snapshot.get("cells")
        if (
            set(input_snapshot) != row_root_keys
            or input_snapshot.get("format") != "ORDERED_CELLS_V1"
            or not isinstance(cells, list)
            or len(cells) != expected_fields
        ):
            wrong_cell_count += 1
            continue

        row_has_wrong_cell = False
        row_has_leakage = False
        row_has_part_cell_mismatch = False
        for position, (cell, column) in enumerate(
            zip(cells, columns, strict=False), start=1
        ):
            if not isinstance(cell, dict) or set(cell) != cell_keys:
                row_has_wrong_cell = True
                continue
            if (
                type(cell.get("columnIndex")) is not int
                or cell.get("columnIndex") != position
                or cell.get("rawHeader") != column.get("rawHeader")
            ):
                row_has_wrong_cell = True
            if position == part_position:
                if cell.get("value") != part_number or cell.get("valueType") != "text":
                    row_has_part_cell_mismatch = True
            else:
                value = cell.get("value")
                value_type = cell.get("valueType")
                if live_input:
                    if not isinstance(value, str) or value_type != (
                        "blank" if value == "" else
                        "formula" if value.startswith(("=", "+", "-", "@")) else "text"
                    ):
                        row_has_wrong_cell = True
                else:
                    if value != "" or value_type != "blank":
                        row_has_wrong_cell = True
                    if value != "" and value is not None:
                        row_has_leakage = True
        wrong_cell_count += int(row_has_wrong_cell)
        completed_input_leakage_count += int(row_has_leakage)
        part_cell_mismatch_count += int(row_has_part_cell_mismatch)

    dataset_hash_mismatch_count = 1
    if source_row_numbers and len(row_envelopes) == expected_rows:
        recomputed_dataset = _canonical_sha256(
            {"format": "ORDERED_CELLS_V1", "rows": row_envelopes}
        )
        dataset_hash_mismatch_count = int(
            recomputed_dataset != stored_dataset_sha256
        )
    decision_mismatch_count = int(
        (unmapped_field_count == 0 and decision != "SAFE_TO_SNAPSHOT")
        or (unmapped_field_count > 0 and decision != "REVIEW_REQUIRED")
    )

    verified = all(
        value == 0
        for value in (
            job_status_mismatch_count,
            part_number_metadata_mismatch_count,
            actual_duplicate_part_number_count,
            schema_structure_mismatch_count,
            column_definition_mismatch_count,
            schema_hash_mismatch_count,
            field_definition_mismatch_count,
            scope_structure_mismatch_count,
            source_row_scope_mismatch_count,
            part_number_mismatch_count,
            wrong_cell_count,
            completed_input_leakage_count,
            part_cell_mismatch_count,
            part_number_hash_mismatch_count,
            row_idempotency_mismatch_count,
            allowed_positions_mismatch_count,
            row_schema_hash_mismatch_count,
            dataset_hash_mismatch_count,
            decision_mismatch_count,
        )
    ) and (
        persisted_row_count == expected_rows
        and input_validated_count == expected_rows
        and persisted_field_count == expected_fields
    )
    return {
        "projectId": project_id,
        "snapshotId": snapshot_id,
        "verified": verified,
        "decision": decision,
        "expectedRowCount": expected_rows,
        "persistedRowCount": persisted_row_count,
        "inputValidatedCount": input_validated_count,
        "partNumberMismatchCount": part_number_mismatch_count,
        "wrongCellCount": wrong_cell_count,
        "rowsWithCompletedInputLeakage": completed_input_leakage_count,
        "partCellTypeOrValueMismatchCount": part_cell_mismatch_count,
        "partNumberHashMismatchCount": part_number_hash_mismatch_count,
        "actualDuplicatePartNumberCount": actual_duplicate_part_number_count,
        "partNumberMetadataMismatchCount": part_number_metadata_mismatch_count,
        "rowIdempotencyMismatchCount": row_idempotency_mismatch_count,
        "allowedFieldPositionMismatchCount": allowed_positions_mismatch_count,
        "rowSchemaHashMismatchCount": row_schema_hash_mismatch_count,
        "sourceRowScopeMismatchCount": source_row_scope_mismatch_count,
        "schemaStructureMismatchCount": schema_structure_mismatch_count,
        "columnDefinitionMismatchCount": column_definition_mismatch_count,
        "schemaHashMismatchCount": schema_hash_mismatch_count,
        "datasetHashMismatchCount": dataset_hash_mismatch_count,
        "fieldDefinitionMismatchCount": field_definition_mismatch_count,
        "scopeStructureMismatchCount": scope_structure_mismatch_count,
        "jobStatusMismatchCount": job_status_mismatch_count,
        "decisionMismatchCount": decision_mismatch_count,
        "expectedFieldCount": expected_fields,
        "persistedFieldCount": persisted_field_count,
        "yesFieldCount": yes_field_count,
        "serviceFieldCount": service_field_count,
        "unmappedFieldCount": unmapped_field_count,
        "partNumberValuesIncluded": False,
    }


def _persist_rule_set(cursor: psycopg.Cursor[Any], registry: dict[str, Any]) -> int:
    sources = registry["sources"]
    cursor.execute(
        """
        INSERT INTO rule_sets (
            version,
            rules_source_path,
            rules_sha256,
            selection_source_path,
            selection_sha256,
            payload
        )
        VALUES (%s, %s, %s, %s, %s, %s::jsonb)
        ON CONFLICT (rules_sha256, selection_sha256)
        DO NOTHING
        RETURNING id
        """,
        (
            registry["version"],
            sources["rules"]["path"],
            sources["rules"]["sha256"],
            sources["columnSelection"]["path"],
            sources["columnSelection"]["sha256"],
            _json(registry),
        ),
    )
    inserted = cursor.fetchone()
    if inserted is not None:
        return int(inserted[0])
    cursor.execute(
        """
        SELECT id
        FROM rule_sets
        WHERE rules_sha256 = %s AND selection_sha256 = %s
        """,
        (
            sources["rules"]["sha256"],
            sources["columnSelection"]["sha256"],
        ),
    )
    existing = cursor.fetchone()
    if existing is None:
        raise SnapshotPersistenceError("Effective rule set could not be persisted")
    return int(existing[0])


def _ensure_project(
    cursor: psycopg.Cursor[Any],
    plan: SnapshotPlan,
    rule_set_id: int,
) -> None:
    cursor.execute(
        "SELECT manufacturer, active_rule_set_id, rule_version, project_profile FROM projects WHERE id = %s",
        (plan.config.project_id,),
    )
    existing = cursor.fetchone()
    if existing is None:
        profile = {
            "historicalPilot": plan.config.import_mode == "HISTORICAL_PART_NUMBERS_ONLY",
            "referenceProjectId": plan.config.project_id,
            "inputDerivation": plan.config.import_mode,
            "completedValuesUsedAsInput": plan.config.import_mode == "LIVE_INPUT",
            "selectionStrategy": plan.config.selection_strategy,
        }
        cursor.execute(
            """
            INSERT INTO projects (
                id, name, manufacturer, project_profile,
                active_rule_set_id, rule_version,
                autonomous_final_writeback
            )
            VALUES (%s, %s, %s, %s::jsonb, %s, %s, false)
            """,
            (
                plan.config.project_id,
                plan.config.name,
                plan.config.manufacturer,
                _json(profile),
                rule_set_id,
                plan.mapping_version,
            ),
        )
        return
    if str(existing[0]) != plan.config.manufacturer:
        raise SnapshotPersistenceError(
            "Existing project manufacturer does not match snapshot config"
        )
    prior_profile = existing[3] if isinstance(existing[3], dict) else {}
    if bool(prior_profile.get("historicalPilot")) != (
        plan.config.import_mode == "HISTORICAL_PART_NUMBERS_ONLY"
    ):
        raise SnapshotPersistenceError(
            "Historical and customer-input modes cannot share one project"
        )
    # A legacy/nonhistorical project with no declared input derivation is not
    # a safe destination for customer cells. Require a matching live-input
    # profile rather than interpreting historicalPilot=false as permission.
    if plan.config.import_mode == "LIVE_INPUT" and prior_profile.get("inputDerivation") != "LIVE_INPUT":
        raise SnapshotPersistenceError(
            "Customer-input snapshots require an existing LIVE_INPUT project profile"
        )
    if existing[1] != rule_set_id or existing[2] != plan.mapping_version:
        cursor.execute(
            """
            UPDATE projects
            SET active_rule_set_id = %s,
                rule_version = %s,
                updated_at = now()
            WHERE id = %s
            """,
            (rule_set_id, plan.mapping_version, plan.config.project_id),
        )


def _existing_snapshot(
    cursor: psycopg.Cursor[Any],
    plan: SnapshotPlan,
) -> SnapshotPersistenceResult | None:
    cursor.execute(
        """
        SELECT snapshot.id, snapshot.import_job_run_id, snapshot.created_at,
               snapshot.imported_row_count
        FROM input_snapshots AS snapshot
        WHERE snapshot.idempotency_key = %s
        """,
        (plan.idempotency_key,),
    )
    existing = cursor.fetchone()
    if existing is None:
        return None
    snapshot_id = int(existing[0])
    imported_row_count = int(existing[3])
    integrity = _snapshot_integrity(cursor, snapshot_id)
    if imported_row_count != len(plan.rows) or not integrity["verified"]:
        raise SnapshotPersistenceError(
            "Existing snapshot failed strict schema or dataset verification"
        )
    created_at = existing[2]
    return SnapshotPersistenceResult(
        snapshot_id=snapshot_id,
        run_id=int(existing[1]),
        created_at=(
            created_at.isoformat()
            if isinstance(created_at, datetime)
            else str(created_at)
        ),
        idempotent_replay=True,
        inserted_row_count=0,
    )


def persist_snapshot(
    database_url: str,
    plan: SnapshotPlan,
    registry: dict[str, Any],
    *,
    archive_path: str,
    archive_byte_size: int,
    connection=None,
) -> SnapshotPersistenceResult:
    try:
        caller_owned = connection is not None
        with (nullcontext(connection) if caller_owned else psycopg.connect(database_url)) as connection:
            with connection.cursor() as cursor:
                if not caller_owned:
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (plan.config.project_id,),
                )
                if plan.source_kind == 'GOOGLE_SHEETS':
                    from product_mvp.inputs.prepared import validate_prepared_plan
                    validate_prepared_plan(cursor, plan, registry)
                elif (plan.source_kind, plan.source_hash_kind) != ('CSV', 'RAW_BYTES_V1'):
                    raise SnapshotPersistenceError('Unsupported snapshot source binding')
                rule_set_id = _persist_rule_set(cursor, registry)
                _ensure_project(cursor, plan, rule_set_id)
                existing = _existing_snapshot(cursor, plan)
                if existing is not None:
                    return existing

                safe_job_input = {
                    "projectId": plan.config.project_id,
                    "sourceKind": plan.source_kind,
                    "sourceSha256": plan.source_sha256,
                    "schemaSha256": plan.schema_sha256,
                    "datasetSha256": plan.dataset_sha256,
                    "selectedRowCount": len(plan.rows),
                    "partNumberValuesIncluded": False,
                }
                cursor.execute(
                    """
                    INSERT INTO job_runs (
                        project_id, job_type, idempotency_key, status,
                        max_attempts, input, started_at
                    )
                    VALUES (%s, 'INPUT_IMPORT', %s, 'RUNNING', 1, %s::jsonb, now())
                    RETURNING id
                    """,
                    (
                        plan.config.project_id,
                        plan.idempotency_key,
                        _json(safe_job_input),
                    ),
                )
                run_id = int(cursor.fetchone()[0])

                cursor.execute(
                    """
                    INSERT INTO input_snapshots (
                        project_id, import_job_run_id, rule_set_id,
                        source_kind, import_mode, source_locator,
                        source_hash_kind, source_sha256, dataset_sha256,
                        schema_sha256, mapping_version,
                        source_sheet_id, source_sheet_title, header_row,
                        scope, schema_payload, archive_path, archive_byte_size,
                        source_data_row_count, imported_row_count,
                        part_number_count, duplicate_part_number_count,
                        decision, issue_summary, idempotency_key,
                        source_modified
                    )
                    VALUES (
                        %s, %s, %s,
                        %s, %s, %s,
                        %s, %s, %s,
                        %s, %s,
                        %s, %s, %s,
                        %s::jsonb, %s::jsonb, %s, %s,
                        %s, %s,
                        %s, 0,
                        %s, %s::jsonb, %s,
                        false
                    )
                    RETURNING id, created_at
                    """,
                    (
                        plan.config.project_id,
                        run_id,
                        rule_set_id,
                        plan.source_kind,
                        plan.config.import_mode,
                        plan.source_locator or str(plan.resolved_source_path),
                        plan.source_hash_kind,
                        plan.source_sha256,
                        plan.dataset_sha256,
                        plan.schema_sha256,
                        plan.mapping_version,
                        plan.config.source_sheet_id,
                        plan.config.source_sheet_title,
                        plan.config.header_row,
                        _json(plan.scope_payload()),
                        _json(plan.schema_payload),
                        archive_path,
                        archive_byte_size,
                        plan.source_data_row_count,
                        len(plan.rows),
                        len(plan.rows),
                        plan.decision,
                        _json(plan.issue_summary),
                        plan.idempotency_key,
                    ),
                )
                inserted_snapshot = cursor.fetchone()
                snapshot_id = int(inserted_snapshot[0])
                created_at_value = inserted_snapshot[1]

                for column in plan.columns:
                    cursor.execute(
                        """
                        INSERT INTO project_fields (
                            project_id, input_snapshot_id,
                            sheet_id, header_row, column_index,
                            raw_header, canonical_field,
                            selection_mode, automation_mode,
                            can_read, can_propose, ai_write_allowed,
                            human_write_allowed, copy_on_snapshot,
                            promotion_requires_approval, requires_review,
                            can_write_after_approval, immutable, policy
                        )
                        VALUES (
                            %s, %s,
                            %s, %s, %s,
                            %s, %s,
                            %s, %s,
                            %s, %s, %s,
                            %s, %s,
                            %s, %s,
                            %s, %s, %s::jsonb
                        )
                        """,
                        (
                            plan.config.project_id,
                            snapshot_id,
                            plan.config.source_sheet_id,
                            plan.config.header_row,
                            column.column_index,
                            column.raw_header,
                            column.canonical_field,
                            column.selection_mode,
                            column.automation_mode,
                            column.can_read,
                            column.can_propose,
                            column.ai_write_allowed,
                            column.human_write_allowed,
                            column.copy_on_snapshot,
                            column.promotion_requires_approval,
                            column.requires_review,
                            column.can_write_after_approval,
                            column.immutable,
                            _json(column.policy),
                        ),
                    )

                for row in plan.rows:
                    part_number_sha256 = hashlib.sha256(
                        row.part_number.encode("utf-8")
                    ).hexdigest()
                    cursor.execute(
                        """
                        INSERT INTO product_rows (
                            project_id, input_snapshot_id,
                            source_sheet_id, source_row_number,
                            part_number, part_number_sha256,
                            schema_sha256, input_snapshot,
                            allowed_field_positions, idempotency_key
                        )
                        VALUES (
                            %s, %s,
                            %s, %s,
                            %s, %s,
                            %s, %s::jsonb,
                            %s::jsonb, %s
                        )
                        """,
                        (
                            plan.config.project_id,
                            snapshot_id,
                            plan.config.source_sheet_id,
                            row.source_row_number,
                            row.part_number,
                            part_number_sha256,
                            plan.schema_sha256,
                            _json(row.input_snapshot),
                            _json(list(row.allowed_field_positions)),
                            row.idempotency_key,
                        ),
                    )

                cursor.execute(
                    """
                    UPDATE product_rows
                    SET status = 'INPUT_VALIDATED',
                        status_reason = 'IMMUTABLE_INPUT_SNAPSHOT_VALIDATED',
                        updated_at = now()
                    WHERE input_snapshot_id = %s
                    """,
                    (snapshot_id,),
                )
                safe_job_output = {
                    "snapshotId": snapshot_id,
                    "decision": plan.decision,
                    "importedRowCount": len(plan.rows),
                    "columnCount": len(plan.columns),
                    "partNumberValuesIncluded": False,
                    "sourceModified": False,
                }
                cursor.execute(
                    """
                    UPDATE job_runs
                    SET status = 'SUCCEEDED',
                        output = %s::jsonb,
                        finished_at = now()
                    WHERE id = %s
                    """,
                    (_json(safe_job_output), run_id),
                )
    except SnapshotPersistenceError:
        raise
    except psycopg.Error as exc:
        raise SnapshotPersistenceError("Snapshot database transaction failed") from None

    return SnapshotPersistenceResult(
        snapshot_id=snapshot_id,
        run_id=run_id,
        created_at=(
            created_at_value.isoformat()
            if isinstance(created_at_value, datetime)
            else str(created_at_value)
        ),
        idempotent_replay=False,
        inserted_row_count=len(plan.rows),
    )


def latest_snapshot_summary(database_url: str, project_id: str) -> dict[str, Any] | None:
    try:
        with psycopg.connect(database_url, autocommit=True) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT id, import_job_run_id, decision, import_mode,
                           source_kind, source_sha256, dataset_sha256,
                           schema_sha256, mapping_version,
                           source_sheet_id, source_sheet_title, header_row,
                           source_data_row_count, imported_row_count,
                           part_number_count, duplicate_part_number_count,
                           jsonb_array_length(schema_payload -> 'columns'),
                           source_modified, created_at
                    FROM input_snapshots
                    WHERE project_id = %s
                    ORDER BY created_at DESC, id DESC
                    LIMIT 1
                    """,
                    (project_id,),
                )
                row = cursor.fetchone()
    except psycopg.Error:
        raise SnapshotPersistenceError("Snapshot status query failed") from None
    if row is None:
        return None
    created_at = row[18]
    return {
        "projectId": project_id,
        "snapshotId": int(row[0]),
        "runId": int(row[1]),
        "decision": row[2],
        "importMode": row[3],
        "sourceKind": row[4],
        "sourceSha256": row[5],
        "datasetSha256": row[6],
        "schemaSha256": row[7],
        "mappingVersion": row[8],
        "sheetId": int(row[9]),
        "sheetTitle": row[10],
        "headerRow": int(row[11]),
        "sourceDataRowCount": int(row[12]),
        "importedRowCount": int(row[13]),
        "partNumberCount": int(row[14]),
        "duplicatePartNumberCount": int(row[15]),
        "columnCount": int(row[16]),
        "sourceModified": bool(row[17]),
        "partNumberValuesIncluded": False,
        "originalWritebackEnabled": False,
        "createdAt": (
            created_at.isoformat()
            if isinstance(created_at, datetime)
            else str(created_at)
        ),
    }


def verify_latest_snapshot(database_url: str, project_id: str) -> dict[str, Any] | None:
    try:
        with psycopg.connect(database_url, autocommit=True) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT id
                    FROM input_snapshots
                    WHERE project_id = %s
                    ORDER BY created_at DESC, id DESC
                    LIMIT 1
                    """,
                    (project_id,),
                )
                snapshot = cursor.fetchone()
                if snapshot is None:
                    return None
                snapshot_id = int(snapshot[0])
                return _snapshot_integrity(cursor, snapshot_id)
    except psycopg.Error:
        raise SnapshotPersistenceError("Snapshot verification query failed") from None
