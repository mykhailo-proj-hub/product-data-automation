from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from typing import Any, Iterable, Mapping, Sequence

from product_mvp.inputs.contracts import ColumnSelection, SchemaConflict
from product_mvp.inputs.headers import HeaderMatch, HeaderResolver, normalize_header


SAFE_DECISION = "SAFE_TO_SNAPSHOT"
REVIEW_DECISION = "REVIEW_REQUIRED"
BLOCKED_DECISION = "BLOCKED"


@dataclass(frozen=True, slots=True)
class GridCell:
    """The small, loss-aware subset of a Google Sheets cell needed for intake."""

    formatted_value: str = ""
    entered_type: str = "blank"
    entered_value: str | int | float | bool | None = None
    formula: str | None = None
    has_data_validation: bool = False

    @property
    def has_content(self) -> bool:
        return bool(
            self.formula is not None
            or self.entered_type != "blank"
            or self.formatted_value != ""
            or self.has_data_validation
        )

    @property
    def has_value(self) -> bool:
        """Cell data only; formatting/validation must never become a product value."""

        return bool(
            self.formula is not None
            or self.entered_type != "blank"
            or self.formatted_value != ""
        )

    @property
    def display_text(self) -> str:
        if self.formatted_value != "":
            return self.formatted_value
        if self.entered_value is None:
            return ""
        return str(self.entered_value)


def column_letter(column_index: int) -> str:
    if column_index < 1:
        raise ValueError("column_index must be positive")
    result = ""
    current = column_index
    while current:
        current, remainder = divmod(current - 1, 26)
        result = chr(65 + remainder) + result
    return result


def _pad_row(row: Sequence[GridCell], width: int) -> list[GridCell]:
    return [*row[:width], *(GridCell() for _ in range(max(0, width - len(row))))]


def _candidate_for_row(
    row_number: int,
    row: Sequence[GridCell],
    following_rows: Sequence[Sequence[GridCell]],
    resolver: HeaderResolver,
) -> dict[str, Any]:
    width = len(row)
    mappings: list[dict[str, Any]] = []
    canonical_positions: dict[str, list[int]] = {}
    recognized = yes_count = service_count = 0
    part_positions: list[int] = []
    unknown_count = 0

    for index, cell in enumerate(row, start=1):
        raw_header = cell.display_text
        if not normalize_header(raw_header):
            continue
        match = resolver.resolve(raw_header)
        if match is None:
            unknown_count += 1
            continue
        recognized += 1
        yes_count += match.selection_mode == "yes"
        service_count += match.selection_mode == "service"
        canonical_positions.setdefault(match.canonical_field, []).append(index)
        if match.canonical_field == "Part #":
            part_positions.append(index)
        mappings.append(
            {
                "columnIndex": index,
                "rawHeader": raw_header,
                "canonicalField": match.canonical_field,
                "selectionMode": match.selection_mode,
                "matchKind": match.match_kind,
            }
        )

    collisions = {
        field: positions
        for field, positions in canonical_positions.items()
        if len(positions) > 1
    }
    part_has_sample = False
    if len(part_positions) == 1:
        part_index = part_positions[0] - 1
        part_has_sample = any(
            part_index < len(data_row) and data_row[part_index].has_value
            for data_row in following_rows
        )

    viable = (
        len(part_positions) == 1
        and recognized >= 2
        and not collisions
    )
    score = (
        recognized * 100
        + yes_count * 20
        + service_count * 5
        + (50 if part_has_sample else 0)
        - unknown_count
    )
    return {
        "rowNumber": row_number,
        "width": width,
        "recognizedCount": recognized,
        "yesCount": yes_count,
        "serviceCount": service_count,
        "unknownCount": unknown_count,
        "partNumberPositions": part_positions,
        "partNumberHasSample": part_has_sample,
        "collisions": collisions,
        "score": score,
        "viable": viable,
        "mappings": mappings,
    }


