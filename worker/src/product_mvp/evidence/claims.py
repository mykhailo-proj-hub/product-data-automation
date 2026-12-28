from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Iterable

from psycopg.types.json import Jsonb

from product_mvp.adapter_contract import (
    ClaimScope,
    ClaimStatus,
    ExtractionResult,
    FieldEvidence,
)


CLAIM_LEDGER_VERSION = "ATOMIC_CLAIM_LEDGER_V1"
_SUPPORTED = frozenset(
    {ClaimStatus.SUPPORTED_CURRENT, ClaimStatus.SUPPORTED_ARCHIVED_OFFICIAL}
)


class ClaimLedgerError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class AtomicClaim:
    claim_id: str
    field: str
    value: Any
    source_label: str
    source_url: str
    source_sha256: str
    excerpt: str
    method: str
    claim_status: ClaimStatus
    claim_scope: ClaimScope
    review_required: bool
    review_reason: str | None


def _canonical_json(value: object) -> str:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    except (TypeError, ValueError) as exc:
        raise ClaimLedgerError("Evidence value must be finite JSON") from exc


def _claim_id(item: FieldEvidence) -> str:
    payload = {
        "field": item.field,
        "value": item.value,
        "sourceLabel": item.source_label,
        "sourceUrl": item.provenance.url,
        "sourceSha256": item.provenance.source_sha256,
        "excerpt": item.provenance.excerpt,
        "method": item.provenance.method,
        "claimStatus": item.claim_status.value,
        "claimScope": item.claim_scope.value,
        "reviewRequired": item.review_required,
        "reviewReason": item.review_reason,
    }
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _validate_item(item: FieldEvidence, extraction: ExtractionResult) -> None:
    if not item.field.strip() or item.value is None:
        raise ClaimLedgerError("Atomic evidence requires a field and value")
    if isinstance(item.value, str) and not item.value.strip():
        raise ClaimLedgerError("Atomic evidence cannot store a blank value")
    if len(item.provenance.source_sha256) != 64:
        raise ClaimLedgerError("Atomic evidence requires a source SHA-256")
    _canonical_json(item.value)

    supported = item.claim_status in _SUPPORTED
    if supported:
        if extraction.identity is None or not extraction.identity.exact:
            raise ClaimLedgerError("Supported evidence requires an exact identity")
        if item.claim_scope is not ClaimScope.EXACT_VARIANT:
            raise ClaimLedgerError(
                "Family evidence needs explicit applicability approval before support"
            )
        if item.review_required:
            raise ClaimLedgerError("Supported evidence cannot still require review")
        if item.claim_status is ClaimStatus.SUPPORTED_ARCHIVED_OFFICIAL:
            raise ClaimLedgerError(
                "Archived official evidence needs a separate human approval record"
            )
    elif not item.review_required:
        raise ClaimLedgerError("Unsupported evidence must remain in review")


def atomic_claims(extraction: ExtractionResult) -> tuple[AtomicClaim, ...]:
    claims: list[AtomicClaim] = []
    seen: set[str] = set()
    for item in extraction.evidence:
        _validate_item(item, extraction)
        claim_id = _claim_id(item)
        if claim_id in seen:
            continue
        seen.add(claim_id)
        claims.append(
            AtomicClaim(
                claim_id=claim_id,
                field=item.field,
                value=item.value,
                source_label=item.source_label,
                source_url=item.provenance.url,
                source_sha256=item.provenance.source_sha256,
                excerpt=item.provenance.excerpt,
                method=item.provenance.method,
                claim_status=item.claim_status,
                claim_scope=item.claim_scope,
                review_required=item.review_required,
                review_reason=item.review_reason,
            )
        )
    return tuple(claims)


