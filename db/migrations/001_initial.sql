BEGIN;

CREATE SCHEMA IF NOT EXISTS n8n;

CREATE TABLE IF NOT EXISTS schema_versions (
    version integer PRIMARY KEY,
    description text NOT NULL,
    applied_at timestamptz NOT NULL DEFAULT now()
);

INSERT INTO schema_versions (version, description)
VALUES (1, 'Initial product-data MVP schema')
ON CONFLICT (version) DO NOTHING;

CREATE TABLE IF NOT EXISTS workflow_states (
    code text PRIMARY KEY,
    kind text NOT NULL CHECK (kind IN ('main', 'side')),
    sequence_no integer,
    is_terminal boolean NOT NULL DEFAULT false,
    description text NOT NULL
);

INSERT INTO workflow_states (code, kind, sequence_no, is_terminal, description) VALUES
    ('RECEIVED', 'main', 10, false, 'Input row received without validation'),
    ('INPUT_VALIDATED', 'main', 20, false, 'Schema and immutable input validated'),
    ('SEARCHING', 'main', 30, false, 'Official-source discovery in progress'),
    ('CANDIDATE_FOUND', 'main', 40, false, 'One or more source candidates found'),
    ('IDENTITY_REVIEW', 'main', 50, false, 'Exact product identity awaits deterministic or human approval'),
    ('SOURCE_LOCKED', 'main', 60, false, 'Approved source snapshot frozen and hashed'),
    ('EXTRACTED', 'main', 70, false, 'Deterministic extraction complete'),
    ('AI_DRAFTED', 'main', 80, false, 'Structured AI proposal created in staging'),
    ('HUMAN_REVIEW', 'main', 90, false, 'Human reviews suggestion/manual-risk fields'),
    ('READY_FOR_QA', 'main', 100, false, 'Approved draft awaits final deterministic gates'),
    ('READY', 'main', 110, false, 'All required gates passed'),
    ('EXPORTED', 'main', 120, true, 'Approved manifest written and reconciled'),
    ('NEEDS_SOURCE', 'side', null, false, 'A reliable exact source is missing'),
    ('AMBIGUOUS', 'side', null, false, 'Identity or evidence is ambiguous'),
    ('VALIDATION_FAILED', 'side', null, false, 'A deterministic validation failed'),
    ('HOLD', 'side', null, false, 'A business policy requires manual confirmation'),
    ('SKIPPED_WITH_APPROVAL', 'side', null, true, 'A reviewer approved skipping the row')
ON CONFLICT (code) DO UPDATE SET
    kind = EXCLUDED.kind,
    sequence_no = EXCLUDED.sequence_no,
    is_terminal = EXCLUDED.is_terminal,
    description = EXCLUDED.description;

CREATE TABLE IF NOT EXISTS workflow_transitions (
    from_state text NOT NULL REFERENCES workflow_states(code),
    to_state text NOT NULL REFERENCES workflow_states(code),
    requires_human_approval boolean NOT NULL DEFAULT false,
    description text NOT NULL,
    PRIMARY KEY (from_state, to_state),
    CHECK (from_state <> to_state)
);

INSERT INTO workflow_transitions (from_state, to_state, requires_human_approval, description) VALUES
    ('RECEIVED', 'INPUT_VALIDATED', false, 'Validate schema and immutable input'),
    ('INPUT_VALIDATED', 'SEARCHING', false, 'Begin source discovery'),
    ('SEARCHING', 'CANDIDATE_FOUND', false, 'Candidate list persisted'),
    ('CANDIDATE_FOUND', 'IDENTITY_REVIEW', false, 'Send candidates to identity gate'),
    ('IDENTITY_REVIEW', 'SOURCE_LOCKED', true, 'Approve exact product and freeze source'),
    ('SOURCE_LOCKED', 'EXTRACTED', false, 'Run deterministic extraction'),
    ('EXTRACTED', 'AI_DRAFTED', false, 'Create structured staging proposal'),
    ('AI_DRAFTED', 'HUMAN_REVIEW', false, 'Queue proposal for review'),
    ('HUMAN_REVIEW', 'READY_FOR_QA', true, 'Reviewer signs off proposed fields'),
    ('READY_FOR_QA', 'READY', false, 'All deterministic gates pass'),
    ('READY', 'EXPORTED', true, 'Apply approved cell manifest and reconcile'),
    ('NEEDS_SOURCE', 'SEARCHING', true, 'Reviewer allows another source attempt'),
    ('AMBIGUOUS', 'IDENTITY_REVIEW', true, 'Identity evidence updated'),
    ('VALIDATION_FAILED', 'EXTRACTED', true, 'Re-run extraction after correction'),
    ('VALIDATION_FAILED', 'AI_DRAFTED', true, 'Re-run drafting after correction'),
    ('VALIDATION_FAILED', 'HUMAN_REVIEW', true, 'Send failure to a reviewer'),
    ('HOLD', 'INPUT_VALIDATED', true, 'Resolved intake policy'),
    ('HOLD', 'IDENTITY_REVIEW', true, 'Resolved identity policy'),
    ('HOLD', 'HUMAN_REVIEW', true, 'Resolved field policy'),
    ('HUMAN_REVIEW', 'SKIPPED_WITH_APPROVAL', true, 'Reviewer explicitly skips row'),
    ('READY_FOR_QA', 'SKIPPED_WITH_APPROVAL', true, 'Reviewer explicitly skips row')
