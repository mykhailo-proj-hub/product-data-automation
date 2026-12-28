BEGIN;

-- Product candidates and frozen source snapshots are immutable row-level facts.
-- A later adapter retry/run may reuse them, but every new evidence item still
-- needs a fresh exact identity approval in the current adapter row run.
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
            SELECT 1 FROM candidate_identity_decisions AS decision
            WHERE decision.adapter_row_run_id = job_row_run_id
              AND decision.candidate_id = snapshot_candidate_id
              AND decision.source_snapshot_id = NEW.source_snapshot_id
              AND decision.decision = 'APPROVED'
              AND decision.match_kind = 'EXACT'
        ) THEN
            RAISE EXCEPTION 'Evidence requires a current exact approval for its frozen source snapshot';
        END IF;
    ELSIF TG_TABLE_NAME = 'assets' THEN
        SELECT snapshot.candidate_id INTO snapshot_candidate_id
        FROM source_snapshots AS snapshot
        WHERE snapshot.id = NEW.source_snapshot_id
          AND snapshot.product_row_id = NEW.product_row_id
          AND snapshot.is_frozen;
        IF NOT FOUND OR snapshot_candidate_id IS NULL OR NOT EXISTS (
            SELECT 1 FROM candidate_identity_decisions AS decision
            WHERE decision.adapter_row_run_id = job_row_run_id
              AND decision.candidate_id = snapshot_candidate_id
              AND decision.decision = 'APPROVED'
              AND decision.match_kind = 'EXACT'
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
VALUES (9, 'Permit immutable candidate and source reuse with current exact approval')
ON CONFLICT (version) DO NOTHING;

COMMIT;
