BEGIN;

CREATE OR REPLACE FUNCTION canonical_jsonb(value jsonb)
RETURNS text
LANGUAGE plpgsql
IMMUTABLE
STRICT
AS $$
DECLARE
    result text;
BEGIN
    CASE jsonb_typeof(value)
        WHEN 'object' THEN
            SELECT '{' || COALESCE(
                string_agg(to_json(key)::text || ':' || canonical_jsonb(item), ',' ORDER BY key),
                ''
            ) || '}'
            INTO result
            FROM jsonb_each(value) AS entry(key, item);
        WHEN 'array' THEN
            SELECT '[' || COALESCE(
                string_agg(canonical_jsonb(item), ',' ORDER BY ordinal),
                ''
            ) || ']'
            INTO result
            FROM jsonb_array_elements(value) WITH ORDINALITY AS entry(item, ordinal);
        ELSE
            result := value::text;
    END CASE;
    RETURN result;
END;
$$;

CREATE OR REPLACE FUNCTION normalized_part_number_key(value text)
RETURNS text
LANGUAGE sql
IMMUTABLE
STRICT
AS $$
    SELECT lower(normalize(
        regexp_replace(value, '^[[:space:]]+|[[:space:]]+$', '', 'g'),
        NFC
    ));
$$;

CREATE TABLE IF NOT EXISTS project_context_versions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id text NOT NULL REFERENCES projects(id) ON DELETE RESTRICT,
    rule_set_id bigint NOT NULL REFERENCES rule_sets(id) ON DELETE RESTRICT,
    schema_version text NOT NULL CHECK (schema_version = 'PROJECT_CONTEXT_V1'),
    context_version text NOT NULL,
    context_sha256 text NOT NULL CHECK (context_sha256 ~ '^[0-9a-f]{64}$'),
    context_payload jsonb NOT NULL CHECK (jsonb_typeof(context_payload) = 'object'),
    approved_by text NOT NULL CHECK (btrim(approved_by) <> ''),
    approved_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (project_id, context_version),
    UNIQUE (project_id, context_sha256),
    UNIQUE (project_id, id)
);

CREATE TABLE IF NOT EXISTS adapter_runs (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id text NOT NULL REFERENCES projects(id) ON DELETE RESTRICT,
    input_snapshot_id bigint NOT NULL REFERENCES input_snapshots(id) ON DELETE RESTRICT,
    project_context_version_id bigint NOT NULL REFERENCES project_context_versions(id) ON DELETE RESTRICT,
    adapter_version text NOT NULL CHECK (btrim(adapter_version) <> ''),
    scope jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(scope) = 'object'),
    status text NOT NULL DEFAULT 'QUEUED' CHECK (
        status IN ('QUEUED', 'RUNNING', 'WAITING_FOR_APPROVAL', 'SUCCEEDED', 'STOPPED', 'FAILED')
    ),
    current_stage text NOT NULL DEFAULT 'CONTEXT' CHECK (
        current_stage IN (
            'CONTEXT', 'ACCESS_PROBE', 'DISCOVERY', 'IDENTITY', 'SOURCE_CAPTURE',
            'EXTRACTION', 'AI_DRAFT', 'QA', 'EXPORT'
        )
    ),
    idempotency_key text NOT NULL UNIQUE CHECK (idempotency_key ~ '^[0-9a-f]{64}$'),
    approved_by text NOT NULL CHECK (btrim(approved_by) <> ''),
    approved_at timestamptz NOT NULL,
    started_at timestamptz,
    finished_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS adapter_row_runs (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    adapter_run_id bigint NOT NULL REFERENCES adapter_runs(id) ON DELETE RESTRICT,
    product_row_id bigint NOT NULL REFERENCES product_rows(id) ON DELETE RESTRICT,
    status text NOT NULL DEFAULT 'QUEUED' CHECK (
        status IN ('QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED', 'CANCELLED')
    ),
    idempotency_key text NOT NULL UNIQUE CHECK (idempotency_key ~ '^[0-9a-f]{64}$'),
    attempt integer NOT NULL DEFAULT 1 CHECK (attempt > 0),
    max_attempts integer NOT NULL DEFAULT 3 CHECK (max_attempts > 0),
    resume_count integer NOT NULL DEFAULT 0 CHECK (resume_count >= 0),
    lease_owner text,
    lease_token uuid,
    lease_acquired_at timestamptz,
    lease_expires_at timestamptz,
    heartbeat_at timestamptz,
    started_at timestamptz,
    finished_at timestamptz,
    error jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (adapter_run_id, product_row_id),
    CHECK (attempt <= max_attempts),
    CHECK (
        (lease_owner IS NULL AND lease_token IS NULL AND lease_acquired_at IS NULL
         AND lease_expires_at IS NULL AND heartbeat_at IS NULL)
        OR
        (lease_owner IS NOT NULL AND lease_token IS NOT NULL AND lease_acquired_at IS NOT NULL
         AND lease_expires_at IS NOT NULL AND heartbeat_at IS NOT NULL
         AND lease_expires_at > lease_acquired_at)
    )
);

ALTER TABLE job_runs
    ADD COLUMN IF NOT EXISTS adapter_run_id bigint
    REFERENCES adapter_runs(id) ON DELETE RESTRICT;
ALTER TABLE job_runs
    ADD COLUMN IF NOT EXISTS adapter_row_run_id bigint
    REFERENCES adapter_row_runs(id) ON DELETE RESTRICT;
ALTER TABLE job_runs
    ADD COLUMN IF NOT EXISTS project_context_version_id bigint
    REFERENCES project_context_versions(id) ON DELETE RESTRICT;
ALTER TABLE job_runs
    ADD COLUMN IF NOT EXISTS stage_code text;

ALTER TABLE product_candidates
    ADD COLUMN IF NOT EXISTS created_by_job_run_id bigint
    REFERENCES job_runs(id) ON DELETE RESTRICT;
