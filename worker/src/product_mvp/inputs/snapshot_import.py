from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from product_mvp.config import get_settings
from product_mvp.inputs.snapshot import (
    SnapshotPersistenceError,
    SnapshotPlan,
    SnapshotValidationError,
    archive_source,
    build_csv_snapshot_plan,
    build_public_report,
    default_snapshot_report_path,
    load_snapshot_project_config,
    write_snapshot_report,
)
from product_mvp.inputs.policy import build_registry, read_column_selection
from product_mvp.inputs.store import persist_snapshot


def parser() -> argparse.ArgumentParser:
    command = argparse.ArgumentParser(
        description=(
            "Create an immutable historical Part-number-only or explicit customer-input CSV snapshot."
        )
    )
    command.add_argument("--project-config", type=Path, required=True)
    command.add_argument("--row-limit", type=int)
    command.add_argument("--output", type=Path)
    command.add_argument(
        "--check-only",
        action="store_true",
        help="Validate and print a safe summary without writing files or PostgreSQL.",
    )
    return command


def _safe_plan_summary(plan: SnapshotPlan) -> dict[str, object]:
    return {
        "status": "validated",
        "decision": plan.decision,
        "projectId": plan.config.project_id,
        "sourceKind": "CSV",
        "sourceSha256": plan.source_sha256,
        "datasetSha256": plan.dataset_sha256,
        "schemaSha256": plan.schema_sha256,
        "sourceDataRowCount": plan.source_data_row_count,
        "selectedRowCount": len(plan.rows),
        "selectedSourceRows": list(plan.selected_source_rows),
        "columnCount": len(plan.columns),
        "partNumberColumn": plan.part_number_column,
        "yesCount": plan.yes_count,
        "serviceCount": plan.service_count,
        "unmappedCount": plan.unmapped_count,
        "partNumberValuesIncluded": False,
        "completedValuesUsedAsInput": plan.config.import_mode == "LIVE_INPUT",
        "sourceModified": False,
        "originalWritebackEnabled": False,
    }


def main() -> None:
    args = parser().parse_args()
    try:
        settings = get_settings()
        project = load_snapshot_project_config(args.project_config)
        registry = build_registry(
            settings.rules_xlsx_path,
            settings.column_selection_csv_path,
            strict=True,
        )
        selections = read_column_selection(settings.column_selection_csv_path)
        plan = build_csv_snapshot_plan(
            project,
            allowed_source_root=(settings.storage_root / "customer_inputs"
                                 if project.import_mode == "LIVE_INPUT"
                                 else settings.historical_sheets_root),
            selections=selections,
            registry=registry,
            row_limit=args.row_limit,
        )
        if args.check_only:
            print(json.dumps(_safe_plan_summary(plan), ensure_ascii=False, indent=2))
            return

        archive_path, archive_byte_size = archive_source(
            plan,
            (settings.storage_root / "customer_input_archive"
             if project.import_mode == "LIVE_INPUT" else settings.benchmark_root),
        )
        if project.import_mode == "LIVE_INPUT":
            archive_path = "customer_input_archive/" + archive_path
        result = persist_snapshot(
            settings.database_url.get_secret_value(),
            plan,
            registry,
            archive_path=archive_path,
            archive_byte_size=archive_byte_size,
        )
        report = build_public_report(
            plan,
            snapshot_id=result.snapshot_id,
            run_id=result.run_id,
            created_at=result.created_at,
            archive_path=archive_path,
        )
        output = args.output or default_snapshot_report_path(settings.storage_root, plan)
        resolved_storage = settings.storage_root.resolve()
        resolved_output = output.resolve()
        if not resolved_output.is_relative_to(resolved_storage):
            raise SnapshotPersistenceError(
                "Snapshot report path must remain inside STORAGE_ROOT"
            )
        write_snapshot_report(resolved_output, report)
    except SnapshotValidationError as exc:
        print(
            json.dumps(
                {
                    "status": "blocked",
                    "decision": "BLOCKED",
                    "issue": exc.public_issue(),
                    "partNumberValuesIncluded": False,
                    "sourceModified": False,
                },
                ensure_ascii=False,
                indent=2,
            ),
            file=sys.stderr,
        )
        raise SystemExit(2) from None
    except (SnapshotPersistenceError, OSError, ValueError) as exc:
        print(
            json.dumps(
                {
                    "status": "error",
                    "error": type(exc).__name__,
                    "message": str(exc),
                    "partNumberValuesIncluded": False,
                },
                ensure_ascii=False,
                indent=2,
            ),
            file=sys.stderr,
        )
        raise SystemExit(1) from None

    print(
        json.dumps(
            {
                "status": "imported",
                "decision": plan.decision,
                "projectId": plan.config.project_id,
                "snapshotId": result.snapshot_id,
                "runId": result.run_id,
                "idempotentReplay": result.idempotent_replay,
                "insertedRowCount": result.inserted_row_count,
                "selectedRowCount": len(plan.rows),
                "columnCount": len(plan.columns),
                "report": str(resolved_output),
                "partNumberValuesIncluded": False,
                "completedValuesUsedAsInput": plan.config.import_mode == "LIVE_INPUT",
                "sourceModified": False,
                "originalWritebackEnabled": False,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