ON CONFLICT (from_state, to_state) DO UPDATE SET
    requires_human_approval = EXCLUDED.requires_human_approval,
    description = EXCLUDED.description;

INSERT INTO workflow_transitions (from_state, to_state, requires_human_approval, description)
SELECT s.code, side.code, false, 'Move to controlled side state'
FROM workflow_states AS s
CROSS JOIN (VALUES ('NEEDS_SOURCE'), ('AMBIGUOUS'), ('VALIDATION_FAILED'), ('HOLD')) AS side(code)
WHERE s.kind = 'main' AND NOT s.is_terminal
ON CONFLICT (from_state, to_state) DO NOTHING;

CREATE TABLE IF NOT EXISTS rule_sets (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    version text NOT NULL UNIQUE,
    rules_source_path text NOT NULL,
    rules_sha256 text NOT NULL CHECK (rules_sha256 ~ '^[0-9a-f]{64}$'),
    selection_source_path text NOT NULL,
    selection_sha256 text NOT NULL CHECK (selection_sha256 ~ '^[0-9a-f]{64}$'),
    payload jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (rules_sha256, selection_sha256)
);

CREATE TABLE IF NOT EXISTS projects (
    id text PRIMARY KEY,
    name text NOT NULL,
    manufacturer text NOT NULL,
    original_spreadsheet_id text,
    working_spreadsheet_id text,
    project_profile jsonb NOT NULL DEFAULT '{}'::jsonb,
    active_rule_set_id bigint REFERENCES rule_sets(id),
    rule_version text,
    adapter_version text,
    taxonomy_version text,
    autonomous_final_writeback boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (autonomous_final_writeback = false)
);

CREATE TABLE IF NOT EXISTS project_fields (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id text NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    sheet_id bigint NOT NULL,
    header_row integer NOT NULL CHECK (header_row > 0),
    column_index integer NOT NULL CHECK (column_index > 0),
    raw_header text NOT NULL,
    canonical_field text,
    selection_mode text NOT NULL CHECK (selection_mode IN ('yes', 'service', 'unmapped')),
    automation_mode text NOT NULL CHECK (
        automation_mode IN ('A', 'S', 'M', 'A/S', 'S+A', 'PRESERVE', 'UNMAPPED')
    ),
    can_read boolean NOT NULL DEFAULT true,
    can_propose boolean NOT NULL DEFAULT false,
    ai_write_allowed boolean NOT NULL DEFAULT false,
    human_write_allowed boolean NOT NULL DEFAULT false,
    copy_on_snapshot boolean NOT NULL DEFAULT true,
    promotion_requires_approval boolean NOT NULL DEFAULT true,
    requires_review boolean NOT NULL DEFAULT true,
    can_write_after_approval boolean NOT NULL DEFAULT false,
    immutable boolean NOT NULL DEFAULT false,
    policy jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (project_id, sheet_id, header_row, column_index),
    CHECK (selection_mode <> 'service' OR (
        can_propose = false
        AND ai_write_allowed = false
        AND human_write_allowed = false
        AND can_write_after_approval = false
        AND automation_mode = 'PRESERVE'
    )),
    CHECK (automation_mode <> 'M' OR (
        can_propose = false AND ai_write_allowed = false AND can_write_after_approval = false
    ))
);

CREATE TABLE IF NOT EXISTS product_rows (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id text NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    source_sheet_id bigint NOT NULL,
    source_row_number integer NOT NULL CHECK (source_row_number > 0),
    part_number text NOT NULL,
    part_number_sha256 text NOT NULL CHECK (part_number_sha256 ~ '^[0-9a-f]{64}$'),
    schema_sha256 text NOT NULL CHECK (schema_sha256 ~ '^[0-9a-f]{64}$'),
    input_snapshot jsonb NOT NULL,
    allowed_field_positions jsonb NOT NULL DEFAULT '[]'::jsonb,
    status text NOT NULL DEFAULT 'RECEIVED' REFERENCES workflow_states(code),
    status_reason text,
    idempotency_key text NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (project_id, source_sheet_id, source_row_number)
);

