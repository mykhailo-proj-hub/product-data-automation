BEGIN;

-- Shared installation authority. Only installation creates READY. Restore owners
-- must quarantine this row before restoring any cross-module state and certify
-- reconciliation separately; application mutations never repair this authority.
CREATE TABLE installation_restore_guard (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    restore_generation text NOT NULL,
    reconciliation_status text NOT NULL CHECK (reconciliation_status IN ('READY','QUARANTINED','RECONCILING')),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
INSERT INTO installation_restore_guard(singleton,restore_generation,reconciliation_status)
VALUES (true, gen_random_uuid()::text, 'READY');
CREATE FUNCTION guard_installation_restore_authority() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname=current_user AND rolsuper)
       AND current_user::regrole::oid <> (SELECT relowner FROM pg_class WHERE oid=TG_RELID)
    THEN RAISE EXCEPTION 'Restore authority is restricted to installation administrators'
         USING ERRCODE='42501'; END IF;
    IF TG_OP='DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER installation_restore_authority_owner_only BEFORE INSERT OR UPDATE OR DELETE
    ON installation_restore_guard FOR EACH ROW EXECUTE FUNCTION guard_installation_restore_authority();

CREATE TABLE m01_workflow_versions (
    project_id text NOT NULL,
    revision bigint NOT NULL CHECK (revision > 0),
    snapshot_id text NOT NULL,
    payload jsonb NOT NULL CHECK (jsonb_typeof(payload)='object'),
    payload_sha256 text NOT NULL CHECK (payload_sha256 ~ '^[0-9a-f]{64}$'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(project_id,revision),
    FOREIGN KEY(project_id,snapshot_id) REFERENCES m01_intake_snapshots(project_id,snapshot_id)
);
CREATE TABLE m01_workflow_heads (
    project_id text PRIMARY KEY CHECK (project_id ~ '^[A-Za-z0-9_-]{1,64}$'),
    revision bigint,
    active_task_id text,
    producer_generation bigint NOT NULL DEFAULT 0 CHECK (producer_generation >= 0),
    applied_basis jsonb,
    FOREIGN KEY(project_id,revision) REFERENCES m01_workflow_versions(project_id,revision)
);
CREATE TABLE m01_prepared_tasks (
    project_id text NOT NULL,
    task_id text NOT NULL,
    task_revision bigint NOT NULL CHECK (task_revision > 0),
    workflow_revision bigint NOT NULL,
    manifest jsonb NOT NULL CHECK (jsonb_typeof(manifest)='object'),
    manifest_sha256 text NOT NULL CHECK (manifest_sha256 ~ '^[0-9a-f]{64}$'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(project_id,task_id),
    UNIQUE(project_id,manifest_sha256),
    FOREIGN KEY(project_id,workflow_revision) REFERENCES m01_workflow_versions(project_id,revision)
);
ALTER TABLE m01_workflow_heads ADD FOREIGN KEY(project_id,active_task_id)
    REFERENCES m01_prepared_tasks(project_id,task_id);
CREATE TABLE m01_workflow_receipts (
    project_id text NOT NULL REFERENCES m01_workflow_heads(project_id),
    request_id uuid NOT NULL,
    command_kind text NOT NULL,
    command_sha256 text NOT NULL CHECK (command_sha256 ~ '^[0-9a-f]{64}$'),
    receipt jsonb NOT NULL CHECK (jsonb_typeof(receipt)='object'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(project_id,request_id)
);
CREATE TABLE m01_dependency_events (
    project_id text NOT NULL REFERENCES m01_workflow_heads(project_id),
    generation bigint NOT NULL CHECK (generation > 0),
    task_id text,
    affected_scope jsonb NOT NULL CHECK (jsonb_typeof(affected_scope)='array'),
    reason_codes jsonb NOT NULL,
    PRIMARY KEY(project_id,generation)
);
CREATE TABLE m01_workflow_outbox (
    event_id text PRIMARY KEY,
    project_id text NOT NULL,
    generation bigint NOT NULL,
    event_type text NOT NULL,
    task_id text,
    payload jsonb NOT NULL,
    delivered_at timestamptz,
    UNIQUE NULLS NOT DISTINCT(project_id,generation,event_type,task_id),
    FOREIGN KEY(project_id,generation) REFERENCES m01_dependency_events(project_id,generation)
);
CREATE FUNCTION guard_m01_workflow_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'M01 workflow evidence is append-only'; END;
$$;
CREATE TRIGGER m01_workflow_versions_immutable BEFORE UPDATE OR DELETE ON m01_workflow_versions
    FOR EACH ROW EXECUTE FUNCTION guard_m01_workflow_immutable();
CREATE TRIGGER m01_prepared_tasks_immutable BEFORE UPDATE OR DELETE ON m01_prepared_tasks
    FOR EACH ROW EXECUTE FUNCTION guard_m01_workflow_immutable();
CREATE TRIGGER m01_workflow_receipts_immutable BEFORE UPDATE OR DELETE ON m01_workflow_receipts
    FOR EACH ROW EXECUTE FUNCTION guard_m01_workflow_immutable();
CREATE TRIGGER m01_dependency_events_immutable BEFORE UPDATE OR DELETE ON m01_dependency_events
    FOR EACH ROW EXECUTE FUNCTION guard_m01_workflow_immutable();
CREATE FUNCTION guard_m01_outbox_delivery() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP='DELETE' THEN RAISE EXCEPTION 'M01 outbox evidence is append-only'; END IF;
    IF (to_jsonb(NEW)-'delivered_at') IS DISTINCT FROM (to_jsonb(OLD)-'delivered_at')
       OR (OLD.delivered_at IS NOT NULL AND NEW.delivered_at IS DISTINCT FROM OLD.delivered_at)
    THEN RAISE EXCEPTION 'Only first outbox delivery acknowledgement may change'; END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER m01_outbox_delivery_only BEFORE UPDATE OR DELETE ON m01_workflow_outbox
    FOR EACH ROW EXECUTE FUNCTION guard_m01_outbox_delivery();

INSERT INTO schema_versions(version,description)
VALUES (18,'Durable M01 context/selection workflow, scoped producer fences and prepared manifests');
COMMIT;
