from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any

from product_mvp.inputs.policy import build_registry, write_registry


DEFAULT_RULES = Path("/app/reference/rules/Правила_заповнення_товарних_полів.xlsx")
DEFAULT_SELECTION = Path("/app/reference/product_column_selection.csv")
DEFAULT_OUTPUT = Path("/app/storage/config/effective_policy.json")


def persist_registry(database_url: str, registry: dict[str, Any]) -> int:
    import psycopg

    sources = registry["sources"]
    payload = json.dumps(registry, ensure_ascii=False)
    with psycopg.connect(database_url, autocommit=True) as connection:
        with connection.cursor() as cursor:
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
                    payload,
                ),
            )
            inserted = cursor.fetchone()
            if inserted is not None:
                return int(inserted[0])
            cursor.execute(
                """
                SELECT id FROM rule_sets
                WHERE rules_sha256 = %s AND selection_sha256 = %s
                """,
                (
                    sources["rules"]["sha256"],
                    sources["columnSelection"]["sha256"],
                ),
            )
            return int(cursor.fetchone()[0])


def parser() -> argparse.ArgumentParser:
    command = argparse.ArgumentParser(
        description="Build an effective field policy from canonical read-only sources."
    )
    command.add_argument(
        "--rules-xlsx",
        type=Path,
        default=Path(os.getenv("RULES_XLSX_PATH", str(DEFAULT_RULES))),
    )
    command.add_argument(
        "--column-selection",
        type=Path,
        default=Path(os.getenv("COLUMN_SELECTION_CSV_PATH", str(DEFAULT_SELECTION))),
    )
    command.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    command.add_argument(
        "--persist-db",
        action="store_true",
        help="Upsert the registry into PostgreSQL using DATABASE_URL.",
    )
    command.add_argument(
        "--check-only",
        action="store_true",
        help="Validate and print a summary without writing a file or database row.",
    )
    return command


def main() -> None:
    args = parser().parse_args()
    registry = build_registry(args.rules_xlsx, args.column_selection, strict=True)
    rule_set_id: int | None = None

    if not args.check_only:
        write_registry(args.output, registry)
        if args.persist_db:
            database_url = os.getenv("DATABASE_URL", "").strip()
            if not database_url:
                raise SystemExit("--persist-db requires DATABASE_URL")
            rule_set_id = persist_registry(database_url, registry)

    print(
        json.dumps(
            {
                "status": "valid" if args.check_only else "written",
                "version": registry["version"],
                "summary": registry["summary"],
                "output": None if args.check_only else str(args.output),
                "ruleSetId": rule_set_id,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
