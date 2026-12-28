from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
import psycopg
from psycopg.types.json import Jsonb

from product_mvp.adapter_contract import (
    AssetCandidate,
    AssetKind,
    DiscoveryResult,
    DiscoveryStatus,
    ExtractionResult,
    ProductCandidate,
)
from product_mvp.adapters.merrill import MerrillAdapter
from product_mvp.evidence.capture import (
    AssetRole,
    capture_asset,
    persist_captured_asset,
)
from product_mvp.evidence.validation import AssetValidationStatus
from product_mvp.runtime.contracts import RuntimeExecutionError
from product_mvp.runtime.reports import build_runtime_report, _write_runtime_report
from product_mvp.inputs.context import ProjectContextDocument, SourceTier, load_project_context
from product_mvp.runtime.contracts import RuntimeRowScope
from product_mvp.runtime.persistence import load_runtime_row_scope, persist_exact_extraction
from product_mvp.integrations.http import DomainPolicy, SafeHttpClient
from product_mvp.evidence.archive import SourceArchive


@dataclass(frozen=True, slots=True)
class ClaimedRuntimeRow:
    scope: RuntimeRowScope
    source_row_number: int
    lease_token: str
    rule_version: str
    adapter_version: str


@dataclass(frozen=True, slots=True)
class RuntimeExecutionSummary:
    adapter_run_id: int
    processed_count: int
    exact_count: int
    review_count: int
    failed_count: int
    asset_count: int
    adapter_run_status: str
    report_path: str


def _canonical_url(value: str) -> str:
    parsed = urlsplit(value)
    query = urlencode(sorted(parse_qsl(parsed.query, keep_blank_values=True)))
    return urlunsplit(
        (
            parsed.scheme.casefold(),
            (parsed.hostname or "").casefold(),
            parsed.path or "/",
            query,
            "",
        )
    )


def _select_unique_exact(discovery: DiscoveryResult) -> ProductCandidate | None:
    """Return an exact product only when exactly one canonical URL remains."""

    if discovery.status is not DiscoveryStatus.EXACT:
        return None
    exact_by_url: dict[str, ProductCandidate] = {}
    for candidate in discovery.candidates:
        if not candidate.exact:
            continue
        key = _canonical_url(candidate.url)
        stored = exact_by_url.get(key)
        if stored is None or candidate.rank > stored.rank:
            exact_by_url[key] = candidate
    if len(exact_by_url) != 1:
        return None
    return next(iter(exact_by_url.values()))


