from __future__ import annotations

import hashlib
import json
import random
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence
from urllib.parse import parse_qs, quote, urlparse

from product_mvp.integrations.google.auth import (
    GoogleAuthenticationError,
    load_google_credentials,
    verify_expected_account,
)
from product_mvp.inputs.policy import ColumnSelection, read_column_selection, sha256_file
from product_mvp.inputs.schema import (
    BLOCKED_DECISION,
    REVIEW_DECISION,
    SAFE_DECISION,
    GridCell,
    cell_from_google_payload,
    column_letter,
    inspect_sheet_grid,
    summarize_part_number_cells,
)


SPREADSHEET_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{20,}$")
SPREADSHEET_URL_PATTERN = re.compile(
    r"/spreadsheets/(?:u/\d+/)?d/([A-Za-z0-9_-]+)"
)


class GoogleSheetsError(RuntimeError):
    pass


class GoogleSheetsAuthorizationError(GoogleSheetsError):
    pass


class GoogleSheetsReadError(GoogleSheetsError):
    pass


@dataclass(frozen=True, slots=True)
class SpreadsheetReference:
    spreadsheet_id: str
    preferred_sheet_id: int | None = None


@dataclass(frozen=True, slots=True)
class SheetMetadata:
    sheet_id: int
    title: str
    index: int
    row_count: int
    column_count: int
    hidden: bool = False
    sheet_type: str = "GRID"


@dataclass(frozen=True, slots=True)
class SpreadsheetMetadata:
    spreadsheet_id: str
    title: str
    locale: str
    time_zone: str
    sheets: tuple[SheetMetadata, ...]


@dataclass(frozen=True, slots=True)
class GridSlice:
    start_row: int
    start_column: int
    rows: tuple[tuple[GridCell, ...], ...]


class SheetsReader(Protocol):
    def get_metadata(self, spreadsheet_id: str) -> SpreadsheetMetadata: ...

    def read_grid(
        self,
        spreadsheet_id: str,
        *,
        sheet_title: str,
        start_row: int,
        end_row: int,
        start_column: int,
        end_column: int,
    ) -> GridSlice: ...


def parse_spreadsheet_reference(value: str) -> SpreadsheetReference:
    raw = value.strip()
    if SPREADSHEET_ID_PATTERN.fullmatch(raw):
        return SpreadsheetReference(spreadsheet_id=raw)

    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or parsed.netloc.casefold() not in {
        "docs.google.com",
        "drive.google.com",
    }:
        raise ValueError("Expected a Google Sheets URL or spreadsheet ID")
    match = SPREADSHEET_URL_PATTERN.search(parsed.path)
    if not match:
        raise ValueError("Google Sheets URL does not contain a spreadsheet ID")

    gid_values = [
        *parse_qs(parsed.query).get("gid", []),
        *parse_qs(parsed.fragment).get("gid", []),
    ]
    preferred_sheet_id: int | None = None
    for raw_gid in gid_values:
        try:
            preferred_sheet_id = int(raw_gid)
            break
        except ValueError:
            continue
    return SpreadsheetReference(
        spreadsheet_id=match.group(1),
        preferred_sheet_id=preferred_sheet_id,
    )


def quote_sheet_title(title: str) -> str:
    return "'" + title.replace("'", "''") + "'"


def a1_range(
    sheet_title: str,
    *,
    start_row: int,
    end_row: int,
    start_column: int,
    end_column: int,
) -> str:
    if min(start_row, end_row, start_column, end_column) < 1:
        raise ValueError("A1 bounds must be positive")
    if end_row < start_row or end_column < start_column:
        raise ValueError("A1 end bounds must not precede start bounds")
    return (
        f"{quote_sheet_title(sheet_title)}!"
        f"{column_letter(start_column)}{start_row}:"
        f"{column_letter(end_column)}{end_row}"
    )


