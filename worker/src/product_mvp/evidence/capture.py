from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit

from psycopg.types.json import Jsonb

from product_mvp.adapter_contract import AssetCandidate, AssetKind, SourceDocument
from product_mvp.evidence.validation import (
    AssetValidationStatus,
    ValidatedAsset,
    validate_asset_bytes,
)
from product_mvp.runtime.contracts import RuntimePersistenceError, RuntimeRowScope
from product_mvp.integrations.http import SafeHttpClient
from product_mvp.evidence.archive import ArchivedSource, SourceArchive


class AssetRole(StrEnum):
    PRIMARY_IMAGE = "PRIMARY_IMAGE"
    GALLERY_IMAGE = "GALLERY_IMAGE"
    SPECIFICATION_SHEET = "SPECIFICATION_SHEET"
    MANUAL = "MANUAL"
    OTHER = "OTHER"


@dataclass(frozen=True, slots=True)
class CapturedAsset:
    candidate: AssetCandidate
    document: SourceDocument
    validation: ValidatedAsset
    archived: ArchivedSource

    @property
    def review_required(self) -> bool:
        return (
            self.candidate.review_required
            or self.validation.status is not AssetValidationStatus.VALID
        )

    @property
    def review_reasons(self) -> tuple[str, ...]:
        return tuple(
            reason
            for reason in (
                self.candidate.review_reason,
                self.validation.review_reason,
            )
            if reason
        )


@dataclass(frozen=True, slots=True)
class PersistedAsset:
    source_snapshot_id: int
    asset_id: int
    archive_blob_path: str
    archive_manifest_path: str


def capture_asset(
    *,
    http: SafeHttpClient,
    candidate: AssetCandidate,
    archive: SourceArchive,
) -> CapturedAsset:
    """Download, freeze, and validate one allowlisted asset candidate.

    Byte validation does not approve variant applicability. Every stored asset
    stays pending until a reviewer explicitly accepts it for export.
    """

    expected_mime_types = (
        ("image/*",)
        if candidate.kind is AssetKind.IMAGE
        else ("application/pdf",)
    )
    document = http.get(candidate.url, expected_mime_types=expected_mime_types)
    archived = archive.archive(document)
    validation = validate_asset_bytes(
        kind=candidate.kind,
        filename=candidate.filename,
        body=document.body,
        content_type=document.content_type,
    )
    return CapturedAsset(
        candidate=candidate,
        document=document,
        validation=validation,
        archived=archived,
    )


