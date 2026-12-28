BEGIN;

ALTER TABLE evidence
    ADD COLUMN IF NOT EXISTS claim_status text NOT NULL DEFAULT 'LEGACY_UNVERIFIED';
ALTER TABLE evidence
    ADD COLUMN IF NOT EXISTS claim_scope text NOT NULL DEFAULT 'EXACT_VARIANT';
ALTER TABLE evidence
    ADD COLUMN IF NOT EXISTS archived_official_approved boolean NOT NULL DEFAULT false;
ALTER TABLE evidence
    ADD COLUMN IF NOT EXISTS applicability_reviewed boolean NOT NULL DEFAULT false;
ALTER TABLE evidence
    ADD COLUMN IF NOT EXISTS claim_reviewed_by text;
ALTER TABLE evidence
    ADD COLUMN IF NOT EXISTS claim_review_reason text;

ALTER TABLE evidence DROP CONSTRAINT IF EXISTS ck_evidence_claim_status;
ALTER TABLE evidence ADD CONSTRAINT ck_evidence_claim_status CHECK (
    claim_status IN (
        'SUPPORTED_CURRENT',
        'SUPPORTED_ARCHIVED_OFFICIAL',
        'LEGACY_UNVERIFIED',
        'CONFLICT',
        'MISSING'
    )
);

ALTER TABLE evidence DROP CONSTRAINT IF EXISTS ck_evidence_claim_scope;
ALTER TABLE evidence ADD CONSTRAINT ck_evidence_claim_scope CHECK (
    claim_scope IN ('EXACT_VARIANT', 'FAMILY_SERIES')
);

ALTER TABLE evidence DROP CONSTRAINT IF EXISTS ck_evidence_review_metadata;
ALTER TABLE evidence ADD CONSTRAINT ck_evidence_review_metadata CHECK (
    (
        claim_reviewed_by IS NULL
        AND claim_review_reason IS NULL
    ) OR (
        claim_reviewed_by IS NOT NULL
        AND btrim(claim_reviewed_by) <> ''
        AND claim_review_reason IS NOT NULL
        AND btrim(claim_review_reason) <> ''
    )
);

ALTER TABLE evidence DROP CONSTRAINT IF EXISTS ck_evidence_archived_official_approval;
ALTER TABLE evidence ADD CONSTRAINT ck_evidence_archived_official_approval CHECK (
    (
        claim_status = 'SUPPORTED_ARCHIVED_OFFICIAL'
        AND archived_official_approved
        AND claim_reviewed_by IS NOT NULL
        AND claim_review_reason IS NOT NULL
    ) OR (
        claim_status <> 'SUPPORTED_ARCHIVED_OFFICIAL'
        AND NOT archived_official_approved
    )
);

ALTER TABLE evidence DROP CONSTRAINT IF EXISTS ck_evidence_family_applicability;
ALTER TABLE evidence ADD CONSTRAINT ck_evidence_family_applicability CHECK (
    (
        claim_scope = 'FAMILY_SERIES'
        AND claim_status IN ('SUPPORTED_CURRENT', 'SUPPORTED_ARCHIVED_OFFICIAL')
        AND applicability_reviewed
        AND claim_reviewed_by IS NOT NULL
        AND claim_review_reason IS NOT NULL
    ) OR (
        claim_scope = 'FAMILY_SERIES'
        AND claim_status NOT IN ('SUPPORTED_CURRENT', 'SUPPORTED_ARCHIVED_OFFICIAL')
        AND NOT applicability_reviewed
    ) OR (
        claim_scope = 'EXACT_VARIANT'
        AND NOT applicability_reviewed
    )
);

CREATE OR REPLACE FUNCTION guard_atomic_evidence_claim()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    snapshot_frozen boolean;
    snapshot_tier text;
    snapshot_candidate_id bigint;
BEGIN
    IF btrim(NEW.field_name) = '' THEN
        RAISE EXCEPTION 'Atomic evidence requires a non-empty field scope';
    END IF;

    IF NEW.claim_status IN ('SUPPORTED_CURRENT', 'SUPPORTED_ARCHIVED_OFFICIAL') THEN
        SELECT is_frozen, source_tier, candidate_id
        INTO snapshot_frozen, snapshot_tier, snapshot_candidate_id
        FROM source_snapshots
        WHERE id = NEW.source_snapshot_id;

        IF NOT FOUND OR NOT snapshot_frozen THEN
            RAISE EXCEPTION 'Supported evidence requires a frozen source snapshot';
        END IF;
        IF snapshot_tier IS NULL THEN
            RAISE EXCEPTION 'Supported evidence requires an approved source tier';
        END IF;
        IF snapshot_candidate_id IS NULL OR NOT (
            EXISTS (
                SELECT 1
                FROM product_candidates AS candidate
                WHERE candidate.id = snapshot_candidate_id
                  AND candidate.product_row_id = NEW.product_row_id
                  AND candidate.identity_status = 'APPROVED'
            )
            OR EXISTS (
                SELECT 1
                FROM candidate_identity_decisions AS decision
                JOIN adapter_row_runs AS row_run
                  ON row_run.id = decision.adapter_row_run_id
                WHERE decision.candidate_id = snapshot_candidate_id
                  AND decision.source_snapshot_id = NEW.source_snapshot_id
                  AND row_run.product_row_id = NEW.product_row_id
                  AND decision.decision = 'APPROVED'
                  AND decision.match_kind = 'EXACT'
            )
        ) THEN
            RAISE EXCEPTION 'Supported evidence requires an approved exact identity for its own source snapshot';
        END IF;
        IF NEW.claim_status = 'SUPPORTED_ARCHIVED_OFFICIAL'
           AND snapshot_tier <> 'OFFICIAL' THEN
            RAISE EXCEPTION 'Archived official evidence requires an OFFICIAL source tier';
        END IF;
    END IF;

    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_guard_atomic_evidence_claim ON evidence;