class GoogleSheetsApiReader:
    _BASE_URL = "https://sheets.googleapis.com/v4/spreadsheets"
    _RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})

    def __init__(
        self,
        session: Any,
        *,
        timeout_seconds: int = 30,
        retryable_exceptions: tuple[type[BaseException], ...] = (
            TimeoutError,
            ConnectionError,
        ),
        non_retryable_exceptions: tuple[type[BaseException], ...] = (),
    ) -> None:
        self._session = session
        self._timeout_seconds = timeout_seconds
        self._retryable_exceptions = retryable_exceptions
        self._non_retryable_exceptions = non_retryable_exceptions

    @classmethod
    def from_credentials(
        cls,
        *,
        token_file: Path,
        expected_email: str,
        timeout_seconds: int = 30,
    ) -> "GoogleSheetsApiReader":
        try:
            credentials = load_google_credentials(
                token_file,
                refresh=False,
                timeout_seconds=timeout_seconds,
            )
            verify_expected_account(
                credentials,
                expected_email,
                timeout_seconds=timeout_seconds,
            )
        except GoogleAuthenticationError as exc:
            raise GoogleSheetsAuthorizationError(
                "Google authorization is not ready"
            ) from exc

        try:
            from google.auth.transport.requests import AuthorizedSession
            from requests.exceptions import ConnectionError as RequestsConnectionError
            from requests.exceptions import SSLError, Timeout

            session = AuthorizedSession(
                credentials,
                max_refresh_attempts=1,
                refresh_timeout=timeout_seconds,
            )
        except Exception as exc:
            raise GoogleSheetsAuthorizationError(
                "Could not initialize Google Sheets API"
            ) from exc
        return cls(
            session,
            timeout_seconds=timeout_seconds,
            retryable_exceptions=(Timeout, RequestsConnectionError),
            non_retryable_exceptions=(SSLError,),
        )

    def close(self) -> None:
        close = getattr(self._session, "close", None)
        if callable(close):
            close()

    def __enter__(self) -> "GoogleSheetsApiReader":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @staticmethod
    def _is_rate_limited_403(response: Any) -> bool:
        if response.status_code != 403:
            return False
        try:
            payload = response.json()
            errors = (payload.get("error") or {}).get("errors") or []
            reasons = {
                str(item.get("reason", ""))
                for item in errors
                if isinstance(item, Mapping)
            }
        except Exception:
            return False
        return bool(
            reasons & {"rateLimitExceeded", "userRateLimitExceeded"}
        )

    def _get_json(
        self,
        spreadsheet_id: str,
        *,
        params: Sequence[tuple[str, str]],
        failure_message: str,
    ) -> Mapping[str, Any]:
        url = f"{self._BASE_URL}/{quote(spreadsheet_id, safe='')}"
        deadline = time.monotonic() + self._timeout_seconds + 10
        for attempt in range(4):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                response = self._session.get(
                    url,
                    params=list(params),
                    timeout=(5, min(float(self._timeout_seconds), remaining)),
                    max_allowed_time=remaining,
                )
            except Exception as exc:
                retryable = isinstance(exc, self._retryable_exceptions) and not isinstance(
                    exc, self._non_retryable_exceptions
                )
                if retryable and attempt < 3:
                    delay = min((2**attempt) + random.uniform(0, 0.25), 8.0)
                    if time.monotonic() + delay >= deadline:
                        break
                    time.sleep(delay)
                    continue
                break

            retryable_status = (
                response.status_code in self._RETRYABLE_STATUS_CODES
                or self._is_rate_limited_403(response)
            )
            if retryable_status and attempt < 3:
                retry_after = response.headers.get("Retry-After", "")
                try:
                    server_delay = min(max(float(retry_after), 0.0), 30.0)
                except ValueError:
                    server_delay = 0.0
                delay = min(
                    max(server_delay, float(2**attempt))
                    + random.uniform(0, 0.25),
                    30.0,
                )
                if time.monotonic() + delay >= deadline:
                    break
                time.sleep(delay)
                continue
            try:
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, Mapping):
                    raise ValueError("Google Sheets response is not a JSON object")
                return payload
            except Exception:
                break
        raise GoogleSheetsReadError(failure_message) from None

    def get_metadata(self, spreadsheet_id: str) -> SpreadsheetMetadata:
        payload = self._get_json(
            spreadsheet_id,
            params=(
                (
                    "fields",
                    "spreadsheetId,properties(title,locale,timeZone),"
                    "sheets(properties(sheetId,title,index,hidden,sheetType,"
                    "gridProperties(rowCount,columnCount)))",
                ),
            ),
            failure_message="Google Sheets metadata read failed",
        )

        try:
            properties = payload.get("properties") or {}
            raw_sheets = payload.get("sheets") or []
            if not isinstance(properties, Mapping) or not isinstance(raw_sheets, list):
                raise TypeError
            sheets: list[SheetMetadata] = []
            for raw_sheet in raw_sheets:
                raw_properties = raw_sheet.get("properties") or {}
                grid = raw_properties.get("gridProperties") or {}
                sheets.append(
                    SheetMetadata(
                        sheet_id=int(raw_properties["sheetId"]),
                        title=str(raw_properties.get("title", "")),
                        index=int(raw_properties.get("index", 0)),
                        row_count=int(grid.get("rowCount", 0)),
                        column_count=int(grid.get("columnCount", 0)),
                        hidden=bool(raw_properties.get("hidden", False)),
                        sheet_type=str(raw_properties.get("sheetType", "GRID")),
                    )
                )
            result = SpreadsheetMetadata(
                spreadsheet_id=str(payload.get("spreadsheetId", spreadsheet_id)),
                title=str(properties.get("title", "")),
                locale=str(properties.get("locale", "")),
                time_zone=str(properties.get("timeZone", "")),
                sheets=tuple(sorted(sheets, key=lambda item: item.index)),
            )
        except (AttributeError, KeyError, TypeError, ValueError):
            raise GoogleSheetsReadError(
                "Google Sheets metadata response is invalid"
            ) from None
        return result

    def read_grid(
        self,
        spreadsheet_id: str,
        *,
        sheet_title: str,
        start_row: int,
        end_row: int,
        start_column: int,
        end_column: int,
    ) -> GridSlice:
        requested_range = a1_range(
            sheet_title,
            start_row=start_row,
            end_row=end_row,
            start_column=start_column,
            end_column=end_column,
        )
        payload = self._get_json(
            spreadsheet_id,
            params=(
                ("ranges", requested_range),
                (
                    "fields",
                    "sheets(properties(sheetId,title),data(startRow,startColumn,"
                    "rowData(values(formattedValue,userEnteredValue,"
                    "dataValidation(condition(type))))))",
                ),
            ),
            failure_message="Bounded Google Sheets grid read failed",
        )

        try:
            raw_sheets = payload.get("sheets") or []
            if not isinstance(raw_sheets, list):
                raise TypeError
            sheet_payload = next(
                (
                    sheet
                    for sheet in raw_sheets
                    if (sheet.get("properties") or {}).get("title") == sheet_title
                ),
                None,
            )
        except (AttributeError, TypeError):
            raise GoogleSheetsReadError(
                "Google Sheets grid response is invalid"
            ) from None
        if sheet_payload is None:
            return GridSlice(start_row=start_row, start_column=start_column, rows=())
        try:
            data = (sheet_payload.get("data") or [{}])[0]
            raw_rows = data.get("rowData") or []
            if not isinstance(data, Mapping) or not isinstance(raw_rows, list):
                raise TypeError
            parsed_rows = tuple(
                tuple(
                    cell_from_google_payload(cell)
                    for cell in (raw_row.get("values") or [])
                )
                for raw_row in raw_rows
            )
            result = GridSlice(
                start_row=int(data.get("startRow", start_row - 1)) + 1,
                start_column=int(data.get("startColumn", start_column - 1)) + 1,
                rows=parsed_rows,
            )
        except (AttributeError, TypeError, ValueError):
            raise GoogleSheetsReadError(
                "Google Sheets grid response is invalid"
            ) from None
        return result


