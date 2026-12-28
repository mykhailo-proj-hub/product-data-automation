BEGIN;

CREATE TABLE IF NOT EXISTS source_applicability_decisions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    adapter_row_run_id bigint NOT NULL REFERENCES adapter_row_runs(id) ON DELETE RESTRICT,
    candidate_id bigint NOT NULL REFERENCES product_candidates(id) ON DELETE RESTRICT,
    source_snapshot_id bigint NOT NULL REFERENCES source_snapshots(id) ON DELETE RESTRICT,
    decision text NOT NULL CHECK (decision IN ('APPROVED', 'REJECTED', 'AMBIGUOUS')),
    claim_scope text NOT NULL CHECK (claim_scope IN ('EXACT_VARIANT', 'FAMILY_SERIES')),
    supporting_excerpt text NOT NULL CHECK (btrim(supporting_excerpt) <> ''),
    method text NOT NULL CHECK (method = 'HUMAN'),
    reviewer text NOT NULL CHECK (btrim(reviewer) <> ''),
    reason text NOT NULL CHECK (btrim(reason) <> ''),
    created_by_job_run_id bigint NOT NULL REFERENCES job_runs(id) ON DELETE RESTRICT,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_source_applicability_one_approval
    ON source_applicability_decisions(adapter_row_run_id, source_snapshot_id)
    WHERE decision = 'APPROVED';

CREATE INDEX IF NOT EXISTS idx_source_applicability_candidate
    ON source_applicability_decisions(candidate_id, source_snapshot_id, created_at DESC);

CREATE OR REPLACE FUNCTION guard_source_applicability_decision()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    row_product_id bigint;
    source_product_id bigint;
    source_candidate_id bigint;
    source_frozen boolean;
    decision_job_row_run_id bigint;
    decision_job_stage text;
    decision_job_status text;
BEGIN
    SELECT product_row_id INTO row_product_id
    FROM adapter_row_runs
    WHERE id = NEW.adapter_row_run_id AND status = 'RUNNING';

    SELECT product_row_id, candidate_id, is_frozen
    INTO source_product_id, source_candidate_id, source_frozen
    FROM source_snapshots
    WHERE id = NEW.source_snapshot_id;

    SELECT adapter_row_run_id, stage_code, status
    INTO decision_job_row_run_id, decision_job_stage, decision_job_status
    FROM job_runs
    WHERE id = NEW.created_by_job_run_id;

    IF row_product_id IS NULL
       OR source_product_id IS DISTINCT FROM row_product_id
       OR source_candidate_id IS DISTINCT FROM NEW.candidate_id
       OR NOT source_frozen
       OR decision_job_row_run_id IS DISTINCT FROM NEW.adapter_row_run_id
       OR decision_job_stage NOT IN ('EXTRACTION', 'QA')
       OR decision_job_status <> 'RUNNING' THEN
        RAISE EXCEPTION 'Source applicability requires matching frozen source, candidate, leased row, and running review job';
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM candidate_identity_decisions AS identity
        WHERE identity.adapter_row_run_id = NEW.adapter_row_run_id
          AND identity.candidate_id = NEW.candidate_id
          AND identity.decision = 'APPROVED'
          AND identity.match_kind = 'EXACT'
    ) THEN
        RAISE EXCEPTION 'Source applicability requires current exact product identity';
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_guard_source_applicability_decision
    ON source_applicability_decisions;
CREATE TRIGGER trg_guard_source_applicability_decision
BEFORE INSERT ON source_applicability_decisions
FOR EACH ROW EXECUTE FUNCTION guard_source_applicability_decision();

DROP TRIGGER IF EXISTS trg_append_only_source_applicability_decisions
    ON source_applicability_decisions;
CREATE TRIGGER trg_append_only_source_applicability_decisions
BEFORE UPDATE OR DELETE ON source_applicability_decisions
FOR EACH ROW EXECUTE FUNCTION reject_audit_mutation();

CREATE OR REPLACE FUNCTION guard_atomic_evidence_claim()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    snapshot_frozen boolean;
    snapshot_tier text;
    snapshot_candidate_id bigint;
    evidence_row_run_id bigint;
    snapshot_found boolean;