def _idempotency_key(*parts: object) -> str:
    payload = json.dumps(
        parts,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _asset_role(candidate: AssetCandidate, image_index: int) -> AssetRole:
    if candidate.kind is AssetKind.IMAGE:
        return AssetRole.PRIMARY_IMAGE if image_index == 0 else AssetRole.GALLERY_IMAGE
    return AssetRole.OTHER


def _is_placeholder_asset(candidate: AssetCandidate) -> bool:
    return candidate.filename.strip().casefold() == "photo_coming_soon.png"


def _claim_next_row(
    connection: Any,
    *,
    adapter_run_id: int,
    worker_name: str,
    lease_seconds: int,
) -> ClaimedRuntimeRow | None:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT row_run.id
            FROM adapter_row_runs AS row_run
            JOIN adapter_runs AS run ON run.id = row_run.adapter_run_id
            WHERE row_run.adapter_run_id = %s
              AND run.status = 'RUNNING'
              AND (
                    row_run.status = 'QUEUED'
                    OR (
                        row_run.status = 'RUNNING'
                        AND row_run.lease_expires_at <= clock_timestamp()
                        AND row_run.attempt < row_run.max_attempts
                    )
              )
            ORDER BY row_run.id
            FOR UPDATE OF row_run SKIP LOCKED
            LIMIT 1
            """,
            (adapter_run_id,),
        )
        selected = cursor.fetchone()
        if selected is None:
            return None
        row_run_id = int(selected[0])
        cursor.execute(
            """
            SELECT adapter_row_run_id, lease_token
            FROM claim_adapter_row_run(%s, %s, %s)
            """,
            (row_run_id, worker_name, lease_seconds),
        )
        claim = cursor.fetchone()
        if claim is None:
            raise RuntimeExecutionError("Row lease claim returned no result")

        scope = load_runtime_row_scope(connection, row_run_id)
        cursor.execute(
            """
            SELECT row.source_row_number, rules.version, run.adapter_version
            FROM adapter_row_runs AS row_run
            JOIN adapter_runs AS run ON run.id = row_run.adapter_run_id
            JOIN product_rows AS row ON row.id = row_run.product_row_id
            JOIN project_context_versions AS context
              ON context.id = run.project_context_version_id
            JOIN rule_sets AS rules ON rules.id = context.rule_set_id
            WHERE row_run.id = %s
            """,
            (row_run_id,),
        )
        metadata = cursor.fetchone()
        if metadata is None:
            raise RuntimeExecutionError("Leased row metadata is unavailable")
    return ClaimedRuntimeRow(
        scope=scope,
        source_row_number=int(metadata[0]),
        lease_token=str(claim[1]),
        rule_version=str(metadata[1]),
        adapter_version=str(metadata[2]),
    )


def _start_stage_job(
    connection: Any,
    *,
    row: ClaimedRuntimeRow,
    stage_code: str,
) -> tuple[int, str]:
    key = _idempotency_key(
        "runtime-stage-v1",
        row.scope.adapter_run_id,
        row.scope.adapter_row_run_id,
        stage_code,
    )
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT id, status, attempt, max_attempts
            FROM job_runs
            WHERE idempotency_key = %s
            FOR UPDATE
            """,
            (key,),
        )
        existing = cursor.fetchone()
        if existing is None:
            cursor.execute(
                """
                INSERT INTO job_runs (
                    project_id, product_row_id, job_type, idempotency_key,
                    status, input, started_at, adapter_run_id,
                    adapter_row_run_id, project_context_version_id, stage_code
                )
                VALUES (
                    %s, %s, %s, %s, 'RUNNING', %s, clock_timestamp(),
                    %s, %s, %s, %s
                )
                RETURNING id, status
                """,
                (
                    row.scope.project_id,
                    row.scope.product_row_id,
                    f"MERRILL_{stage_code}",
                    key,
                    Jsonb(
                        {
                            "adapterRowRunId": row.scope.adapter_row_run_id,
                            "partNumberValueIncluded": False,
                        }
                    ),
                    row.scope.adapter_run_id,
                    row.scope.adapter_row_run_id,
                    row.scope.project_context_version_id,
                    stage_code,
                ),
            )
            created = cursor.fetchone()
            if created is None:
                raise RuntimeExecutionError("Stage job insert returned no result")
            return int(created[0]), str(created[1])

        job_id, status, attempt, max_attempts = existing
        if str(status) == "FAILED" and int(attempt) < int(max_attempts):
            cursor.execute(
                """
                UPDATE job_runs
                SET status = 'RUNNING', attempt = attempt + 1,
                    output = NULL, error = NULL,
                    started_at = clock_timestamp(), finished_at = NULL
                WHERE id = %s
                RETURNING status
                """,
                (int(job_id),),
            )
            restarted = cursor.fetchone()
            if restarted is None:
                raise RuntimeExecutionError("Stage job retry could not start")
            status = restarted[0]
        if str(status) not in {"RUNNING", "SUCCEEDED"}:
            raise RuntimeExecutionError(
                f"Stage job {stage_code} is not resumable from {status}"
            )
        return int(job_id), str(status)


def _heartbeat(connection: Any, row: ClaimedRuntimeRow, lease_seconds: int) -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT heartbeat_adapter_row_run(%s, %s::uuid, %s)",
            (row.scope.adapter_row_run_id, row.lease_token, lease_seconds),
        )
        if cursor.fetchone() is None:
            raise RuntimeExecutionError("Row heartbeat returned no result")