def _elevate_decision(current: str, issues: Sequence[Mapping[str, Any]]) -> str:
    if any(issue.get("severity") == "BLOCKER" for issue in issues):
        return BLOCKED_DECISION
    if issues and current == SAFE_DECISION:
        return REVIEW_DECISION
    return current


def inspect_spreadsheet(
    *,
    source: str,
    reader: SheetsReader,
    selections: Sequence[ColumnSelection],
    mapping_version: str,
    selected_sheet_id: int | None = None,
    selected_header_row: int | None = None,
    project_mappings: Mapping[str, str] | None = None,
    max_header_rows: int = 30,
    sample_data_rows: int = 10,
    max_columns: int = 300,
    max_part_rows: int = 10_000,
    max_grid_cells: int = 50_000,
) -> dict[str, Any]:
    if min(
        max_header_rows,
        sample_data_rows,
        max_columns,
        max_part_rows,
        max_grid_cells,
    ) < 1:
        raise ValueError("Google Sheets inspection limits must be positive")
    reference = parse_spreadsheet_reference(source)
    metadata = reader.get_metadata(reference.spreadsheet_id)
    if metadata.spreadsheet_id != reference.spreadsheet_id:
        raise GoogleSheetsError("Google returned a different spreadsheet ID")

    explicit_sheet_id = selected_sheet_id
    if selected_header_row is not None and explicit_sheet_id is None:
        raise GoogleSheetsError(
            "A configured header row requires an explicit sheet ID"
        )
    if explicit_sheet_id is not None and not any(
        sheet.sheet_id == explicit_sheet_id for sheet in metadata.sheets
    ):
        raise GoogleSheetsError("Requested sheet ID does not exist in the spreadsheet")

    analyses: list[dict[str, Any]] = []
    for sheet in metadata.sheets:
        should_read = sheet.sheet_type == "GRID" and (
            sheet.sheet_id == explicit_sheet_id
            if explicit_sheet_id is not None
            else not sheet.hidden
        )
        if not should_read:
            if sheet.sheet_type != "GRID":
                issue_code = "NON_GRID_SHEET_SKIPPED"
            elif explicit_sheet_id is not None:
                issue_code = "NOT_SELECTED_SHEET_SKIPPED"
            else:
                issue_code = "HIDDEN_SHEET_SKIPPED"
            analyses.append(
                {
                    "sheetId": sheet.sheet_id,
                    "sheetTitle": sheet.title,
                    "decision": "SKIPPED",
                    "headerRow": None,
                    "schemaSha256": None,
                    "partNumberColumn": None,
                    "columns": [],
                    "issues": [
                        {
                            "code": issue_code,
                            "severity": "INFO",
                        }
                    ],
                    "headerCandidates": [],
                }
            )
            continue

        required_header_rows = (
            selected_header_row
            if sheet.sheet_id == explicit_sheet_id and selected_header_row is not None
            else max_header_rows
        )
        preview_end_row = min(
            max(1, sheet.row_count), required_header_rows + sample_data_rows
        )
        preview_end_column = min(max(1, sheet.column_count), max_columns)
        requested_preview_cells = preview_end_row * preview_end_column
        if requested_preview_cells > max_grid_cells:
            raise GoogleSheetsError(
                "Configured header preview exceeds the bounded grid cell limit"
            )
        grid = reader.read_grid(
            reference.spreadsheet_id,
            sheet_title=sheet.title,
            start_row=1,
            end_row=preview_end_row,
            start_column=1,
            end_column=preview_end_column,
        )
        analysis = inspect_sheet_grid(
            sheet_id=sheet.sheet_id,
            sheet_title=sheet.title,
            rows=grid.rows,
            selections=selections,
            mapping_version=mapping_version,
            max_header_rows=max_header_rows,
            sample_data_rows=sample_data_rows,
            project_mappings=project_mappings,
            selected_header_row=(
                selected_header_row if sheet.sheet_id == explicit_sheet_id else None
            ),
        )
        if sheet.column_count > max_columns:
            issue = {
                "code": "COLUMN_SCAN_LIMIT_REACHED",
                "severity": "REVIEW",
                "limit": max_columns,
            }
            analysis["issues"].append(issue)
            analysis["decision"] = _elevate_decision(
                analysis["decision"], [issue]
            )
        analyses.append(analysis)

    processable = [
        analysis
        for analysis in analyses
        if analysis["decision"] in {SAFE_DECISION, REVIEW_DECISION}
    ]
    blocked_product_candidates = [
        analysis
        for analysis in analyses
        if analysis["decision"] == BLOCKED_DECISION
        and any(
            int(candidate.get("recognizedCount", 0)) >= 2
            or bool(candidate.get("collisions"))
            or len(candidate.get("partNumberPositions") or []) > 1
            for candidate in analysis.get("headerCandidates") or []
        )
    ]
    workbook_issues: list[dict[str, Any]] = []
    target: dict[str, Any] | None = None
    if explicit_sheet_id is not None:
        target = next(
            analysis for analysis in analyses if analysis["sheetId"] == explicit_sheet_id
        )
        if target["decision"] == "SKIPPED":
            workbook_issues.append(
                {"code": "SELECTED_SHEET_CANNOT_BE_INSPECTED", "severity": "BLOCKER"}
            )
    elif len(processable) == 1 and blocked_product_candidates:
        workbook_issues.append(
            {
                "code": "MULTIPLE_OR_CONFLICTING_PRODUCT_SHEETS",
                "severity": "BLOCKER",
                "sheetIds": [
                    processable[0]["sheetId"],
                    *[
                        analysis["sheetId"]
                        for analysis in blocked_product_candidates
                    ],
                ],
            }
        )
    elif len(processable) == 1:
        target = processable[0]
    elif len(processable) > 1:
        workbook_issues.append(
            {
                "code": "MULTIPLE_PRODUCT_SHEETS_REQUIRE_SELECTION",
                "severity": "BLOCKER",
                "sheetIds": [analysis["sheetId"] for analysis in processable],
            }
        )
    else:
        workbook_issues.append(
            {"code": "NO_PRODUCT_SHEET_FOUND", "severity": "BLOCKER"}
        )

    if target is not None and target.get("partNumberColumn") is not None:
        sheet = next(
            item for item in metadata.sheets if item.sheet_id == target["sheetId"]
        )
        first_part_row = int(target["headerRow"]) + 1
        end_part_row = min(
            max(first_part_row, sheet.row_count),
            first_part_row + max_part_rows - 1,
        )
        part_cells: list[GridCell] = []
        chunk_start = first_part_row
        while chunk_start <= end_part_row:
            chunk_end = min(
                end_part_row,
                chunk_start + max_grid_cells - 1,
            )
            part_grid = reader.read_grid(
                reference.spreadsheet_id,
                sheet_title=sheet.title,
                start_row=chunk_start,
                end_row=chunk_end,
                start_column=int(target["partNumberColumn"]),
                end_column=int(target["partNumberColumn"]),
            )
            expected_rows = chunk_end - chunk_start + 1
            leading_blank_rows = max(0, part_grid.start_row - chunk_start)
            chunk_cells = [GridCell() for _ in range(leading_blank_rows)]
            chunk_cells.extend(row[0] if row else GridCell() for row in part_grid.rows)
            if len(chunk_cells) < expected_rows:
                chunk_cells.extend(
                    GridCell() for _ in range(expected_rows - len(chunk_cells))
                )
            part_cells.extend(chunk_cells[:expected_rows])
            chunk_start = chunk_end + 1
        part_summary = summarize_part_number_cells(
            part_cells,
            first_row_number=first_part_row,
            scan_limit=max_part_rows,
        )
        if sheet.row_count > end_part_row:
            part_summary["issues"].append(
                {
                    "code": "PART_NUMBER_SCAN_LIMIT_REACHED",
                    "severity": "REVIEW",
                    "scannedThroughRow": end_part_row,
                    "sheetRowCount": sheet.row_count,
                }
            )
        target["partNumberSummary"] = part_summary
        target["issues"].extend(part_summary["issues"])
        if part_summary["nonEmptyCount"] == 0:
            target["issues"].append(
                {"code": "NO_PART_NUMBERS_FOUND", "severity": "BLOCKER"}
            )
        target["decision"] = _elevate_decision(
            target["decision"], target["issues"]
        )

    if workbook_issues:
        workbook_decision = BLOCKED_DECISION
    elif target is None:
        workbook_decision = BLOCKED_DECISION
    else:
        workbook_decision = target["decision"]

    return {
        "inspectionVersion": 1,
        "inspectedAt": datetime.now(UTC).isoformat(),
        "readOnly": True,
        "originalWritebackEnabled": False,
        "spreadsheetId": metadata.spreadsheet_id,
        "spreadsheetTitle": metadata.title,
        "locale": metadata.locale,
        "timeZone": metadata.time_zone,
        "preferredSheetIdFromUrl": reference.preferred_sheet_id,
        "explicitSheetId": explicit_sheet_id,
        "explicitHeaderRow": selected_header_row,
        "selectedSheetId": target["sheetId"] if target is not None else None,
        "mappingVersion": mapping_version,
        "decision": workbook_decision,
        "issues": workbook_issues,
        "sheets": analyses,
        "limits": {
            "maxHeaderRows": max_header_rows,
            "sampleDataRows": sample_data_rows,
            "maxColumns": max_columns,
            "maxPartRows": max_part_rows,
            "maxGridCellsPerRequest": max_grid_cells,
        },
    }