ALTER TABLE product_candidates
    ADD COLUMN IF NOT EXISTS source_tier text;
ALTER TABLE source_snapshots
    ADD COLUMN IF NOT EXISTS created_by_job_run_id bigint
    REFERENCES job_runs(id) ON DELETE RESTRICT;
ALTER TABLE source_snapshots
    ADD COLUMN IF NOT EXISTS source_domain text;
ALTER TABLE source_snapshots
    ADD COLUMN IF NOT EXISTS source_tier text;
ALTER TABLE evidence
    ADD COLUMN IF NOT EXISTS created_by_job_run_id bigint
    REFERENCES job_runs(id) ON DELETE RESTRICT;
ALTER TABLE field_candidates
    ADD COLUMN IF NOT EXISTS created_by_job_run_id bigint
    REFERENCES job_runs(id) ON DELETE RESTRICT;
ALTER TABLE assets
    ADD COLUMN IF NOT EXISTS created_by_job_run_id bigint
    REFERENCES job_runs(id) ON DELETE RESTRICT;
ALTER TABLE validation_issues
    ADD COLUMN IF NOT EXISTS created_by_job_run_id bigint
    REFERENCES job_runs(id) ON DELETE RESTRICT;
ALTER TABLE export_runs
    ADD COLUMN IF NOT EXISTS adapter_run_id bigint
    REFERENCES adapter_runs(id) ON DELETE RESTRICT;
ALTER TABLE export_runs
    ADD COLUMN IF NOT EXISTS project_context_version_id bigint
    REFERENCES project_context_versions(id) ON DELETE RESTRICT;
ALTER TABLE export_runs
    ADD COLUMN IF NOT EXISTS created_by_job_run_id bigint
    REFERENCES job_runs(id) ON DELETE RESTRICT;

ALTER TABLE job_runs DROP CONSTRAINT IF EXISTS ck_job_runs_adapter_stage;
ALTER TABLE job_runs ADD CONSTRAINT ck_job_runs_adapter_stage CHECK (
    stage_code IS NULL OR stage_code IN (
        'ACCESS_PROBE', 'DISCOVERY', 'IDENTITY', 'SOURCE_CAPTURE',
        'EXTRACTION', 'AI_DRAFT', 'QA', 'EXPORT'
    )
) NOT VALID;

ALTER TABLE product_candidates DROP CONSTRAINT IF EXISTS ck_product_candidates_source_tier;
ALTER TABLE product_candidates ADD CONSTRAINT ck_product_candidates_source_tier CHECK (
    source_tier IS NULL OR source_tier IN ('OFFICIAL', 'AUTHORIZED_DEALER', 'VERIFIED_FALLBACK')
) NOT VALID;
ALTER TABLE source_snapshots DROP CONSTRAINT IF EXISTS ck_source_snapshots_source_tier;
ALTER TABLE source_snapshots ADD CONSTRAINT ck_source_snapshots_source_tier CHECK (
    source_tier IS NULL OR source_tier IN ('OFFICIAL', 'AUTHORIZED_DEALER', 'VERIFIED_FALLBACK')
) NOT VALID;

CREATE TABLE IF NOT EXISTS candidate_identity_decisions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    adapter_row_run_id bigint NOT NULL REFERENCES adapter_row_runs(id) ON DELETE RESTRICT,
    candidate_id bigint NOT NULL REFERENCES product_candidates(id) ON DELETE RESTRICT,
    source_snapshot_id bigint NOT NULL REFERENCES source_snapshots(id) ON DELETE RESTRICT,
    decision text NOT NULL CHECK (decision IN ('APPROVED', 'REJECTED', 'AMBIGUOUS')),
    match_kind text NOT NULL CHECK (match_kind IN ('EXACT', 'MISMATCH', 'AMBIGUOUS')),
    expected_part_sha256 text NOT NULL CHECK (expected_part_sha256 ~ '^[0-9a-f]{64}$'),
    observed_part text,
    supporting_excerpt text NOT NULL CHECK (btrim(supporting_excerpt) <> ''),
    method text NOT NULL CHECK (method IN ('DETERMINISTIC', 'HUMAN')),
    reviewer text,
    reason text NOT NULL CHECK (btrim(reason) <> ''),
    created_by_job_run_id bigint NOT NULL REFERENCES job_runs(id) ON DELETE RESTRICT,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (method <> 'HUMAN' OR (reviewer IS NOT NULL AND btrim(reviewer) <> ''))
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_identity_decisions_one_approved_per_run
    ON candidate_identity_decisions(adapter_row_run_id)
    WHERE decision = 'APPROVED';