def _schema_sha256(
    *,
    sheet_id: int,
    header_row: int,
    columns: Sequence[Mapping[str, Any]],
    mapping_version: str,
) -> str:
    payload = {
        "sheetId": sheet_id,
        "headerRow": header_row,
        "mappingVersion": mapping_version,
        "columns": [
            {
                "columnIndex": column["columnIndex"],
                "rawHeader": column["rawHeader"],
                "canonicalField": column["canonicalField"],
                "selectionMode": column["selectionMode"],
            }
            for column in columns
        ],
    }
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def inspect_sheet_grid(
    *,
    sheet_id: int,
    sheet_title: str,
    rows: Sequence[Sequence[GridCell]],
    selections: Iterable[ColumnSelection],
    mapping_version: str,
    max_header_rows: int = 30,
    sample_data_rows: int = 10,
    project_mappings: Mapping[str, str] | None = None,
    selected_header_row: int | None = None,
) -> dict[str, Any]:
    """Inspect a bounded top-of-sheet grid without changing any cell."""

    resolver = HeaderResolver(selections, project_mappings=project_mappings)
    grid_width = max((len(row) for row in rows), default=0)
    normalized_rows = [_pad_row(row, grid_width) for row in rows]
    if selected_header_row is not None and selected_header_row < 1:
        raise ValueError("selected_header_row must be positive")
    if selected_header_row is not None:
        candidate_indexes = [selected_header_row - 1]
    else:
        candidate_indexes = list(range(min(max_header_rows, len(normalized_rows))))
    candidates: list[dict[str, Any]] = []
    for row_index in candidate_indexes:
        if row_index >= len(normalized_rows):
            continue
        row = normalized_rows[row_index]
        following = normalized_rows[
            row_index + 1 : row_index + 1 + sample_data_rows
        ]
        candidate = _candidate_for_row(
            row_index + 1, row, following, resolver
        )
        if candidate["partNumberPositions"]:
            candidates.append(candidate)

    public_candidates = [
        {key: value for key, value in candidate.items() if key != "mappings"}
        for candidate in candidates
    ]
    viable = sorted(
        (candidate for candidate in candidates if candidate["viable"]),
        key=lambda item: (-item["score"], item["rowNumber"]),
    )
    if not viable:
        invalid_issues: list[dict[str, Any]] = []
        if candidates:
            best = max(candidates, key=lambda item: item["score"])
            for field, positions in best["collisions"].items():
                invalid_issues.append(
                    {
                        "code": "CANONICAL_COLUMN_COLLISION",
                        "severity": "BLOCKER",
                        "canonicalField": field,
                        "columnIndexes": positions,
                    }
                )
            if len(best["partNumberPositions"]) > 1:
                invalid_issues.append(
                    {
                        "code": "MULTIPLE_PART_NUMBER_COLUMNS",
                        "severity": "BLOCKER",
                        "columnIndexes": best["partNumberPositions"],
                    }
                )
            if best["recognizedCount"] < 2:
                invalid_issues.append(
                    {
                        "code": "HEADER_HAS_TOO_FEW_RECOGNIZED_FIELDS",
                        "severity": "BLOCKER",
                    }
                )
        if not invalid_issues:
            issue_code = (
                "CONFIGURED_HEADER_ROW_INVALID"
                if selected_header_row is not None
                else (
                    "INVALID_PART_NUMBER_HEADER"
                    if candidates
                    else "PART_NUMBER_HEADER_NOT_FOUND"
                )
            )
            invalid_issues.append({"code": issue_code, "severity": "BLOCKER"})
        return {
            "sheetId": sheet_id,
            "sheetTitle": sheet_title,
            "decision": BLOCKED_DECISION,
            "headerRow": None,
            "schemaSha256": None,
            "partNumberColumn": None,
            "columns": [],
            "issues": invalid_issues,
            "headerCandidates": public_candidates,
        }

    chosen = viable[0]
    conflicting_invalid = [
        candidate
        for candidate in candidates
        if not candidate["viable"]
        and (
            bool(candidate["collisions"])
            or len(candidate["partNumberPositions"]) > 1
        )
        and candidate["score"] >= chosen["score"] - 200
    ]
    if conflicting_invalid:
        return {
            "sheetId": sheet_id,
            "sheetTitle": sheet_title,
            "decision": BLOCKED_DECISION,
            "headerRow": None,
            "schemaSha256": None,
            "partNumberColumn": None,
            "columns": [],
            "issues": [
                {
                    "code": "CONFLICTING_HEADER_CANDIDATE",
                    "severity": "BLOCKER",
                    "rowNumbers": [
                        candidate["rowNumber"]
                        for candidate in conflicting_invalid
                    ],
                }
            ],
            "headerCandidates": public_candidates,
        }

    if len(viable) > 1 and viable[0]["score"] - viable[1]["score"] < 200:
        return {
            "sheetId": sheet_id,
            "sheetTitle": sheet_title,
            "decision": BLOCKED_DECISION,
            "headerRow": None,
            "schemaSha256": None,
            "partNumberColumn": None,
            "columns": [],
            "issues": [{"code": "AMBIGUOUS_HEADER_ROW", "severity": "BLOCKER"}],
            "headerCandidates": public_candidates,
        }

    header_index = chosen["rowNumber"] - 1
    header = list(normalized_rows[header_index])
    relevant_rows = normalized_rows[
        header_index : header_index + 1 + sample_data_rows
    ]
    last_nonempty = max(
        (index for index, cell in enumerate(header, start=1) if cell.has_content),
        default=0,
    )
    last_sample_content = max(
        (
            index
            for row in relevant_rows
            for index, cell in enumerate(row, start=1)
            if cell.has_content
        ),
        default=0,
    )
    width = max(last_nonempty, last_sample_content)
    header = _pad_row(header, width)
    sample_rows = [
        _pad_row(row, width)
        for row in normalized_rows[
            header_index + 1 : header_index + 1 + sample_data_rows
        ]
    ]

    columns: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    canonical_positions: dict[str, list[int]] = {}
    part_column: int | None = None

    for index, cell in enumerate(header, start=1):
        raw_header = cell.display_text
        match = resolver.resolve(raw_header)
        has_sample_data = any(row[index - 1].has_content for row in sample_rows)
        if not normalize_header(raw_header):
            if has_sample_data:
                issues.append(
                    {
                        "code": "DATA_UNDER_BLANK_HEADER",
                        "severity": "BLOCKER",
                        "columnIndex": index,
                    }
                )
            columns.append(
                {
                    "columnIndex": index,
                    "a1Column": column_letter(index),
                    "rawHeader": raw_header,
                    "canonicalField": None,
                    "selectionMode": "unmapped",
                    "matchKind": "blank",
                    "hasSampleData": has_sample_data,
                    "suggestions": [],
                }
            )
            continue

        if cell.formula is not None:
            issues.append(
                {
                    "code": "FORMULA_HEADER",
                    "severity": "BLOCKER",
                    "columnIndex": index,
                }
            )

        if match is None:
            issues.append(
                {
                    "code": "UNMAPPED_COLUMN",
                    "severity": "REVIEW",
                    "columnIndex": index,
                    "rawHeader": raw_header,
                }
            )
            columns.append(
                {
                    "columnIndex": index,
                    "a1Column": column_letter(index),
                    "rawHeader": raw_header,
                    "canonicalField": None,
                    "selectionMode": "unmapped",
                    "matchKind": "unmapped",
                    "hasSampleData": has_sample_data,
                    "suggestions": resolver.suggestions(raw_header),
                }
            )
            continue

        canonical_positions.setdefault(match.canonical_field, []).append(index)
        if match.canonical_field == "Part #":
            part_column = index
        columns.append(
            {
                "columnIndex": index,
                "a1Column": column_letter(index),
                "rawHeader": raw_header,
                "canonicalField": match.canonical_field,
                "selectionMode": match.selection_mode,
                "matchKind": match.match_kind,
                "hasSampleData": has_sample_data,
                "suggestions": [],
            }
        )

    collisions = {
        field: positions
        for field, positions in canonical_positions.items()
        if len(positions) > 1
    }
    for field, positions in collisions.items():
        issues.append(
            {
                "code": "CANONICAL_COLUMN_COLLISION",
                "severity": "BLOCKER",
                "canonicalField": field,
                "columnIndexes": positions,
            }
        )

    if part_column is None:
        issues.append({"code": "PART_NUMBER_HEADER_NOT_FOUND", "severity": "BLOCKER"})
    elif len(canonical_positions.get("Part #", [])) != 1:
        issues.append({"code": "MULTIPLE_PART_NUMBER_COLUMNS", "severity": "BLOCKER"})

    decision = SAFE_DECISION
    if any(issue["severity"] == "BLOCKER" for issue in issues):
        decision = BLOCKED_DECISION
    elif issues:
        decision = REVIEW_DECISION

    return {
        "sheetId": sheet_id,
        "sheetTitle": sheet_title,
        "decision": decision,
        "headerRow": chosen["rowNumber"],
        "schemaSha256": _schema_sha256(
            sheet_id=sheet_id,
            header_row=chosen["rowNumber"],
            columns=columns,
            mapping_version=mapping_version,
        ),
        "partNumberColumn": part_column,
        "columns": columns,
        "issues": issues,
        "headerCandidates": public_candidates,
    }


