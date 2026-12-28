BEGIN;
-- Private originals are resolved only by the installed collector after current
-- authority checks. Public request/plan/dispatch envelopes carry exact refs.
CREATE TABLE m02_http_private_inputs (
 project_id text NOT NULL, request_id uuid NOT NULL, request_version bigint NOT NULL,
 body jsonb NOT NULL, body_sha256 text NOT NULL CHECK(body_sha256 ~ '^[0-9a-f]{64}$'),
 PRIMARY KEY(project_id,request_id,request_version),
 FOREIGN KEY(project_id,request_id,request_version) REFERENCES m02_collection_requests(project_id,request_id,request_version)
 DEFERRABLE INITIALLY DEFERRED
);
REVOKE ALL ON m02_http_private_inputs FROM PUBLIC;
ALTER TABLE m02_work_items DROP CONSTRAINT m02_work_items_state_check;
ALTER TABLE m02_work_items ADD CONSTRAINT m02_work_items_state_check CHECK(state IN
 ('WAITING_DEPENDENCY','QUEUED','RUNNING','RECONCILIATION_REQUIRED','FIXTURE_COMPLETED',
  'STOPPED_LIMIT','STOPPED_OPERATOR','FAILED','SUCCEEDED','WAITING_RETRY'));
CREATE TABLE m02_http_work_bindings (
 project_id text NOT NULL, request_id uuid NOT NULL, request_version bigint NOT NULL,
 work_id text NOT NULL, row_id text NOT NULL,
 PRIMARY KEY(project_id,request_id,request_version,work_id,row_id),
 FOREIGN KEY(project_id,request_id,request_version,work_id) REFERENCES m02_work_items(project_id,request_id,request_version,work_id),
 FOREIGN KEY(project_id,request_id,request_version,row_id) REFERENCES m02_collection_rows(project_id,request_id,request_version,row_id)
);
CREATE TABLE m02_http_dispatches (
 project_id text NOT NULL, dispatch_id uuid NOT NULL, request_id uuid NOT NULL, request_version bigint NOT NULL,
 work_id text NOT NULL, attempt_id uuid NOT NULL, reservation_id uuid NOT NULL,
 assignment_generation bigint NOT NULL CHECK(assignment_generation>0),
 body jsonb NOT NULL, body_sha256 text NOT NULL CHECK(body_sha256 ~ '^[0-9a-f]{64}$'),
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(), PRIMARY KEY(project_id,dispatch_id),
 UNIQUE(project_id,attempt_id), UNIQUE(project_id,reservation_id),
 UNIQUE(project_id,request_id,request_version,work_id,dispatch_id),
 FOREIGN KEY(project_id,request_id,request_version,work_id) REFERENCES m02_work_items(project_id,request_id,request_version,work_id),
 FOREIGN KEY(project_id,reservation_id) REFERENCES m02_http_resource_reservations(project_id,reservation_id)
);
CREATE TABLE m02_http_dispatch_results (
 project_id text NOT NULL, dispatch_id uuid NOT NULL, body jsonb NOT NULL,
 body_sha256 text NOT NULL CHECK(body_sha256 ~ '^[0-9a-f]{64}$'), admitted boolean NOT NULL,
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(), PRIMARY KEY(project_id,dispatch_id),
 FOREIGN KEY(project_id,dispatch_id) REFERENCES m02_http_dispatches(project_id,dispatch_id)
);
CREATE TABLE m02_http_origin_blocks (
 origin_group text NOT NULL, project_id text NOT NULL, dispatch_id uuid NOT NULL,
 body jsonb NOT NULL, body_sha256 text NOT NULL CHECK(body_sha256 ~ '^[0-9a-f]{64}$'),
 PRIMARY KEY(origin_group,project_id,dispatch_id),
 FOREIGN KEY(project_id,dispatch_id) REFERENCES m02_http_dispatches(project_id,dispatch_id)
);
CREATE TABLE m02_http_captures (
 project_id text NOT NULL, capture_id uuid NOT NULL, request_id uuid NOT NULL, request_version bigint NOT NULL,
 work_id text NOT NULL, dispatch_id uuid NOT NULL, response_ref jsonb NOT NULL,
 body jsonb NOT NULL, body_sha256 text NOT NULL CHECK(body_sha256 ~ '^[0-9a-f]{64}$'),
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(), PRIMARY KEY(project_id,capture_id),
 UNIQUE(project_id,dispatch_id),
 FOREIGN KEY(project_id,request_id,request_version,work_id,dispatch_id)
 REFERENCES m02_http_dispatches(project_id,request_id,request_version,work_id,dispatch_id)
);
CREATE INDEX m02_http_capture_request ON m02_http_captures(project_id,request_id,request_version,work_id);
DO $$ DECLARE t text; BEGIN
 FOREACH t IN ARRAY ARRAY['m02_http_private_inputs','m02_http_origin_blocks','m02_http_work_bindings','m02_http_dispatches','m02_http_dispatch_results','m02_http_captures'] LOOP
  EXECUTE format('CREATE TRIGGER %I BEFORE UPDATE OR DELETE ON %I FOR EACH ROW EXECUTE FUNCTION guard_m02_immutable()',t||'_immutable',t);
  EXECUTE format('CREATE TRIGGER %I BEFORE TRUNCATE ON %I FOR EACH STATEMENT EXECUTE FUNCTION guard_m02_http_truncate()',t||'_truncate_guard',t);
 END LOOP;
END $$;
INSERT INTO schema_versions(version,description) VALUES(22,'M02 production HTTP seed plans, durable dispatch intents and retained capture admission');
COMMIT;
