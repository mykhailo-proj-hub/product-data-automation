BEGIN;

-- M01 current-final authority is registered transactionally; file timestamps
-- and hash ordering never select a version. Existing proposals are not adopted.
CREATE TABLE m01_final_versions (
    project_id text NOT NULL REFERENCES projects(id),
    adapter_run_id bigint NOT NULL REFERENCES adapter_runs(id),
    revision bigint NOT NULL CHECK (revision > 0),
    final_version_ref text NOT NULL,
    proposal_sha256 text NOT NULL CHECK (proposal_sha256 ~ '^[0-9a-f]{64}$'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(project_id,adapter_run_id,revision),
    UNIQUE(project_id,adapter_run_id,final_version_ref),
    CHECK(final_version_ref=project_id||'-runtime-'||adapter_run_id||'-release-'||proposal_sha256)
);
CREATE TABLE m01_final_version_heads (
    project_id text NOT NULL REFERENCES projects(id),
    adapter_run_id bigint NOT NULL REFERENCES adapter_runs(id),
    revision bigint CHECK (revision > 0),
    PRIMARY KEY(project_id,adapter_run_id),
    FOREIGN KEY(project_id,adapter_run_id,revision)
        REFERENCES m01_final_versions(project_id,adapter_run_id,revision)
);
CREATE FUNCTION guard_m01_final_version() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS(SELECT 1 FROM adapter_runs WHERE id=NEW.adapter_run_id
        AND project_id=NEW.project_id AND scope->>'orchestrator'='m02-bridge-v1')
    THEN RAISE EXCEPTION 'Final version requires exact M01 bridge runtime'; END IF;
    IF TG_TABLE_NAME='m01_final_version_heads' AND TG_OP='UPDATE' AND
        ((NEW.project_id,NEW.adapter_run_id) IS DISTINCT FROM (OLD.project_id,OLD.adapter_run_id)
         OR NEW.revision IS NULL OR NEW.revision <> COALESCE(OLD.revision,0)+1)
    THEN RAISE EXCEPTION 'Final version head must advance monotonically'; END IF;
    RETURN NEW;
END; $$;
CREATE TRIGGER m01_final_versions_identity BEFORE INSERT ON m01_final_versions
    FOR EACH ROW EXECUTE FUNCTION guard_m01_final_version();
CREATE TRIGGER m01_final_heads_identity BEFORE INSERT OR UPDATE ON m01_final_version_heads
    FOR EACH ROW EXECUTE FUNCTION guard_m01_final_version();
CREATE TRIGGER m01_final_versions_immutable BEFORE UPDATE OR DELETE ON m01_final_versions
    FOR EACH ROW EXECUTE FUNCTION reject_audit_mutation();
CREATE TRIGGER m01_final_versions_no_truncate BEFORE TRUNCATE ON m01_final_versions
    FOR EACH STATEMENT EXECUTE FUNCTION reject_audit_mutation();
CREATE TRIGGER m01_final_heads_no_delete BEFORE DELETE ON m01_final_version_heads
    FOR EACH ROW EXECUTE FUNCTION reject_audit_mutation();
CREATE TRIGGER m01_final_heads_no_truncate BEFORE TRUNCATE ON m01_final_version_heads
    FOR EACH STATEMENT EXECUTE FUNCTION reject_audit_mutation();
INSERT INTO schema_versions(version,description)
VALUES(35,'Exact M01 runtime final proposal registration and monotonic current heads');
COMMIT;