CREATE TABLE IF NOT EXISTS row_state_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    product_row_id bigint NOT NULL REFERENCES product_rows(id) ON DELETE CASCADE,
    from_state text REFERENCES workflow_states(code),
    to_state text NOT NULL REFERENCES workflow_states(code),
    actor text NOT NULL DEFAULT 'system',
    reason text,
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS transition_approvals (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    product_row_id bigint NOT NULL REFERENCES product_rows(id) ON DELETE CASCADE,
    from_state text NOT NULL REFERENCES workflow_states(code),
    to_state text NOT NULL REFERENCES workflow_states(code),
    reviewer text NOT NULL,
    reason text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    consumed_at timestamptz,
    CHECK (from_state <> to_state)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_transition_approval_unconsumed
    ON transition_approvals(product_row_id, from_state, to_state)
    WHERE consumed_at IS NULL;

CREATE TABLE IF NOT EXISTS product_candidates (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    product_row_id bigint NOT NULL REFERENCES product_rows(id) ON DELETE CASCADE,
    source_url text NOT NULL,
    normalized_url text NOT NULL,
    source_domain text NOT NULL,
    source_type text NOT NULL,
    rank integer CHECK (rank IS NULL OR rank > 0),
    score numeric(7,6) CHECK (score IS NULL OR (score >= 0 AND score <= 1)),
    part_seen text,
    model_seen text,
    region text,
    identity_status text NOT NULL DEFAULT 'PROPOSED' CHECK (
        identity_status IN ('PROPOSED', 'APPROVED', 'REJECTED', 'AMBIGUOUS')
    ),
    identity_reason text,
    discovered_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (product_row_id, normalized_url)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_product_rows_one_approved_identity
    ON product_candidates(product_row_id)
    WHERE identity_status = 'APPROVED';

CREATE TABLE IF NOT EXISTS source_snapshots (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    product_row_id bigint NOT NULL REFERENCES product_rows(id) ON DELETE CASCADE,
    candidate_id bigint REFERENCES product_candidates(id) ON DELETE SET NULL,
    source_url text,
    source_file text,
    source_type text NOT NULL,
    retrieved_at timestamptz NOT NULL,
    http_status integer,
    content_sha256 text NOT NULL CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
    mime_type text,
    local_locator text,
    drive_file_id text,
    is_frozen boolean NOT NULL DEFAULT true,
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (source_url IS NOT NULL OR source_file IS NOT NULL),
    UNIQUE (product_row_id, content_sha256)
);

CREATE TABLE IF NOT EXISTS evidence (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    product_row_id bigint NOT NULL REFERENCES product_rows(id) ON DELETE CASCADE,
    source_snapshot_id bigint NOT NULL REFERENCES source_snapshots(id) ON DELETE RESTRICT,
    field_name text NOT NULL,
    source_url_or_file text NOT NULL,
    source_type text NOT NULL,
    dom_selector text,
    pdf_page integer CHECK (pdf_page IS NULL OR pdf_page > 0),
    supporting_excerpt text,
    part_seen text,
    model_seen text,
    raw_value jsonb,
    normalized_value jsonb,
    transformation text,
    rule_version text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (dom_selector IS NOT NULL OR pdf_page IS NOT NULL OR supporting_excerpt IS NOT NULL)
);

CREATE TABLE IF NOT EXISTS field_candidates (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    product_row_id bigint NOT NULL REFERENCES product_rows(id) ON DELETE CASCADE,
    project_field_id bigint REFERENCES project_fields(id) ON DELETE RESTRICT,
    field_name text NOT NULL,
    raw_value jsonb,
    normalized_value jsonb,
    confidence numeric(7,6) CHECK (confidence IS NULL OR (confidence >= 0 AND confidence <= 1)),
    requires_evidence boolean NOT NULL DEFAULT true,
    generation_method text NOT NULL CHECK (
        generation_method IN ('DETERMINISTIC', 'AI', 'HUMAN', 'PRESERVED')
    ),
    review_status text NOT NULL DEFAULT 'PROPOSED' CHECK (
        review_status IN ('PROPOSED', 'APPROVED', 'REJECTED', 'NEEDS_SOURCE', 'CONFLICT', 'HOLD')
    ),
    rule_version text NOT NULL,
    adapter_version text,
    prompt_version text,
    model text,
    source_snapshot_hash text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS field_candidate_evidence (
    field_candidate_id bigint NOT NULL REFERENCES field_candidates(id) ON DELETE CASCADE,
    evidence_id bigint NOT NULL REFERENCES evidence(id) ON DELETE RESTRICT,
    PRIMARY KEY (field_candidate_id, evidence_id)
);

CREATE TABLE IF NOT EXISTS assets (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    product_row_id bigint NOT NULL REFERENCES product_rows(id) ON DELETE CASCADE,
    source_snapshot_id bigint REFERENCES source_snapshots(id) ON DELETE SET NULL,
    role text NOT NULL CHECK (role IN ('PRIMARY_IMAGE', 'GALLERY_IMAGE', 'SPECIFICATION_SHEET', 'MANUAL', 'OTHER')),
    source_url text,
    filename text NOT NULL,
    mime_type text,
    sha256 text CHECK (sha256 IS NULL OR sha256 ~ '^[0-9a-f]{64}$'),
    byte_size bigint CHECK (byte_size IS NULL OR byte_size >= 0),
    width_px integer CHECK (width_px IS NULL OR width_px > 0),
    height_px integer CHECK (height_px IS NULL OR height_px > 0),
    page_count integer CHECK (page_count IS NULL OR page_count > 0),
    drive_file_id text,
    archive_path text,
    selected_for_export boolean NOT NULL DEFAULT false,
    visual_review_status text NOT NULL DEFAULT 'PENDING' CHECK (
        visual_review_status IN ('PENDING', 'APPROVED', 'REJECTED', 'NOT_APPLICABLE')
    ),
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (filename <> 'Photo_Coming_Soon.png')
);

CREATE TABLE IF NOT EXISTS field_candidate_assets (
    field_candidate_id bigint NOT NULL REFERENCES field_candidates(id) ON DELETE CASCADE,
    asset_id bigint NOT NULL REFERENCES assets(id) ON DELETE RESTRICT,
    PRIMARY KEY (field_candidate_id, asset_id)
);

CREATE TABLE IF NOT EXISTS review_decisions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    product_row_id bigint NOT NULL REFERENCES product_rows(id) ON DELETE CASCADE,
    field_candidate_id bigint REFERENCES field_candidates(id) ON DELETE CASCADE,
    reviewer text NOT NULL,
    decision text NOT NULL CHECK (decision IN ('APPROVED', 'REJECTED', 'CORRECTED', 'SKIPPED')),
    approved_value jsonb,
    correction jsonb,
    reason text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS validation_issues (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    product_row_id bigint NOT NULL REFERENCES product_rows(id) ON DELETE CASCADE,
    field_candidate_id bigint REFERENCES field_candidates(id) ON DELETE SET NULL,
    severity text NOT NULL CHECK (severity IN ('INFO', 'WARNING', 'ERROR', 'BLOCKER')),
    gate text NOT NULL CHECK (
        gate IN ('SCHEMA_LOCK', 'IDENTITY', 'SOURCE', 'CONTENT', 'CLASSIFICATION_MEASURES', 'MEDIA_DOCS', 'ROW_QA', 'EXPORT')
    ),
    code text NOT NULL,
    message text NOT NULL,
    evidence jsonb NOT NULL DEFAULT '[]'::jsonb,
    status text NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'RESOLVED', 'WAIVED_WITH_APPROVAL')),
    resolved_by text,
    resolution text,
    created_at timestamptz NOT NULL DEFAULT now(),
    resolved_at timestamptz
);

CREATE TABLE IF NOT EXISTS row_gate_results (
    product_row_id bigint NOT NULL REFERENCES product_rows(id) ON DELETE CASCADE,
    gate text NOT NULL CHECK (
        gate IN ('SCHEMA_LOCK', 'IDENTITY', 'SOURCE', 'CONTENT', 'CLASSIFICATION_MEASURES', 'MEDIA_DOCS', 'ROW_QA', 'EXPORT')
    ),
    status text NOT NULL CHECK (status IN ('PENDING', 'PASS', 'FAIL', 'WAIVED_WITH_APPROVAL')),
    evaluator text NOT NULL,
    details jsonb NOT NULL DEFAULT '{}'::jsonb,
    approved_by text,
    approval_reason text,
    evaluated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (product_row_id, gate),
    CHECK (
        status <> 'WAIVED_WITH_APPROVAL'
        OR (approved_by IS NOT NULL AND approval_reason IS NOT NULL)
    )
);

CREATE TABLE IF NOT EXISTS job_runs (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id text REFERENCES projects(id) ON DELETE CASCADE,
    product_row_id bigint REFERENCES product_rows(id) ON DELETE CASCADE,
    job_type text NOT NULL,
    idempotency_key text NOT NULL UNIQUE,
    status text NOT NULL CHECK (status IN ('QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED', 'CANCELLED')),
    attempt integer NOT NULL DEFAULT 1 CHECK (attempt > 0),
    max_attempts integer NOT NULL DEFAULT 3 CHECK (max_attempts > 0),
    input jsonb NOT NULL DEFAULT '{}'::jsonb,
    output jsonb,
    error jsonb,
    started_at timestamptz,
    finished_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS api_usage (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id text REFERENCES projects(id) ON DELETE CASCADE,
    product_row_id bigint REFERENCES product_rows(id) ON DELETE SET NULL,
    job_run_id bigint REFERENCES job_runs(id) ON DELETE SET NULL,
    provider text NOT NULL,
    model text NOT NULL,
    input_tokens bigint NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
    cached_input_tokens bigint NOT NULL DEFAULT 0 CHECK (cached_input_tokens >= 0),
    output_tokens bigint NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
    cost_usd numeric(12,6) NOT NULL DEFAULT 0 CHECK (cost_usd >= 0),
    latency_ms integer CHECK (latency_ms IS NULL OR latency_ms >= 0),
    request_id text,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS export_runs (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id text NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    original_revision_before text NOT NULL,
    original_revision_after text,
    schema_sha256_before text NOT NULL CHECK (schema_sha256_before ~ '^[0-9a-f]{64}$'),
    row_count_before integer NOT NULL CHECK (row_count_before >= 0),
    status text NOT NULL DEFAULT 'DRAFT' CHECK (
        status IN ('DRAFT', 'VALIDATED', 'APPLIED', 'RECONCILED', 'FAILED')
    ),
    manifest_sha256 text CHECK (manifest_sha256 IS NULL OR manifest_sha256 ~ '^[0-9a-f]{64}$'),
    manifest jsonb NOT NULL DEFAULT '[]'::jsonb,
    reconciliation jsonb,
    approved_by text,
    created_at timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz
);

CREATE TABLE IF NOT EXISTS export_cells (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    export_run_id bigint NOT NULL REFERENCES export_runs(id) ON DELETE CASCADE,
    product_row_id bigint NOT NULL REFERENCES product_rows(id) ON DELETE RESTRICT,
    project_field_id bigint NOT NULL REFERENCES project_fields(id) ON DELETE RESTRICT,
    review_decision_id bigint NOT NULL REFERENCES review_decisions(id) ON DELETE RESTRICT,
    a1_range text NOT NULL,
    approved_value jsonb,
    applied_value jsonb,
    reconciled boolean NOT NULL DEFAULT false,
    UNIQUE (export_run_id, a1_range)
);

CREATE INDEX IF NOT EXISTS idx_product_rows_project_status ON product_rows(project_id, status);
CREATE INDEX IF NOT EXISTS idx_state_events_row_created ON row_state_events(product_row_id, created_at);
CREATE INDEX IF NOT EXISTS idx_candidates_row_rank ON product_candidates(product_row_id, rank);
CREATE INDEX IF NOT EXISTS idx_snapshots_row ON source_snapshots(product_row_id);
CREATE INDEX IF NOT EXISTS idx_evidence_row_field ON evidence(product_row_id, field_name);
CREATE INDEX IF NOT EXISTS idx_field_candidates_review ON field_candidates(product_row_id, review_status);
CREATE UNIQUE INDEX IF NOT EXISTS uq_field_candidates_one_approved
    ON field_candidates(product_row_id, COALESCE(project_field_id, 0), field_name)
    WHERE review_status = 'APPROVED';
CREATE INDEX IF NOT EXISTS idx_issues_open ON validation_issues(product_row_id, severity) WHERE status = 'OPEN';
CREATE INDEX IF NOT EXISTS idx_assets_selected ON assets(product_row_id) WHERE selected_for_export;
CREATE INDEX IF NOT EXISTS idx_jobs_status_created ON job_runs(status, created_at);
CREATE INDEX IF NOT EXISTS idx_api_usage_project_created ON api_usage(project_id, created_at);

CREATE OR REPLACE FUNCTION guard_product_row_insert()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF NEW.status <> 'RECEIVED' THEN
        RAISE EXCEPTION 'A product row must be inserted in RECEIVED state, got %', NEW.status;
    END IF;

    NEW.part_number_sha256 := encode(sha256(convert_to(NEW.part_number, 'UTF8')), 'hex');

    IF jsonb_typeof(NEW.input_snapshot) <> 'object' THEN
        RAISE EXCEPTION 'input_snapshot must be a JSON object';
    END IF;

    IF NEW.input_snapshot ? 'Part #'
       AND NEW.input_snapshot ->> 'Part #' IS DISTINCT FROM NEW.part_number THEN
        RAISE EXCEPTION 'input_snapshot Part # does not match the immutable Part #';
    END IF;

    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_guard_product_row_insert ON product_rows;
CREATE TRIGGER trg_guard_product_row_insert
BEFORE INSERT ON product_rows
FOR EACH ROW EXECUTE FUNCTION guard_product_row_insert();

CREATE OR REPLACE FUNCTION guard_product_row_update()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    transition_needs_approval boolean;
    approval_id bigint;
    passed_gate_count integer;
BEGIN
    IF NEW.project_id IS DISTINCT FROM OLD.project_id
       OR NEW.source_sheet_id IS DISTINCT FROM OLD.source_sheet_id
       OR NEW.source_row_number IS DISTINCT FROM OLD.source_row_number
       OR NEW.part_number IS DISTINCT FROM OLD.part_number
       OR NEW.part_number_sha256 IS DISTINCT FROM OLD.part_number_sha256
       OR NEW.schema_sha256 IS DISTINCT FROM OLD.schema_sha256
       OR NEW.input_snapshot IS DISTINCT FROM OLD.input_snapshot
       OR NEW.allowed_field_positions IS DISTINCT FROM OLD.allowed_field_positions
       OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
       OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
        RAISE EXCEPTION 'Immutable row input changed for product_row_id=%', OLD.id;
    END IF;

    IF NEW.status IS DISTINCT FROM OLD.status THEN
        SELECT requires_human_approval
        INTO transition_needs_approval
        FROM workflow_transitions
        WHERE from_state = OLD.status AND to_state = NEW.status;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'Disallowed workflow transition: % -> % for product_row_id=%',
                OLD.status, NEW.status, OLD.id;
        END IF;

        IF transition_needs_approval THEN
            SELECT id
            INTO approval_id
            FROM transition_approvals
            WHERE product_row_id = OLD.id
              AND from_state = OLD.status
              AND to_state = NEW.status
              AND consumed_at IS NULL
            ORDER BY created_at, id
            LIMIT 1
            FOR UPDATE;

            IF approval_id IS NULL THEN
                RAISE EXCEPTION 'Transition % -> % requires an unconsumed human approval for product_row_id=%',
                    OLD.status, NEW.status, OLD.id;
            END IF;

            UPDATE transition_approvals
            SET consumed_at = now()
            WHERE id = approval_id;
        END IF;
    END IF;

    IF NEW.status IN ('READY', 'EXPORTED') THEN
        IF NOT EXISTS (
            SELECT 1
            FROM product_candidates AS candidate
            JOIN source_snapshots AS snapshot
              ON snapshot.candidate_id = candidate.id
             AND snapshot.product_row_id = candidate.product_row_id
            WHERE candidate.product_row_id = OLD.id
              AND candidate.identity_status = 'APPROVED'
              AND snapshot.is_frozen
        ) THEN
            RAISE EXCEPTION 'READY requires an approved exact product with a frozen source for product_row_id=%', OLD.id;
        END IF;

        SELECT count(*)
        INTO passed_gate_count
        FROM row_gate_results
        WHERE product_row_id = OLD.id
          AND status IN ('PASS', 'WAIVED_WITH_APPROVAL');

        IF passed_gate_count <> 8 THEN
            RAISE EXCEPTION 'READY requires all 8 gates to pass or have an approved waiver for product_row_id=%, got %',
                OLD.id, passed_gate_count;
        END IF;

        IF EXISTS (
            SELECT 1 FROM validation_issues
            WHERE product_row_id = OLD.id
              AND status = 'OPEN'
              AND severity IN ('ERROR', 'BLOCKER')
        ) THEN
            RAISE EXCEPTION 'READY is blocked by open validation issues for product_row_id=%', OLD.id;
        END IF;

        IF EXISTS (
            SELECT 1
            FROM field_candidates AS fc
            WHERE fc.product_row_id = OLD.id
              AND fc.review_status = 'APPROVED'
              AND fc.requires_evidence
              AND NOT EXISTS (
                  SELECT 1 FROM field_candidate_evidence AS fce
                  WHERE fce.field_candidate_id = fc.id
              )
        ) THEN
            RAISE EXCEPTION 'READY has approved fields without evidence for product_row_id=%', OLD.id;
        END IF;

        IF EXISTS (
            SELECT 1
            FROM field_candidates AS fc
            JOIN project_fields AS pf ON pf.id = fc.project_field_id
            WHERE fc.product_row_id = OLD.id
              AND fc.review_status = 'APPROVED'
              AND pf.requires_review
              AND NOT EXISTS (
                  SELECT 1
                  FROM review_decisions AS decision
                  WHERE decision.product_row_id = OLD.id
                    AND decision.field_candidate_id = fc.id
                    AND decision.decision IN ('APPROVED', 'CORRECTED')
              )
        ) THEN
            RAISE EXCEPTION 'READY has suggestion fields without a human approval for product_row_id=%', OLD.id;
        END IF;

        IF EXISTS (
            SELECT 1
            FROM assets
            WHERE product_row_id = OLD.id
              AND selected_for_export
              AND (
                  mime_type IS NULL
                  OR sha256 IS NULL
                  OR archive_path IS NULL
                  OR (role IN ('PRIMARY_IMAGE', 'GALLERY_IMAGE') AND visual_review_status <> 'APPROVED')
                  OR (role IN ('SPECIFICATION_SHEET', 'MANUAL') AND page_count IS NULL)
              )
        ) THEN
            RAISE EXCEPTION 'READY contains an unverified selected asset for product_row_id=%', OLD.id;
        END IF;
    END IF;

    IF NEW.status = 'EXPORTED' AND NOT EXISTS (
        SELECT 1
        FROM export_runs AS run
        JOIN export_cells AS cell ON cell.export_run_id = run.id
        WHERE run.project_id = OLD.project_id
          AND run.status = 'RECONCILED'
          AND cell.product_row_id = OLD.id
          AND cell.reconciled
    ) THEN
        RAISE EXCEPTION 'EXPORTED requires a reconciled export manifest for product_row_id=%', OLD.id;
    END IF;

    NEW.updated_at := now();
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_guard_product_row_update ON product_rows;
CREATE TRIGGER trg_guard_product_row_update
BEFORE UPDATE ON product_rows
FOR EACH ROW EXECUTE FUNCTION guard_product_row_update();

CREATE OR REPLACE FUNCTION log_product_row_state()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    actor_name text;
BEGIN
    actor_name := COALESCE(NULLIF(current_setting('app.actor', true), ''), 'system');

    IF TG_OP = 'INSERT' THEN
        INSERT INTO row_state_events (product_row_id, from_state, to_state, actor, reason)
        VALUES (NEW.id, null, NEW.status, actor_name, 'row created');
    ELSIF NEW.status IS DISTINCT FROM OLD.status THEN
        INSERT INTO row_state_events (product_row_id, from_state, to_state, actor, reason)
        VALUES (NEW.id, OLD.status, NEW.status, actor_name, NEW.status_reason);
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_log_product_row_state_insert ON product_rows;
CREATE TRIGGER trg_log_product_row_state_insert
AFTER INSERT ON product_rows
FOR EACH ROW EXECUTE FUNCTION log_product_row_state();

DROP TRIGGER IF EXISTS trg_log_product_row_state_update ON product_rows;
CREATE TRIGGER trg_log_product_row_state_update
AFTER UPDATE OF status ON product_rows
FOR EACH ROW EXECUTE FUNCTION log_product_row_state();

CREATE OR REPLACE FUNCTION guard_cross_record_consistency()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    primary_row_id bigint;
    referenced_row_id bigint;
    primary_project_id text;
    referenced_project_id text;
    decision_kind text;
BEGIN
    CASE TG_TABLE_NAME
        WHEN 'transition_approvals' THEN
            IF NOT EXISTS (
                SELECT 1 FROM workflow_transitions
                WHERE from_state = NEW.from_state
                  AND to_state = NEW.to_state
                  AND requires_human_approval
            ) THEN
                RAISE EXCEPTION 'Approval is only valid for a declared human-approved transition';
            END IF;

        WHEN 'source_snapshots' THEN
            IF NEW.candidate_id IS NOT NULL THEN
                SELECT product_row_id INTO referenced_row_id
                FROM product_candidates WHERE id = NEW.candidate_id;
                IF referenced_row_id IS DISTINCT FROM NEW.product_row_id THEN
                    RAISE EXCEPTION 'Source snapshot candidate belongs to another product row';
                END IF;
            END IF;

        WHEN 'evidence' THEN
            SELECT product_row_id INTO referenced_row_id
            FROM source_snapshots WHERE id = NEW.source_snapshot_id;
            IF referenced_row_id IS DISTINCT FROM NEW.product_row_id THEN
                RAISE EXCEPTION 'Evidence snapshot belongs to another product row';
            END IF;

        WHEN 'field_candidates' THEN
            IF NEW.project_field_id IS NOT NULL THEN
                SELECT project_id INTO primary_project_id
                FROM product_rows WHERE id = NEW.product_row_id;
                SELECT project_id INTO referenced_project_id
                FROM project_fields WHERE id = NEW.project_field_id;
                IF primary_project_id IS DISTINCT FROM referenced_project_id THEN
                    RAISE EXCEPTION 'Field candidate project field belongs to another project';
                END IF;
            END IF;

        WHEN 'field_candidate_evidence' THEN
            SELECT product_row_id INTO primary_row_id
            FROM field_candidates WHERE id = NEW.field_candidate_id;
            SELECT product_row_id INTO referenced_row_id
            FROM evidence WHERE id = NEW.evidence_id;
            IF primary_row_id IS DISTINCT FROM referenced_row_id THEN
                RAISE EXCEPTION 'Field candidate evidence belongs to another product row';
            END IF;

        WHEN 'assets' THEN
            IF NEW.source_snapshot_id IS NOT NULL THEN
                SELECT product_row_id INTO referenced_row_id
                FROM source_snapshots WHERE id = NEW.source_snapshot_id;
                IF referenced_row_id IS DISTINCT FROM NEW.product_row_id THEN
                    RAISE EXCEPTION 'Asset snapshot belongs to another product row';
                END IF;
            END IF;

        WHEN 'field_candidate_assets' THEN
            SELECT product_row_id INTO primary_row_id
            FROM field_candidates WHERE id = NEW.field_candidate_id;
            SELECT product_row_id INTO referenced_row_id
            FROM assets WHERE id = NEW.asset_id;
            IF primary_row_id IS DISTINCT FROM referenced_row_id THEN
                RAISE EXCEPTION 'Field candidate asset belongs to another product row';
            END IF;

        WHEN 'review_decisions' THEN
            IF NEW.field_candidate_id IS NOT NULL THEN
                SELECT product_row_id INTO referenced_row_id
                FROM field_candidates WHERE id = NEW.field_candidate_id;
                IF referenced_row_id IS DISTINCT FROM NEW.product_row_id THEN
                    RAISE EXCEPTION 'Review decision candidate belongs to another product row';
                END IF;
            END IF;

        WHEN 'validation_issues' THEN
            IF NEW.field_candidate_id IS NOT NULL THEN
                SELECT product_row_id INTO referenced_row_id
                FROM field_candidates WHERE id = NEW.field_candidate_id;
                IF referenced_row_id IS DISTINCT FROM NEW.product_row_id THEN
                    RAISE EXCEPTION 'Validation issue candidate belongs to another product row';
                END IF;
            END IF;

        WHEN 'export_cells' THEN
            SELECT project_id INTO primary_project_id
            FROM export_runs WHERE id = NEW.export_run_id;
            SELECT project_id INTO referenced_project_id
            FROM product_rows WHERE id = NEW.product_row_id;
            IF primary_project_id IS DISTINCT FROM referenced_project_id THEN
                RAISE EXCEPTION 'Export run belongs to another project';
            END IF;

            SELECT project_id INTO referenced_project_id
            FROM project_fields WHERE id = NEW.project_field_id;
            IF primary_project_id IS DISTINCT FROM referenced_project_id THEN
                RAISE EXCEPTION 'Export field belongs to another project';
            END IF;

            SELECT product_row_id, decision
            INTO referenced_row_id, decision_kind
            FROM review_decisions WHERE id = NEW.review_decision_id;
            IF referenced_row_id IS DISTINCT FROM NEW.product_row_id
               OR decision_kind NOT IN ('APPROVED', 'CORRECTED') THEN
                RAISE EXCEPTION 'Export cell requires an approved decision for the same product row';
            END IF;
    END CASE;

    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION guard_frozen_source_snapshot()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF OLD.is_frozen THEN
        RAISE EXCEPTION 'Frozen source snapshot % is immutable', OLD.id;
    END IF;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION reject_audit_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION '% is append-only; create a new audit record instead', TG_TABLE_NAME;
END;
$$;

DROP TRIGGER IF EXISTS trg_consistency_transition_approvals ON transition_approvals;
CREATE TRIGGER trg_consistency_transition_approvals
BEFORE INSERT ON transition_approvals
FOR EACH ROW EXECUTE FUNCTION guard_cross_record_consistency();

DROP TRIGGER IF EXISTS trg_consistency_source_snapshots ON source_snapshots;
CREATE TRIGGER trg_consistency_source_snapshots
BEFORE INSERT OR UPDATE ON source_snapshots
FOR EACH ROW EXECUTE FUNCTION guard_cross_record_consistency();

DROP TRIGGER IF EXISTS trg_consistency_evidence ON evidence;
CREATE TRIGGER trg_consistency_evidence
BEFORE INSERT OR UPDATE ON evidence
FOR EACH ROW EXECUTE FUNCTION guard_cross_record_consistency();

DROP TRIGGER IF EXISTS trg_consistency_field_candidates ON field_candidates;
CREATE TRIGGER trg_consistency_field_candidates
BEFORE INSERT OR UPDATE ON field_candidates
FOR EACH ROW EXECUTE FUNCTION guard_cross_record_consistency();

DROP TRIGGER IF EXISTS trg_consistency_field_candidate_evidence ON field_candidate_evidence;
CREATE TRIGGER trg_consistency_field_candidate_evidence
BEFORE INSERT OR UPDATE ON field_candidate_evidence
FOR EACH ROW EXECUTE FUNCTION guard_cross_record_consistency();

DROP TRIGGER IF EXISTS trg_consistency_assets ON assets;
CREATE TRIGGER trg_consistency_assets
BEFORE INSERT OR UPDATE ON assets
FOR EACH ROW EXECUTE FUNCTION guard_cross_record_consistency();

DROP TRIGGER IF EXISTS trg_consistency_field_candidate_assets ON field_candidate_assets;
CREATE TRIGGER trg_consistency_field_candidate_assets
BEFORE INSERT OR UPDATE ON field_candidate_assets
FOR EACH ROW EXECUTE FUNCTION guard_cross_record_consistency();

DROP TRIGGER IF EXISTS trg_consistency_review_decisions ON review_decisions;
CREATE TRIGGER trg_consistency_review_decisions
BEFORE INSERT OR UPDATE ON review_decisions
FOR EACH ROW EXECUTE FUNCTION guard_cross_record_consistency();

DROP TRIGGER IF EXISTS trg_consistency_validation_issues ON validation_issues;
CREATE TRIGGER trg_consistency_validation_issues
BEFORE INSERT OR UPDATE ON validation_issues
FOR EACH ROW EXECUTE FUNCTION guard_cross_record_consistency();

DROP TRIGGER IF EXISTS trg_consistency_export_cells ON export_cells;
CREATE TRIGGER trg_consistency_export_cells
BEFORE INSERT OR UPDATE ON export_cells
FOR EACH ROW EXECUTE FUNCTION guard_cross_record_consistency();

DROP TRIGGER IF EXISTS trg_frozen_source_snapshot ON source_snapshots;
CREATE TRIGGER trg_frozen_source_snapshot
BEFORE UPDATE OR DELETE ON source_snapshots
FOR EACH ROW EXECUTE FUNCTION guard_frozen_source_snapshot();

DROP TRIGGER IF EXISTS trg_append_only_rule_sets ON rule_sets;
CREATE TRIGGER trg_append_only_rule_sets
BEFORE UPDATE OR DELETE ON rule_sets
FOR EACH ROW EXECUTE FUNCTION reject_audit_mutation();

DROP TRIGGER IF EXISTS trg_append_only_row_state_events ON row_state_events;
CREATE TRIGGER trg_append_only_row_state_events
BEFORE UPDATE OR DELETE ON row_state_events
FOR EACH ROW EXECUTE FUNCTION reject_audit_mutation();

DROP TRIGGER IF EXISTS trg_append_only_evidence ON evidence;
CREATE TRIGGER trg_append_only_evidence
BEFORE UPDATE OR DELETE ON evidence
FOR EACH ROW EXECUTE FUNCTION reject_audit_mutation();

DROP TRIGGER IF EXISTS trg_append_only_review_decisions ON review_decisions;
CREATE TRIGGER trg_append_only_review_decisions
BEFORE UPDATE OR DELETE ON review_decisions
FOR EACH ROW EXECUTE FUNCTION reject_audit_mutation();

COMMIT;
