from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from product_mvp.adapter_contract import AssetKind, SourceDocument
from product_mvp.evidence.validation import AssetValidationStatus, validate_asset_bytes
from product_mvp.runtime.report_store import JsonReportStore
from product_mvp.evidence.pdf import (
    PdfPartMatchStatus,
    PdfScopedRow,
    PdfScopedRowStatus,
    extract_exact_pdf_table_row,
    extract_exact_pdf_visual_row,
    find_part_number_in_pdf,
)
from product_mvp.inputs.context import (
    SourceTier,
    load_project_context,
    normalized_part_number_key,
    part_numbers_match,
)
from product_mvp.integrations.http import DomainPolicy, SafeHttpClient
from product_mvp.evidence.archive import SourceArchive


MANIFEST_VERSION = "FALLBACK_SOURCE_MANIFEST_V1"
REVIEW_VERSION = "PDF_FALLBACK_REVIEW_V2"
_URL_RE = re.compile(r"https://[^\s<>\"']+", re.IGNORECASE)
_TRACKING_QUERY_KEYS = frozenset({"client_id", "session_id", "_ga"})
_CANDIDATE_FIELDS = ("Comment", "Datasheets")


class FallbackReviewError(RuntimeError):
    pass


def _canonical_json(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _part_hash(value: str) -> str:
    normalized = normalized_part_number_key(value)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _sanitize_candidate_url(value: str) -> str:
    parsed = urlsplit(value.rstrip(".,;)]}"))
    if parsed.scheme.casefold() != "https" or not parsed.hostname:
        raise FallbackReviewError("Fallback URL must be HTTPS with a hostname")
    query = [
        (key, item)
        for key, item in parse_qsl(parsed.query, keep_blank_values=True)
        if key.casefold() not in _TRACKING_QUERY_KEYS
    ]
    return urlunsplit(
        (
            "https",
            parsed.hostname.casefold().rstrip("."),
            parsed.path or "/",
            urlencode(query),
            "",
        )
    )


def _looks_like_pdf_url(value: str) -> bool:
    parsed = urlsplit(value)
    if parsed.path.casefold().endswith(".pdf"):
        return True
    return any(
        item.casefold().endswith(".pdf")
        for _key, item in parse_qsl(parsed.query, keep_blank_values=True)
    )


def build_fallback_manifest(
    *,
    source_csv: Path,
    project_config: Path,
) -> dict[str, Any]:
    """Extract only Part # hashes and allowlisted PDF URLs from a teacher CSV.

    Completed field values never leave this offline preprocessing step. Runtime
    fallback review consumes the resulting input-only manifest, not the CSV.
    """

    context = load_project_context(project_config)
    fallback_tiers = [
        tier
        for tier in context.payload.source_policy.tiers
        if tier.tier is SourceTier.VERIFIED_FALLBACK and tier.enabled
    ]
    if len(fallback_tiers) != 1:
        raise FallbackReviewError("One VERIFIED_FALLBACK tier must be enabled")
    tier = fallback_tiers[0]
    if not tier.requires_official_failure or not tier.requires_human_review:
        raise FallbackReviewError("Fallback must require official failure and review")
    allowed_domains = frozenset(tier.domains)

    raw = source_csv.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise FallbackReviewError("Historical source must be UTF-8 CSV") from exc
    reader = csv.DictReader(text.splitlines())
    if reader.fieldnames is None or "Part #" not in reader.fieldnames:
        raise FallbackReviewError("Historical source is missing the exact Part # header")
    candidate_fields = [name for name in _CANDIDATE_FIELDS if name in reader.fieldnames]
    if not candidate_fields:
        raise FallbackReviewError("Historical source has no approved fallback URL field")

    source_sha256 = hashlib.sha256(raw).hexdigest()
    records: list[dict[str, Any]] = []
    seen_parts: set[str] = set()
    for source_row, row in enumerate(reader, start=2):
        part_number = str(row.get("Part #") or "")
        if not part_number.strip():
            continue
        part_hash = _part_hash(part_number)
        urls: list[str] = []
        for field_name in candidate_fields:
            for match in _URL_RE.findall(str(row.get(field_name) or "")):
                url = _sanitize_candidate_url(match)
                host = (urlsplit(url).hostname or "").casefold().rstrip(".")
                if host not in allowed_domains or not _looks_like_pdf_url(url):
                    continue
                if url not in urls:
                    urls.append(url)
        if not urls:
            continue
        if part_hash in seen_parts:
            raise FallbackReviewError(
                "More than one historical row supplies fallback URLs for one Part #"
            )
        seen_parts.add(part_hash)
        record_id = hashlib.sha256(
            f"{source_sha256}:{source_row}:{part_hash}".encode("utf-8")
        ).hexdigest()
        records.append(
            {
                "recordId": record_id,
                "sourceRow": source_row,
                "partNumberSha256": part_hash,
                "candidateUrls": urls,
            }
        )

    if not records:
        raise FallbackReviewError("No allowlisted fallback PDF URLs were found")
    return {
        "schemaVersion": MANIFEST_VERSION,
        "projectId": context.payload.project_id,
        "contextSha256": context.approval.context_sha256,
        "source": {
            "fileName": source_csv.name,
            "sha256": source_sha256,
            "labelsIncluded": False,
        },
        "policy": {
            "sourceTier": SourceTier.VERIFIED_FALLBACK.value,
            "domains": sorted(allowed_domains),
            "requiresOfficialFailure": True,
            "requiresHumanReview": True,
        },
        "records": records,
    }


def publish_manifest(path: Path, manifest: dict[str, Any]) -> Path:
    payload = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        existing = json.loads(path.read_text(encoding="utf-8"))
        if _canonical_json(existing) != _canonical_json(manifest):
            raise FallbackReviewError("Fallback manifest is immutable and differs")
        return path
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(payload, encoding="utf-8")
    os.replace(temporary, path)
    return path


def _load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FallbackReviewError("Required JSON artifact is unreadable") from exc
    if not isinstance(value, dict):
        raise FallbackReviewError("Required JSON artifact must be an object")
    return value


def _manifest_record(
    manifest: dict[str, Any],
    *,
    project_id: str,
    context_sha256: str,
    part_number: str,
) -> dict[str, Any]:
    source = manifest.get("source")
    if (
        manifest.get("schemaVersion") != MANIFEST_VERSION
        or manifest.get("projectId") != project_id
        or manifest.get("contextSha256") != context_sha256
        or not isinstance(source, dict)
        or source.get("labelsIncluded") is not False
    ):
        raise FallbackReviewError("Fallback manifest does not match the approved context")
    part_hash = _part_hash(part_number)
    records = manifest.get("records")
    if not isinstance(records, list):
        raise FallbackReviewError("Fallback manifest records are invalid")
    matches = [
        item
        for item in records
        if isinstance(item, dict) and item.get("partNumberSha256") == part_hash
    ]
    if len(matches) != 1:
        raise FallbackReviewError("Part # has no unique fallback source candidate")
    return matches[0]


def confirm_official_failure(
    report: dict[str, Any],
    *,
    project_id: str,
    part_number: str,
) -> str:
    if report.get("projectId") != project_id or report.get("runtimeInputOnly") is not True:
        raise FallbackReviewError("Official runtime report has the wrong scope")
    rows = report.get("rows")
    if not isinstance(rows, list):
        raise FallbackReviewError("Official runtime report rows are invalid")
    matches = [
        row
        for row in rows
        if isinstance(row, dict)
        and part_numbers_match(str(row.get("partNumber") or ""), part_number)
    ]
    if len(matches) != 1:
        raise FallbackReviewError("Official runtime report has no unique Part # row")
    row = matches[0]
    if (
        row.get("rowRunStatus") != "SUCCEEDED"
        or row.get("identityStatus") != "NO_SOURCE"
        or row.get("sourceSha256") is not None
        or row.get("errorCode") is not None
        or row.get("officialDiscovery", {}).get("identityStatus") != "NO_SOURCE"
        or row.get("officialDiscovery", {}).get("candidateCount") != 0
    ):
        raise FallbackReviewError("Official-source absence is not safely established")
    run_id = report.get("runId")
    if not isinstance(run_id, str) or not run_id:
        raise FallbackReviewError("Official runtime report has no runId")
    return run_id


def build_review_report(
    *,
    project_id: str,
    context_version: str,
    context_sha256: str,
    part_number: str,
    record: dict[str, Any],
    official_failure_run_id: str,
    document: SourceDocument,
    archive_blob_path: str,
    archive_manifest_path: str,
) -> dict[str, Any]:
    validation = validate_asset_bytes(
        kind=AssetKind.DOCUMENT,
        filename="fallback.pdf",
        body=document.body,
        content_type=document.content_type,
    )
    part_match = find_part_number_in_pdf(document, part_number)
    matched_pages = (
        part_match.pages
        if part_match.status is PdfPartMatchStatus.EXACT_TEXT_FOUND
        else None
    )
    scoped_row = (
        extract_exact_pdf_table_row(
            document,
            part_number,
            pages=matched_pages,
        )
        if matched_pages
        else PdfScopedRow(
            status=PdfScopedRowStatus.NO_SCOPED_ROW,
            requested_part_number=part_number,
            cells=(),
            matched_row_count=0,
            reason="Exact Part # text is required before scoped row extraction",
        )
    )
    extraction_method = "VECTOR_TABLE"
    if matched_pages and scoped_row.status is PdfScopedRowStatus.NO_SCOPED_ROW:
        scoped_row = extract_exact_pdf_visual_row(
            document,
            part_number,
            part_headers=("Part #", "Part Number", "SKU", "Order No."),
            pages=matched_pages,
        )
        extraction_method = "VISUAL_ROW"
    bytes_valid = validation.status is AssetValidationStatus.VALID
    exact_text = part_match.status is PdfPartMatchStatus.EXACT_TEXT_FOUND
    status = "REVIEW" if bytes_valid and exact_text else "BLOCKED"
    record_id = str(record.get("recordId") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", record_id):
        raise FallbackReviewError("Fallback recordId is invalid")
    filename = f"{project_id}_{record.get('sourceRow')}_{document.sha256[:12]}.pdf"
    issues = []
    if not bytes_valid:
        issues.append(validation.review_reason or "INVALID_PDF_BYTES")
    if not exact_text:
        issues.append(part_match.status.value)
    candidate_cells = [
        {
            "page": cell.page,
            "table": cell.table_index,
            "row": cell.row_index,
            "column": cell.column_index,
            "header": cell.header,
            "value": cell.value,
        }
        for cell in scoped_row.cells[:100]
    ]
    row_id = f"fallback-row-{record_id[:16]}"
    return {
        "reportVersion": REVIEW_VERSION,
        "runId": f"{project_id}-fallback-v2-{record_id[:12]}-{document.sha256[:12]}",
        "projectId": project_id,
        "status": status,
        "gate": "SOURCE",
        "metrics": {
            "rowCount": 1,
            "exactTextCount": 1 if exact_text else 0,
            "exactTableRowCount": (
                1 if scoped_row.status is PdfScopedRowStatus.EXACT_ROW_FOUND else 0
            ),
            "assetCount": 1 if bytes_valid else 0,
        },
        "context": {"version": context_version, "sha256": context_sha256},
        "runtimeInputOnly": True,
        "historicalLabelsReadAtRuntime": False,
        "aiUsed": False,
        "originalGoogleSheetModified": False,
        "rows": [
            {
                "rowId": row_id,
                "sourceRow": int(record.get("sourceRow")),
                "partNumber": part_number,
                "status": status,
                "identityStatus": (
                    "FALLBACK_EXACT_TEXT_REVIEW" if exact_text else "REVIEW"
                ),
                "fields": [],
                "assets": (
                    [
                        {
                            "role": "OTHER",
                            "filename": filename,
                            "sourceUrl": document.final_url,
                            "mimeType": validation.detected_mime_type,
                            "sha256": document.sha256,
                            "byteSize": validation.byte_size,
                            "pageCount": validation.page_count,
                            "status": "PENDING",
                            "validationStatus": validation.status.value,
                            "reviewRequired": True,
                            "reviewReason": "FALLBACK_PDF_APPLICABILITY_UNVERIFIED",
                        }
                    ]
                    if bytes_valid
                    else []
                ),
                "assetIssues": [
                    {"code": code, "severity": "ERROR"} for code in issues
                ],
                "fallback": {
                    "sourceTier": SourceTier.VERIFIED_FALLBACK.value,
                    "officialFailureRunId": official_failure_run_id,
                    "sourceCandidateRecordId": record_id,
                    "sourceUrl": document.final_url,
                    "sourceSha256": document.sha256,
                    "archiveBlobPath": archive_blob_path,
                    "archiveManifestPath": archive_manifest_path,
                    "partMatch": {
                        "status": part_match.status.value,
                        "pages": list(part_match.pages),
                        "excerpts": list(part_match.excerpts),
                    },
                    "scopedTableRow": {
                        "status": scoped_row.status.value,
                        "extractionMethod": extraction_method,
                        "matchedRowCount": scoped_row.matched_row_count,
                        "candidateCells": candidate_cells,
                    },
                    "approvalRequired": True,
                    "valuesPromoted": False,
                },
            }
        ],
    }


def parser() -> argparse.ArgumentParser:
    command = argparse.ArgumentParser(
        description="Build an input-only fallback manifest or review one fallback PDF."
    )
    subcommands = command.add_subparsers(dest="operation", required=True)
    build = subcommands.add_parser("build-manifest")
    build.add_argument("--project-config", type=Path, required=True)
    build.add_argument("--source-csv", type=Path, required=True)
    build.add_argument("--output", type=Path, required=True)

    review = subcommands.add_parser("review")
    review.add_argument("--project-id", required=True)
    review.add_argument("--project-config", type=Path, required=True)
    review.add_argument("--manifest", type=Path, required=True)
    review.add_argument("--official-failure-report", type=Path, required=True)
    review.add_argument("--part-number", required=True)
    review.add_argument("--storage-root", type=Path, default=Path("/app/storage"))
    review.add_argument("--live", action="store_true")
    return command


def main() -> None:
    args = parser().parse_args()
    try:
        if args.operation == "build-manifest":
            manifest = build_fallback_manifest(
                source_csv=args.source_csv,
                project_config=args.project_config,
            )
            path = publish_manifest(args.output, manifest)
            print(
                json.dumps(
                    {
                        "status": "created",
                        "path": str(path),
                        "recordCount": len(manifest["records"]),
                        "labelsIncluded": False,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return

        if not args.live:
            raise FallbackReviewError("Fallback download requires explicit --live")
        context = load_project_context(args.project_config)
        if context.payload.project_id != args.project_id:
            raise FallbackReviewError("Project Context does not match --project-id")
        fallback_tiers = [
            tier
            for tier in context.payload.source_policy.tiers
            if tier.tier is SourceTier.VERIFIED_FALLBACK and tier.enabled
        ]
        if len(fallback_tiers) != 1:
            raise FallbackReviewError("One VERIFIED_FALLBACK tier must be enabled")
        tier = fallback_tiers[0]
        if not tier.requires_official_failure or not tier.requires_human_review:
            raise FallbackReviewError("Fallback must require official failure and review")
        manifest = _load_json(args.manifest)
        record = _manifest_record(
            manifest,
            project_id=args.project_id,
            context_sha256=context.approval.context_sha256,
            part_number=args.part_number,
        )
        runtime = _load_json(args.official_failure_report)
        official_failure_run_id = confirm_official_failure(
            runtime,
            project_id=args.project_id,
            part_number=args.part_number,
        )
        urls = record.get("candidateUrls")
        if not isinstance(urls, list) or len(urls) != 1 or not isinstance(urls[0], str):
            raise FallbackReviewError("Part # must have one fallback PDF candidate")
        policy = DomainPolicy(
            allowed_hosts=frozenset(tier.domains),
            allowed_redirect_hosts=frozenset(tier.domains),
            allow_subdomains=tier.include_subdomains,
        )
        with httpx.Client(
            follow_redirects=False,
            timeout=httpx.Timeout(30.0),
            headers={"User-Agent": "ProductDataMVP/0.1 (read-only fallback review)"},
        ) as raw_client:
            document = SafeHttpClient(
                policy=policy,
                client=raw_client,
                minimum_request_interval_seconds=1.0,
            ).get(
                urls[0],
                expected_mime_types=("application/pdf", "application/octet-stream"),
            )
        archived = SourceArchive(args.storage_root / "raw" / "fallback").archive(document)
        report = build_review_report(
            project_id=args.project_id,
            context_version=context.version,
            context_sha256=context.approval.context_sha256,
            part_number=args.part_number,
            record=record,
            official_failure_run_id=official_failure_run_id,
            document=document,
            archive_blob_path=archived.blob_path,
            archive_manifest_path=archived.manifest_path,
        )
        path = JsonReportStore(args.storage_root).write_run_report(report)
        print(
            json.dumps(
                {
                    "status": report["status"],
                    "reportPath": str(path),
                    "exactTextFound": report["metrics"]["exactTextCount"] == 1,
                    "approvalRequired": True,
                    "historicalLabelsReadAtRuntime": False,
                    "aiUsed": False,
                    "originalGoogleSheetModified": False,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    except (FallbackReviewError, OSError, ValueError) as exc:
        raise SystemExit(f"{type(exc).__name__}: {exc}") from exc


if __name__ == "__main__":
    main()
