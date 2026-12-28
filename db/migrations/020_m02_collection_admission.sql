BEGIN;
CREATE TABLE m02_configuration_versions (
 project_id text NOT NULL REFERENCES m01_workflow_heads(project_id), kind text NOT NULL CHECK(kind IN ('COLLECTION','RESOURCE','FRESHNESS','EXECUTOR')),
 config_id text NOT NULL, version bigint NOT NULL CHECK(version>0), body jsonb NOT NULL CHECK(jsonb_typeof(body)='object'),
 body_sha256 text NOT NULL CHECK(body_sha256 ~ '^[0-9a-f]{64}$'), PRIMARY KEY(project_id,kind,config_id,version)
);
CREATE TABLE m02_authority_heads (
 project_id text PRIMARY KEY REFERENCES m01_workflow_heads(project_id), configuration_revision bigint NOT NULL DEFAULT 1 CHECK(configuration_revision>0),
 grant_revision bigint NOT NULL DEFAULT 0 CHECK(grant_revision>=0), active_refs jsonb NOT NULL, status text NOT NULL CHECK(status='DISABLED')
);
CREATE TABLE m02_collection_requests (
 project_id text NOT NULL REFERENCES m01_workflow_heads(project_id), request_id uuid NOT NULL, request_version bigint NOT NULL CHECK(request_version>0),
 m01_task_id text NOT NULL, workflow_revision bigint NOT NULL, body jsonb NOT NULL, fingerprint text NOT NULL CHECK(fingerprint ~ '^[0-9a-f]{64}$'),
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(), deadline_at timestamptz NOT NULL,
 PRIMARY KEY(project_id,request_id,request_version),
 FOREIGN KEY(project_id,m01_task_id) REFERENCES m01_prepared_tasks(project_id,task_id),
 FOREIGN KEY(project_id,workflow_revision) REFERENCES m01_workflow_versions(project_id,revision)
);
-- Project-scoped exact server policy/task references cannot be substituted.
CREATE FUNCTION validate_m02_request_references() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE task m01_prepared_tasks%ROWTYPE; name text; kind_value text; ref jsonb;
BEGIN
 SELECT * INTO task FROM m01_prepared_tasks WHERE project_id=NEW.project_id AND task_id=NEW.m01_task_id;
 IF NOT FOUND OR task.task_revision <> (NEW.body->'preparedTaskRef'->>'taskRevision')::bigint
 OR task.workflow_revision <> NEW.workflow_revision
 OR task.manifest_sha256 <> NEW.body->'preparedTaskRef'->>'manifestSha256'
 THEN RAISE EXCEPTION 'M02 task identity/version/hash mismatch'; END IF;
 FOR name,kind_value IN SELECT * FROM (VALUES ('collectionPolicyRef','COLLECTION'),('resourcePolicyRef','RESOURCE'),
   ('freshnessPolicyRef','FRESHNESS'),('executorProfileRef','EXECUTOR')) AS refs(name,kind_value)
 LOOP
  ref:=NEW.body->name;
  IF NOT EXISTS(SELECT 1 FROM m02_configuration_versions WHERE project_id=NEW.project_id AND kind=kind_value
    AND config_id=ref->>'id' AND version=(ref->>'version')::bigint AND body_sha256=ref->>'sha256')
  THEN RAISE EXCEPTION 'M02 policy reference unavailable in project'; END IF;
 END LOOP;
 RETURN NEW;
END; $$;
CREATE TRIGGER m02_request_reference_guard BEFORE INSERT ON m02_collection_requests
 FOR EACH ROW EXECUTE FUNCTION validate_m02_request_references();