CREATE INDEX IF NOT EXISTS idx_adapter_runs_project_created
    ON adapter_runs(project_id, created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_adapter_row_runs_claim
    ON adapter_row_runs(status, lease_expires_at, id);
CREATE INDEX IF NOT EXISTS idx_job_runs_adapter_stage
    ON job_runs(adapter_run_id, adapter_row_run_id, stage_code, status);
CREATE UNIQUE INDEX IF NOT EXISTS uq_job_runs_project_adapter_stage
    ON job_runs(adapter_run_id, stage_code)
    WHERE adapter_run_id IS NOT NULL
      AND adapter_row_run_id IS NULL
      AND stage_code IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_job_runs_row_adapter_stage
    ON job_runs(adapter_row_run_id, stage_code)
    WHERE adapter_row_run_id IS NOT NULL
      AND stage_code IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_identity_decisions_candidate
    ON candidate_identity_decisions(candidate_id, created_at DESC, id DESC);

CREATE OR REPLACE FUNCTION guard_project_context_version()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    expected_sha256 text;
    project_manufacturer text;
BEGIN
    SELECT manufacturer INTO project_manufacturer
    FROM projects
    WHERE id = NEW.project_id;

    IF NOT FOUND
       OR NEW.context_payload ->> 'projectId' IS DISTINCT FROM NEW.project_id
       OR NEW.context_payload #>> '{identity,manufacturer}' IS DISTINCT FROM project_manufacturer THEN
        RAISE EXCEPTION 'Project Context identity does not match its project';
    END IF;

    IF NEW.context_payload #>> '{sourcePolicy,allowUnlistedDomains}' IS DISTINCT FROM 'false' THEN
        RAISE EXCEPTION 'Project Context cannot allow unlisted domains';
    END IF;

    expected_sha256 := encode(
        sha256(convert_to(canonical_jsonb(jsonb_build_object(
            'schemaVersion', NEW.schema_version,
            'version', NEW.context_version,
            'payload', NEW.context_payload
        )), 'UTF8')),
        'hex'
    );
    IF NEW.context_sha256 IS DISTINCT FROM expected_sha256 THEN
        RAISE EXCEPTION 'Project Context canonical hash mismatch';
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_guard_project_context_version ON project_context_versions;
CREATE TRIGGER trg_guard_project_context_version
BEFORE INSERT ON project_context_versions
FOR EACH ROW EXECUTE FUNCTION guard_project_context_version();

DROP TRIGGER IF EXISTS trg_append_only_project_context_versions ON project_context_versions;
CREATE TRIGGER trg_append_only_project_context_versions
BEFORE UPDATE OR DELETE ON project_context_versions
FOR EACH ROW EXECUTE FUNCTION reject_audit_mutation();

CREATE OR REPLACE FUNCTION guard_adapter_run()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    snapshot_project_id text;
    snapshot_rule_set_id bigint;
    snapshot_import_status text;
    context_project_id text;
    context_rule_set_id bigint;
BEGIN
    SELECT snapshot.project_id, snapshot.rule_set_id, import_run.status
    INTO snapshot_project_id, snapshot_rule_set_id, snapshot_import_status
    FROM input_snapshots AS snapshot
    JOIN job_runs AS import_run ON import_run.id = snapshot.import_job_run_id
    WHERE snapshot.id = NEW.input_snapshot_id;

    SELECT project_id, rule_set_id
    INTO context_project_id, context_rule_set_id
    FROM project_context_versions
    WHERE id = NEW.project_context_version_id;

    IF NOT FOUND
       OR snapshot_project_id IS DISTINCT FROM NEW.project_id
       OR context_project_id IS DISTINCT FROM NEW.project_id
       OR snapshot_rule_set_id IS DISTINCT FROM context_rule_set_id
       OR snapshot_import_status <> 'SUCCEEDED' THEN
        RAISE EXCEPTION 'Adapter run requires matching sealed snapshot, rule set, context, and project';
    END IF;

    IF TG_OP = 'UPDATE' THEN
        IF NEW.project_id IS DISTINCT FROM OLD.project_id
           OR NEW.input_snapshot_id IS DISTINCT FROM OLD.input_snapshot_id
           OR NEW.project_context_version_id IS DISTINCT FROM OLD.project_context_version_id
           OR NEW.adapter_version IS DISTINCT FROM OLD.adapter_version
           OR NEW.scope IS DISTINCT FROM OLD.scope
           OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
           OR NEW.approved_by IS DISTINCT FROM OLD.approved_by
           OR NEW.approved_at IS DISTINCT FROM OLD.approved_at
           OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
            RAISE EXCEPTION 'Adapter run provenance is immutable';
        END IF;

        IF NEW.status IS DISTINCT FROM OLD.status AND NOT (
            (OLD.status = 'QUEUED' AND NEW.status IN ('RUNNING', 'STOPPED', 'FAILED'))
            OR (OLD.status = 'RUNNING' AND NEW.status IN ('WAITING_FOR_APPROVAL', 'SUCCEEDED', 'STOPPED', 'FAILED'))
            OR (OLD.status = 'WAITING_FOR_APPROVAL' AND NEW.status IN ('RUNNING', 'STOPPED', 'FAILED'))
        ) THEN
            RAISE EXCEPTION 'Disallowed adapter run transition: % -> %', OLD.status, NEW.status;
        END IF;
    END IF;

    IF NEW.status = 'RUNNING' AND NEW.started_at IS NULL THEN
        NEW.started_at := now();
    END IF;
    IF NEW.status IN ('SUCCEEDED', 'STOPPED', 'FAILED') AND NEW.finished_at IS NULL THEN
        NEW.finished_at := now();
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_guard_adapter_run ON adapter_runs;
CREATE TRIGGER trg_guard_adapter_run
BEFORE INSERT OR UPDATE ON adapter_runs
FOR EACH ROW EXECUTE FUNCTION guard_adapter_run();

CREATE OR REPLACE FUNCTION guard_adapter_row_run()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    run_project_id text;
    run_snapshot_id bigint;
    row_project_id text;
    row_snapshot_id bigint;
BEGIN
    SELECT project_id, input_snapshot_id
    INTO run_project_id, run_snapshot_id
    FROM adapter_runs WHERE id = NEW.adapter_run_id;
    SELECT project_id, input_snapshot_id
    INTO row_project_id, row_snapshot_id
    FROM product_rows WHERE id = NEW.product_row_id;

    IF NOT FOUND
       OR row_project_id IS DISTINCT FROM run_project_id
       OR row_snapshot_id IS DISTINCT FROM run_snapshot_id THEN
        RAISE EXCEPTION 'Adapter row run must use a row from the adapter input snapshot';
    END IF;

    IF TG_OP = 'INSERT' THEN
        IF NEW.status <> 'QUEUED'
           OR NEW.lease_owner IS NOT NULL
           OR NEW.lease_token IS NOT NULL
           OR NEW.attempt <> 1
           OR NEW.resume_count <> 0 THEN
            RAISE EXCEPTION 'Adapter row run must be inserted as an unleased QUEUED row';
        END IF;
    ELSE
        IF NEW.adapter_run_id IS DISTINCT FROM OLD.adapter_run_id
           OR NEW.product_row_id IS DISTINCT FROM OLD.product_row_id
           OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
           OR NEW.max_attempts IS DISTINCT FROM OLD.max_attempts
           OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
            RAISE EXCEPTION 'Adapter row run provenance is immutable';
        END IF;
        IF current_setting('app.adapter_lease_mutation', true) IS DISTINCT FROM 'on' THEN
            RAISE EXCEPTION 'Adapter row execution can change only through lease functions';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_guard_adapter_row_run ON adapter_row_runs;
CREATE TRIGGER trg_guard_adapter_row_run
BEFORE INSERT OR UPDATE ON adapter_row_runs
FOR EACH ROW EXECUTE FUNCTION guard_adapter_row_run();

CREATE OR REPLACE FUNCTION claim_adapter_row_run(
    requested_row_run_id bigint,
    worker_name text,
    lease_seconds integer DEFAULT 300
)
RETURNS TABLE (
    adapter_row_run_id bigint,
    lease_token uuid,
    attempt integer,
    resumed boolean
)
LANGUAGE plpgsql
AS $$
DECLARE
    current_row adapter_row_runs%ROWTYPE;
    was_resumed boolean;
BEGIN
    IF btrim(COALESCE(worker_name, '')) = '' THEN
        RAISE EXCEPTION 'worker_name is required';
    END IF;
    IF lease_seconds < 1 OR lease_seconds > 3600 THEN
        RAISE EXCEPTION 'lease_seconds must be between 1 and 3600';
    END IF;

    SELECT * INTO current_row
    FROM adapter_row_runs
    WHERE id = requested_row_run_id
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Adapter row run not found';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM adapter_runs
        WHERE id = current_row.adapter_run_id AND status = 'RUNNING'
    ) THEN
        RAISE EXCEPTION 'Parent adapter run must be RUNNING before row claim';
    END IF;

    was_resumed := current_row.status = 'RUNNING';
    IF current_row.status = 'RUNNING' AND current_row.lease_expires_at > now() THEN
        RAISE EXCEPTION 'Adapter row run already has an active lease';
    END IF;
    IF current_row.status NOT IN ('QUEUED', 'RUNNING') THEN
        RAISE EXCEPTION 'Adapter row run is not claimable from status %', current_row.status;
    END IF;
    IF was_resumed AND current_row.attempt >= current_row.max_attempts THEN
        RAISE EXCEPTION 'Adapter row run exhausted max_attempts';
    END IF;

    PERFORM set_config('app.adapter_lease_mutation', 'on', true);
    UPDATE adapter_row_runs
    SET status = 'RUNNING',
        attempt = CASE WHEN was_resumed THEN current_row.attempt + 1 ELSE current_row.attempt END,
        resume_count = current_row.resume_count + CASE WHEN was_resumed THEN 1 ELSE 0 END,
        lease_owner = worker_name,
        lease_token = gen_random_uuid(),
        lease_acquired_at = now(),
        heartbeat_at = now(),
        lease_expires_at = now() + make_interval(secs => lease_seconds),
        started_at = COALESCE(current_row.started_at, now()),
        finished_at = NULL
    WHERE id = requested_row_run_id
    RETURNING id, adapter_row_runs.lease_token, adapter_row_runs.attempt, was_resumed
    INTO adapter_row_run_id, lease_token, attempt, resumed;
    PERFORM set_config('app.adapter_lease_mutation', 'off', true);
    RETURN NEXT;