def _finish_job(connection: Any, job_id: int, output: dict[str, Any]) -> None:
    with connection.cursor() as cursor:
        cursor.execute("SELECT status FROM job_runs WHERE id = %s FOR UPDATE", (job_id,))
        found = cursor.fetchone()
        if found is None:
            raise RuntimeExecutionError("Stage job disappeared")
        if str(found[0]) == "SUCCEEDED":
            return
        if str(found[0]) != "RUNNING":
            raise RuntimeExecutionError("Only a running stage job can succeed")
        cursor.execute(
            """
            UPDATE job_runs
            SET status = 'SUCCEEDED', output = %s, finished_at = clock_timestamp()
            WHERE id = %s
            """,
            (Jsonb(output), job_id),
        )


def _cancel_job(connection: Any, job_id: int, reason_code: str) -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE job_runs
            SET status = 'CANCELLED',
                error = %s,
                finished_at = clock_timestamp()
            WHERE id = %s AND status = 'RUNNING'
            """,
            (Jsonb({"code": reason_code}), job_id),
        )


def _fail_job(connection: Any, job_id: int, error_code: str) -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE job_runs
            SET status = 'FAILED',
                error = %s,
                finished_at = clock_timestamp()
            WHERE id = %s AND status = 'RUNNING'
            """,
            (Jsonb({"code": error_code}), job_id),
        )


def _record_asset_issue(
    connection: Any,
    *,
    row: ClaimedRuntimeRow,
    job_id: int,
    candidate: AssetCandidate,
    code: str,
    severity: str = "WARNING",
) -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO validation_issues (
                product_row_id, severity, gate, code, message,
                evidence, created_by_job_run_id
            )
            VALUES (%s, %s, 'MEDIA_DOCS', %s, %s, %s, %s)
            """,
            (
                row.scope.product_row_id,
                severity,
                code,
                "Asset candidate requires review and was not accepted",
                Jsonb(
                    [
                        {
                            "kind": candidate.kind.value,
                            "filename": candidate.filename,
                            "sourceUrl": candidate.url,
                        }
                    ]
                ),
                job_id,
            ),
        )


def _finish_row(
    connection: Any,
    row: ClaimedRuntimeRow,
    *,
    final_status: str,
    error_code: str | None = None,
) -> None:
    payload = Jsonb({"code": error_code}) if error_code else None
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT finish_adapter_row_run(%s, %s::uuid, %s, %s)",
            (
                row.scope.adapter_row_run_id,
                row.lease_token,
                final_status,
                payload,
            ),
        )
        if cursor.fetchone() is None:
            raise RuntimeExecutionError("Row completion returned no result")


def _run_status(connection: Any, adapter_run_id: int) -> tuple[str, int, int]:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT run.status,
                   count(*) FILTER (WHERE row_run.status = 'SUCCEEDED'),
                   count(*) FILTER (WHERE row_run.status = 'FAILED')
            FROM adapter_runs AS run
            JOIN adapter_row_runs AS row_run ON row_run.adapter_run_id = run.id
            WHERE run.id = %s
            GROUP BY run.status
            """,
            (adapter_run_id,),
        )
        record = cursor.fetchone()
    if record is None:
        raise RuntimeExecutionError("Adapter run does not exist or has no rows")
    return str(record[0]), int(record[1]), int(record[2])


