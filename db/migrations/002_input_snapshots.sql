BEGIN;

CREATE TABLE IF NOT EXISTS input_snapshots (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id text NOT NULL REFERENCES projects(id) ON DELETE RESTRICT,
    import_job_run_id bigint NOT NULL UNIQUE REFERENCES job_runs(id) ON DELETE RESTRICT,
    rule_set_id bigint NOT NULL REFERENCES rule_sets(id) ON DELETE RESTRICT,
    source_kind text NOT NULL CHECK (source_kind IN ('CSV', 'GOOGLE_SHEETS')),
    import_mode text NOT NULL CHECK (
        import_mode IN ('LIVE_INPUT', 'HISTORICAL_PART_NUMBERS_ONLY')
    ),
    source_locator text NOT NULL,
    source_hash_kind text NOT NULL CHECK (
        source_hash_kind IN ('RAW_BYTES_V1', 'CANONICAL_GRID_V1')
    ),
    source_sha256 text NOT NULL CHECK (source_sha256 ~ '^[0-9a-f]{64}$'),
    dataset_sha256 text NOT NULL CHECK (dataset_sha256 ~ '^[0-9a-f]{64}$'),
    schema_sha256 text NOT NULL CHECK (schema_sha256 ~ '^[0-9a-f]{64}$'),
    mapping_version text NOT NULL,
    source_sheet_id bigint NOT NULL,
    source_sheet_title text NOT NULL,
    header_row integer NOT NULL CHECK (header_row > 0),
    scope jsonb NOT NULL CHECK (jsonb_typeof(scope) = 'object'),
    schema_payload jsonb NOT NULL CHECK (jsonb_typeof(schema_payload) = 'object'),
    archive_path text NOT NULL,
    archive_byte_size bigint NOT NULL CHECK (archive_byte_size >= 0),
    source_data_row_count integer NOT NULL CHECK (source_data_row_count >= 0),
    imported_row_count integer NOT NULL CHECK (imported_row_count >= 0),
    part_number_count integer NOT NULL CHECK (part_number_count >= 0),
    duplicate_part_number_count integer NOT NULL CHECK (
        duplicate_part_number_count >= 0
    ),
    decision text NOT NULL CHECK (
        decision IN ('SAFE_TO_SNAPSHOT', 'REVIEW_REQUIRED')
    ),
    issue_summary jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (
        jsonb_typeof(issue_summary) = 'object'
    ),
    idempotency_key text NOT NULL UNIQUE CHECK (
        idempotency_key ~ '^[0-9a-f]{64}$'
    ),
    source_modified boolean NOT NULL DEFAULT false CHECK (source_modified = false),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (
        project_id,
        source_sha256,
        dataset_sha256,
        schema_sha256,
        rule_set_id,
        import_mode
    )
);

ALTER TABLE project_fields
    ADD COLUMN IF NOT EXISTS input_snapshot_id bigint
    REFERENCES input_snapshots(id) ON DELETE RESTRICT;

ALTER TABLE product_rows
    ADD COLUMN IF NOT EXISTS input_snapshot_id bigint
    REFERENCES input_snapshots(id) ON DELETE RESTRICT;

ALTER TABLE project_fields
    DROP CONSTRAINT IF EXISTS project_fields_project_id_sheet_id_header_row_column_index_key;

ALTER TABLE product_rows
    DROP CONSTRAINT IF EXISTS product_rows_project_id_source_sheet_id_source_row_number_key;

CREATE UNIQUE INDEX IF NOT EXISTS uq_project_fields_legacy_position
    ON project_fields(project_id, sheet_id, header_row, column_index)
    WHERE input_snapshot_id IS NULL;

CREATE UNIQUE INDEX IF NOT EXISTS uq_project_fields_snapshot_position
    ON project_fields(input_snapshot_id, column_index)
    WHERE input_snapshot_id IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS uq_product_rows_legacy_position
    ON product_rows(project_id, source_sheet_id, source_row_number)
    WHERE input_snapshot_id IS NULL;