def claim_ledger_summary(claims: Iterable[AtomicClaim]) -> dict[str, Any]:
    items = tuple(claims)
    return {
        "schemaVersion": CLAIM_LEDGER_VERSION,
        "claimCount": len(items),
        "supportedCurrentCount": sum(
            item.claim_status is ClaimStatus.SUPPORTED_CURRENT for item in items
        ),
        "conflictCount": sum(
            item.claim_status is ClaimStatus.CONFLICT for item in items
        ),
        "reviewCount": sum(item.review_required for item in items),
        "exactVariantCount": sum(
            item.claim_scope is ClaimScope.EXACT_VARIANT for item in items
        ),
        "familySeriesCount": sum(
            item.claim_scope is ClaimScope.FAMILY_SERIES for item in items
        ),
        # This is a claim-set property, not row readiness. Required-field
        # completeness is evaluated later by the project schema/READY gate.
        "allClaimsSupportedExact": bool(items) and all(
            item.claim_status is ClaimStatus.SUPPORTED_CURRENT
            and item.claim_scope is ClaimScope.EXACT_VARIANT
            and not item.review_required
            for item in items
        ),
    }


def persist_atomic_claims(
    connection: Any,
    *,
    product_row_id: int,
    source_snapshot_id: int,
    source_type: str,
    rule_version: str,
    claims: Iterable[AtomicClaim],
    created_by_job_run_id: int | None = None,
) -> tuple[int, ...]:
    """Idempotently append validated claims to the database evidence ledger."""

    ids: list[int] = []
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT content_sha256
            FROM source_snapshots
            WHERE id = %s
              AND product_row_id = %s
              AND is_frozen
            """,
            (source_snapshot_id, product_row_id),
        )
        snapshot = cursor.fetchone()
        if snapshot is None:
            raise ClaimLedgerError(
                "Atomic claims require their own frozen source snapshot"
            )
        snapshot_sha256 = str(snapshot[0])
        for item in claims:
            if item.source_sha256 != snapshot_sha256:
                raise ClaimLedgerError(
                    "Atomic claim SHA-256 does not match its source snapshot"
                )
            if item.claim_status in _SUPPORTED and (
                item.claim_scope is not ClaimScope.EXACT_VARIANT
                or item.review_required
            ):
                raise ClaimLedgerError(
                    "Supported database claim must be approved exact-variant evidence"
                )
            if item.claim_status not in _SUPPORTED and not item.review_required:
                raise ClaimLedgerError(
                    "Unsupported database claim must remain in review"
                )
            transformation = item.method
            if item.review_reason:
                transformation = f"{transformation}; review={item.review_reason}"
            cursor.execute(
                """
                SELECT id
                FROM evidence
                WHERE product_row_id = %s
                  AND source_snapshot_id = %s
                  AND field_name = %s
                  AND raw_value = %s
                  AND transformation = %s
                  AND claim_status = %s
                  AND claim_scope = %s
                  AND created_by_job_run_id IS NOT DISTINCT FROM %s
                ORDER BY id
                LIMIT 1
                """,
                (
                    product_row_id,
                    source_snapshot_id,
                    item.field,
                    Jsonb(item.value),
                    transformation,
                    item.claim_status.value,
                    item.claim_scope.value,
                    created_by_job_run_id,
                ),
            )
            existing = cursor.fetchone()
            if existing is not None:
                ids.append(int(existing[0]))
                continue
            cursor.execute(
                """
                INSERT INTO evidence (
                    product_row_id,
                    source_snapshot_id,
                    field_name,
                    source_url_or_file,
                    source_type,
                    supporting_excerpt,
                    raw_value,
                    normalized_value,
                    transformation,
                    rule_version,
                    created_by_job_run_id,
                    claim_status,
                    claim_scope
                )
                VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                )
                RETURNING id
                """,
                (
                    product_row_id,
                    source_snapshot_id,
                    item.field,
                    item.source_url,
                    source_type,
                    item.excerpt,
                    Jsonb(item.value),
                    Jsonb(item.value),
                    transformation,
                    rule_version,
                    created_by_job_run_id,
                    item.claim_status.value,
                    item.claim_scope.value,
                ),
            )
            created = cursor.fetchone()
            if created is None:
                raise ClaimLedgerError("Evidence insert did not return an ID")
            ids.append(int(created[0]))
    return tuple(ids)
