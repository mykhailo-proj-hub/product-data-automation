from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import tempfile
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from product_mvp.inputs.policy import (
    ColumnSelection,
    SchemaConflict,
    resolve_template_schema,
    sha256_file,
)


PART_NUMBER_HEADER = "Part #"
SCHEMA_FORMAT = "POSITIONAL_SCHEMA_V1"
ROW_FORMAT = "ORDERED_CELLS_V1"
SOURCE_HASH_KIND = "RAW_BYTES_V1"
MAX_CSV_BYTES = 100 * 1024 * 1024
MAX_COLUMNS = 1_000
MAX_DATA_ROWS = 100_000


class SnapshotError(RuntimeError):
    """Base exception for safe snapshot operations."""


class SnapshotValidationError(SnapshotError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        row_numbers: Iterable[int] = (),
        column_positions: Iterable[int] = (),
    ) -> None:
        super().__init__(message)
        self.code = code
        self.row_numbers = tuple(int(value) for value in row_numbers)
        self.column_positions = tuple(int(value) for value in column_positions)

    def public_issue(self) -> dict[str, object]:
        issue: dict[str, object] = {"code": self.code, "message": str(self)}
        if self.row_numbers:
            issue["rowNumbers"] = list(self.row_numbers)
        if self.column_positions:
            issue["columnPositions"] = list(self.column_positions)
        return issue


class SnapshotPersistenceError(SnapshotError):
    """Raised when an otherwise valid snapshot cannot be persisted safely."""


@dataclass(frozen=True, slots=True)
class SnapshotProjectConfig:
    project_id: str
    name: str
    manufacturer: str
    source_path: Path
    expected_source_sha256: str
    source_sheet_id: int
    source_sheet_title: str
    header_row: int
    import_mode: str
    pilot_row_limit: int
    selected_source_rows: tuple[int, ...]
    selection_strategy: str
    input_data_role: str = "HISTORICAL_REFERENCE_LABELS_ONLY"
    attribute_columns: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True, slots=True)
class SnapshotColumn:
    column_index: int
    raw_header: str
    canonical_field: str | None
    selection_mode: str
    automation_mode: str
    can_read: bool
    can_propose: bool
    ai_write_allowed: bool
    human_write_allowed: bool
    copy_on_snapshot: bool
    promotion_requires_approval: bool
    requires_review: bool
    can_write_after_approval: bool
    immutable: bool
    policy: dict[str, Any]

    def schema_payload(self) -> dict[str, object]:
        return {
            "columnIndex": self.column_index,
            "rawHeader": self.raw_header,
            "canonicalField": self.canonical_field,
            "selectionMode": self.selection_mode,
            "automationMode": self.automation_mode,
            "canPropose": self.can_propose,
            "aiWriteAllowed": self.ai_write_allowed,
            "humanWriteAllowed": self.human_write_allowed,
            "requiresReview": self.requires_review,
            "immutable": self.immutable,
        }


@dataclass(frozen=True, slots=True)
class SnapshotRow:
    source_row_number: int
    part_number: str
    input_snapshot: dict[str, Any]
    allowed_field_positions: tuple[int, ...]
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class SnapshotPlan:
    config: SnapshotProjectConfig
    resolved_source_path: Path
    source_sha256: str
    source_byte_size: int
    source_data_row_count: int
    headers: tuple[str, ...]
    columns: tuple[SnapshotColumn, ...]
    rows: tuple[SnapshotRow, ...]
    schema_payload: dict[str, Any]
    schema_sha256: str
    dataset_sha256: str
    mapping_version: str
    decision: str
    issue_summary: dict[str, Any]
    idempotency_key: str
    source_kind: str = "CSV"
    source_hash_kind: str = "RAW_BYTES_V1"
    source_locator: str | None = None

    @property
    def selected_source_rows(self) -> tuple[int, ...]:
        return tuple(row.source_row_number for row in self.rows)

    @property
    def part_number_column(self) -> int:
        for column in self.columns:
            if column.raw_header == PART_NUMBER_HEADER:
                return column.column_index
        raise AssertionError("Validated snapshot has no Part # column")

    @property
    def yes_count(self) -> int:
        return sum(column.selection_mode == "yes" for column in self.columns)

    @property
    def service_count(self) -> int:
        return sum(column.selection_mode == "service" for column in self.columns)

    @property
    def unmapped_count(self) -> int:
        return sum(column.selection_mode == "unmapped" for column in self.columns)

    def scope_payload(self) -> dict[str, object]:
        return {
            "sourceRowNumbers": list(self.selected_source_rows),
            "selectionStrategy": self.config.selection_strategy,
            "configuredPilotRowLimit": self.config.pilot_row_limit,
            "completedValuesUsedAsInput": self.config.import_mode == "LIVE_INPUT",
        }