CREATE UNIQUE INDEX IF NOT EXISTS uq_product_rows_snapshot_position
    ON product_rows(input_snapshot_id, source_row_number)
    WHERE input_snapshot_id IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS uq_product_rows_snapshot_part_number
    ON product_rows(input_snapshot_id, part_number)
    WHERE input_snapshot_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_input_snapshots_project_created
    ON input_snapshots(project_id, created_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS idx_product_rows_input_snapshot
    ON product_rows(input_snapshot_id, source_row_number)
    WHERE input_snapshot_id IS NOT NULL;

CREATE OR REPLACE FUNCTION guard_input_snapshot_insert()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    run_project_id text;
    run_job_type text;
    run_status text;
BEGIN
    SELECT project_id, job_type, status
    INTO run_project_id, run_job_type, run_status
    FROM job_runs
    WHERE id = NEW.import_job_run_id;

    IF NOT FOUND
       OR run_project_id IS DISTINCT FROM NEW.project_id
       OR run_job_type <> 'INPUT_IMPORT'
       OR run_status <> 'RUNNING' THEN
        RAISE EXCEPTION 'Input snapshot requires a matching RUNNING import job';
    END IF;

    IF NEW.part_number_count <> NEW.imported_row_count THEN
        RAISE EXCEPTION 'Every imported row must contain one exact Part #';
    END IF;

    IF NEW.duplicate_part_number_count <> 0 THEN
        RAISE EXCEPTION 'Duplicate Part # values cannot enter an immutable snapshot';
    END IF;

    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_guard_input_snapshot_insert ON input_snapshots;
CREATE TRIGGER trg_guard_input_snapshot_insert
BEFORE INSERT ON input_snapshots
FOR EACH ROW EXECUTE FUNCTION guard_input_snapshot_insert();

CREATE OR REPLACE FUNCTION guard_snapshot_child_consistency()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    snapshot_project_id text;
    snapshot_sheet_id bigint;
    snapshot_header_row integer;
    snapshot_schema_sha256 text;
    snapshot_run_status text;
BEGIN
    IF NEW.input_snapshot_id IS NULL THEN
        RETURN NEW;
    END IF;

    SELECT snapshot.project_id, snapshot.source_sheet_id,
           snapshot.header_row, snapshot.schema_sha256, run.status
    INTO snapshot_project_id, snapshot_sheet_id, snapshot_header_row,
         snapshot_schema_sha256, snapshot_run_status
    FROM input_snapshots AS snapshot
    JOIN job_runs AS run ON run.id = snapshot.import_job_run_id
    WHERE snapshot.id = NEW.input_snapshot_id;

    IF NOT FOUND OR NEW.project_id IS DISTINCT FROM snapshot_project_id THEN
        RAISE EXCEPTION 'Snapshot child belongs to another project';
    END IF;

    IF TG_OP = 'INSERT' AND snapshot_run_status <> 'RUNNING' THEN
        RAISE EXCEPTION 'Input snapshot child set is sealed';
    END IF;

    IF TG_TABLE_NAME = 'project_fields' THEN
        IF NEW.sheet_id IS DISTINCT FROM snapshot_sheet_id
           OR NEW.header_row IS DISTINCT FROM snapshot_header_row THEN
            RAISE EXCEPTION 'Project field coordinates do not match input snapshot';
        END IF;
    ELSIF TG_TABLE_NAME = 'product_rows' THEN
        IF NEW.source_sheet_id IS DISTINCT FROM snapshot_sheet_id
           OR NEW.schema_sha256 IS DISTINCT FROM snapshot_schema_sha256 THEN
            RAISE EXCEPTION 'Product row provenance does not match input snapshot';
        END IF;
    END IF;

    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_snapshot_project_field_consistency ON project_fields;
CREATE TRIGGER trg_snapshot_project_field_consistency
BEFORE INSERT OR UPDATE ON project_fields
FOR EACH ROW EXECUTE FUNCTION guard_snapshot_child_consistency();

DROP TRIGGER IF EXISTS trg_snapshot_product_row_consistency ON product_rows;
CREATE TRIGGER trg_snapshot_product_row_consistency
BEFORE INSERT OR UPDATE ON product_rows
FOR EACH ROW EXECUTE FUNCTION guard_snapshot_child_consistency();

CREATE OR REPLACE FUNCTION guard_snapshot_project_field_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF OLD.input_snapshot_id IS NOT NULL THEN
        RAISE EXCEPTION 'Snapshot project field is append-only';
    END IF;
    IF TG_OP = 'UPDATE'
       AND NEW.input_snapshot_id IS DISTINCT FROM OLD.input_snapshot_id THEN
        RAISE EXCEPTION 'Project field input snapshot reference is immutable';
    END IF;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_guard_snapshot_project_field_mutation ON project_fields;
CREATE TRIGGER trg_guard_snapshot_project_field_mutation
BEFORE UPDATE OR DELETE ON project_fields
FOR EACH ROW EXECUTE FUNCTION guard_snapshot_project_field_mutation();

CREATE OR REPLACE FUNCTION guard_snapshot_product_row_reference()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF TG_OP = 'DELETE' AND OLD.input_snapshot_id IS NOT NULL THEN
        RAISE EXCEPTION 'Snapshot product row cannot be deleted';
    END IF;

    IF TG_OP = 'UPDATE'
       AND NEW.input_snapshot_id IS DISTINCT FROM OLD.input_snapshot_id THEN
        RAISE EXCEPTION 'Product row input snapshot reference is immutable';
    END IF;

    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_guard_snapshot_product_row_reference ON product_rows;
CREATE TRIGGER trg_guard_snapshot_product_row_reference
BEFORE UPDATE OR DELETE ON product_rows
FOR EACH ROW EXECUTE FUNCTION guard_snapshot_product_row_reference();

DROP TRIGGER IF EXISTS trg_append_only_input_snapshots ON input_snapshots;
CREATE TRIGGER trg_append_only_input_snapshots
BEFORE UPDATE OR DELETE ON input_snapshots
FOR EACH ROW EXECUTE FUNCTION reject_audit_mutation();

INSERT INTO schema_versions (version, description)
VALUES (2, 'Immutable input snapshots and idempotent historical imports')
ON CONFLICT (version) DO NOTHING;

COMMIT;