CREATE TABLE m02_collection_heads (
 project_id text PRIMARY KEY REFERENCES m01_workflow_heads(project_id), revision bigint NOT NULL DEFAULT 0 CHECK(revision>=0),
 active_request_id uuid, active_request_version bigint, producer_generation bigint NOT NULL DEFAULT 0 CHECK(producer_generation>=0),
 FOREIGN KEY(project_id,active_request_id,active_request_version) REFERENCES m02_collection_requests(project_id,request_id,request_version),
 CHECK((active_request_id IS NULL)=(active_request_version IS NULL))
);
CREATE TABLE m02_admission_receipts (
 project_id text NOT NULL REFERENCES m01_workflow_heads(project_id), command_id uuid NOT NULL, command_sha256 text NOT NULL CHECK(command_sha256 ~ '^[0-9a-f]{64}$'),
 disposition text NOT NULL CHECK(disposition IN ('ACCEPTED','NO_ROWS','REJECTED')), request_id uuid, request_version bigint,
 body jsonb NOT NULL, body_sha256 text NOT NULL CHECK(body_sha256 ~ '^[0-9a-f]{64}$'), created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(project_id,command_id), FOREIGN KEY(project_id,request_id,request_version) REFERENCES m02_collection_requests(project_id,request_id,request_version)
);
CREATE TABLE m02_collection_rows (
 project_id text NOT NULL, request_id uuid NOT NULL, request_version bigint NOT NULL, row_id text NOT NULL, ordinal integer NOT NULL CHECK(ordinal>=0), snapshot_id text NOT NULL,
 part_text text NOT NULL CHECK(length(part_text)>0), body jsonb NOT NULL, body_sha256 text NOT NULL CHECK(body_sha256 ~ '^[0-9a-f]{64}$'),
 PRIMARY KEY(project_id,request_id,request_version,row_id), UNIQUE(project_id,request_id,request_version,ordinal),
 FOREIGN KEY(project_id,request_id,request_version) REFERENCES m02_collection_requests(project_id,request_id,request_version),
 FOREIGN KEY(project_id,snapshot_id) REFERENCES m01_intake_snapshots(project_id,snapshot_id)
);
CREATE TABLE m02_plan_versions (
 project_id text NOT NULL, request_id uuid NOT NULL, request_version bigint NOT NULL, plan_revision bigint NOT NULL CHECK(plan_revision>0), body jsonb NOT NULL,
 body_sha256 text NOT NULL CHECK(body_sha256 ~ '^[0-9a-f]{64}$'), PRIMARY KEY(project_id,request_id,request_version,plan_revision),
 FOREIGN KEY(project_id,request_id,request_version) REFERENCES m02_collection_requests(project_id,request_id,request_version)
);
CREATE TABLE m02_work_items (
 project_id text NOT NULL, request_id uuid NOT NULL, request_version bigint NOT NULL, work_id text NOT NULL,
 row_id text NOT NULL, plan_revision bigint NOT NULL, body jsonb NOT NULL,
 state text NOT NULL CHECK(state IN ('WAITING_DEPENDENCY','QUEUED','RUNNING','RECONCILIATION_REQUIRED','FIXTURE_COMPLETED','STOPPED_LIMIT','STOPPED_OPERATOR','FAILED')),
 reason text NOT NULL, revision bigint NOT NULL DEFAULT 1 CHECK(revision>0), attempt_count integer NOT NULL DEFAULT 0 CHECK(attempt_count BETWEEN 0 AND 3),
 assignment_generation bigint NOT NULL DEFAULT 0 CHECK(assignment_generation>=0), worker_identity text, attempt_id uuid,
 lease_expires_at timestamptz, first_started_at timestamptz, deadline_at timestamptz NOT NULL, not_before timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(project_id,request_id,request_version,work_id),
 FOREIGN KEY(project_id,request_id,request_version,row_id) REFERENCES m02_collection_rows(project_id,request_id,request_version,row_id),
 FOREIGN KEY(project_id,request_id,request_version,plan_revision) REFERENCES m02_plan_versions(project_id,request_id,request_version,plan_revision)
);
CREATE TABLE m02_work_events (
 project_id text NOT NULL, request_id uuid NOT NULL, request_version bigint NOT NULL, event_id uuid NOT NULL, sequence bigint NOT NULL CHECK(sequence>0),
 work_id text, kind text NOT NULL, body jsonb NOT NULL, body_sha256 text NOT NULL CHECK(body_sha256 ~ '^[0-9a-f]{64}$'), created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(project_id,event_id), UNIQUE(project_id,request_id,request_version,sequence),
 FOREIGN KEY(project_id,request_id,request_version) REFERENCES m02_collection_requests(project_id,request_id,request_version),
 FOREIGN KEY(project_id,request_id,request_version,work_id) REFERENCES m02_work_items(project_id,request_id,request_version,work_id)
);
CREATE TABLE m02_prepared_inbox (
 consumer_name text NOT NULL, event_id text NOT NULL REFERENCES m01_workflow_outbox(event_id), project_id text, task_id text,
 payload_sha256 text NOT NULL CHECK(payload_sha256 ~ '^[0-9a-f]{64}$'), receipt jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(consumer_name,event_id), FOREIGN KEY(project_id,task_id) REFERENCES m01_prepared_tasks(project_id,task_id)
);
CREATE FUNCTION guard_m02_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'M02 immutable evidence is append-only'; END; $$;
CREATE TRIGGER m02_configuration_versions_immutable BEFORE UPDATE OR DELETE ON m02_configuration_versions FOR EACH ROW EXECUTE FUNCTION guard_m02_immutable();
CREATE TRIGGER m02_collection_requests_immutable BEFORE UPDATE OR DELETE ON m02_collection_requests FOR EACH ROW EXECUTE FUNCTION guard_m02_immutable();
CREATE TRIGGER m02_admission_receipts_immutable BEFORE UPDATE OR DELETE ON m02_admission_receipts FOR EACH ROW EXECUTE FUNCTION guard_m02_immutable();
CREATE TRIGGER m02_collection_rows_immutable BEFORE UPDATE OR DELETE ON m02_collection_rows FOR EACH ROW EXECUTE FUNCTION guard_m02_immutable();
CREATE TRIGGER m02_plan_versions_immutable BEFORE UPDATE OR DELETE ON m02_plan_versions FOR EACH ROW EXECUTE FUNCTION guard_m02_immutable();
CREATE TRIGGER m02_work_events_immutable BEFORE UPDATE OR DELETE ON m02_work_events FOR EACH ROW EXECUTE FUNCTION guard_m02_immutable();
CREATE TRIGGER m02_prepared_inbox_immutable BEFORE UPDATE OR DELETE ON m02_prepared_inbox FOR EACH ROW EXECUTE FUNCTION guard_m02_immutable();
CREATE FUNCTION guard_m02_administrator() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF NOT EXISTS(SELECT 1 FROM pg_roles WHERE rolname=current_user AND rolsuper)
 AND current_user::regrole::oid <> (SELECT relowner FROM pg_class WHERE oid=TG_RELID)
 THEN RAISE EXCEPTION 'M02 policy authority is installation-administrator only' USING ERRCODE='42501'; END IF;
 IF TG_OP='DELETE' THEN RETURN OLD; END IF; RETURN NEW;