def _canonical_json(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _sha256_json(value: object) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _required_text(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise SnapshotValidationError(
            "INVALID_PROJECT_CONFIG",
            f"Project config requires non-empty {key}",
        )
    return value.strip()


def load_snapshot_project_config(path: Path) -> SnapshotProjectConfig:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SnapshotValidationError(
            "INVALID_PROJECT_CONFIG",
            "Project config is not valid UTF-8 JSON",
        ) from exc
    if not isinstance(payload, dict):
        raise SnapshotValidationError(
            "INVALID_PROJECT_CONFIG",
            "Project config root must be a JSON object",
        )

    snapshot = payload.get("snapshot")
    if not isinstance(snapshot, dict):
        raise SnapshotValidationError(
            "INVALID_PROJECT_CONFIG",
            "Project config requires a snapshot object",
        )

    project_id = _required_text(payload, "project_id")
    if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", project_id) is None:
        raise SnapshotValidationError(
            "INVALID_PROJECT_CONFIG",
            "project_id must contain only letters, digits, underscore or hyphen",
        )

    expected_hash = _required_text(snapshot, "expectedSourceSha256").lower()
    if re.fullmatch(r"[0-9a-f]{64}", expected_hash) is None:
        raise SnapshotValidationError(
            "INVALID_PROJECT_CONFIG",
            "expectedSourceSha256 must be a lowercase SHA-256 value",
        )

    import_mode = _required_text(snapshot, "importMode")
    if import_mode not in {"HISTORICAL_PART_NUMBERS_ONLY", "LIVE_INPUT"}:
        raise SnapshotValidationError(
            "UNSAFE_IMPORT_MODE",
            "Unsupported CSV input mode",
        )
    input_data_role = str(snapshot.get("inputDataRole") or "").strip()
    learning = payload.get("supervisedLearning")
    if import_mode == "LIVE_INPUT":
        if input_data_role != "CUSTOMER_PROVIDED" or (
            isinstance(learning, dict)
            and learning.get("sourceRole") == "HISTORICAL_REFERENCE_LABELS_ONLY"
        ):
            raise SnapshotValidationError(
                "UNSAFE_LIVE_INPUT_ROLE",
                "LIVE_INPUT requires an explicit customer-provided source, not historical labels",
            )
    elif input_data_role not in {"", "HISTORICAL_REFERENCE_LABELS_ONLY"}:
        raise SnapshotValidationError(
            "UNSAFE_IMPORT_MODE",
            "Historical input cannot claim a customer-provided data role",
        )

    source_kind = _required_text(snapshot, "sourceKind")
    if source_kind != "CSV":
        raise SnapshotValidationError(
            "UNSUPPORTED_SOURCE_KIND",
            "This importer currently accepts only CSV sources",
        )

    try:
        header_row = int(snapshot.get("headerRow", 1))
        source_sheet_id = int(snapshot.get("sourceSheetId", 0))
        pilot_row_limit = int(snapshot.get("pilotRowLimit", 30))
    except (TypeError, ValueError) as exc:
        raise SnapshotValidationError(
            "INVALID_PROJECT_CONFIG",
            "Snapshot coordinates and limits must be integers",
        ) from exc
    if not 1 <= header_row <= 100:
        raise SnapshotValidationError(
            "INVALID_PROJECT_CONFIG",
            "headerRow must be between 1 and 100",
        )
    if not 1 <= pilot_row_limit <= 10_000:
        raise SnapshotValidationError(
            "INVALID_PROJECT_CONFIG",
            "pilotRowLimit must be between 1 and 10000",
        )

    raw_rows = snapshot.get("selectedSourceRows", [])
    if not isinstance(raw_rows, list):
        raise SnapshotValidationError(
            "INVALID_PROJECT_CONFIG",
            "selectedSourceRows must be an array of row numbers",
        )
    try:
        selected_source_rows = tuple(int(value) for value in raw_rows)
    except (TypeError, ValueError) as exc:
        raise SnapshotValidationError(
            "INVALID_PROJECT_CONFIG",
            "selectedSourceRows must contain integers",
        ) from exc
    if len(set(selected_source_rows)) != len(selected_source_rows):
        raise SnapshotValidationError(
            "INVALID_PROJECT_CONFIG",
            "selectedSourceRows contains duplicate row numbers",
        )
    if any(value <= header_row for value in selected_source_rows):
        raise SnapshotValidationError(
            "INVALID_PROJECT_CONFIG",
            "Every selected source row must be below the header row",
        )
    if selected_source_rows and len(selected_source_rows) != pilot_row_limit:
        raise SnapshotValidationError(
            "INVALID_PROJECT_CONFIG",
            "selectedSourceRows count must equal pilotRowLimit",
        )

    raw_attribute_columns = snapshot.get('attributeColumns', [])
    if not isinstance(raw_attribute_columns, list):
        raise SnapshotValidationError('INVALID_PROJECT_CONFIG', 'attributeColumns must be a positional mapping array')
    from product_mvp.fields.variants.policy import AttributeColumnMapping
    try:
        attribute_columns = tuple(AttributeColumnMapping.model_validate(a).model_dump(by_alias=True, mode='json')
                                  for a in raw_attribute_columns)
    except (ValueError, TypeError) as exc:
        raise SnapshotValidationError('INVALID_PROJECT_CONFIG', 'Invalid positional intake Attr mapping') from exc

    return SnapshotProjectConfig(
        project_id=project_id,
        name=_required_text(payload, "name"),
        manufacturer=_required_text(payload, "manufacturer"),
        source_path=Path(_required_text(snapshot, "sourcePath")),
        expected_source_sha256=expected_hash,
        source_sheet_id=source_sheet_id,
        source_sheet_title=str(snapshot.get("sourceSheetTitle") or "CSV"),
        header_row=header_row,
        import_mode=import_mode,
        pilot_row_limit=pilot_row_limit,
        selected_source_rows=selected_source_rows,
        selection_strategy=str(
            snapshot.get("selectionStrategy") or "first_nonempty_part_rows_v1"
        ),
        input_data_role=input_data_role or "HISTORICAL_REFERENCE_LABELS_ONLY",
        attribute_columns=attribute_columns,
    )


def _resolve_source_path(source_path: Path, allowed_root: Path) -> Path:
    try:
        resolved_root = allowed_root.resolve(strict=True)
        resolved_source = source_path.resolve(strict=True)
    except OSError as exc:
        raise SnapshotValidationError(
            "SOURCE_NOT_FOUND",
            "Configured CSV source is not available",
        ) from exc
    if not resolved_source.is_relative_to(resolved_root):
        raise SnapshotValidationError(
            "SOURCE_OUTSIDE_ALLOWED_ROOT",
            "Configured CSV source is outside the allowed historical root",
        )
    if not resolved_source.is_file() or resolved_source.suffix.casefold() != ".csv":
        raise SnapshotValidationError(
            "INVALID_SOURCE_FILE",
            "Configured source must be a CSV file",
        )
    if resolved_source.stat().st_size > MAX_CSV_BYTES:
        raise SnapshotValidationError(
            "SOURCE_TOO_LARGE",
            "CSV source exceeds the 100 MB safety limit",
        )
    return resolved_source


def _read_csv_records(
    source_path: Path,
    *,
    header_row: int,
    intake_attributes: Iterable[Any] = (),
) -> tuple[tuple[str, ...], list[tuple[int, tuple[str, ...]]]]:
    try:
        with source_path.open("r", encoding="utf-8-sig", newline="") as stream:
            records = [tuple(row) for row in csv.reader(stream, strict=True)]
    except UnicodeDecodeError as exc:
        raise SnapshotValidationError(
            "UNSUPPORTED_SOURCE_ENCODING",
            "CSV source must be UTF-8 or UTF-8 with BOM",
        ) from exc
    except csv.Error as exc:
        raise SnapshotValidationError(
            "INVALID_CSV",
            "CSV source cannot be parsed safely",
        ) from exc

    if len(records) < header_row:
        raise SnapshotValidationError("MISSING_HEADER", "Configured header row is absent")
    headers = records[header_row - 1]
    if not headers:
        raise SnapshotValidationError("MISSING_HEADER", "CSV header row is empty")
    if len(headers) > MAX_COLUMNS:
        raise SnapshotValidationError(
            "TOO_MANY_COLUMNS",
            f"CSV contains more than {MAX_COLUMNS} columns",
        )
    blank_positions = [index for index, value in enumerate(headers, start=1) if value == ""]
    if blank_positions:
        raise SnapshotValidationError(
            "BLANK_HEADER",
            "CSV contains blank header cells",
            column_positions=blank_positions,
        )
    duplicate_positions: list[int] = []
    seen_headers: dict[str, int] = {}
    for index, header in enumerate(headers, start=1):
        previous = seen_headers.setdefault(header, index)
        if previous != index:
            duplicate_positions.extend((previous, index))
    from product_mvp.fields.variants.policy import AttributeColumnMapping
    try:
        mappings = [AttributeColumnMapping.model_validate(a) for a in intake_attributes]
        approved_positions = {a.column_index for a in mappings if a.column_index <= len(headers)
                              and headers[a.column_index - 1] == a.raw_header}
        if len(approved_positions) != len(mappings):
            raise ValueError('Invalid intake mapping positions')
    except (ValueError, TypeError) as exc:
        raise SnapshotValidationError('SCHEMA_CONFLICT', 'Invalid positional intake mapping') from exc
    if set(duplicate_positions) - approved_positions:
        raise SnapshotValidationError(
            "DUPLICATE_HEADER",
            "CSV contains duplicate headers and cannot be represented losslessly",
            column_positions=sorted(set(duplicate_positions)),
        )

    data_records = [
        (row_number, row)
        for row_number, row in enumerate(records[header_row:], start=header_row + 1)
    ]
    while data_records and all(value == "" for value in data_records[-1][1]):
        data_records.pop()
    if len(data_records) > MAX_DATA_ROWS:
        raise SnapshotValidationError(
            "TOO_MANY_ROWS",
            f"CSV contains more than {MAX_DATA_ROWS} data rows",
        )

    for row_number, row in data_records:
        if len(row) != len(headers):
            raise SnapshotValidationError(
                "INCONSISTENT_ROW_WIDTH",
                "CSV data row width does not match the header",
                row_numbers=(row_number,),
            )
        if all(value == "" for value in row):
            raise SnapshotValidationError(
                "EMPTY_DATA_ROW",
                "Empty rows inside the data region require manual confirmation",
                row_numbers=(row_number,),
            )
    if not data_records:
        raise SnapshotValidationError("NO_DATA_ROWS", "CSV contains no data rows")
    return headers, data_records


def _validate_part_numbers(
    records: list[tuple[int, tuple[str, ...]]],
    *,
    part_index: int,
) -> None:
    seen: dict[str, int] = {}
    for row_number, values in records:
        part_number = values[part_index]
        if part_number == "" or part_number.isspace():
            raise SnapshotValidationError(
                "BLANK_PART_NUMBER",
                "Every non-empty data row must contain Part #",
                row_numbers=(row_number,),
            )
        if part_number != part_number.strip():
            raise SnapshotValidationError(
                "PART_NUMBER_WHITESPACE",
                "Part # with leading or trailing whitespace requires review",
                row_numbers=(row_number,),
            )
        if part_number.startswith("="):
            raise SnapshotValidationError(
                "PART_NUMBER_FORMULA",
                "Formula-like Part # values are not allowed in a CSV snapshot",
                row_numbers=(row_number,),
            )
        if any(unicodedata.category(character) in {"Cc", "Cs"} for character in part_number):
            raise SnapshotValidationError(
                "PART_NUMBER_CONTROL_CHARACTER",
                "Part # contains a control character",
                row_numbers=(row_number,),
            )
        previous = seen.get(part_number)
        if previous is not None:
            raise SnapshotValidationError(
                "DUPLICATE_PART_NUMBER",
                "Exact duplicate Part # values block the whole snapshot",
                row_numbers=(previous, row_number),
            )
        seen[part_number] = row_number


def _unmapped_policy() -> dict[str, Any]:
    return {
        "automation": "UNMAPPED",
        "effective_action": "UNMAPPED_HOLD",
        "can_read": True,
        "can_propose": False,
        "ai_write_allowed": False,
        "human_write_allowed": False,
        "copy_on_snapshot": True,
        "promotion_requires_approval": True,
        "requires_review": True,
        "can_write_after_approval": False,
        "immutable": True,
        "unresolvedPolicyKeys": [],
    }


def _resolve_columns(
    headers: tuple[str, ...],
    *,
    selections: Iterable[ColumnSelection],
    registry: dict[str, Any],
    intake_attributes: Iterable[Any] = (),
) -> tuple[SnapshotColumn, ...]:
    from product_mvp.inputs.contract import field_contract

    try:
        resolved = resolve_template_schema(headers, selections, intake_attributes=intake_attributes)
    except (SchemaConflict, ValueError, TypeError) as exc:
        raise SnapshotValidationError(
            "SCHEMA_CONFLICT",
            "Template headers require manual mapping before snapshot",
        ) from exc

    policies = {
        str(item["columnName"]): item
        for item in registry.get("policies", [])
        if isinstance(item, dict) and item.get("columnName")
    }
    columns: list[SnapshotColumn] = []
    for item in resolved:
        canonical = item["canonicalField"]
        policy = dict(policies.get(str(canonical), _unmapped_policy()))
        selection_mode = str(item["selected"])
        columns.append(
            SnapshotColumn(
                column_index=int(item["columnIndex"]),
                raw_header=str(item["rawHeader"]),
                canonical_field=str(canonical) if canonical is not None else None,
                selection_mode=selection_mode,
                automation_mode=str(policy.get("automation", "UNMAPPED")),
                can_read=bool(policy.get("can_read", True)),
                can_propose=bool(policy.get("can_propose", False)),
                ai_write_allowed=bool(policy.get("ai_write_allowed", False)),
                human_write_allowed=bool(policy.get("human_write_allowed", False)),
                copy_on_snapshot=bool(policy.get("copy_on_snapshot", True)),
                promotion_requires_approval=bool(
                    policy.get("promotion_requires_approval", True)
                ),
                requires_review=bool(policy.get("requires_review", True)),
                can_write_after_approval=bool(
                    policy.get("can_write_after_approval", False)
                ),
                immutable=bool(policy.get("immutable", True)),
                policy={
                    "fieldContract": field_contract(policy),
                    "effectiveAction": policy.get("effective_action", "UNMAPPED_HOLD"),
                    "unresolvedPolicyKeys": list(
                        policy.get("unresolvedPolicyKeys", [])
                    ),
                    **({'intakeAttributeMapping': item['intakeAttributeMapping'],
                        'mappingAuthorization': 'INTAKE_ONLY_NO_WRITE_PERMISSION'} if 'intakeAttributeMapping' in item else {}),
                },
            )
        )
    return tuple(columns)


def build_csv_snapshot_plan(
    config: SnapshotProjectConfig,
    *,
    allowed_source_root: Path,
    selections: Iterable[ColumnSelection],
    registry: dict[str, Any],
    row_limit: int | None = None,
) -> SnapshotPlan:
    if config.import_mode == "LIVE_INPUT" and config.input_data_role != "CUSTOMER_PROVIDED":
        raise SnapshotValidationError("UNSAFE_LIVE_INPUT_ROLE", "Customer source role is required")
    source_path = _resolve_source_path(config.source_path, allowed_source_root)
    source_byte_size = source_path.stat().st_size
    source_sha256 = sha256_file(source_path)
    if source_sha256 != config.expected_source_sha256:
        raise SnapshotValidationError(
            "SOURCE_HASH_MISMATCH",
            "CSV source does not match the approved P025 reference hash",
        )

    headers, data_records = _read_csv_records(
        source_path,
        header_row=config.header_row,
        intake_attributes=config.attribute_columns,
    )
    if sha256_file(source_path) != source_sha256:
        raise SnapshotValidationError(
            "SOURCE_CHANGED_DURING_READ",
            "CSV source changed while it was being validated",
        )

    part_positions = [
        index for index, header in enumerate(headers) if header == PART_NUMBER_HEADER
    ]
    if len(part_positions) != 1:
        raise SnapshotValidationError(
            "PART_NUMBER_COLUMN_NOT_EXACT",
            "CSV must contain exactly one case-sensitive Part # header",
            column_positions=(position + 1 for position in part_positions),
        )
    part_index = part_positions[0]
    _validate_part_numbers(data_records, part_index=part_index)

    columns = _resolve_columns(headers, selections=selections, registry=registry, intake_attributes=config.attribute_columns)
    part_column = columns[part_index]
    if part_column.canonical_field != PART_NUMBER_HEADER:
        raise SnapshotValidationError(
            "PART_NUMBER_MAPPING_UNSAFE",
            "Exact Part # header did not resolve to the immutable Part # policy",
            column_positions=(part_index + 1,),
        )

    effective_limit = row_limit if row_limit is not None else config.pilot_row_limit
    if not 1 <= effective_limit <= config.pilot_row_limit:
        raise SnapshotValidationError(
            "INVALID_ROW_LIMIT",
            "row_limit must be positive and cannot exceed the approved pilot limit",
        )
    records_by_number = {row_number: values for row_number, values in data_records}
    if config.selected_source_rows:
        selected_numbers = config.selected_source_rows[:effective_limit]
        missing_rows = [
            row_number for row_number in selected_numbers if row_number not in records_by_number
        ]
        if missing_rows:
            raise SnapshotValidationError(
                "SELECTED_ROW_NOT_FOUND",
                "Configured pilot row is absent from the CSV source",
                row_numbers=missing_rows,
            )
    else:
        selected_numbers = tuple(
            row_number for row_number, _ in data_records[:effective_limit]
        )
    if len(selected_numbers) != effective_limit:
        raise SnapshotValidationError(
            "INSUFFICIENT_SOURCE_ROWS",
            "CSV does not contain enough validated rows for the pilot",
        )

    schema_payload: dict[str, Any] = {
        "format": SCHEMA_FORMAT,
        "sourceSheetId": config.source_sheet_id,
        "sourceSheetTitle": config.source_sheet_title,
        "headerRow": config.header_row,
        "mappingVersion": str(registry["version"]),
        "columns": [column.schema_payload() for column in columns],
    }
    schema_sha256 = _sha256_json(schema_payload)
    allowed_positions = tuple(
        column.column_index
        for column in columns
        if column.selection_mode == "yes" and column.raw_header != PART_NUMBER_HEADER
    )

    row_envelopes: list[dict[str, Any]] = []
    pending_rows: list[tuple[int, str, dict[str, Any]]] = []
    for source_row_number in selected_numbers:
        values = records_by_number[source_row_number]
        part_number = values[part_index]
        cells = []
        for index, header in enumerate(headers, start=1):
            value = (values[index - 1] if config.import_mode == "LIVE_INPUT"
                     else part_number if index - 1 == part_index else "")
            value_type = ("text" if index - 1 == part_index else "blank" if value == "" else
                          "formula" if value.startswith(("=", "+", "-", "@")) else "text")
            cells.append({"columnIndex": index, "rawHeader": header,
                          "value": value, "valueType": value_type})
        input_snapshot = {
            PART_NUMBER_HEADER: part_number,
            "format": ROW_FORMAT,
            "cells": cells,
        }
        envelope = {
            "sourceRowNumber": source_row_number,
            "inputSnapshot": input_snapshot,
        }
        row_envelopes.append(envelope)
        pending_rows.append((source_row_number, part_number, input_snapshot))

    dataset_sha256 = _sha256_json(
        {"format": ROW_FORMAT, "rows": row_envelopes}
    )
    unmapped_positions = [
        column.column_index for column in columns if column.selection_mode == "unmapped"
    ]
    decision = "REVIEW_REQUIRED" if unmapped_positions else "SAFE_TO_SNAPSHOT"
    issue_summary: dict[str, Any] = {
        "codes": ["UNMAPPED_COLUMNS"] if unmapped_positions else [],
        "unmappedColumnPositions": unmapped_positions,
    }
    scope = {
        "sourceRowNumbers": list(selected_numbers),
        "selectionStrategy": config.selection_strategy,
        "completedValuesUsedAsInput": config.import_mode == "LIVE_INPUT",
    }
    idempotency_key = _sha256_json(
        {
            "format": "INPUT_SNAPSHOT_IDEMPOTENCY_V1",
            "projectId": config.project_id,
            "sourceKind": "CSV",
            "sourceSha256": source_sha256,
            "sourceSheetId": config.source_sheet_id,
            "headerRow": config.header_row,
            "importMode": config.import_mode,
            "mappingVersion": registry["version"],
            "schemaSha256": schema_sha256,
            "datasetSha256": dataset_sha256,
            "scope": scope,
        }
    )
    rows = tuple(
        SnapshotRow(
            source_row_number=source_row_number,
            part_number=part_number,
            input_snapshot=input_snapshot,
            allowed_field_positions=allowed_positions,
            idempotency_key=_sha256_json(
                {
                    "format": "INPUT_ROW_IDEMPOTENCY_V1",
                    "snapshotKey": idempotency_key,
                    "sourceRowNumber": source_row_number,
                    "partNumberSha256": hashlib.sha256(
                        part_number.encode("utf-8")
                    ).hexdigest(),
                }
            ),
        )
        for source_row_number, part_number, input_snapshot in pending_rows
    )
    return SnapshotPlan(
        config=config,
        resolved_source_path=source_path,
        source_sha256=source_sha256,
        source_byte_size=source_byte_size,
        source_data_row_count=len(data_records),
        headers=headers,
        columns=columns,
        rows=rows,
        schema_payload=schema_payload,
        schema_sha256=schema_sha256,
        dataset_sha256=dataset_sha256,
        mapping_version=str(registry["version"]),
        decision=decision,
        issue_summary=issue_summary,
        idempotency_key=idempotency_key,
    )


def archive_source(plan: SnapshotPlan, benchmark_root: Path) -> tuple[str, int]:
    benchmark_root.mkdir(parents=True, exist_ok=True)
    archive_directory = benchmark_root / "input_snapshots"
    archive_directory.mkdir(parents=True, exist_ok=True)
    relative_path = Path("input_snapshots") / f"{plan.source_sha256}.csv"
    destination = benchmark_root / relative_path
    source = plan.resolved_source_path

    if destination.exists():
        if not destination.is_file() or sha256_file(destination) != plan.source_sha256:
            raise SnapshotPersistenceError("Existing benchmark archive failed hash verification")
    else:
        temporary: Path | None = None
        try:
            descriptor, temporary_name = tempfile.mkstemp(
                prefix=f".{plan.source_sha256}.",
                suffix=".tmp",
                dir=archive_directory,
            )
            temporary = Path(temporary_name)
            with source.open("rb") as input_stream, os.fdopen(
                descriptor, "wb"
            ) as output_stream:
                for chunk in iter(lambda: input_stream.read(1024 * 1024), b""):
                    output_stream.write(chunk)
                output_stream.flush()
                os.fsync(output_stream.fileno())
            if sha256_file(temporary) != plan.source_sha256:
                raise SnapshotPersistenceError(
                    "Benchmark archive temporary copy failed hash verification"
                )
            try:
                os.link(temporary, destination)
            except FileExistsError:
                # Another importer atomically published the same content first.
                pass
        except SnapshotPersistenceError:
            raise
        except Exception as exc:
            raise SnapshotPersistenceError("Benchmark archive could not be created") from exc
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        if not destination.is_file() or sha256_file(destination) != plan.source_sha256:
            raise SnapshotPersistenceError("Benchmark archive hash verification failed")

    if sha256_file(source) != plan.source_sha256:
        raise SnapshotPersistenceError("Source changed during benchmark archiving")
    return relative_path.as_posix(), destination.stat().st_size


def default_snapshot_report_path(storage_root: Path, plan: SnapshotPlan) -> Path:
    return (
        storage_root
        / "config"
        / "input_snapshots"
        / f"{plan.config.project_id}_{plan.idempotency_key[:16]}.json"
    )


def build_public_report(
    plan: SnapshotPlan,
    *,
    snapshot_id: int,
    run_id: int,
    created_at: str,
    archive_path: str,
) -> dict[str, Any]:
    return {
        "inspectionVersion": "input-snapshot-v1",
        "projectId": plan.config.project_id,
        "manufacturer": plan.config.manufacturer,
        "decision": plan.decision,
        "snapshotId": snapshot_id,
        "runId": run_id,
        "createdAt": created_at,
        "source": {
            "kind": "CSV",
            "fileName": plan.config.source_path.name,
            "sha256": plan.source_sha256,
            "byteSize": plan.source_byte_size,
            "sourceDataRowCount": plan.source_data_row_count,
            "sourceModified": False,
        },
        "snapshot": {
            "importMode": plan.config.import_mode,
            "selectedRowCount": len(plan.rows),
            "selectedSourceRows": list(plan.selected_source_rows),
            "selectionStrategy": plan.config.selection_strategy,
            "datasetSha256": plan.dataset_sha256,
            "schemaSha256": plan.schema_sha256,
            "mappingVersion": plan.mapping_version,
            "archivePath": archive_path,
        },
        "schema": {
            "sheetId": plan.config.source_sheet_id,
            "sheetTitle": plan.config.source_sheet_title,
            "headerRow": plan.config.header_row,
            "columnCount": len(plan.columns),
            "partNumberColumn": plan.part_number_column,
            "yesCount": plan.yes_count,
            "serviceCount": plan.service_count,
            "unmappedCount": plan.unmapped_count,
        },
        "issues": plan.issue_summary,
        "safety": {
            "partNumberValuesIncludedInReport": False,
            "completedValuesUsedAsInput": plan.config.import_mode == "LIVE_INPUT",
            "benchmarkIsolatedFromRuntimeWorker": True,
            "inputRowsImmutable": True,
            "sourceModified": False,
            "originalWritebackEnabled": False,
        },
    }


def write_snapshot_report(path: Path, report: dict[str, Any]) -> None:
    serialized = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        try:
            existing = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise SnapshotPersistenceError("Existing snapshot report cannot be read") from exc
        if existing != serialized:
            raise SnapshotPersistenceError(
                "Immutable snapshot report already exists with different content"
            )
        return
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(serialized, encoding="utf-8")
    try:
        temporary.replace(path)
    except OSError:
        temporary.unlink(missing_ok=True)
        raise
