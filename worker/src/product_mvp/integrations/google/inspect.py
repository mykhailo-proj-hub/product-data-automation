from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from product_mvp.config import get_settings
from product_mvp.integrations.google.sheets import (
    GoogleSheetsApiReader,
    GoogleSheetsError,
    default_report_path,
    inspect_with_local_policy,
    write_inspection_report,
)
from product_mvp.inputs.schema import BLOCKED_DECISION


def _load_project_config(path: Path | None) -> dict[str, Any]:
    if path is None:
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("Project config is not valid UTF-8 JSON") from exc
    if not isinstance(payload, dict):
        raise ValueError("Project config root must be a JSON object")
    return payload


def parser() -> argparse.ArgumentParser:
    command = argparse.ArgumentParser(
        description=(
            "Read a Google spreadsheet without modifying it and produce a "
            "fail-safe schema inspection report."
        )
    )
    command.add_argument(
        "source",
        nargs="?",
        help="Google Sheets URL or spreadsheet ID",
    )
    command.add_argument("--project-config", type=Path)
    command.add_argument("--sheet-id", type=int)
    command.add_argument("--header-row", type=int)
    command.add_argument("--output", type=Path)
    command.add_argument("--check-only", action="store_true")
    return command


def main() -> None:
    args = parser().parse_args()
    try:
        settings = get_settings()
        if not settings.google_enabled:
            raise GoogleSheetsError(
                "Google integration is disabled; authorize first and set GOOGLE_ENABLED=true"
            )

        project = _load_project_config(args.project_config)
        google = project.get("google") or {}
        schema = project.get("schema") or {}
        source = args.source or google.get("original_spreadsheet_id")
        if not source:
            raise ValueError(
                "Provide a Google Sheets URL/ID or original_spreadsheet_id in project config"
            )

        selected_sheet_id = (
            args.sheet_id if args.sheet_id is not None else google.get("sheet_id")
        )
        selected_header_row = (
            args.header_row
            if args.header_row is not None
            else google.get("header_row")
        )
        project_mappings = schema.get("column_mappings") or {}
        if not isinstance(project_mappings, dict):
            raise ValueError("schema.column_mappings must be a JSON object")

        with GoogleSheetsApiReader.from_credentials(
            token_file=settings.google_token_file,
            expected_email=settings.google_expected_email,
            timeout_seconds=settings.google_request_timeout_seconds,
        ) as reader:
            report = inspect_with_local_policy(
                source=str(source),
                reader=reader,
                selection_path=settings.column_selection_csv_path,
                selected_sheet_id=(
                    int(selected_sheet_id) if selected_sheet_id is not None else None
                ),
                selected_header_row=(
                    int(selected_header_row)
                    if selected_header_row is not None
                    else None
                ),
                project_mappings={
                    str(raw): str(canonical)
                    for raw, canonical in project_mappings.items()
                },
                max_header_rows=settings.google_header_scan_max_rows,
                sample_data_rows=settings.google_header_sample_data_rows,
                max_columns=settings.google_schema_max_columns,
                max_part_rows=settings.google_part_scan_max_rows,
                max_grid_cells=settings.google_grid_read_max_cells,
            )

        output: Path | None = None
        if not args.check_only:
            output = args.output or default_report_path(settings.storage_root, report)
            write_inspection_report(output, report)
    except (GoogleSheetsError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc

    print(
        json.dumps(
            {
                "status": "inspected",
                "decision": report["decision"],
                "spreadsheetId": report["spreadsheetId"],
                "selectedSheetId": report["selectedSheetId"],
                "output": str(output) if output is not None else None,
                "sourceModified": False,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    if report["decision"] == BLOCKED_DECISION:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