END; $$;
CREATE TRIGGER m02_configuration_admin BEFORE INSERT ON m02_configuration_versions FOR EACH ROW EXECUTE FUNCTION guard_m02_administrator();
CREATE TRIGGER m02_authority_admin BEFORE INSERT OR UPDATE OR DELETE ON m02_authority_heads FOR EACH ROW EXECUTE FUNCTION guard_m02_administrator();
-- Fixed disabled installation defaults are the only automatic provisioning.
-- SECURITY DEFINER uses an explicit safe path; operators cannot pass bodies.
CREATE FUNCTION initialize_m02_disabled_project() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path=public,pg_temp AS $$
BEGIN
INSERT INTO m02_configuration_versions(project_id,kind,config_id,version,body,body_sha256) VALUES(NEW.project_id,'COLLECTION','disabled-v1',1,'{"format":"M02_COLLECTION_POLICY_V1","goalMappingVersion":1,"methods":[],"productionDispatch":false,"sourceDiscovery":"UNAVAILABLE"}'::jsonb,'c2d2e9b9061fde915600ee2414f6c8dbd5b2e93b5e509725a82e5aa29d96aed3');
INSERT INTO m02_configuration_versions(project_id,kind,config_id,version,body,body_sha256) VALUES(NEW.project_id,'RESOURCE','disabled-v1',1,'{"browserContexts":0,"finalizationSeconds":60,"format":"M02_DISABLED_RESOURCE_PROFILE_V1","logicalAttempts":3,"maxRows":2000,"networkRequests":0,"ocrProcesses":0,"paidCalls":0,"productionCapable":false,"redirects":5,"requestWallSeconds":86400,"retryPausesSeconds":[5,20],"rowActiveSeconds":600,"rowWallSeconds":1800}'::jsonb,'9fe3941b3a1d4711cf73e622e098c486b0fcd22d4c7d4b3773e4a6afd713153f');
INSERT INTO m02_configuration_versions(project_id,kind,config_id,version,body,body_sha256) VALUES(NEW.project_id,'FRESHNESS','disabled-v1',1,'{"cacheReuse":false,"format":"M02_FRESHNESS_POLICY_V1","requireCurrentGrants":true,"requireCurrentProducer":true}'::jsonb,'25be609570547d49288212f33f98c6e863469ef618bdeee715235f936d394e2f');
INSERT INTO m02_configuration_versions(project_id,kind,config_id,version,body,body_sha256) VALUES(NEW.project_id,'EXECUTOR','disabled-v1',1,'{"enabled":false,"executor":"DISABLED","format":"M02_EXECUTOR_PROFILE_V1","productionDispatch":false,"productionPublication":false}'::jsonb,'51f5b19dfc0df80375158a7df795221ffeea7a23c34d832df8a506d13fdb5877');
INSERT INTO m02_authority_heads(project_id,active_refs,status) VALUES(NEW.project_id,'{"COLLECTION":{"kind":"COLLECTION","id":"disabled-v1","version":1,"sha256":"c2d2e9b9061fde915600ee2414f6c8dbd5b2e93b5e509725a82e5aa29d96aed3","serialization":"M02_CANONICAL_JSON_V1"},"RESOURCE":{"kind":"RESOURCE","id":"disabled-v1","version":1,"sha256":"9fe3941b3a1d4711cf73e622e098c486b0fcd22d4c7d4b3773e4a6afd713153f","serialization":"M02_CANONICAL_JSON_V1"},"FRESHNESS":{"kind":"FRESHNESS","id":"disabled-v1","version":1,"sha256":"25be609570547d49288212f33f98c6e863469ef618bdeee715235f936d394e2f","serialization":"M02_CANONICAL_JSON_V1"},"EXECUTOR":{"kind":"EXECUTOR","id":"disabled-v1","version":1,"sha256":"51f5b19dfc0df80375158a7df795221ffeea7a23c34d832df8a506d13fdb5877","serialization":"M02_CANONICAL_JSON_V1"}}'::jsonb,'DISABLED');

 INSERT INTO m02_collection_heads(project_id) VALUES(NEW.project_id);
 RETURN NEW;