END;
$$;

CREATE OR REPLACE FUNCTION heartbeat_adapter_row_run(
    requested_row_run_id bigint,
    expected_lease_token uuid,
    lease_seconds integer DEFAULT 300
)
RETURNS timestamptz
LANGUAGE plpgsql
AS $$
DECLARE
    new_expiry timestamptz;
BEGIN
    IF lease_seconds < 1 OR lease_seconds > 3600 THEN
        RAISE EXCEPTION 'lease_seconds must be between 1 and 3600';
    END IF;
    PERFORM set_config('app.adapter_lease_mutation', 'on', true);
    UPDATE adapter_row_runs
    SET heartbeat_at = now(),
        lease_expires_at = now() + make_interval(secs => lease_seconds)
    WHERE id = requested_row_run_id
      AND status = 'RUNNING'
      AND lease_token = expected_lease_token
      AND lease_expires_at > now()
    RETURNING lease_expires_at INTO new_expiry;
    PERFORM set_config('app.adapter_lease_mutation', 'off', true);
    IF new_expiry IS NULL THEN
        RAISE EXCEPTION 'Adapter row heartbeat rejected for stale or expired lease';
    END IF;
    RETURN new_expiry;
END;
$$;

CREATE OR REPLACE FUNCTION finish_adapter_row_run(
    requested_row_run_id bigint,
    expected_lease_token uuid,
    final_status text,
    final_error jsonb DEFAULT NULL
)
RETURNS boolean
LANGUAGE plpgsql
AS $$
DECLARE
    updated_id bigint;
BEGIN
    IF final_status NOT IN ('SUCCEEDED', 'FAILED', 'CANCELLED') THEN
        RAISE EXCEPTION 'Invalid final adapter row status';
    END IF;
    PERFORM set_config('app.adapter_lease_mutation', 'on', true);
    UPDATE adapter_row_runs
    SET status = final_status,
        error = final_error,
        lease_owner = NULL,
        lease_token = NULL,
        lease_acquired_at = NULL,
        lease_expires_at = NULL,
        heartbeat_at = NULL,
        finished_at = now()
    WHERE id = requested_row_run_id
      AND status = 'RUNNING'
      AND lease_token = expected_lease_token
      AND lease_expires_at > now()
    RETURNING id INTO updated_id;
    PERFORM set_config('app.adapter_lease_mutation', 'off', true);
    IF updated_id IS NULL THEN
        RAISE EXCEPTION 'Adapter row completion rejected for stale or expired lease';
    END IF;
    RETURN true;
END;
$$;

