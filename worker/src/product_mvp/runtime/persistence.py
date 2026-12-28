from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from psycopg.types.json import Jsonb

from product_mvp.runtime.contracts import RuntimePersistenceError, RuntimeRowScope
from product_mvp.adapter_contract import ExtractionResult, part_numbers_match
from product_mvp.evidence.claims import atomic_claims, persist_atomic_claims
from product_mvp.evidence.archive import SourceArchive


@dataclass(frozen=True, slots=True)
class PersistedExtraction:
    candidate_id: int
    source_snapshot_id: int
    identity_decision_id: int
    evidence_ids: tuple[int, ...]
    field_candidate_ids: tuple[int, ...]
    archive_blob_path: str
    archive_manifest_path: str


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


def load_runtime_row_scope(connection: Any, adapter_row_run_id: int) -> RuntimeRowScope:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT run.id,
                   row_run.id,
                   row.id,
                   run.project_id,
                   run.project_context_version_id,
                   row.part_number,
                   row.part_number_sha256,
                   row_run.status
            FROM adapter_row_runs AS row_run
            JOIN adapter_runs AS run ON run.id = row_run.adapter_run_id
            JOIN product_rows AS row ON row.id = row_run.product_row_id
            WHERE row_run.id = %s
            """,
            (adapter_row_run_id,),
        )
        record = cursor.fetchone()
    if record is None:
        raise RuntimePersistenceError("Adapter row run does not exist")
    return RuntimeRowScope(
        adapter_run_id=int(record[0]),
        adapter_row_run_id=int(record[1]),
        product_row_id=int(record[2]),
        project_id=str(record[3]),
        project_context_version_id=int(record[4]),
        part_number=str(record[5]),
        part_number_sha256=str(record[6]),
        row_status=str(record[7]),
    )


def persist_exact_extraction(
    connection: Any,
    *,
    scope: RuntimeRowScope,
    extraction: ExtractionResult,
    identity_job_run_id: int,
    extraction_job_run_id: int,
    archive: SourceArchive,
    rule_version: str,
    adapter_version: str,
    source_tier: str = "OFFICIAL",
) -> PersistedExtraction:
    """Persist one parsed exact product into the guarded runtime ledger.

    The caller owns the database transaction and must hold an active row lease
    with RUNNING IDENTITY and EXTRACTION jobs. No network request happens here.
    """

    if scope.row_status != "RUNNING":
        raise RuntimePersistenceError("Runtime row must hold an active lease")
    if source_tier != "OFFICIAL":
        raise RuntimePersistenceError(
            "Non-official identity requires a separate human approval flow"
        )
    if not rule_version.strip() or not adapter_version.strip():
        raise RuntimePersistenceError("Rule and adapter versions are required")
    identity = extraction.identity
    document = extraction.source_document
    if identity is None or document is None or not identity.exact:
        raise RuntimePersistenceError(
            "Exact identity and its parsed source document are required"
        )
    if not part_numbers_match(scope.part_number, extraction.requested_part_number):
        raise RuntimePersistenceError("Extraction Part # differs from runtime input")
    if not part_numbers_match(scope.part_number, identity.observed_part_number):
        raise RuntimePersistenceError("Observed Part # differs from runtime input")
    if document.sha256 != identity.provenance.source_sha256:
        raise RuntimePersistenceError("Identity is not bound to the parsed source bytes")

    claims = atomic_claims(extraction)
    if any(item.source_sha256 != document.sha256 for item in claims):
        raise RuntimePersistenceError("Evidence crossed source snapshot boundaries")
    archived = archive.archive(document)
    normalized_url = _canonical_url(identity.url)
    source_domain = (urlsplit(identity.url).hostname or "").casefold().rstrip(".")
    snapshot_domain = (document.final_url and urlsplit(document.final_url).hostname or "")
    snapshot_domain = snapshot_domain.casefold().rstrip(".")
    if not source_domain or not snapshot_domain:
        raise RuntimePersistenceError("Manufacturer source URL has no hostname")

    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT id, part_seen, source_tier
            FROM product_candidates
            WHERE product_row_id = %s AND normalized_url = %s
            """,
            (scope.product_row_id, normalized_url),
        )
        candidate = cursor.fetchone()
        if candidate is None:
            cursor.execute(
                """
                INSERT INTO product_candidates (
                    product_row_id, source_url, normalized_url, source_domain,
                    source_type, rank, part_seen, identity_status,
                    identity_reason, created_by_job_run_id, source_tier
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, 'PROPOSED', %s, %s, %s)
                RETURNING id
                """,
                (
                    scope.product_row_id,
                    identity.url,
                    normalized_url,
                    source_domain,
                    "MANUFACTURER_PRODUCT_PAGE",
                    max(identity.rank, 1),
                    identity.observed_part_number,
                    extraction.reason,
                    identity_job_run_id,
                    source_tier,
                ),
            )
            created_candidate = cursor.fetchone()
            if created_candidate is None:
                raise RuntimePersistenceError("Candidate insert returned no ID")
            candidate_id = int(created_candidate[0])
        else:
            candidate_id = int(candidate[0])
            if (
                not part_numbers_match(str(candidate[1] or ""), scope.part_number)
                or str(candidate[2]) != source_tier
            ):
                raise RuntimePersistenceError("Stored candidate conflicts with runtime identity")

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
                    "HTML",
                    document.fetched_at,
                    document.status_code,
                    document.sha256,
                    document.content_type,
                    archived.blob_path,
                    Jsonb(
                        {
                            "archiveManifest": archived.manifest_path,
                            "requestedUrl": document.requested_url,
                            "captureMethod": document.method,
                            "adapterVersion": adapter_version,
                        }
                    ),
                    identity_job_run_id,
                    snapshot_domain,
                    source_tier,
                ),
            )
            created_snapshot = cursor.fetchone()
            if created_snapshot is None:
                raise RuntimePersistenceError("Source snapshot insert returned no ID")
            source_snapshot_id = int(created_snapshot[0])
        else:
            source_snapshot_id = int(snapshot[0])
            if int(snapshot[1]) != candidate_id:
                raise RuntimePersistenceError(
                    "Frozen source snapshot belongs to another candidate"
                )

        cursor.execute(
            """
            SELECT id, candidate_id, source_snapshot_id,
                   expected_part_sha256, observed_part
            FROM candidate_identity_decisions
            WHERE adapter_row_run_id = %s AND decision = 'APPROVED'
            """,
            (scope.adapter_row_run_id,),
        )
        decision = cursor.fetchone()
        if decision is None:
            cursor.execute(
                """
                INSERT INTO candidate_identity_decisions (
                    adapter_row_run_id, candidate_id, source_snapshot_id,
                    decision, match_kind, expected_part_sha256, observed_part,
                    supporting_excerpt, method, reason, created_by_job_run_id
                )
                VALUES (
                    %s, %s, %s, 'APPROVED', 'EXACT', %s, %s,
                    %s, 'DETERMINISTIC', %s, %s
                )
                RETURNING id
                """,
                (
                    scope.adapter_row_run_id,
                    candidate_id,
                    source_snapshot_id,
                    scope.part_number_sha256,
                    identity.observed_part_number,
                    identity.provenance.excerpt,
                    "Normalized-exact Part # on approved official source",
                    identity_job_run_id,
                ),
            )
            created_decision = cursor.fetchone()
            if created_decision is None:
                raise RuntimePersistenceError("Identity decision insert returned no ID")
            identity_decision_id = int(created_decision[0])
        else:
            identity_decision_id = int(decision[0])
            if (
                int(decision[1]) != candidate_id
                or int(decision[2]) != source_snapshot_id
                or str(decision[3]) != scope.part_number_sha256
                or not part_numbers_match(str(decision[4] or ""), scope.part_number)
            ):
                raise RuntimePersistenceError(
                    "Existing identity approval conflicts with current extraction"
                )

    evidence_ids = persist_atomic_claims(
        connection,
        product_row_id=scope.product_row_id,
        source_snapshot_id=source_snapshot_id,
        source_type="HTML",
        rule_version=rule_version,
        claims=claims,
        created_by_job_run_id=extraction_job_run_id,
    )
    # Local import avoids a module cycle: the field layer reuses the runtime
    # scope type but remains independently testable.
    from product_mvp.runtime.candidates import (
        persist_supported_field_candidates,
    )

    field_candidates = persist_supported_field_candidates(
        connection,
        scope=scope,
        claims=claims,
        evidence_ids=evidence_ids,
        source_snapshot_hash=document.sha256,
        extraction_job_run_id=extraction_job_run_id,
        rule_version=rule_version,
        adapter_version=adapter_version,
    )
    return PersistedExtraction(
        candidate_id=candidate_id,
        source_snapshot_id=source_snapshot_id,
        identity_decision_id=identity_decision_id,
        evidence_ids=evidence_ids,
        field_candidate_ids=tuple(
            item.field_candidate_id for item in field_candidates
        ),
        archive_blob_path=archived.blob_path,
        archive_manifest_path=archived.manifest_path,
    )
