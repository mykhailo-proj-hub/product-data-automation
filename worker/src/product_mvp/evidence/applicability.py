from __future__ import annotations

from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any, Iterable

from product_mvp.adapter_contract import ClaimScope, ClaimStatus, FieldEvidence
from product_mvp.runtime.contracts import RuntimePersistenceError, RuntimeRowScope


class ApplicabilityDecision(StrEnum):
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    AMBIGUOUS = "AMBIGUOUS"


@dataclass(frozen=True, slots=True)
class RecordedApplicability:
    decision_id: int
    decision: ApplicabilityDecision
    claim_scope: ClaimScope


def record_source_applicability(
    connection: Any,
    *,
    scope: RuntimeRowScope,
    candidate_id: int,
    source_snapshot_id: int,
    review_job_run_id: int,
    decision: ApplicabilityDecision,
    claim_scope: ClaimScope,
    reviewer: str,
    reason: str,
    supporting_excerpt: str,
) -> RecordedApplicability:
    """Append one explicit human decision about PDF/media applicability."""

    if scope.row_status != "RUNNING":
        raise RuntimePersistenceError("Runtime row must hold an active lease")
    if not reviewer.strip() or not reason.strip() or not supporting_excerpt.strip():
        raise RuntimePersistenceError(
            "Reviewer, reason, and supporting excerpt are required"
        )

    values = (
        decision.value,
        claim_scope.value,
        reviewer.strip(),
        reason.strip(),
        supporting_excerpt.strip(),
    )
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT id, decision, claim_scope, reviewer, reason, supporting_excerpt
            FROM source_applicability_decisions
            WHERE adapter_row_run_id = %s AND source_snapshot_id = %s
            ORDER BY id
            """,
            (scope.adapter_row_run_id, source_snapshot_id),
        )
        existing = cursor.fetchone()
        if existing is not None:
            existing_values = tuple(str(value) for value in existing[1:])
            if existing_values != values:
                raise RuntimePersistenceError(
                    "Source already has a different applicability decision"
                )
            return RecordedApplicability(
                decision_id=int(existing[0]),
                decision=decision,
                claim_scope=claim_scope,
            )

        cursor.execute(
            """
            INSERT INTO source_applicability_decisions (
                adapter_row_run_id, candidate_id, source_snapshot_id,
                decision, claim_scope, supporting_excerpt, method,
                reviewer, reason, created_by_job_run_id
            )
            VALUES (%s, %s, %s, %s, %s, %s, 'HUMAN', %s, %s, %s)
            RETURNING id
            """,
            (
                scope.adapter_row_run_id,
                candidate_id,
                source_snapshot_id,
                decision.value,
                claim_scope.value,
                supporting_excerpt.strip(),
                reviewer.strip(),
                reason.strip(),
                review_job_run_id,
            ),
        )
        created = cursor.fetchone()
        if created is None:
            raise RuntimePersistenceError("Applicability decision insert returned no ID")
    return RecordedApplicability(
        decision_id=int(created[0]),
        decision=decision,
        claim_scope=claim_scope,
    )


def approve_pdf_table_evidence(
    connection: Any,
    *,
    scope: RuntimeRowScope,
    candidate_id: int,
    source_snapshot_id: int,
    evidence: Iterable[FieldEvidence],
) -> tuple[FieldEvidence, ...]:
    """Promote review-only PDF cells after a recorded exact-scope approval."""

    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT source.content_sha256
            FROM source_applicability_decisions AS decision
            JOIN source_snapshots AS source ON source.id = decision.source_snapshot_id
            WHERE decision.adapter_row_run_id = %s
              AND decision.candidate_id = %s
              AND decision.source_snapshot_id = %s
              AND decision.decision = 'APPROVED'
              AND decision.claim_scope = 'EXACT_VARIANT'
            """,
            (scope.adapter_row_run_id, candidate_id, source_snapshot_id),
        )
        approved = cursor.fetchone()
    if approved is None:
        raise RuntimePersistenceError(
            "PDF source needs an explicit exact-variant applicability approval"
        )
    source_sha256 = str(approved[0])
    output: list[FieldEvidence] = []
    for item in evidence:
        if item.claim_scope is not ClaimScope.EXACT_VARIANT:
            raise RuntimePersistenceError("Only exact-variant PDF cells may be promoted")
        if item.provenance.source_sha256 != source_sha256:
            raise RuntimePersistenceError("PDF evidence crossed source snapshot boundaries")
        output.append(
            replace(
                item,
                claim_status=ClaimStatus.SUPPORTED_CURRENT,
                review_required=False,
                review_reason=None,
            )
        )
    return tuple(output)