CREATE TRIGGER trg_guard_atomic_evidence_claim
BEFORE INSERT ON evidence
FOR EACH ROW EXECUTE FUNCTION guard_atomic_evidence_claim();

CREATE OR REPLACE FUNCTION guard_atomic_claim_link()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    candidate_row_id bigint;
    candidate_field text;
    candidate_row_status text;
    evidence_row_id bigint;
    evidence_field text;
BEGIN
    SELECT candidate.product_row_id, candidate.field_name, product_row.status
    INTO candidate_row_id, candidate_field, candidate_row_status
    FROM field_candidates AS candidate
    JOIN product_rows AS product_row ON product_row.id = candidate.product_row_id
    WHERE candidate.id = NEW.field_candidate_id;

    SELECT product_row_id, field_name
    INTO evidence_row_id, evidence_field
    FROM evidence
    WHERE id = NEW.evidence_id;

    IF candidate_row_id IS NULL OR evidence_row_id IS NULL THEN
        RAISE EXCEPTION 'Atomic evidence link references a missing record';
    END IF;
    IF candidate_row_id IS DISTINCT FROM evidence_row_id THEN
        RAISE EXCEPTION 'Atomic evidence link belongs to another product row';
    END IF;
    IF candidate_field IS DISTINCT FROM evidence_field THEN
        RAISE EXCEPTION 'Atomic evidence field scope does not match its field candidate';
    END IF;
    IF candidate_row_status IN ('READY', 'EXPORTED') THEN
        RAISE EXCEPTION 'Finalized product row evidence links are immutable';
    END IF;

    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_guard_atomic_claim_link ON field_candidate_evidence;
CREATE TRIGGER trg_guard_atomic_claim_link
BEFORE INSERT OR UPDATE ON field_candidate_evidence
FOR EACH ROW EXECUTE FUNCTION guard_atomic_claim_link();

DROP TRIGGER IF EXISTS trg_append_only_field_candidate_evidence ON field_candidate_evidence;
CREATE TRIGGER trg_append_only_field_candidate_evidence
BEFORE UPDATE OR DELETE ON field_candidate_evidence
FOR EACH ROW EXECUTE FUNCTION reject_audit_mutation();

CREATE OR REPLACE FUNCTION guard_finalized_field_candidate()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    target_row_id bigint;
    target_row_status text;
BEGIN
    target_row_id := CASE
        WHEN TG_OP = 'INSERT' THEN NEW.product_row_id
        ELSE OLD.product_row_id
    END;

    SELECT status INTO target_row_status
    FROM product_rows
    WHERE id = target_row_id;

    IF target_row_status IN ('READY', 'EXPORTED') THEN
        RAISE EXCEPTION 'Finalized product row field candidates are immutable';
    END IF;

    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_00_guard_finalized_field_candidate ON field_candidates;
CREATE TRIGGER trg_00_guard_finalized_field_candidate
BEFORE INSERT OR UPDATE OR DELETE ON field_candidates
FOR EACH ROW EXECUTE FUNCTION guard_finalized_field_candidate();

CREATE OR REPLACE FUNCTION guard_ready_atomic_claims()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF NEW.status NOT IN ('READY', 'EXPORTED') THEN
        RETURN NEW;
    END IF;

    IF EXISTS (
        SELECT 1
        FROM field_candidates AS candidate
        WHERE candidate.product_row_id = OLD.id
          AND candidate.review_status = 'APPROVED'
          AND candidate.requires_evidence
          AND NOT EXISTS (
              SELECT 1
              FROM field_candidate_evidence AS link
              JOIN evidence AS item ON item.id = link.evidence_id
              WHERE link.field_candidate_id = candidate.id
                AND item.field_name = candidate.field_name
                AND item.claim_status IN (
                    'SUPPORTED_CURRENT',
                    'SUPPORTED_ARCHIVED_OFFICIAL'
                )
                AND (
                    item.claim_scope = 'EXACT_VARIANT'
                    OR item.applicability_reviewed
                )
                AND (
                    item.claim_status <> 'SUPPORTED_ARCHIVED_OFFICIAL'
                    OR item.archived_official_approved
                )
          )
    ) THEN
        RAISE EXCEPTION 'READY has approved fields without supported atomic evidence for product_row_id=%', OLD.id;
    END IF;

    IF EXISTS (
        SELECT 1
        FROM field_candidates AS candidate
        JOIN field_candidate_evidence AS link
          ON link.field_candidate_id = candidate.id
        JOIN evidence AS item ON item.id = link.evidence_id
        WHERE candidate.product_row_id = OLD.id
          AND candidate.review_status = 'APPROVED'
          AND item.claim_status = 'CONFLICT'
    ) THEN
        RAISE EXCEPTION 'READY is blocked by unresolved atomic evidence conflicts for product_row_id=%', OLD.id;
    END IF;

    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_00_guard_ready_atomic_claims ON product_rows;
CREATE TRIGGER trg_00_guard_ready_atomic_claims
BEFORE UPDATE ON product_rows
FOR EACH ROW EXECUTE FUNCTION guard_ready_atomic_claims();

CREATE INDEX IF NOT EXISTS idx_evidence_claim_ledger
    ON evidence(product_row_id, field_name, claim_status, claim_scope);

INSERT INTO schema_versions (version, description)
VALUES (8, 'Evidence-bound atomic claim ledger and READY gate')
ON CONFLICT (version) DO NOTHING;

COMMIT;