def summarize_part_number_cells(
    cells: Sequence[GridCell],
    *,
    first_row_number: int,
    scan_limit: int,
) -> dict[str, Any]:
    """Return structural statistics only; never expose Part # values in reports."""

    exact_seen: dict[str, list[int]] = {}
    nonempty = formula_count = non_text_count = 0
    for offset, cell in enumerate(cells):
        row_number = first_row_number + offset
        if not cell.has_value:
            continue
        nonempty += 1
        if cell.formula is not None:
            formula_count += 1
        if cell.entered_type not in {"string", "blank"} and cell.formula is None:
            non_text_count += 1
        raw_value = (
            str(cell.entered_value)
            if cell.entered_type == "string" and cell.entered_value is not None
            else cell.display_text
        )
        exact_seen.setdefault(raw_value, []).append(row_number)

    duplicate_rows = [
        rows for rows in exact_seen.values() if len(rows) > 1
    ]
    issues: list[dict[str, Any]] = []
    if formula_count:
        issues.append(
            {
                "code": "PART_NUMBER_FORMULA_NOT_BYTE_SAFE",
                "severity": "BLOCKER",
                "count": formula_count,
            }
        )
    if non_text_count:
        issues.append(
            {
                "code": "NON_TEXT_PART_NUMBER_NOT_BYTE_SAFE",
                "severity": "BLOCKER",
                "count": non_text_count,
            }
        )
    if duplicate_rows:
        issues.append(
            {
                "code": "DUPLICATE_PART_NUMBER_VALUES",
                "severity": "REVIEW",
                "groups": len(duplicate_rows),
                "rowNumbers": duplicate_rows[:20],
            }
        )
    return {
        "nonEmptyCount": nonempty,
        "formulaCount": formula_count,
        "nonTextCount": non_text_count,
        "duplicateGroupCount": len(duplicate_rows),
        "scanLimit": scan_limit,
        "issues": issues,
    }


def cell_from_google_payload(payload: Mapping[str, Any]) -> GridCell:
    user_entered = payload.get("userEnteredValue") or {}
    if "formulaValue" in user_entered:
        entered_type = "formula"
        entered_value: str | int | float | bool | None = user_entered["formulaValue"]
        formula = str(user_entered["formulaValue"])
    elif "stringValue" in user_entered:
        entered_type = "string"
        entered_value = user_entered["stringValue"]
        formula = None
    elif "numberValue" in user_entered:
        entered_type = "number"
        entered_value = user_entered["numberValue"]
        formula = None
    elif "boolValue" in user_entered:
        entered_type = "boolean"
        entered_value = user_entered["boolValue"]
        formula = None
    elif "errorValue" in user_entered:
        entered_type = "error"
        entered_value = None
        formula = None
    else:
        entered_type = "blank"
        entered_value = None
        formula = None

    return GridCell(
        formatted_value=str(payload.get("formattedValue", "")),
        entered_type=entered_type,
        entered_value=entered_value,
        formula=formula,
        has_data_validation="dataValidation" in payload,
    )


def grid_cell_to_dict(cell: GridCell) -> dict[str, Any]:
    return asdict(cell)
