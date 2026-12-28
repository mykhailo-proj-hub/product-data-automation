BEGIN;

CREATE UNIQUE INDEX IF NOT EXISTS uq_product_rows_snapshot_part_number
    ON product_rows(input_snapshot_id, part_number)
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

CREATE OR REPLACE FUNCTION guard_snapshot_import_job_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    snapshot_id bigint;
    expected_rows integer;
    expected_fields integer;
    persisted_rows integer;
    validated_rows integer;
    persisted_fields integer;
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF EXISTS (
            SELECT 1 FROM input_snapshots
            WHERE import_job_run_id = OLD.id
        ) THEN
            RAISE EXCEPTION 'Referenced input import job is immutable';
        END IF;
        RETURN OLD;
    END IF;

    SELECT snapshot.id,
           snapshot.imported_row_count,
           jsonb_array_length(snapshot.schema_payload -> 'columns')
    INTO snapshot_id, expected_rows, expected_fields
    FROM input_snapshots AS snapshot
    WHERE snapshot.import_job_run_id = OLD.id;

    IF NOT FOUND THEN
        RETURN NEW;
    END IF;

    IF NEW.project_id IS DISTINCT FROM OLD.project_id
       OR NEW.product_row_id IS DISTINCT FROM OLD.product_row_id
       OR NEW.job_type IS DISTINCT FROM OLD.job_type
       OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
       OR NEW.attempt IS DISTINCT FROM OLD.attempt
       OR NEW.max_attempts IS DISTINCT FROM OLD.max_attempts
       OR NEW.input IS DISTINCT FROM OLD.input
       OR NEW.started_at IS DISTINCT FROM OLD.started_at
       OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
        RAISE EXCEPTION 'Referenced input import job provenance is immutable';
    END IF;

    IF OLD.status <> 'RUNNING'
       OR NEW.status <> 'SUCCEEDED'
       OR NEW.finished_at IS NULL
       OR NEW.output IS NULL
       OR NEW.error IS DISTINCT FROM OLD.error THEN
        RAISE EXCEPTION 'Referenced input import job allows only RUNNING to SUCCEEDED sealing';
    END IF;

    SELECT count(*),
           count(*) FILTER (WHERE status = 'INPUT_VALIDATED')
    INTO persisted_rows, validated_rows
    FROM product_rows
    WHERE input_snapshot_id = snapshot_id;

    SELECT count(*)
    INTO persisted_fields
    FROM project_fields
    WHERE input_snapshot_id = snapshot_id;

    IF persisted_rows <> expected_rows
       OR validated_rows <> expected_rows
       OR persisted_fields <> expected_fields THEN
        RAISE EXCEPTION 'Input snapshot cannot be sealed with incomplete child sets';
    END IF;

    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_guard_snapshot_import_job_mutation ON job_runs;
CREATE TRIGGER trg_guard_snapshot_import_job_mutation
BEFORE UPDATE OR DELETE ON job_runs
FOR EACH ROW EXECUTE FUNCTION guard_snapshot_import_job_mutation();

INSERT INTO schema_versions (version, description)
VALUES (5, 'Seal snapshot child sets and immutable import-job provenance')
ON CONFLICT (version) DO NOTHING;

COMMIT;
