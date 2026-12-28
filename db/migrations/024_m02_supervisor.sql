BEGIN;
-- Extends dispatch authority; this is deliberately not another work queue.
CREATE TABLE m02_supervisor_runs (
 project_id text NOT NULL, dispatch_id uuid NOT NULL, run_id uuid NOT NULL,
 body jsonb NOT NULL, body_sha256 text NOT NULL CHECK(body_sha256 ~ '^[0-9a-f]{64}$'),
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(project_id,dispatch_id), UNIQUE(run_id),
 FOREIGN KEY(project_id,dispatch_id) REFERENCES m02_http_dispatches(project_id,dispatch_id),
 CHECK((body->>'format') IS NOT DISTINCT FROM 'M02_SUPERVISOR_RUN_V1'),
 CHECK(body->>'projectId'=project_id), CHECK(body->>'dispatchId'=dispatch_id::text),
 CHECK(body->>'runId'=run_id::text), CHECK(m02_http_json_sha256(body)=body_sha256)
);
CREATE TABLE m02_supervisor_receipts (
 project_id text NOT NULL, dispatch_id uuid NOT NULL, receipt_id uuid NOT NULL,
 kind text NOT NULL CHECK(kind IN ('CHILD_BOUND','HEARTBEAT','FENCED','ISOLATED','ISOLATION_UNKNOWN',
     'COMPLETION_VERIFIED','RECOVERED_SETTLEMENT','CLOSED')),
 body jsonb NOT NULL, body_sha256 text NOT NULL CHECK(body_sha256 ~ '^[0-9a-f]{64}$'),
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(project_id,dispatch_id,receipt_id),
 FOREIGN KEY(project_id,dispatch_id) REFERENCES m02_http_dispatches(project_id,dispatch_id),
 CHECK((body->>'format') IS NOT DISTINCT FROM 'M02_SUPERVISOR_RECEIPT_V1'),
 CHECK(body->>'projectId'=project_id), CHECK(body->>'dispatchId'=dispatch_id::text),
 CHECK(body->>'kind'=kind), CHECK(m02_http_json_sha256(body)=body_sha256)
);
CREATE UNIQUE INDEX m02_supervisor_one_child ON m02_supervisor_receipts(project_id,dispatch_id) WHERE kind='CHILD_BOUND';
CREATE INDEX m02_supervisor_receipt_lookup ON m02_supervisor_receipts(project_id,dispatch_id,kind);
CREATE INDEX m02_http_ready_bounded_scan ON m02_work_items(project_id,request_id,request_version,work_id)
 WHERE state IN ('QUEUED','WAITING_DEPENDENCY') AND body->>'stage' IN ('ROBOTS','HTML');
DO $$ DECLARE t text; BEGIN
 FOREACH t IN ARRAY ARRAY['m02_supervisor_runs','m02_supervisor_receipts'] LOOP
  EXECUTE format('CREATE TRIGGER %I BEFORE UPDATE OR DELETE ON %I FOR EACH ROW EXECUTE FUNCTION guard_m02_immutable()',t||'_immutable',t);
  EXECUTE format('CREATE TRIGGER %I BEFORE TRUNCATE ON %I FOR EACH STATEMENT EXECUTE FUNCTION guard_m02_http_truncate()',t||'_truncate_guard',t);
 END LOOP;
END $$;
INSERT INTO schema_versions(version,description) VALUES(24,'M02 bounded process supervisor runs and append-only recovery receipts');
COMMIT;