CREATE OR REPLACE FUNCTION guard_adapter_job_run()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    run_project_id text;
    run_context_id bigint;
    row_run_adapter_id bigint;
    row_run_product_id bigint;
BEGIN
    IF NEW.adapter_run_id IS NULL
       AND NEW.adapter_row_run_id IS NULL
       AND NEW.project_context_version_id IS NULL
       AND NEW.stage_code IS NULL THEN
        RETURN NEW;
    END IF;

    IF NEW.adapter_run_id IS NULL
       OR NEW.project_context_version_id IS NULL
       OR NEW.stage_code IS NULL
       OR NEW.project_id IS NULL
       OR NEW.idempotency_key !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'Adapter job requires project, context, stage, and SHA-256 idempotency key';
    END IF;

    SELECT project_id, project_context_version_id
    INTO run_project_id, run_context_id
    FROM adapter_runs WHERE id = NEW.adapter_run_id;
    IF NOT FOUND
       OR NEW.project_id IS DISTINCT FROM run_project_id
       OR NEW.project_context_version_id IS DISTINCT FROM run_context_id THEN
        RAISE EXCEPTION 'Adapter job project/context does not match adapter run';
    END IF;

    IF NEW.adapter_row_run_id IS NULL THEN
        IF NEW.product_row_id IS NOT NULL OR NEW.stage_code NOT IN ('ACCESS_PROBE', 'EXPORT') THEN
            RAISE EXCEPTION 'Only ACCESS_PROBE or EXPORT may be a project-level adapter job';
        END IF;
    ELSE
        SELECT adapter_run_id, product_row_id
        INTO row_run_adapter_id, row_run_product_id
        FROM adapter_row_runs WHERE id = NEW.adapter_row_run_id;
        IF NOT FOUND
           OR row_run_adapter_id IS DISTINCT FROM NEW.adapter_run_id
           OR row_run_product_id IS DISTINCT FROM NEW.product_row_id THEN
            RAISE EXCEPTION 'Adapter job row does not match adapter row run';
        END IF;
    END IF;

    IF TG_OP = 'UPDATE' AND (
        NEW.project_id IS DISTINCT FROM OLD.project_id
        OR NEW.product_row_id IS DISTINCT FROM OLD.product_row_id
        OR NEW.job_type IS DISTINCT FROM OLD.job_type
        OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
        OR NEW.input IS DISTINCT FROM OLD.input
        OR NEW.adapter_run_id IS DISTINCT FROM OLD.adapter_run_id
        OR NEW.adapter_row_run_id IS DISTINCT FROM OLD.adapter_row_run_id
        OR NEW.project_context_version_id IS DISTINCT FROM OLD.project_context_version_id
        OR NEW.stage_code IS DISTINCT FROM OLD.stage_code
        OR NEW.max_attempts IS DISTINCT FROM OLD.max_attempts
        OR NEW.created_at IS DISTINCT FROM OLD.created_at
    ) THEN
        RAISE EXCEPTION 'Adapter job provenance is immutable';
    END IF;

    IF TG_OP = 'UPDATE' THEN
        IF NEW.status IS DISTINCT FROM OLD.status AND NOT (
            (OLD.status = 'QUEUED' AND NEW.status IN ('RUNNING', 'CANCELLED'))
            OR (OLD.status = 'RUNNING' AND NEW.status IN ('SUCCEEDED', 'FAILED', 'CANCELLED'))
            OR (
                OLD.status = 'FAILED' AND NEW.status = 'RUNNING'
                AND NEW.attempt = OLD.attempt + 1
                AND NEW.attempt <= NEW.max_attempts
            )
        ) THEN
            RAISE EXCEPTION 'Disallowed adapter job transition: % -> %', OLD.status, NEW.status;
        END IF;
        IF NEW.attempt IS DISTINCT FROM OLD.attempt AND NOT (
            OLD.status = 'FAILED' AND NEW.status = 'RUNNING'
            AND NEW.attempt = OLD.attempt + 1
        ) THEN
            RAISE EXCEPTION 'Adapter job attempt can increment only on FAILED retry';
        END IF;
    END IF;

    IF NEW.status = 'SUCCEEDED' AND (NEW.output IS NULL OR NEW.finished_at IS NULL) THEN
        RAISE EXCEPTION 'Succeeded adapter job requires output and finished_at';
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_guard_adapter_job_run ON job_runs;
CREATE TRIGGER trg_guard_adapter_job_run
BEFORE INSERT OR UPDATE ON job_runs
FOR EACH ROW EXECUTE FUNCTION guard_adapter_job_run();

CREATE OR REPLACE FUNCTION guard_adapter_api_usage()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    job_project_id text;
    job_product_row_id bigint;
    job_adapter_run_id bigint;
BEGIN
    IF NEW.job_run_id IS NULL THEN
        RETURN NEW;
    END IF;
    SELECT project_id, product_row_id, adapter_run_id
    INTO job_project_id, job_product_row_id, job_adapter_run_id
    FROM job_runs WHERE id = NEW.job_run_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'API usage job does not exist';
    END IF;
    IF job_adapter_run_id IS NOT NULL AND (
        NEW.project_id IS DISTINCT FROM job_project_id
        OR NEW.product_row_id IS DISTINCT FROM job_product_row_id
    ) THEN
        RAISE EXCEPTION 'API usage project/row must match its adapter job';
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_guard_adapter_api_usage ON api_usage;
CREATE TRIGGER trg_guard_adapter_api_usage
BEFORE INSERT OR UPDATE ON api_usage
FOR EACH ROW EXECUTE FUNCTION guard_adapter_api_usage();

CREATE OR REPLACE FUNCTION guard_adapter_export_run()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    adapter_project_id text;
    adapter_context_id bigint;
    job_project_id text;
    job_adapter_id bigint;
    job_context_id bigint;
    job_stage text;
    job_status text;
