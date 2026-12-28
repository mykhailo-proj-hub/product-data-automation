"""Runtime-only PDF capture; never reads completed CSVs or historical answers."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import psycopg
from psycopg.types.json import Jsonb

from product_mvp.evidence.fallback import (
    FallbackReviewError, _load_json, _manifest_record, build_review_report,
    confirm_official_failure,
)
from product_mvp.inputs.context import SourceTier, load_project_context, part_numbers_match
from product_mvp.integrations.http import DomainPolicy, SafeHttpClient
from product_mvp.evidence.archive import SourceArchive


def sha(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                    separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def tier_policy(context, kind):
    tiers = [t for t in context.payload.source_policy.tiers if t.enabled and t.tier is kind]
    if len(tiers) != 1:
        raise FallbackReviewError("Required source tier is not enabled")
    tier = tiers[0]
    if kind is SourceTier.VERIFIED_FALLBACK and not (tier.requires_official_failure and tier.requires_human_review):
        raise FallbackReviewError("Fallback must require official absence and human review")
    if kind is SourceTier.VERIFIED_FALLBACK and tier.requires_official_link_or_redirect:
        raise FallbackReviewError("This fallback additionally needs official-link proof; manifest alone is insufficient")
    return DomainPolicy(frozenset(tier.domains), frozenset(tier.domains), tier.include_subdomains)


def allowed_url(url, policy):
    try:
        parsed = urlsplit(url)
        return (parsed.scheme == "https" and not parsed.username and not parsed.password
                and parsed.port in (None, 443) and policy.host_allowed(parsed.hostname or ""))
    except (ValueError, TypeError):
        return False


def official_row(report, context, part_number):
    if report.get("context", {}).get("sha256") != context.approval.context_sha256:
        raise FallbackReviewError("Official lookup uses a stale context; start a new runtime")
    confirm_official_failure(report, project_id=context.payload.project_id, part_number=part_number)
    row = next(r for r in report["rows"] if part_numbers_match(r["partNumber"], part_number))
    proof = row.get("officialDiscovery", {})
    if proof.get("proofVersion") != "MERRILL_OFFICIAL_DISCOVERY_V2" or not proof.get("sources"):
        raise FallbackReviewError("Official absence has no complete versioned discovery proof")
    policy = tier_policy(context, SourceTier.OFFICIAL)
    for source in proof["sources"]:
        if not allowed_url(source.get("url"), policy) or not isinstance(source.get("sha256"), str) or len(source["sha256"]) != 64:
            raise FallbackReviewError("Official proof crossed the allowed source boundary")
    return row


def capture_one(database_url, *, adapter_run_id, part_number, context, manifest_path,
                storage_root, fetcher=None, connection_factory=None):
    """Network/PDF work runs outside SQL transactions; publication rechecks scope."""
    from product_mvp.runtime.reports import build_runtime_report
    connect = connection_factory or (lambda: psycopg.connect(database_url))
    with connect() as connection:
        report = build_runtime_report(connection, adapter_run_id=adapter_run_id)
        row = official_row(report, context, part_number)
        row_id = int(row["rowId"].removeprefix("runtime-row-"))
        existing = connection.execute("SELECT capture_sha256 FROM runtime_pdf_fallbacks WHERE adapter_row_run_id=%s", (row_id,)).fetchone()
        if existing:
            return {"status": "EXISTING", "captureSha256": existing[0]}
    manifest = _load_json(manifest_path)
    record = _manifest_record(manifest, project_id=context.payload.project_id,
                              context_sha256=context.approval.context_sha256, part_number=part_number)
    urls = record.get("candidateUrls")
    policy = tier_policy(context, SourceTier.VERIFIED_FALLBACK)
    if not isinstance(urls, list) or len(urls) != 1 or not allowed_url(urls[0], policy):
        raise FallbackReviewError("One allowlisted PDF candidate is required")
    if fetcher is None:
        with httpx.Client(follow_redirects=False, timeout=30.0) as client:
            document = SafeHttpClient(policy=policy, client=client, minimum_request_interval_seconds=1).get(
                urls[0], expected_mime_types=("application/pdf", "application/octet-stream"))
    else:
        document = fetcher(urls[0])
    if not allowed_url(document.final_url, policy) or document.requested_url != urls[0] or document.status_code != 200:
        raise FallbackReviewError("Fallback response escaped its approved candidate")
    archive = SourceArchive(storage_root / "raw" / "fallback")
    saved = archive.archive(document)
    captured = build_review_report(
        project_id=context.payload.project_id, context_version=context.version,
        context_sha256=context.approval.context_sha256, part_number=part_number,
        record=record, official_failure_run_id=report["runId"], document=document,
        archive_blob_path=saved.blob_path, archive_manifest_path=saved.manifest_path)
    payload = {"version": "RUNTIME_PDF_FALLBACK_V1", "projectId": report["projectId"],
               "contextSha256": context.approval.context_sha256, "partNumber": row["partNumber"],
               "officialRunId": report["runId"], "officialDiscovery": row["officialDiscovery"],
               "manifestSha256": sha(manifest), "requestedUrl": document.requested_url,
               "sourceSha256": document.sha256, "fetchedAt": document.fetched_at,
               "row": captured["rows"][0]}
    fingerprint = sha(payload)
    with connect() as connection:
        if connection.info.transaction_status == psycopg.pq.TransactionStatus.IDLE:
            connection.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
        connection.execute("SET LOCAL lock_timeout='5s'")
        current = build_runtime_report(connection, adapter_run_id=adapter_run_id)
        fresh = official_row(current, context, part_number)
        if fresh["officialDiscovery"] != row["officialDiscovery"]:
            raise FallbackReviewError("Official evidence changed while capturing PDF")
        connection.execute("INSERT INTO runtime_pdf_fallbacks(adapter_row_run_id,payload,capture_sha256) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                           (row_id, Jsonb(payload), fingerprint))
        stored = connection.execute("SELECT capture_sha256 FROM runtime_pdf_fallbacks WHERE adapter_row_run_id=%s", (row_id,)).fetchone()
        if stored[0] != fingerprint:
            raise FallbackReviewError("Another immutable capture already exists; use a new runtime")
    return {"status": captured["status"], "captureSha256": fingerprint, "valuesPromoted": False}


def validate_capture(report, row, context, storage_root):
    """Fail closed for historical JSON, changed bytes, context, sources or lookup."""
    try:
        official_row(report, context, row["partNumber"])
        capture = row["fallbackCapture"]
        payload = capture["payload"]
        fallback = payload["row"]["fallback"]
        if (capture["sha256"] != sha(payload) or payload["version"] != "RUNTIME_PDF_FALLBACK_V1"
                or payload["officialDiscovery"] != row["officialDiscovery"]
                or payload["officialRunId"] != report["runId"]
                or payload["contextSha256"] != context.approval.context_sha256
                or payload["projectId"] != report["projectId"]
                or payload["partNumber"] != row["partNumber"]
                or fallback["partMatch"]["status"] != "EXACT_TEXT_FOUND"
                or fallback["scopedTableRow"]["status"] != "EXACT_ROW_FOUND"
                or fallback["scopedTableRow"]["matchedRowCount"] != 1):
            raise FallbackReviewError("Exact immutable PDF row is not established")
        policy = tier_policy(context, SourceTier.VERIFIED_FALLBACK)
        if not allowed_url(payload["requestedUrl"], policy) or not allowed_url(fallback["sourceUrl"], policy):
            raise FallbackReviewError("PDF source is no longer allowlisted")
        root = (storage_root / "raw" / "fallback").resolve()
        blob = (root / fallback["archiveBlobPath"]).resolve()
        if not blob.is_relative_to(root) or blob.is_symlink():
            raise FallbackReviewError("PDF archive path escaped storage")
        actual = hashlib.sha256(blob.read_bytes()).hexdigest()
        assets = payload["row"]["assets"]
        if (actual != payload["sourceSha256"] or actual != fallback["sourceSha256"]
                or len(assets) != 1 or assets[0].get("sha256") != actual
                or assets[0].get("validationStatus") != "VALID"):
            raise FallbackReviewError("PDF bytes are missing or changed")
        return {"eligible": True, "captureSha256": capture["sha256"], "reason": None}
    except (FallbackReviewError, KeyError, TypeError, ValueError, OSError) as exc:
        return {"eligible": False, "reason": type(exc).__name__ + ": fallback must be recaptured or reviewed"}


def main():
    parser = argparse.ArgumentParser(description="Capture a runtime PDF after versioned official NO_SOURCE")
    parser.add_argument("--adapter-run-id", type=int, required=True)
    parser.add_argument("--part-number", required=True)
    parser.add_argument("--project-config", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    if not args.live:
        raise SystemExit("Read-only network capture requires --live")
    result = capture_one(os.environ["DATABASE_URL"], adapter_run_id=args.adapter_run_id,
                         part_number=args.part_number, context=load_project_context(args.project_config),
                         manifest_path=args.manifest, storage_root=Path(os.getenv("STORAGE_ROOT", "/app/storage")))
    print(json.dumps(result))


if __name__ == "__main__":
    main()
