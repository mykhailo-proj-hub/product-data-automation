"""Pure immutable M01 acquisition projection; no approvals or source writes."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

from product_mvp.inputs.headers import normalize_header
from .cells import CellSnapshot, classify_cell, read_part
from .duplicates import IntakeRow, find_duplicate_groups

MAX_PRODUCT_ROWS = 2_000
MAX_PHYSICAL_COLUMNS = 100


class IntakeCaptureError(RuntimeError):
    """Public, sanitized capture failure, never a remote response body."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _sha(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _invalid() -> IntakeCaptureError:
    return IntakeCaptureError("INVALID_GRID_RESPONSE", "Google returned an invalid complete grid")


def build_intake_snapshot(payload: Mapping[str, Any], *, spreadsheet_id: str,
                          sheet_id: int, header_row: int, revision: Any,
                          captured_at: str) -> dict[str, Any]:
    """Build from one complete Sheets response, without evaluating formulas.

    This pure fixture/transport boundary does not itself prove remote coherence.
    The capture service attaches its before/after revision proof after building.
    Empty grid reserve is not a product row or physical table column.
    """
    if type(header_row) is not int or header_row < 1:
        raise IntakeCaptureError("INVALID_HEADER_ROW", "Header row must be a positive integer")
    try:
        if payload.get("spreadsheetId") != spreadsheet_id:
            raise _invalid()
        sheets = payload["sheets"]
        selected = [sheet for sheet in sheets if sheet["properties"]["sheetId"] == sheet_id]
        if len(selected) != 1:
            raise IntakeCaptureError("SHEET_NOT_FOUND", "The selected sheet is unavailable")
        sheet = selected[0]
        properties = sheet["properties"]
        if properties.get("sheetType", "GRID") != "GRID":
            raise IntakeCaptureError("UNSUPPORTED_SHEET", "A product grid sheet is required")
        # Sparse grid offsets remain physical coordinates; multiple overlapping
        # blocks are rejected rather than selecting one convenient value.
        raw_rows: dict[int, dict[int, Mapping[str, Any]]] = {}
        dimensions: list[tuple[str, int, Mapping[str, Any]]] = []
        width = 0
        for block in sheet.get("data", []):
            start_row = block.get("startRow", 0)
            start_column = block.get("startColumn", 0)
            if type(start_row) is not int or type(start_column) is not int or min(start_row, start_column) < 0:
                raise _invalid()
            for offset, row in enumerate(block.get("rowData", [])):
                row_number = start_row + offset + 1
                if row_number < header_row:
                    continue
                target = raw_rows.setdefault(row_number, {})
                for column_offset, cell in enumerate(row.get("values", [])):
                    column = start_column + column_offset + 1
                    if not isinstance(cell, Mapping) or column in target:
                        raise _invalid()
                    target[column] = cell
                    if CellSnapshot.from_google(cell, row_number, column).has_snapshot_content:
                        width = max(width, column)
            for key, axis, start in (("rowMetadata", "ROW", start_row),
                                     ("columnMetadata", "COLUMN", start_column)):
                for offset, item in enumerate(block.get(key, [])):
                    if not isinstance(item, Mapping):
                        raise _invalid()
                    if item.get("hiddenByUser") or item.get("hiddenByFilter"):
                        dimensions.append((axis, start + offset + 1, item))
        if width > MAX_PHYSICAL_COLUMNS:
            raise IntakeCaptureError("TOO_MANY_COLUMNS", "The table exceeds 100 physical columns")
        product_numbers = [number for number, cells in sorted(raw_rows.items())
                           if number > header_row and any(
                               CellSnapshot.from_google(cell, number, column).has_snapshot_content
                               for column, cell in cells.items())]
        if len(product_numbers) > MAX_PRODUCT_ROWS:
            raise IntakeCaptureError("TOO_MANY_ROWS", "The table exceeds 2000 product rows")
        issues: list[dict[str, Any]] = []

        def issue(code: str, **details: Any) -> None:
            issues.append({"code": code, "severity": "BLOCKER", **details})

        if not width:
            issue("MISSING_HEADER")
        if not product_numbers:
            issue("NO_PRODUCT_ROWS")
        if properties.get("hidden"):
            issue("HIDDEN_PRODUCT_SHEET")
        last_row = max(product_numbers, default=header_row)
        for axis, index, metadata in dimensions:
            if axis == "ROW" and header_row <= index <= last_row:
                issue("HIDDEN_ROW", index=index, metadata=dict(metadata))
            elif axis == "COLUMN" and index <= width:
                # Owner decision 2026-11-01: hidden columns are read in full, so
                # they only warn; hidden rows/filters still block (what the
                # operator sees would differ from what is read).
                issues.append({"code": "HIDDEN_COLUMN", "severity": "WARNING", "index": index,
                               "metadata": dict(metadata)})
        for merge in sheet.get("merges", []):
            if not isinstance(merge, Mapping):
                raise _invalid()
            if (merge.get("startRowIndex", 0) < last_row
                    and merge.get("endRowIndex", last_row) >= header_row
                    and merge.get("startColumnIndex", 0) < width):
                issue("MERGED_TABLE_CELLS", range=dict(merge))
        columns = []
        header_cells = raw_rows.get(header_row, {})
        for column in range(1, width + 1):
            cell = CellSnapshot.from_google(header_cells.get(column, {}), header_row, column)
            entered = cell.user_entered_value or {}
            raw = entered.get("stringValue")
            if not isinstance(raw, str):
                raw = cell.formatted_value or ""
                if entered or raw:  # a number/formula header still needs an explicit mapping
                    issue("HEADER_REQUIRES_MAPPING", columnIndex=column)
            if not raw:
                # Owner decision 2026-11-01: an unnamed column is kept as an
                # unmapped PRESERVE_ONLY column like any unknown header; warn only.
                issues.append({"code": "BLANK_HEADER", "severity": "WARNING", "columnIndex": column})
            if cell.formula is not None:
                issue("FORMULA_HEADER", columnIndex=column)
            columns.append({"columnIndex": column, "rawHeader": raw,
                            "canonicalField": "Part #" if normalize_header(raw) == "part #" else None,
                            "cell": cell.to_payload()})
        part_columns = [column["columnIndex"] for column in columns if column["canonicalField"] == "Part #"]
        if len(part_columns) != 1:
            issue("PART_COLUMN_MAPPING_REQUIRED", columnPositions=part_columns)
        part_column = part_columns[0] if len(part_columns) == 1 else None
        row_payloads = []
        duplicate_rows = []
        for number in product_numbers:
            source_id = _sha({"spreadsheetId": spreadsheet_id, "sheetId": sheet_id, "sourceRow": number})
            cells = tuple(CellSnapshot.from_google(raw_rows[number].get(column, {}), number, column)
                          for column in range(1, width + 1))
            assessments = []
            for cell in cells:
                assessment = read_part(cell) if cell.column_index == part_column else classify_cell(cell)
                assessments.append({"columnIndex": cell.column_index, **assessment.to_payload()})
                for problem in assessment.issues:
                    issues.append({**problem.to_payload(), "severity": "ROW_BLOCKER", "rowId": source_id})
                for warning in assessment.warnings:
                    issues.append({**warning.to_payload(), "severity": "WARNING", "rowId": source_id})
            row_payloads.append({"rowId": source_id, "sourceRow": number,
                                 "cells": [cell.to_payload() for cell in cells],
                                 "assessments": assessments,
                                 "part": assessments[part_column - 1] if part_column else None})
            if part_column:
                duplicate_rows.append(IntakeRow(source_id, number, cells, part_column))
        duplicates = [group.to_payload() for group in find_duplicate_groups(duplicate_rows)]
        # Gaps are ranges, avoiding allocations proportional to a sparse sheet's
        # final row coordinate while preserving every internal blank location.
        blank_ranges = []
        previous = header_row
        for number in product_numbers:
            if number > previous + 1:
                blank_ranges.append({"startRow": previous + 1, "endRow": number - 1})
            previous = number
        source = {"spreadsheetId": spreadsheet_id, "sheetId": sheet_id,
                  "title": properties["title"], "spreadsheetTitle": payload.get("properties", {}).get("title"),
                  "revision": revision, "headerRow": header_row}
        source_hash = _sha({"payload": payload, "revision": revision})
        snapshot_id = _sha({"format": "M01_INTAKE_V1", "sourceSha256": source_hash,
                            "sheetId": sheet_id, "headerRow": header_row})
        for column in columns:
            column["columnId"] = _sha({"snapshotId": snapshot_id, "columnIndex": column["columnIndex"],
                                       "rawHeader": column["rawHeader"]})
        return {"format": "M01_INTAKE_V1", "snapshotId": snapshot_id, "capturedAt": captured_at,
                "source": source, "columns": columns, "rows": row_payloads,
                "blankRowRanges": blank_ranges, "issues": issues, "duplicates": duplicates,
                "counts": {"productRows": len(product_numbers), "physicalColumns": width,
                           "cells": len(product_numbers) * width, "duplicateGroups": len(duplicates)},
                "sourceSha256": source_hash,
                "structuralReady": not any(item["severity"] == "BLOCKER" for item in issues),
                "coherence": {"verified": False}, "productReady": False, "handoffReady": False}
    except IntakeCaptureError:
        raise
    except (TypeError, ValueError, KeyError, AttributeError, OverflowError):
        raise _invalid() from None