BEGIN
    IF NEW.adapter_run_id IS NULL
       AND NEW.project_context_version_id IS NULL
       AND NEW.created_by_job_run_id IS NULL THEN
        RETURN NEW;
    END IF;
    IF NEW.adapter_run_id IS NULL
       OR NEW.project_context_version_id IS NULL
       OR NEW.created_by_job_run_id IS NULL THEN
        RAISE EXCEPTION 'Adapter export requires run, context, and EXPORT stage job';
    END IF;

    SELECT project_id, project_context_version_id
    INTO adapter_project_id, adapter_context_id
    FROM adapter_runs WHERE id = NEW.adapter_run_id;
    SELECT project_id, adapter_run_id, project_context_version_id, stage_code, status
    INTO job_project_id, job_adapter_id, job_context_id, job_stage, job_status
    FROM job_runs WHERE id = NEW.created_by_job_run_id;
    IF NOT FOUND
       OR NEW.project_id IS DISTINCT FROM adapter_project_id
       OR NEW.project_id IS DISTINCT FROM job_project_id
       OR NEW.project_context_version_id IS DISTINCT FROM adapter_context_id
       OR NEW.project_context_version_id IS DISTINCT FROM job_context_id
       OR NEW.adapter_run_id IS DISTINCT FROM job_adapter_id
       OR job_stage <> 'EXPORT'
       OR (TG_OP = 'INSERT' AND job_status <> 'RUNNING') THEN
        RAISE EXCEPTION 'Adapter export provenance does not match its run/context/job';
    END IF;

    IF TG_OP = 'UPDATE' AND (
        NEW.adapter_run_id IS DISTINCT FROM OLD.adapter_run_id
        OR NEW.project_context_version_id IS DISTINCT FROM OLD.project_context_version_id
        OR NEW.created_by_job_run_id IS DISTINCT FROM OLD.created_by_job_run_id
    ) THEN
        RAISE EXCEPTION 'Adapter export provenance is immutable';
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_guard_adapter_export_run ON export_runs;
CREATE TRIGGER trg_guard_adapter_export_run
BEFORE INSERT OR UPDATE ON export_runs
FOR EACH ROW EXECUTE FUNCTION guard_adapter_export_run();

CREATE OR REPLACE FUNCTION guard_adapter_export_cell()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    run_adapter_id bigint;
    run_project_id text;
    run_snapshot_id bigint;
    row_project_id text;
    row_snapshot_id bigint;
    field_project_id text;
    field_snapshot_id bigint;
    decision_row_id bigint;
    decision_field_candidate_id bigint;
    decision_kind text;
    candidate_field_id bigint;
    candidate_job_adapter_id bigint;
BEGIN
    SELECT export.adapter_run_id, export.project_id, adapter.input_snapshot_id
    INTO run_adapter_id, run_project_id, run_snapshot_id
    FROM export_runs AS export
    LEFT JOIN adapter_runs AS adapter ON adapter.id = export.adapter_run_id
    WHERE export.id = NEW.export_run_id;
    IF run_adapter_id IS NULL THEN
        RETURN NEW;
    END IF;

    SELECT project_id, input_snapshot_id
    INTO row_project_id, row_snapshot_id
    FROM product_rows WHERE id = NEW.product_row_id;
    SELECT project_id, input_snapshot_id
    INTO field_project_id, field_snapshot_id
    FROM project_fields WHERE id = NEW.project_field_id;
    SELECT product_row_id, field_candidate_id, decision
    INTO decision_row_id, decision_field_candidate_id, decision_kind
    FROM review_decisions WHERE id = NEW.review_decision_id;
    SELECT candidate.project_field_id, job.adapter_run_id
    INTO candidate_field_id, candidate_job_adapter_id
    FROM field_candidates AS candidate
    JOIN job_runs AS job ON job.id = candidate.created_by_job_run_id
    WHERE candidate.id = decision_field_candidate_id;

    IF row_project_id IS DISTINCT FROM run_project_id
       OR field_project_id IS DISTINCT FROM run_project_id
       OR row_snapshot_id IS DISTINCT FROM run_snapshot_id
       OR field_snapshot_id IS DISTINCT FROM run_snapshot_id
       OR decision_row_id IS DISTINCT FROM NEW.product_row_id
       OR decision_kind NOT IN ('APPROVED', 'CORRECTED')
       OR candidate_field_id IS DISTINCT FROM NEW.project_field_id
       OR candidate_job_adapter_id IS DISTINCT FROM run_adapter_id THEN
        RAISE EXCEPTION 'Adapter export cell must use the same run/snapshot/field approval';
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_guard_adapter_export_cell ON export_cells;
CREATE TRIGGER trg_guard_adapter_export_cell
BEFORE INSERT OR UPDATE ON export_cells
FOR EACH ROW EXECUTE FUNCTION guard_adapter_export_cell();

