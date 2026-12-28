BEGIN;

-- Frozen M01/M02 provenance belongs to a specific adapter run. Product rows
-- are reusable across runs; neither product_row_id nor M01 row alone is a key.
CREATE TABLE bridge_row_bindings (
    project_id text NOT NULL CHECK (project_id ~ '^[A-Za-z0-9_-]{1,64}$'),
    runtime_run_id bigint NOT NULL,
    product_row_id bigint NOT NULL,
    m01_snapshot_id text NOT NULL CHECK (m01_snapshot_id ~ '^[0-9a-f]{64}$'),
    m01_row_id text NOT NULL CHECK (btrim(m01_row_id) <> ''),
    source_row integer NOT NULL CHECK (source_row > 0),
    part text NOT NULL CHECK (btrim(part) <> ''),
    package_ref jsonb NOT NULL CHECK (jsonb_typeof(package_ref) = 'object' AND package_ref <> '{}'::jsonb),
    prepared_task_ref jsonb NOT NULL CHECK (jsonb_typeof(prepared_task_ref) = 'object' AND prepared_task_ref <> '{}'::jsonb),
    input_bindings_ref jsonb NOT NULL CHECK (jsonb_typeof(input_bindings_ref) = 'object' AND input_bindings_ref <> '{}'::jsonb),
    package_row_id text NOT NULL CHECK (btrim(package_row_id) <> ''),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (project_id, runtime_run_id, product_row_id),
    UNIQUE (project_id, runtime_run_id, m01_snapshot_id, m01_row_id),
    FOREIGN KEY (runtime_run_id, product_row_id)
        REFERENCES adapter_row_runs(adapter_run_id, product_row_id) ON DELETE RESTRICT,
    FOREIGN KEY (project_id, m01_snapshot_id)
        REFERENCES m01_intake_snapshots(project_id, snapshot_id) ON DELETE RESTRICT
);

CREATE FUNCTION guard_bridge_binding_scope() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE run_project text; row_project text; row_part text;
BEGIN
    SELECT run.project_id, product.project_id, product.part_number
    INTO run_project, row_project, row_part
    FROM adapter_row_runs AS row_run
    JOIN adapter_runs AS run ON run.id = row_run.adapter_run_id
    JOIN product_rows AS product ON product.id = row_run.product_row_id
    WHERE row_run.adapter_run_id = NEW.runtime_run_id AND row_run.product_row_id = NEW.product_row_id;
    -- The declared composite FK owns absent-pair rejection.
    IF NOT FOUND THEN RETURN NEW; END IF;
    IF run_project IS DISTINCT FROM NEW.project_id OR row_project IS DISTINCT FROM NEW.project_id
       OR normalized_part_number_key(row_part) IS DISTINCT FROM normalized_part_number_key(NEW.part) THEN
        RAISE EXCEPTION 'Bridge binding runtime project or exact Part differs' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER bridge_row_bindings_scope BEFORE INSERT ON bridge_row_bindings
    FOR EACH ROW EXECUTE FUNCTION guard_bridge_binding_scope();

CREATE FUNCTION guard_bridge_binding_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'Bridge row bindings are immutable';
END $$;
CREATE TRIGGER bridge_row_bindings_immutable BEFORE UPDATE OR DELETE ON bridge_row_bindings
    FOR EACH ROW EXECUTE FUNCTION guard_bridge_binding_mutation();
CREATE TRIGGER bridge_row_bindings_no_truncate BEFORE TRUNCATE ON bridge_row_bindings
    FOR EACH STATEMENT EXECUTE FUNCTION guard_bridge_binding_mutation();

INSERT INTO schema_versions(version, description)
VALUES (31, 'Immutable per-runtime M01/M02 bridge row provenance');
COMMIT;