def persist_captured_asset(
    connection: Any,
    *,
    scope: RuntimeRowScope,
    candidate_id: int,
    captured: CapturedAsset,
    source_capture_job_run_id: int,
    role: AssetRole,
    source_tier: str = "OFFICIAL",
    archive_store: str | None = None,
) -> PersistedAsset:
    """Persist validated bytes without selecting them for final export."""

    if scope.row_status != "RUNNING":
        raise RuntimePersistenceError("Runtime row must hold an active lease")
    if archive_store is not None and archive_store not in {"raw/merrill-runtime", "media/merrill-runtime"}:
        raise RuntimePersistenceError("Asset archive store is not an allowed runtime store")
    if captured.validation.status is not AssetValidationStatus.VALID:
        raise RuntimePersistenceError("Invalid or mismatched asset bytes cannot be persisted")
    if captured.document.sha256 != captured.validation.sha256:
        raise RuntimePersistenceError("Asset validation is not bound to captured bytes")
    if source_tier != "OFFICIAL":
        raise RuntimePersistenceError(
            "Non-official assets require a separate human approval flow"
        )
    if captured.candidate.kind is AssetKind.IMAGE and role not in {
        AssetRole.PRIMARY_IMAGE,
        AssetRole.GALLERY_IMAGE,
    }:
        raise RuntimePersistenceError("Image asset has an incompatible role")
    if captured.candidate.kind is AssetKind.DOCUMENT and role in {
        AssetRole.PRIMARY_IMAGE,
        AssetRole.GALLERY_IMAGE,
    }:
        raise RuntimePersistenceError("Document asset has an incompatible role")

    document = captured.document
    source_domain = (urlsplit(document.final_url).hostname or "").casefold().rstrip(".")
    if not source_domain:
        raise RuntimePersistenceError("Asset source URL has no hostname")
    source_type = "IMAGE" if captured.candidate.kind is AssetKind.IMAGE else "PDF"

    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT 1
            FROM candidate_identity_decisions
            WHERE adapter_row_run_id = %s
              AND candidate_id = %s
              AND decision = 'APPROVED'
              AND match_kind = 'EXACT'
            """,
            (scope.adapter_row_run_id, candidate_id),
        )
        if cursor.fetchone() is None:
            raise RuntimePersistenceError(
                "Asset requires an exact identity approval in the current row run"
            )

        cursor.execute(
            """
            SELECT id, candidate_id
            FROM source_snapshots
            WHERE product_row_id = %s AND content_sha256 = %s
            """,
            (scope.product_row_id, document.sha256),
        )
        snapshot = cursor.fetchone()
        if snapshot is None:
            cursor.execute(
                """
                INSERT INTO source_snapshots (
                    product_row_id, candidate_id, source_url, source_type,
                    retrieved_at, http_status, content_sha256, mime_type,
                    local_locator, is_frozen, metadata, created_by_job_run_id,
                    source_domain, source_tier
                )
                VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, true, %s, %s, %s, %s
                )
                RETURNING id
                """,
                (
                    scope.product_row_id,
                    candidate_id,
                    document.final_url,
                    source_type,
                    document.fetched_at,
                    document.status_code,
                    document.sha256,
                    captured.validation.detected_mime_type,
                    captured.archived.blob_path,
                    Jsonb(
                        {
                            "archiveManifest": captured.archived.manifest_path,
                            "archiveStore": archive_store,
                            "requestedUrl": document.requested_url,
                            "captureMethod": document.method,
                            "candidateReviewRequired": captured.candidate.review_required,
                            "candidateReviewReason": captured.candidate.review_reason,
                        }
                    ),
                    source_capture_job_run_id,
                    source_domain,
                    source_tier,
                ),
            )
            created_snapshot = cursor.fetchone()
            if created_snapshot is None:
                raise RuntimePersistenceError("Asset snapshot insert returned no ID")
            source_snapshot_id = int(created_snapshot[0])
        else:
            source_snapshot_id = int(snapshot[0])
            if int(snapshot[1]) != candidate_id:
                raise RuntimePersistenceError(
                    "Frozen asset bytes belong to another product candidate"
                )

        cursor.execute(
            """
            SELECT id
            FROM assets
            WHERE product_row_id = %s
              AND source_snapshot_id = %s
              AND role = %s
              AND sha256 = %s
              AND created_by_job_run_id = %s
            """,
            (
                scope.product_row_id,
                source_snapshot_id,
                role.value,
                captured.validation.sha256,
                source_capture_job_run_id,
            ),
        )
        asset = cursor.fetchone()
        if asset is None:
            cursor.execute(
                """
                INSERT INTO assets (
                    product_row_id, source_snapshot_id, role, source_url,
                    filename, mime_type, sha256, byte_size, width_px,
                    height_px, page_count, archive_path, selected_for_export,
                    visual_review_status, created_by_job_run_id
                )
                VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, false, 'PENDING', %s
                )
                RETURNING id
                """,
                (
                    scope.product_row_id,
                    source_snapshot_id,
                    role.value,
                    document.final_url,
                    captured.candidate.filename,
                    captured.validation.detected_mime_type,
                    captured.validation.sha256,
                    captured.validation.byte_size,
                    captured.validation.width,
                    captured.validation.height,
                    captured.validation.page_count,
                    captured.archived.blob_path,
                    source_capture_job_run_id,
                ),
            )
            created_asset = cursor.fetchone()
            if created_asset is None:
                raise RuntimePersistenceError("Asset insert returned no ID")
            asset_id = int(created_asset[0])
        else:
            asset_id = int(asset[0])

    return PersistedAsset(
        source_snapshot_id=source_snapshot_id,
        asset_id=asset_id,
        archive_blob_path=captured.archived.blob_path,
        archive_manifest_path=captured.archived.manifest_path,
    )
