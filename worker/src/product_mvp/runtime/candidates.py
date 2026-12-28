from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from psycopg.types.json import Jsonb

from product_mvp.evidence.claims import AtomicClaim
from product_mvp.adapter_contract import ClaimScope, ClaimStatus
from product_mvp.runtime.contracts import RuntimePersistenceError, RuntimeRowScope


@dataclass(frozen=True, slots=True)
class PersistedFieldCandidate:
    claim_id: str
    field_name: str
    field_candidate_id: int
    evidence_id: int


def persist_supported_field_candidates(
    connection: Any,
    *,
    scope: RuntimeRowScope,
    claims: Iterable[AtomicClaim],
    evidence_ids: Iterable[int],
    source_snapshot_hash: str,
    extraction_job_run_id: int,
    rule_version: str,
    adapter_version: str,
) -> tuple[PersistedFieldCandidate, ...]:
    """Create reviewable field proposals only from current exact evidence.

    Part # is immutable input identity, not generated output. Project-field and
    database guards decide which other columns may receive proposals.
    """

    claim_items = tuple(claims)
    evidence_items = tuple(evidence_ids)
    if len(claim_items) != len(evidence_items):
        raise RuntimePersistenceError("Every atomic claim must have one evidence row")
    if scope.row_status != "RUNNING":
        raise RuntimePersistenceError("Runtime row must hold an active lease")

    persisted: list[PersistedFieldCandidate] = []
    with connection.cursor() as cursor:
        for claim, evidence_id in zip(claim_items, evidence_items, strict=True):
            if claim.field == "Part #":
                continue
            if (
                claim.claim_status is not ClaimStatus.SUPPORTED_CURRENT
                or claim.claim_scope is not ClaimScope.EXACT_VARIANT
                or claim.review_required
            ):
                continue

            cursor.execute(
                """
                SELECT field.id
                FROM product_rows AS row
                JOIN project_fields AS field
                  ON field.input_snapshot_id = row.input_snapshot_id
                 AND field.project_id = row.project_id
                WHERE row.id = %s
                  AND field.canonical_field = %s
                  AND field.selection_mode = 'yes'
                  AND field.can_propose
                  AND NOT field.immutable
                  AND EXISTS (
                      SELECT 1
                      FROM jsonb_array_elements_text(row.allowed_field_positions) AS item(value)
                      WHERE item.value::integer = field.column_index
                  )
                ORDER BY field.column_index
                LIMIT 1
                """,
                (scope.product_row_id, claim.field),
            )
            project_field = cursor.fetchone()
            if project_field is None:
                continue
            project_field_id = int(project_field[0])
            normalized = Jsonb(claim.value)

            cursor.execute(
                """
                SELECT id
                FROM field_candidates
                WHERE product_row_id = %s
                  AND project_field_id = %s
                  AND field_name = %s
                  AND normalized_value = %s
                  AND generation_method = 'DETERMINISTIC'
                  AND created_by_job_run_id = %s
                """,
                (
                    scope.product_row_id,
                    project_field_id,
                    claim.field,
                    normalized,
                    extraction_job_run_id,
                ),
            )
            candidate = cursor.fetchone()
            if candidate is None:
                cursor.execute(
                    """
                    INSERT INTO field_candidates (
                        product_row_id, project_field_id, field_name,
                        raw_value, normalized_value, confidence,
                        requires_evidence, generation_method, review_status,
                        rule_version, adapter_version, source_snapshot_hash,
                        created_by_job_run_id
                    )
                    VALUES (
                        %s, %s, %s, %s, %s, 1.0,
                        true, 'DETERMINISTIC', 'PROPOSED',
                        %s, %s, %s, %s
                    )
                    RETURNING id
                    """,
                    (
                        scope.product_row_id,
                        project_field_id,
                        claim.field,
                        Jsonb(claim.value),
                        normalized,
                        rule_version,
                        adapter_version,
                        source_snapshot_hash,
                        extraction_job_run_id,
                    ),
                )
                created = cursor.fetchone()
                if created is None:
                    raise RuntimePersistenceError("Field candidate insert returned no ID")
                field_candidate_id = int(created[0])
            else:
                field_candidate_id = int(candidate[0])

            cursor.execute(
                """
                INSERT INTO field_candidate_evidence (field_candidate_id, evidence_id)
                VALUES (%s, %s)
                ON CONFLICT (field_candidate_id, evidence_id) DO NOTHING
                """,
                (field_candidate_id, evidence_id),
            )
            persisted.append(
                PersistedFieldCandidate(
                    claim_id=claim.claim_id,
                    field_name=claim.field,
                    field_candidate_id=field_candidate_id,
                    evidence_id=evidence_id,
                )
            )
    return tuple(persisted)