def inspect_with_local_policy(
    *,
    source: str,
    reader: SheetsReader,
    selection_path: Path,
    selected_sheet_id: int | None = None,
    selected_header_row: int | None = None,
    project_mappings: Mapping[str, str] | None = None,
    max_header_rows: int = 30,
    sample_data_rows: int = 10,
    max_columns: int = 300,
    max_part_rows: int = 10_000,
    max_grid_cells: int = 50_000,
) -> dict[str, Any]:
    selections = read_column_selection(selection_path)
    mapping_payload = json.dumps(
        dict(project_mappings or {}),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    mapping_version = (
        f"selection-{sha256_file(selection_path)[:16]}-"
        f"project-{hashlib.sha256(mapping_payload).hexdigest()[:16]}"
    )
    return inspect_spreadsheet(
        source=source,
        reader=reader,
        selections=selections,
        mapping_version=mapping_version,
        selected_sheet_id=selected_sheet_id,
        selected_header_row=selected_header_row,
        project_mappings=project_mappings,
        max_header_rows=max_header_rows,
        sample_data_rows=sample_data_rows,
        max_columns=max_columns,
        max_part_rows=max_part_rows,
        max_grid_cells=max_grid_cells,
    )


def write_inspection_report(path: Path, report: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def default_report_path(storage_root: Path, report: Mapping[str, Any]) -> Path:
    fingerprint = hashlib.sha256(
        (
            str(report["spreadsheetId"])
            + str(report.get("selectedSheetId"))
            + str(report.get("mappingVersion"))
            + str(report.get("inspectedAt"))
        ).encode("utf-8")
    ).hexdigest()[:12]
    return (
        storage_root
        / "config"
        / "sheet_inspections"
        / f"{report['spreadsheetId']}_{fingerprint}.json"
    )