CREATE OR REPLACE FUNCTION adapter_context_domain_allowed(
    context_id bigint,
    requested_tier text,
    requested_domain text
)
RETURNS boolean
LANGUAGE sql
STABLE
AS $$
    SELECT EXISTS (
        SELECT 1
        FROM project_context_versions AS context,
             jsonb_array_elements(context.context_payload #> '{sourcePolicy,tiers}') AS tier,
             jsonb_array_elements_text(tier -> 'domains') AS domain(value)
        WHERE context.id = context_id
          AND tier ->> 'tier' = requested_tier
          AND COALESCE((tier ->> 'enabled')::boolean, false)
          AND (
              lower(requested_domain) = lower(domain.value)
              OR (
                  COALESCE((tier ->> 'includeSubdomains')::boolean, false)
                  AND lower(requested_domain) LIKE '%.' || lower(domain.value)
              )
          )
    );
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
    candidate_job_row_run_id bigint;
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
        SELECT job.adapter_row_run_id, candidate.source_domain, candidate.source_tier
        INTO candidate_job_row_run_id, candidate_domain, candidate_tier
        FROM product_candidates AS candidate
        JOIN job_runs AS job ON job.id = candidate.created_by_job_run_id
        WHERE candidate.id = NEW.candidate_id;
        IF NOT FOUND OR candidate_job_row_run_id IS DISTINCT FROM job_row_run_id THEN
            RAISE EXCEPTION 'Source snapshot candidate belongs to another adapter row run';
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
    ELSIF TG_TABLE_NAME IN ('evidence', 'assets') THEN
        SELECT snapshot.candidate_id INTO snapshot_candidate_id
        FROM source_snapshots AS snapshot
        JOIN job_runs AS source_job ON source_job.id = snapshot.created_by_job_run_id
        WHERE snapshot.id = NEW.source_snapshot_id
          AND source_job.adapter_row_run_id = job_row_run_id
          AND snapshot.is_frozen;
        IF NOT FOUND OR snapshot_candidate_id IS NULL OR NOT EXISTS (
            SELECT 1 FROM candidate_identity_decisions AS decision
            WHERE decision.adapter_row_run_id = job_row_run_id
              AND decision.candidate_id = snapshot_candidate_id
              AND decision.decision = 'APPROVED'
        ) THEN
            RAISE EXCEPTION 'Evidence/assets require an approved candidate and frozen source in the same adapter row run';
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

DROP TRIGGER IF EXISTS trg_adapter_product_candidate_provenance ON product_candidates;
CREATE TRIGGER trg_adapter_product_candidate_provenance
BEFORE INSERT OR UPDATE ON product_candidates
FOR EACH ROW EXECUTE FUNCTION guard_adapter_output_provenance();
DROP TRIGGER IF EXISTS trg_adapter_source_snapshot_provenance ON source_snapshots;
CREATE TRIGGER trg_adapter_source_snapshot_provenance
BEFORE INSERT OR UPDATE ON source_snapshots
FOR EACH ROW EXECUTE FUNCTION guard_adapter_output_provenance();
DROP TRIGGER IF EXISTS trg_adapter_evidence_provenance ON evidence;
CREATE TRIGGER trg_adapter_evidence_provenance
BEFORE INSERT OR UPDATE ON evidence
FOR EACH ROW EXECUTE FUNCTION guard_adapter_output_provenance();
DROP TRIGGER IF EXISTS trg_adapter_field_candidate_provenance ON field_candidates;
CREATE TRIGGER trg_adapter_field_candidate_provenance
BEFORE INSERT OR UPDATE ON field_candidates
FOR EACH ROW EXECUTE FUNCTION guard_adapter_output_provenance();
DROP TRIGGER IF EXISTS trg_adapter_asset_provenance ON assets;
CREATE TRIGGER trg_adapter_asset_provenance
BEFORE INSERT OR UPDATE ON assets
FOR EACH ROW EXECUTE FUNCTION guard_adapter_output_provenance();
DROP TRIGGER IF EXISTS trg_adapter_validation_issue_provenance ON validation_issues;
CREATE TRIGGER trg_adapter_validation_issue_provenance
BEFORE INSERT OR UPDATE ON validation_issues
FOR EACH ROW EXECUTE FUNCTION guard_adapter_output_provenance();

CREATE OR REPLACE FUNCTION guard_candidate_identity_decision()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    expected_row_id bigint;
    expected_part text;
    expected_hash text;
    candidate_row_id bigint;
    candidate_tier text;
    snapshot_tier text;
    snapshot_row_id bigint;
    snapshot_candidate_id bigint;
    snapshot_frozen boolean;
    decision_job_row_run_id bigint;
BEGIN
    SELECT row_run.product_row_id, row.part_number, row.part_number_sha256
    INTO expected_row_id, expected_part, expected_hash
    FROM adapter_row_runs AS row_run
    JOIN product_rows AS row ON row.id = row_run.product_row_id
    WHERE row_run.id = NEW.adapter_row_run_id;
    SELECT product_row_id, source_tier
    INTO candidate_row_id, candidate_tier
    FROM product_candidates WHERE id = NEW.candidate_id;
    SELECT product_row_id, candidate_id, is_frozen, source_tier
    INTO snapshot_row_id, snapshot_candidate_id, snapshot_frozen, snapshot_tier
    FROM source_snapshots WHERE id = NEW.source_snapshot_id;
    SELECT adapter_row_run_id INTO decision_job_row_run_id
    FROM job_runs
    WHERE id = NEW.created_by_job_run_id AND stage_code = 'IDENTITY' AND status = 'RUNNING';

    IF NOT FOUND
       OR candidate_row_id IS DISTINCT FROM expected_row_id
       OR snapshot_row_id IS DISTINCT FROM expected_row_id
       OR snapshot_candidate_id IS DISTINCT FROM NEW.candidate_id
       OR NOT snapshot_frozen
       OR decision_job_row_run_id IS DISTINCT FROM NEW.adapter_row_run_id THEN
        RAISE EXCEPTION 'Identity decision candidate, frozen source, job, and row run must match';
    END IF;

    IF NEW.expected_part_sha256 IS DISTINCT FROM expected_hash THEN
        RAISE EXCEPTION 'Identity decision expected Part # hash does not match immutable input';
    END IF;
    IF NEW.decision = 'APPROVED' AND (
        NEW.match_kind <> 'EXACT'
        OR NEW.observed_part IS NULL
        OR normalized_part_number_key(NEW.observed_part) IS DISTINCT FROM normalized_part_number_key(expected_part)
    ) THEN
        RAISE EXCEPTION 'Approved identity requires normalized-exact Part # evidence';
    END IF;
    IF NEW.decision = 'APPROVED'
       AND (candidate_tier <> 'OFFICIAL' OR snapshot_tier <> 'OFFICIAL')
       AND (NEW.method <> 'HUMAN' OR NEW.reviewer IS NULL OR btrim(NEW.reviewer) = '') THEN
        RAISE EXCEPTION 'Non-official identity approval requires a human reviewer';
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_guard_candidate_identity_decision ON candidate_identity_decisions;
CREATE TRIGGER trg_guard_candidate_identity_decision
BEFORE INSERT ON candidate_identity_decisions
FOR EACH ROW EXECUTE FUNCTION guard_candidate_identity_decision();
DROP TRIGGER IF EXISTS trg_append_only_candidate_identity_decisions ON candidate_identity_decisions;
CREATE TRIGGER trg_append_only_candidate_identity_decisions
BEFORE UPDATE OR DELETE ON candidate_identity_decisions
FOR EACH ROW EXECUTE FUNCTION reject_audit_mutation();

CREATE OR REPLACE FUNCTION guard_decided_candidate_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM candidate_identity_decisions
        WHERE candidate_id = OLD.id
    ) THEN
        RAISE EXCEPTION 'Candidate with an identity decision is immutable';
    END IF;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_guard_decided_candidate_mutation ON product_candidates;