END; $$;
REVOKE ALL ON FUNCTION initialize_m02_disabled_project() FROM PUBLIC;
CREATE TRIGGER m02_project_disabled_defaults AFTER INSERT ON m01_workflow_heads FOR EACH ROW EXECUTE FUNCTION initialize_m02_disabled_project();
-- Populate pre-existing projects through the exact same fixed data.
INSERT INTO m02_configuration_versions(project_id,kind,config_id,version,body,body_sha256) SELECT project_id,'COLLECTION','disabled-v1',1,'{"format":"M02_COLLECTION_POLICY_V1","goalMappingVersion":1,"methods":[],"productionDispatch":false,"sourceDiscovery":"UNAVAILABLE"}'::jsonb,'c2d2e9b9061fde915600ee2414f6c8dbd5b2e93b5e509725a82e5aa29d96aed3' FROM m01_workflow_heads;
INSERT INTO m02_configuration_versions(project_id,kind,config_id,version,body,body_sha256) SELECT project_id,'RESOURCE','disabled-v1',1,'{"browserContexts":0,"finalizationSeconds":60,"format":"M02_DISABLED_RESOURCE_PROFILE_V1","logicalAttempts":3,"maxRows":2000,"networkRequests":0,"ocrProcesses":0,"paidCalls":0,"productionCapable":false,"redirects":5,"requestWallSeconds":86400,"retryPausesSeconds":[5,20],"rowActiveSeconds":600,"rowWallSeconds":1800}'::jsonb,'9fe3941b3a1d4711cf73e622e098c486b0fcd22d4c7d4b3773e4a6afd713153f' FROM m01_workflow_heads;
INSERT INTO m02_configuration_versions(project_id,kind,config_id,version,body,body_sha256) SELECT project_id,'FRESHNESS','disabled-v1',1,'{"cacheReuse":false,"format":"M02_FRESHNESS_POLICY_V1","requireCurrentGrants":true,"requireCurrentProducer":true}'::jsonb,'25be609570547d49288212f33f98c6e863469ef618bdeee715235f936d394e2f' FROM m01_workflow_heads;
INSERT INTO m02_configuration_versions(project_id,kind,config_id,version,body,body_sha256) SELECT project_id,'EXECUTOR','disabled-v1',1,'{"enabled":false,"executor":"DISABLED","format":"M02_EXECUTOR_PROFILE_V1","productionDispatch":false,"productionPublication":false}'::jsonb,'51f5b19dfc0df80375158a7df795221ffeea7a23c34d832df8a506d13fdb5877' FROM m01_workflow_heads;
INSERT INTO m02_authority_heads(project_id,active_refs,status) SELECT project_id,'{"COLLECTION":{"kind":"COLLECTION","id":"disabled-v1","version":1,"sha256":"c2d2e9b9061fde915600ee2414f6c8dbd5b2e93b5e509725a82e5aa29d96aed3","serialization":"M02_CANONICAL_JSON_V1"},"RESOURCE":{"kind":"RESOURCE","id":"disabled-v1","version":1,"sha256":"9fe3941b3a1d4711cf73e622e098c486b0fcd22d4c7d4b3773e4a6afd713153f","serialization":"M02_CANONICAL_JSON_V1"},"FRESHNESS":{"kind":"FRESHNESS","id":"disabled-v1","version":1,"sha256":"25be609570547d49288212f33f98c6e863469ef618bdeee715235f936d394e2f","serialization":"M02_CANONICAL_JSON_V1"},"EXECUTOR":{"kind":"EXECUTOR","id":"disabled-v1","version":1,"sha256":"51f5b19dfc0df80375158a7df795221ffeea7a23c34d832df8a506d13fdb5877","serialization":"M02_CANONICAL_JSON_V1"}}'::jsonb,'DISABLED' FROM m01_workflow_heads;
INSERT INTO m02_collection_heads(project_id) SELECT project_id FROM m01_workflow_heads;
INSERT INTO schema_versions(version,description) VALUES(20,'M02 immutable admission, availability inbox and isolated fixture attempt ledger; production dispatch/publication disabled');
COMMIT;
