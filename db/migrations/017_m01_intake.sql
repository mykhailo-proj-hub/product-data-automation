BEGIN;

-- A raw intake can contain unknown/duplicate/invalid Part # values. Historical
-- input_snapshots/product_rows keep their original stricter runtime contract.
CREATE TABLE m01_intake_snapshots (
    project_id text NOT NULL CHECK (project_id ~ '^[A-Za-z0-9_-]{1,64}$'),
    snapshot_id text NOT NULL CHECK (snapshot_id ~ '^[0-9a-f]{64}$'),
    content_sha256 text NOT NULL CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
    payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    captured_at timestamptz NOT NULL,
    stored_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (project_id, snapshot_id),
    CHECK (payload->>'snapshotId' IS NOT DISTINCT FROM snapshot_id),
    CHECK (payload->'handoffReady' IS NOT DISTINCT FROM 'false'::jsonb),
    CHECK (payload#>'{coherence,verified}' IS NOT DISTINCT FROM 'true'::jsonb),
    CHECK (payload->'productReady' IS NOT DISTINCT FROM 'false'::jsonb)
);

CREATE TABLE m01_intake_requests (
    project_id text NOT NULL,
    request_id uuid NOT NULL,
    request_sha256 text NOT NULL CHECK (request_sha256 ~ '^[0-9a-f]{64}$'),
    request_payload jsonb NOT NULL CHECK (jsonb_typeof(request_payload) = 'object'),
    snapshot_id text NOT NULL,
    actor_scope text NOT NULL CHECK (actor_scope = 'LOCAL_OPERATOR'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (project_id, request_id),
    FOREIGN KEY (project_id, snapshot_id)
        REFERENCES m01_intake_snapshots(project_id, snapshot_id)
);

CREATE FUNCTION guard_m01_intake_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'M01 source snapshots and receipts are append-only';
END;
$$;
CREATE TRIGGER m01_intake_snapshots_immutable BEFORE UPDATE OR DELETE
    ON m01_intake_snapshots FOR EACH ROW EXECUTE FUNCTION guard_m01_intake_append_only();
CREATE TRIGGER m01_intake_requests_immutable BEFORE UPDATE OR DELETE
    ON m01_intake_requests FOR EACH ROW EXECUTE FUNCTION guard_m01_intake_append_only();

INSERT INTO schema_versions(version,description)
VALUES (17,'Immutable M01 raw Google intake, separate from historical unique-Part snapshots');
COMMIT;