def _finalize_run(connection: Any, adapter_run_id: int) -> str:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT count(*) FILTER (
                       WHERE status IN ('QUEUED', 'RUNNING')
                   ),
                   count(*)
            FROM adapter_row_runs
            WHERE adapter_run_id = %s
            """,
            (adapter_run_id,),
        )
        pending, total = cursor.fetchone()
        if int(total) == 0:
            raise RuntimeExecutionError("Adapter run has no approved rows")
        if int(pending) == 0:
            cursor.execute(
                """
                UPDATE adapter_runs
                SET status = 'WAITING_FOR_APPROVAL', current_stage = 'QA'
                WHERE id = %s AND status = 'RUNNING'
                RETURNING status
                """,
                (adapter_run_id,),
            )
            updated = cursor.fetchone()
            if updated is not None:
                return str(updated[0])
        cursor.execute("SELECT status FROM adapter_runs WHERE id = %s", (adapter_run_id,))
        current = cursor.fetchone()
        if current is None:
            raise RuntimeExecutionError("Adapter run does not exist")
        return str(current[0])


def execute_runtime(
    database_url: str,
    *,
    adapter_run_id: int,
    adapter: MerrillAdapter,
    archive: SourceArchive,
    asset_archive: SourceArchive | None = None,
    storage_root: Path,
    worker_name: str,
    lease_seconds: int = 900,
    max_rows: int = 3,
    max_assets_per_row: int = 12,
) -> RuntimeExecutionSummary:
    if adapter_run_id < 1:
        raise RuntimeExecutionError("adapter_run_id must be positive")
    if not 1 <= max_rows <= 30:
        raise RuntimeExecutionError("max_rows must be between 1 and 30")
    if not 30 <= lease_seconds <= 3600:
        raise RuntimeExecutionError("lease_seconds must be between 30 and 3600")
    if re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", worker_name) is None:
        raise RuntimeExecutionError("worker_name must be a safe identifier")
    if not 1 <= max_assets_per_row <= 30:
        raise RuntimeExecutionError("max_assets_per_row must be between 1 and 30")

    processed = 0
    exact = 0
    review = 0
    failed = 0
    asset_count = 0
    from product_mvp.fields.accessories.collection import collect_accessories, RunSourceCache
    from product_mvp.fields.accessories.runtime import load_authorization, seal_collection, persist_collection, reuse_collection
    from product_mvp.fields.accessories.runtime import load_run_collections, hydrate_run_cache
    collection_cache = None
    with psycopg.connect(database_url) as connection:
        for _ in range(max_rows):
            with connection.transaction():
                row = _claim_next_row(
                    connection,
                    adapter_run_id=adapter_run_id,
                    worker_name=worker_name,
                    lease_seconds=lease_seconds,
                )
                if row is None:
                    break
                identity_job_id, _ = _start_stage_job(
                    connection, row=row, stage_code="IDENTITY"
                )
                extraction_job_id, _ = _start_stage_job(
                    connection, row=row, stage_code="EXTRACTION"
                )
                source_job_id = None
                if asset_archive is not None:
                    source_job_id, _ = _start_stage_job(
                        connection, row=row, stage_code="SOURCE_CAPTURE"
                    )

            processed += 1
            try:
                discovery = adapter.discover(row.scope.part_number)
                candidate = _select_unique_exact(discovery)
                if candidate is None:
                    with connection.transaction():
                        _finish_job(
                            connection,
                            identity_job_id,
                            {
                                "identityStatus": discovery.status.value,
                                "uniqueExact": False,
                                "candidateCount": len(discovery.candidates),
                                "partNumberValueIncluded": False,
                                "proofVersion": "MERRILL_OFFICIAL_DISCOVERY_V2",
                                "sources": adapter.discovery_evidence,
                            },
                        )
                        _cancel_job(connection, extraction_job_id, "NO_UNIQUE_EXACT_IDENTITY")
                        if source_job_id is not None:
                            _cancel_job(
                                connection, source_job_id, "NO_UNIQUE_EXACT_IDENTITY"
                            )
                        _finish_row(connection, row, final_status="SUCCEEDED")
                    review += 1
                    continue

                extraction: ExtractionResult = adapter.extract(candidate)
                from product_mvp.adapter_contract import part_numbers_match
                if (extraction.source_document is None or extraction.identity is None or not extraction.identity.exact
                        or not part_numbers_match(extraction.requested_part_number, row.scope.part_number)
                        or not part_numbers_match(extraction.identity.observed_part_number, row.scope.part_number)
                        or extraction.identity.provenance.source_sha256 != extraction.source_document.sha256):
                    raise RuntimeExecutionError('Collection requires exact extraction bound to primary bytes')
                with connection.transaction():
                    _heartbeat(connection, row, lease_seconds)
                    collection_scope, collection_policy, collection_snapshot = load_authorization(
                        connection, row.scope.adapter_row_run_id)
                    stored_collection = connection.execute('''SELECT payload,payload_sha256
                        FROM runtime_accessories_collections WHERE adapter_row_run_id=%s''',
                        (row.scope.adapter_row_run_id,)).fetchone()
                    durable_records = load_run_collections(connection, adapter_run_id) if collection_scope is not None and collection_cache is None else []
                collection_payload = None
                if collection_scope is not None:
                    if collection_cache is None:
                        collection_cache = RunSourceCache(collection_scope.run_id)
                        hydrate_run_cache(durable_records, scope=collection_scope, source_policy=collection_policy,
                            input_snapshot_id=collection_snapshot, storage_root=storage_root, cache=collection_cache)
                    if stored_collection:
                        collection_payload = reuse_collection({'payload': stored_collection[0], 'sha256': stored_collection[1]},
                            scope=collection_scope, source_policy=collection_policy, input_snapshot_id=collection_snapshot,
                            primary=extraction.source_document, storage_root=storage_root)
                    else:
                        collection = collect_accessories(scope=collection_scope, primary=extraction.source_document,
                            source_policy=collection_policy, http=adapter.http, storage_root=storage_root,
                            cache=collection_cache)
                        collection_payload = seal_collection(collection, scope=collection_scope,
                            source_policy=collection_policy, input_snapshot_id=collection_snapshot,
                            primary=extraction.source_document)
                with connection.transaction():
                    _heartbeat(connection, row, lease_seconds)
                    refreshed_scope = load_runtime_row_scope(
                        connection, row.scope.adapter_row_run_id
                    )
                    refreshed_row = ClaimedRuntimeRow(
                        scope=refreshed_scope,
                        source_row_number=row.source_row_number,
                        lease_token=row.lease_token,
                        rule_version=row.rule_version,
                        adapter_version=row.adapter_version,
                    )
                    persisted = persist_exact_extraction(
                        connection,
                        scope=refreshed_row.scope,
                        extraction=extraction,
                        identity_job_run_id=identity_job_id,
                        extraction_job_run_id=extraction_job_id,
                        archive=archive,
                        rule_version=row.rule_version,
                        adapter_version=row.adapter_version,
                    )
                    if collection_payload is not None:
                        persist_collection(connection, row_run_id=row.scope.adapter_row_run_id,
                            job_id=extraction_job_id, payload=collection_payload)
                captured_count = 0
                invalid_count = 0
                skipped_count = 0
                if source_job_id is not None and asset_archive is not None:
                    image_index = 0
                    for asset_candidate in extraction.assets[:max_assets_per_row]:
                        if _is_placeholder_asset(asset_candidate):
                            with connection.transaction():
                                _record_asset_issue(
                                    connection,
                                    row=refreshed_row,
                                    job_id=source_job_id,
                                    candidate=asset_candidate,
                                    code="PLACEHOLDER_ASSET_REJECTED",
                                    severity="INFO",
                                )
                            skipped_count += 1
                            continue
                        try:
                            captured = capture_asset(
                                http=adapter.http,
                                candidate=asset_candidate,
                                archive=asset_archive,
                            )
                            if captured.validation.status is not AssetValidationStatus.VALID:
                                with connection.transaction():
                                    _record_asset_issue(
                                        connection,
                                        row=refreshed_row,
                                        job_id=source_job_id,
                                        candidate=asset_candidate,
                                        code=(
                                            captured.validation.review_reason
                                            or "ASSET_BYTE_VALIDATION_FAILED"
                                        ),
                                    )
                                invalid_count += 1
                                continue
                            role = _asset_role(asset_candidate, image_index)
                            with connection.transaction():
                                _heartbeat(connection, refreshed_row, lease_seconds)
                                stored_asset = persist_captured_asset(
                                    connection,
                                    scope=load_runtime_row_scope(
                                        connection, row.scope.adapter_row_run_id
                                    ),
                                    candidate_id=persisted.candidate_id,
                                    captured=captured,
                                    source_capture_job_run_id=source_job_id,
                                    role=role,
                                    archive_store=next((store for store in (
                                        'raw/merrill-runtime', 'media/merrill-runtime')
                                        if asset_archive.root == (storage_root / store).resolve()), None),
                                )
                                if asset_candidate.kind is AssetKind.DOCUMENT:
                                    from dataclasses import replace
                                    from urllib.parse import urlsplit
                                    from product_mvp.evidence.official_pdf import official_pdf_evidence
                                    from product_mvp.evidence.claims import atomic_claims, persist_atomic_claims
                                    # Supplement the official page only; external fallback keeps its own NO_SOURCE gate.
                                    if urlsplit(captured.document.final_url).hostname in {'merrillmfg.com', 'www.merrillmfg.com'}:
                                        pdf_fields = official_pdf_evidence(captured.document, row.scope.part_number)
                                        pdf_claims = atomic_claims(replace(extraction, evidence=pdf_fields, source_document=captured.document))
                                        persist_atomic_claims(connection, product_row_id=row.scope.product_row_id,
                                            source_snapshot_id=stored_asset.source_snapshot_id, source_type='PDF',
                                            rule_version=row.rule_version, claims=pdf_claims,
                                            created_by_job_run_id=extraction_job_id)
                            captured_count += 1
                            asset_count += 1
                            if asset_candidate.kind is AssetKind.IMAGE:
                                image_index += 1
                        except Exception as asset_error:
                            with connection.transaction():
                                _record_asset_issue(
                                    connection,
                                    row=refreshed_row,
                                    job_id=source_job_id,
                                    candidate=asset_candidate,
                                    code=type(asset_error).__name__,
                                )
                            invalid_count += 1

                with connection.transaction():
                    _finish_job(
                        connection,
                        identity_job_id,
                        {
                            "identityStatus": "EXACT",
                            "candidateId": persisted.candidate_id,
                            "sourceSnapshotId": persisted.source_snapshot_id,
                            "partNumberValueIncluded": False,
                        },
                    )
                    _finish_job(
                        connection,
                        extraction_job_id,
                        {
                            "evidenceCount": len(persisted.evidence_ids),
                            "fieldCandidateCount": len(persisted.field_candidate_ids),
                            "assetCandidateCount": len(extraction.assets),
                            "aiUsed": False,
                            "partNumberValueIncluded": False,
                        },
                    )
                    if source_job_id is not None:
                        _finish_job(
                            connection,
                            source_job_id,
                            {
                                "candidateCount": min(
                                    len(extraction.assets), max_assets_per_row
                                ),
                                "capturedCount": captured_count,
                                "invalidCount": invalid_count,
                                "skippedCount": skipped_count,
                                "allAssetsPendingReview": True,
                            },
                        )
                    _finish_row(connection, refreshed_row, final_status="SUCCEEDED")
                exact += 1
                review += 1
            except Exception as exc:
                error_code = type(exc).__name__
                with connection.transaction():
                    _fail_job(connection, identity_job_id, error_code)
                    _fail_job(connection, extraction_job_id, error_code)
                    if source_job_id is not None:
                        _fail_job(connection, source_job_id, error_code)
                    _finish_row(
                        connection,
                        row,
                        final_status="FAILED",
                        error_code=error_code,
                    )
                failed += 1
                review += 1

        with connection.transaction():
            adapter_status = _finalize_run(connection, adapter_run_id)
        report = build_runtime_report(connection, adapter_run_id=adapter_run_id)

    report_path = _write_runtime_report(storage_root, report)
    return RuntimeExecutionSummary(
        adapter_run_id=adapter_run_id,
        processed_count=processed,
        exact_count=exact,
        review_count=review,
        failed_count=failed,
        asset_count=asset_count,
        adapter_run_status=adapter_status,
        report_path=str(report_path),
    )


@contextmanager
def merrill_runtime_adapter(context: ProjectContextDocument, storage_root: Path):
    """Server/CLI-owned deterministic evidence client; never an AI client."""
    if context.payload.identity.manufacturer.casefold() != "merrill":
        raise RuntimeExecutionError("Merrill runtime requires manufacturer=Merrill")
    official_tiers = [tier for tier in context.payload.source_policy.tiers
                      if tier.tier is SourceTier.OFFICIAL and tier.enabled]
    if len(official_tiers) != 1 or not official_tiers[0].domains:
        raise RuntimeExecutionError("Project Context must enable one OFFICIAL source tier")
    official = official_tiers[0]
    policy = DomainPolicy(
        allowed_hosts=frozenset(official.domains),
        allowed_redirect_hosts=frozenset(official.domains),
        allow_subdomains=official.include_subdomains,
    )
    with httpx.Client(
        follow_redirects=False, timeout=httpx.Timeout(30.0),
        headers={"User-Agent": "ProductDataMVP/0.1 (read-only evidence capture)"},
    ) as raw_client:
        yield MerrillAdapter(
            http=SafeHttpClient(policy=policy, client=raw_client,
                                minimum_request_interval_seconds=1.0),
            base_url=f"https://{official.domains[0]}",
            archive=SourceArchive(storage_root / "raw" / "merrill-discovery"),
        )


def parser() -> argparse.ArgumentParser:
    command = argparse.ArgumentParser(
        description="Execute a leased Merrill pilot and stop for operator review."
    )
    command.add_argument("--project-id", required=True)
    command.add_argument("--adapter-run-id", type=int, required=True)
    command.add_argument("--project-config")
    command.add_argument("--max-rows", type=int, default=3)
    command.add_argument("--lease-seconds", type=int, default=900)
    command.add_argument("--worker-name", default="local-merrill-pilot")
    command.add_argument("--capture-assets", action="store_true")
    command.add_argument("--max-assets-per-row", type=int, default=12)
    command.add_argument("--fallback-manifest", type=Path, help="Opt in to allowlisted PDF capture for successful NO_SOURCE rows")
    command.add_argument(
        "--live",
        action="store_true",
        help="Required acknowledgement that public manufacturer pages will be requested.",
    )
    return command


def main() -> None:
    args = parser().parse_args()
    if not args.live:
        raise SystemExit("Manufacturer requests are disabled unless --live is supplied")
    if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", args.project_id) is None:
        raise SystemExit("Invalid project_id")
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
    with merrill_runtime_adapter(context, storage_root) as adapter:
        summary = execute_runtime(
            database_url,
            adapter_run_id=args.adapter_run_id,
            adapter=adapter,
            archive=SourceArchive(storage_root / "raw" / "merrill-runtime"),
            asset_archive=(
                SourceArchive(storage_root / "media" / "merrill-runtime")
                if args.capture_assets
                else None
            ),
            storage_root=storage_root,
            worker_name=args.worker_name,
            lease_seconds=args.lease_seconds,
            max_rows=args.max_rows,
            max_assets_per_row=args.max_assets_per_row,
        )
    if args.fallback_manifest:
        from product_mvp.runtime.fallback import capture_one
        with psycopg.connect(database_url) as connection:
            report = build_runtime_report(connection, adapter_run_id=args.adapter_run_id)
        for row in report["rows"]:
            if row["identityStatus"] == "NO_SOURCE" and row["rowRunStatus"] == "SUCCEEDED":
                capture_one(database_url, adapter_run_id=args.adapter_run_id,
                            part_number=row["partNumber"], context=context,
                            manifest_path=args.fallback_manifest, storage_root=storage_root)
    print(
        json.dumps(
            {
                "projectId": args.project_id,
                "adapterRunId": summary.adapter_run_id,
                "processedCount": summary.processed_count,
                "exactCount": summary.exact_count,
                "reviewCount": summary.review_count,
                "failedCount": summary.failed_count,
                "assetCount": summary.asset_count,
                "adapterRunStatus": summary.adapter_run_status,
                "reportPath": summary.report_path,
                "partNumberValuesPrinted": False,
                "aiUsed": False,
                "originalGoogleSheetModified": False,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