BEGIN
    IF btrim(NEW.field_name) = '' THEN
        RAISE EXCEPTION 'Atomic evidence requires a non-empty field scope';
    END IF;

    IF NEW.claim_status IN ('SUPPORTED_CURRENT', 'SUPPORTED_ARCHIVED_OFFICIAL') THEN
        SELECT is_frozen, source_tier, candidate_id
        INTO snapshot_frozen, snapshot_tier, snapshot_candidate_id
        FROM source_snapshots
        WHERE id = NEW.source_snapshot_id;
        snapshot_found := FOUND;

        IF NEW.created_by_job_run_id IS NOT NULL THEN
            SELECT adapter_row_run_id INTO evidence_row_run_id
            FROM job_runs
            WHERE id = NEW.created_by_job_run_id;
        END IF;

        IF NOT snapshot_found OR NOT snapshot_frozen THEN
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
                  AND (
                      evidence_row_run_id IS NULL
                      OR decision.adapter_row_run_id = evidence_row_run_id
                  )
            )
            OR EXISTS (
                SELECT 1
                FROM source_applicability_decisions AS applicability
                JOIN adapter_row_runs AS row_run
                  ON row_run.id = applicability.adapter_row_run_id
                WHERE applicability.candidate_id = snapshot_candidate_id
                  AND applicability.source_snapshot_id = NEW.source_snapshot_id
                  AND row_run.product_row_id = NEW.product_row_id
                  AND applicability.decision = 'APPROVED'
                  AND applicability.claim_scope = NEW.claim_scope
                  AND (
                      evidence_row_run_id IS NULL
                      OR applicability.adapter_row_run_id = evidence_row_run_id
                  )
            )
        ) THEN
            RAISE EXCEPTION 'Supported evidence requires exact identity or approved source applicability';
        END IF;
        IF NEW.claim_status = 'SUPPORTED_ARCHIVED_OFFICIAL'
           AND snapshot_tier <> 'OFFICIAL' THEN
            RAISE EXCEPTION 'Archived official evidence requires an OFFICIAL source tier';
        END IF;
    END IF;

    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION guard_adapter_output_provenance()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    row_snapshot_id bigint;
    job_row_id bigint;
    job_row_run_id bigint;
    job_context_id bigint;
    job_stage text;
    job_status text;
    row_run_status text;
    allowed_stages text[];
    candidate_row_id bigint;
    candidate_domain text;
    candidate_tier text;
    snapshot_candidate_id bigint;
