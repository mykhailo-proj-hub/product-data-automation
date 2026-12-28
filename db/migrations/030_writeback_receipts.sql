BEGIN;
CREATE TABLE writeback_plans (
    id text PRIMARY KEY CHECK (id ~ '^[0-9a-f]{64}$'),
    project_id text NOT NULL,
    request_id uuid NOT NULL,
    request_sha256 text NOT NULL CHECK (request_sha256 ~ '^[0-9a-f]{64}$'),
    request_payload jsonb NOT NULL,
    spreadsheet_id text NOT NULL,
    sheet_id integer NOT NULL CHECK (sheet_id >= 0),
    final_version_ref text NOT NULL,
    snapshot_ref text NOT NULL,
    cells jsonb NOT NULL CHECK (jsonb_typeof(cells) = 'array'),
    plan_payload jsonb NOT NULL,
    status text NOT NULL CHECK (status IN ('PLANNED','PRECHECKED','APPLIED',
        'PARTIAL_CONFLICTS','BLOCKED_STRUCTURE','UNKNOWN','VERIFIED')),
    send_cells jsonb,
    check_result jsonb,
    result jsonb,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE(project_id,request_id)
);
CREATE TABLE writeback_receipts (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    plan_id text NOT NULL REFERENCES writeback_plans(id),
    row_number integer NOT NULL CHECK (row_number > 0),
    column_index integer NOT NULL CHECK (column_index > 0),
    written_value_sha256 text NOT NULL CHECK (written_value_sha256 ~ '^[0-9a-f]{64}$'),
    final_version_ref text NOT NULL,
    verified_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE(plan_id,row_number,column_index)
);
CREATE INDEX writeback_target_history ON writeback_plans(project_id,spreadsheet_id,sheet_id,created_at);
REVOKE ALL ON writeback_plans,writeback_receipts FROM PUBLIC;
INSERT INTO schema_versions(version,description) VALUES(30,'M06 writeback plans, send intent, verified typed-cell receipts');
COMMIT;
