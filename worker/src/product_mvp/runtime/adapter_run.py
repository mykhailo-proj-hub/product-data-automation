from __future__ import annotations

import argparse
import json
import os
import re
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import httpx

from product_mvp.adapter_contract import DiscoveryStatus
from product_mvp.adapters.merrill import MerrillAdapter
from product_mvp.runtime.report_store import JsonReportStore
from product_mvp.inputs.context import SourceTier, load_project_context
from product_mvp.integrations.http import DomainPolicy, SafeHttpClient, SafeHttpError
from product_mvp.evidence.archive import SourceArchive


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _load_runtime_rows(
    database_url: str,
    *,
    project_id: str,
    limit: int,
) -> tuple[int | None, list[tuple[int, int, str]]]:
    """Read only immutable runtime rows; benchmark storage is never opened."""

    import psycopg

    with psycopg.connect(database_url, autocommit=True) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                WITH latest_sealed AS (
                    SELECT snapshot.id
                    FROM input_snapshots AS snapshot
                    JOIN job_runs AS import_run
                      ON import_run.id = snapshot.import_job_run_id
                    WHERE snapshot.project_id = %s
                      AND import_run.job_type = 'INPUT_IMPORT'
                      AND import_run.status = 'SUCCEEDED'
                    ORDER BY snapshot.created_at DESC, snapshot.id DESC
                    LIMIT 1
                )
                SELECT latest.id, row.id, row.source_row_number, row.part_number
                FROM latest_sealed AS latest
                JOIN product_rows AS row ON row.input_snapshot_id = latest.id
                WHERE row.project_id = %s
                ORDER BY row.source_row_number
                LIMIT %s
                """,
                (project_id, project_id, limit),
            )
            records = cursor.fetchall()
            if not records:
                return None, []
            snapshot_ids = {int(record[0]) for record in records}
            if len(snapshot_ids) != 1:
                raise RuntimeError("Runtime identity scope crossed input snapshots")
            return next(iter(snapshot_ids)), [
                (int(row_id), int(source_row), str(part_number))
                for _snapshot_id, row_id, source_row, part_number in records
            ]


def run_identity_rows(
    adapter: MerrillAdapter,
    rows: Iterable[tuple[int, int, str]],
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for row_id, source_row, part_number in rows:
        try:
            discovery = adapter.discover(part_number)
            exact = [item for item in discovery.candidates if item.exact]
            row_result: dict[str, Any] = {
                "rowId": f"row-{row_id}",
                "sourceRow": source_row,
                "partNumber": part_number,
                "status": "REVIEW",
                "fields": [],
                "discoveryStatus": discovery.status.value,
                "discoveryReason": discovery.reason,
                "candidates": [asdict(item) for item in discovery.candidates],
                "identityStatus": discovery.status.value,
                "identity": None,
            }
            if discovery.status is DiscoveryStatus.EXACT:
                unique_exact = {
                    item.url: item for item in sorted(exact, key=lambda item: item.rank)
                }
                selected = max(unique_exact.values(), key=lambda item: item.rank)
                extraction = adapter.extract(selected)
                row_result["identityStatus"] = (
                    "EXACT" if extraction.identity is not None else extraction.status.value
                )
                row_result["identity"] = (
                    asdict(extraction.identity) if extraction.identity is not None else None
                )
                row_result["identityReason"] = extraction.reason
                if extraction.identity is not None:
                    identity = extraction.identity
                    row_result["status"] = "PASS"
                    row_result["fields"] = [
                        {
                            "name": "Manuf Link",
                            "value": identity.url,
                            "sourceUrl": identity.provenance.url,
                            "excerpt": identity.provenance.excerpt,
                            "method": identity.provenance.method,
                            "status": "PROPOSED",
                            "claimStatus": "SUPPORTED_CURRENT",
                            "claimScope": "EXACT_VARIANT",
                            "reviewRequired": False,
                            "reviewReason": None,
                        }
                    ]
                    row_result["fields"].extend(
                        {
                            "name": item.field,
                            "value": item.value,
                            "sourceUrl": item.provenance.url,
                            "excerpt": item.provenance.excerpt,
                            "method": item.provenance.method,
                            "status": (
                                "REVIEW" if item.review_required else "PROPOSED"
                            ),
                            "claimStatus": item.claim_status.value,
                            "claimScope": item.claim_scope.value,
                            "reviewRequired": item.review_required,
                            "reviewReason": item.review_reason,
                        }
                        for item in extraction.evidence
                        if item.field != "Manuf Link"
                    )
                    row_result["assets"] = [
                        {
                            "kind": item.kind.value,
                            "filename": item.filename,
                            "sourceUrl": item.url,
                            "status": "CANDIDATE",
                            "validationStatus": "NOT_CAPTURED",
                            "reviewRequired": True,
                            "reviewReason": item.review_reason,
                        }
                        for item in extraction.assets
                    ]
            results.append(row_result)
        except SafeHttpError as exc:
            results.append(
                {
                    "rowId": f"row-{row_id}",
                    "sourceRow": source_row,
                    "partNumber": part_number,
                    "status": "REVIEW",
                    "fields": [],
                    "discoveryStatus": "ERROR",
                    "discoveryReason": type(exc).__name__,
                    "candidates": [],
                    "identityStatus": "ERROR",
                    "identity": None,
                }
            )
    return results


def parser() -> argparse.ArgumentParser:
    command = argparse.ArgumentParser(
        description="Run a read-only Merrill exact-identity gate from runtime Part # rows."
    )
    subcommands = command.add_subparsers(dest="command", required=True)
    identity = subcommands.add_parser("identity")
    identity.add_argument("--project-id", required=True)
    identity.add_argument(
        "--project-config",
        help="Approved Project Context file; defaults to /app/config/projects/{project_id}.json",
    )
    identity.add_argument("--limit", type=int, default=3)
    identity.add_argument(
        "--live",
        action="store_true",
        help="Required acknowledgement that public manufacturer pages will be requested.",
    )
    return command


def main() -> None:
    args = parser().parse_args()
    if args.command != "identity":
        raise SystemExit("Unsupported command")
    if not args.live:
        raise SystemExit("Identity requests are disabled unless --live is supplied")
    if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", args.project_id) is None:
        raise SystemExit("Invalid project_id")
    if not 1 <= args.limit <= 30:
        raise SystemExit("--limit must be between 1 and 30")
    database_url = os.environ.get("DATABASE_URL", "").strip()
    if not database_url:
        raise SystemExit("DATABASE_URL is required")
    storage_root = Path(os.environ.get("STORAGE_ROOT", "/app/storage"))
    project_config = Path(
        args.project_config or f"/app/config/projects/{args.project_id}.json"
    )
    context = load_project_context(project_config)
    if context.payload.project_id != args.project_id:
        raise SystemExit("Project Context projectId does not match --project-id")
    if context.payload.identity.manufacturer.casefold() != "merrill":
        raise SystemExit("Merrill adapter requires manufacturer=Merrill")
    official_tiers = [
        tier
        for tier in context.payload.source_policy.tiers
        if tier.tier is SourceTier.OFFICIAL and tier.enabled
    ]
    if len(official_tiers) != 1 or not official_tiers[0].domains:
        raise SystemExit("Project Context must enable one OFFICIAL source tier")
    official = official_tiers[0]

    snapshot_id, rows = _load_runtime_rows(
        database_url,
        project_id=args.project_id,
        limit=args.limit,
    )
    if len(rows) != args.limit:
        raise SystemExit(
            f"Expected {args.limit} immutable runtime rows, found {len(rows)}"
        )

    policy = DomainPolicy(
        allowed_hosts=frozenset(official.domains),
        allowed_redirect_hosts=frozenset(official.domains),
        allow_subdomains=official.include_subdomains,
    )
    with httpx.Client(
        follow_redirects=False,
        timeout=httpx.Timeout(30.0),
        headers={"User-Agent": "ProductDataMVP/0.1 (read-only identity verification)"},
    ) as raw_client:
        safe_http = SafeHttpClient(
            policy=policy,
            client=raw_client,
            minimum_request_interval_seconds=1.0,
        )
        adapter = MerrillAdapter(
            http=safe_http,
            base_url=f"https://{official.domains[0]}",
            archive=SourceArchive(storage_root / "raw" / "merrill"),
        )
        results = run_identity_rows(adapter, rows)

    exact_count = sum(item["identityStatus"] == "EXACT" for item in results)
    created_at = _utc_now()
    run_id = f"{args.project_id}-identity-{created_at.strftime('%Y%m%dT%H%M%S%fZ')}"
    report = {
        "reportVersion": "merrill-identity-gate-v1",
        "runId": run_id,
        "projectId": args.project_id,
        "createdAt": created_at.isoformat(),
        # Deterministic exact matches are still proposals until the operator
        # records APPROVE_GATE in the append-only review log.
        "status": "REVIEW",
        "gate": "IDENTITY",
        "metrics": {
            "rowCount": len(results),
            "exactCount": exact_count,
            "reviewCount": len(results) - exact_count,
            "proposedGateResult": (
                "PASS" if exact_count == len(results) else "REVIEW"
            ),
        },
        "context": {
            "version": context.version,
            "sha256": context.approval.context_sha256,
            "manufacturer": context.payload.identity.manufacturer,
            "officialDomains": list(official.domains),
        },
        "inputSnapshotId": snapshot_id,
        "runtimeInputOnly": True,
        "benchmarkRead": False,
        "originalGoogleSheetModified": False,
        "rows": results,
    }
    output = JsonReportStore(storage_root).write_run_report(report)
    print(
        json.dumps(
            {
                "projectId": args.project_id,
                "rowCount": len(results),
                "exactCount": exact_count,
                "runId": run_id,
                "status": report["status"],
                "reportPath": str(output),
                "partNumberValuesPrinted": False,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