CREATE TRIGGER trg_guard_decided_candidate_mutation
BEFORE UPDATE OR DELETE ON product_candidates
FOR EACH ROW EXECUTE FUNCTION guard_decided_candidate_mutation();

CREATE OR REPLACE FUNCTION guard_adapter_field_policy()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    row_project_id text;
    row_snapshot_id bigint;
    allowed_positions jsonb;
    field_project_id text;
    field_snapshot_id bigint;
    field_column_index integer;
    field_canonical text;
    field_selection text;
    field_can_propose boolean;
    field_ai_allowed boolean;
    field_human_allowed boolean;
    field_can_write boolean;
    field_immutable boolean;
    job_context_id bigint;
    context_field jsonb;
BEGIN
    IF NEW.created_by_job_run_id IS NULL THEN
        RETURN NEW;
    END IF;
    IF NEW.project_field_id IS NULL THEN
        RAISE EXCEPTION 'Adapter field candidate requires a project field';
    END IF;

    SELECT project_id, input_snapshot_id, allowed_field_positions
    INTO row_project_id, row_snapshot_id, allowed_positions
    FROM product_rows WHERE id = NEW.product_row_id;
    SELECT project_id, input_snapshot_id, column_index, canonical_field,
           selection_mode, can_propose, ai_write_allowed, human_write_allowed,
           can_write_after_approval, immutable
    INTO field_project_id, field_snapshot_id, field_column_index, field_canonical,
         field_selection, field_can_propose, field_ai_allowed, field_human_allowed,
         field_can_write, field_immutable
    FROM project_fields WHERE id = NEW.project_field_id;

    IF NOT FOUND
       OR field_project_id IS DISTINCT FROM row_project_id
       OR field_snapshot_id IS DISTINCT FROM row_snapshot_id
       OR field_canonical IS NULL
       OR NEW.field_name IS DISTINCT FROM field_canonical THEN
        RAISE EXCEPTION 'Field candidate must use the same snapshot/project field and canonical name';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM jsonb_array_elements_text(allowed_positions) AS item(value)
        WHERE item.value::integer = field_column_index
    ) THEN
        RAISE EXCEPTION 'Field candidate column is not in the row allowed-field set';
    END IF;
    IF field_selection <> 'yes' OR field_immutable OR NOT field_can_propose THEN
        RAISE EXCEPTION 'Field policy does not allow proposals for this column';
    END IF;
    IF NEW.generation_method = 'AI' AND NOT field_ai_allowed THEN
        RAISE EXCEPTION 'Field policy does not allow AI generation';
    END IF;
    IF NEW.generation_method = 'HUMAN' AND NOT field_human_allowed THEN
        RAISE EXCEPTION 'Field policy does not allow human generation';
    END IF;
    IF NEW.review_status = 'APPROVED' AND NOT field_can_write THEN
        RAISE EXCEPTION 'Field policy does not allow approved writeback';
    END IF;

    SELECT project_context_version_id INTO job_context_id
    FROM job_runs WHERE id = NEW.created_by_job_run_id;
    SELECT item INTO context_field
    FROM project_context_versions AS context,
         jsonb_array_elements(context.context_payload -> 'fields') AS item
    WHERE context.id = job_context_id
      AND item ->> 'name' = NEW.field_name;
    IF context_field IS NULL
       OR context_field ->> 'requirement' = 'MANUAL_OPTIONAL' THEN
        RAISE EXCEPTION 'Project Context does not allow automatic output for this field';
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_guard_adapter_field_policy ON field_candidates;
CREATE TRIGGER trg_guard_adapter_field_policy
BEFORE INSERT OR UPDATE ON field_candidates
FOR EACH ROW EXECUTE FUNCTION guard_adapter_field_policy();

CREATE OR REPLACE FUNCTION guard_adapter_field_evidence_run()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    candidate_row_run_id bigint;
    evidence_row_run_id bigint;
BEGIN
    SELECT job.adapter_row_run_id INTO candidate_row_run_id
    FROM field_candidates AS candidate
    LEFT JOIN job_runs AS job ON job.id = candidate.created_by_job_run_id
    WHERE candidate.id = NEW.field_candidate_id;
    SELECT job.adapter_row_run_id INTO evidence_row_run_id
    FROM evidence AS item
    LEFT JOIN job_runs AS job ON job.id = item.created_by_job_run_id
    WHERE item.id = NEW.evidence_id;

    IF candidate_row_run_id IS NOT NULL
       AND candidate_row_run_id IS DISTINCT FROM evidence_row_run_id THEN
        RAISE EXCEPTION 'Field candidate evidence belongs to another adapter row run';
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_guard_adapter_field_evidence_run ON field_candidate_evidence;
CREATE TRIGGER trg_guard_adapter_field_evidence_run
BEFORE INSERT OR UPDATE ON field_candidate_evidence
FOR EACH ROW EXECUTE FUNCTION guard_adapter_field_evidence_run();

INSERT INTO schema_versions (version, description)
VALUES (6, 'Immutable Project Context and crash-safe adapter runtime provenance')
ON CONFLICT (version) DO NOTHING;

COMMIT;