BEGIN
    SELECT input_snapshot_id INTO row_snapshot_id
    FROM product_rows WHERE id = NEW.product_row_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Adapter output product row does not exist';
    END IF;

    IF row_snapshot_id IS NULL AND NEW.created_by_job_run_id IS NULL THEN
        RETURN NEW;
    END IF;
    IF NEW.created_by_job_run_id IS NULL THEN
        RAISE EXCEPTION 'Snapshot-based adapter output requires a stage job';
    END IF;

    SELECT job.product_row_id, job.adapter_row_run_id,
           job.project_context_version_id, job.stage_code, job.status,
           row_run.status
    INTO job_row_id, job_row_run_id, job_context_id, job_stage, job_status,
         row_run_status
    FROM job_runs AS job
    JOIN adapter_row_runs AS row_run ON row_run.id = job.adapter_row_run_id
    WHERE job.id = NEW.created_by_job_run_id;
    IF NOT FOUND OR job_row_id IS DISTINCT FROM NEW.product_row_id THEN
        RAISE EXCEPTION 'Adapter output job must belong to the same adapter row';
    END IF;
    IF TG_OP = 'INSERT' AND (job_status <> 'RUNNING' OR row_run_status <> 'RUNNING') THEN
        RAISE EXCEPTION 'Adapter output insert requires a RUNNING stage job and leased row';
    END IF;

    allowed_stages := CASE TG_TABLE_NAME
        WHEN 'product_candidates' THEN ARRAY['DISCOVERY', 'IDENTITY']
        WHEN 'source_snapshots' THEN ARRAY['IDENTITY', 'SOURCE_CAPTURE']
        WHEN 'evidence' THEN ARRAY['EXTRACTION']
        WHEN 'field_candidates' THEN ARRAY['EXTRACTION', 'AI_DRAFT']
        WHEN 'assets' THEN ARRAY['SOURCE_CAPTURE']
        WHEN 'validation_issues' THEN ARRAY[
            'DISCOVERY', 'IDENTITY', 'SOURCE_CAPTURE', 'EXTRACTION', 'AI_DRAFT', 'QA', 'EXPORT'
        ]
        ELSE ARRAY[]::text[]
    END;
    IF NOT (job_stage = ANY(allowed_stages)) THEN
        RAISE EXCEPTION 'Adapter output table % does not allow stage %', TG_TABLE_NAME, job_stage;
    END IF;

    IF TG_TABLE_NAME = 'product_candidates' THEN
        IF NEW.source_tier IS NULL
           OR NOT adapter_context_domain_allowed(job_context_id, NEW.source_tier, NEW.source_domain) THEN
            RAISE EXCEPTION 'Candidate source domain/tier is not approved by Project Context';
        END IF;
    ELSIF TG_TABLE_NAME = 'source_snapshots' THEN
        IF NEW.candidate_id IS NULL OR NEW.source_domain IS NULL OR NEW.source_tier IS NULL THEN
            RAISE EXCEPTION 'Adapter source snapshot requires candidate, source_domain, and source_tier';
        END IF;
        SELECT candidate.product_row_id, candidate.source_domain, candidate.source_tier
        INTO candidate_row_id, candidate_domain, candidate_tier
        FROM product_candidates AS candidate
        WHERE candidate.id = NEW.candidate_id;
        IF NOT FOUND OR candidate_row_id IS DISTINCT FROM NEW.product_row_id THEN
            RAISE EXCEPTION 'Source snapshot candidate belongs to another product row';
        END IF;
        IF NOT adapter_context_domain_allowed(job_context_id, NEW.source_tier, NEW.source_domain) THEN
            RAISE EXCEPTION 'Source snapshot domain/tier is not approved by Project Context';
        END IF;
        IF NEW.source_tier IS DISTINCT FROM candidate_tier AND NOT (
            candidate_tier = 'OFFICIAL'
            AND NEW.source_tier = 'VERIFIED_FALLBACK'
            AND COALESCE((NEW.metadata ->> 'officialLinkOrRedirect')::boolean, false)
            AND lower(NEW.metadata ->> 'officialOriginDomain') = lower(candidate_domain)
        ) THEN
            RAISE EXCEPTION 'Source snapshot domain differs without an approved official redirect policy';
        END IF;
    ELSIF TG_TABLE_NAME = 'evidence' THEN
        SELECT snapshot.candidate_id INTO snapshot_candidate_id
        FROM source_snapshots AS snapshot
        WHERE snapshot.id = NEW.source_snapshot_id
          AND snapshot.product_row_id = NEW.product_row_id
          AND snapshot.is_frozen;
        IF NOT FOUND OR snapshot_candidate_id IS NULL OR NOT EXISTS (
            SELECT 1 FROM candidate_identity_decisions AS identity
            WHERE identity.adapter_row_run_id = job_row_run_id
              AND identity.candidate_id = snapshot_candidate_id
              AND identity.decision = 'APPROVED'
              AND identity.match_kind = 'EXACT'
        ) THEN
            RAISE EXCEPTION 'Evidence requires a current exact product identity and frozen source';
        END IF;
        IF NEW.claim_status IN ('SUPPORTED_CURRENT', 'SUPPORTED_ARCHIVED_OFFICIAL')
           AND NOT (
               EXISTS (
                   SELECT 1 FROM candidate_identity_decisions AS identity
                   WHERE identity.adapter_row_run_id = job_row_run_id
                     AND identity.candidate_id = snapshot_candidate_id
                     AND identity.source_snapshot_id = NEW.source_snapshot_id
                     AND identity.decision = 'APPROVED'
                     AND identity.match_kind = 'EXACT'
               )
               OR EXISTS (
                   SELECT 1 FROM source_applicability_decisions AS applicability
                   WHERE applicability.adapter_row_run_id = job_row_run_id
                     AND applicability.candidate_id = snapshot_candidate_id
                     AND applicability.source_snapshot_id = NEW.source_snapshot_id
                     AND applicability.decision = 'APPROVED'
                     AND applicability.claim_scope = NEW.claim_scope
               )
           ) THEN
            RAISE EXCEPTION 'Supported evidence source applicability is not approved for this scope';
        END IF;
    ELSIF TG_TABLE_NAME = 'assets' THEN
        SELECT snapshot.candidate_id INTO snapshot_candidate_id
        FROM source_snapshots AS snapshot
        WHERE snapshot.id = NEW.source_snapshot_id
          AND snapshot.product_row_id = NEW.product_row_id
          AND snapshot.is_frozen;
        IF NOT FOUND OR snapshot_candidate_id IS NULL OR NOT EXISTS (
            SELECT 1 FROM candidate_identity_decisions AS identity
            WHERE identity.adapter_row_run_id = job_row_run_id
              AND identity.candidate_id = snapshot_candidate_id
              AND identity.decision = 'APPROVED'
              AND identity.match_kind = 'EXACT'
        ) THEN
            RAISE EXCEPTION 'Assets require a current exact approval for their product candidate';
        END IF;
    ELSIF TG_TABLE_NAME = 'field_candidates' THEN
        IF NOT EXISTS (
            SELECT 1 FROM candidate_identity_decisions AS decision
            WHERE decision.adapter_row_run_id = job_row_run_id
              AND decision.decision = 'APPROVED'
        ) THEN
            RAISE EXCEPTION 'Field candidates require an approved identity in the same adapter row run';
        END IF;
    END IF;

    IF TG_OP = 'UPDATE'
       AND NEW.created_by_job_run_id IS DISTINCT FROM OLD.created_by_job_run_id THEN
        RAISE EXCEPTION 'Adapter output stage job is immutable';
    END IF;
    RETURN NEW;
END;
$$;

INSERT INTO schema_versions (version, description)
VALUES (10, 'Add explicit human source applicability decisions for PDF and media evidence')
ON CONFLICT (version) DO NOTHING;

COMMIT;
