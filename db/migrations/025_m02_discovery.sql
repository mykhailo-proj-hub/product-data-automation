BEGIN;
-- Exact addresses remain restricted; public envelopes contain hashes only.
CREATE TABLE m02_discovery_addresses (
 project_id text NOT NULL, request_id uuid NOT NULL, request_version bigint NOT NULL,
 exact_sha256 text NOT NULL CHECK(exact_sha256 ~ '^[0-9a-f]{64}$'),
 body jsonb NOT NULL, body_sha256 text NOT NULL,
 PRIMARY KEY(project_id,request_id,request_version,exact_sha256),
 FOREIGN KEY(project_id,request_id,request_version) REFERENCES m02_collection_requests(project_id,request_id,request_version)
);
REVOKE ALL ON m02_discovery_addresses FROM PUBLIC;
CREATE TABLE m02_discovery_pending (
 project_id text NOT NULL, request_id uuid NOT NULL, request_version bigint NOT NULL,
 capture_id uuid NOT NULL, work_id text NOT NULL, body jsonb NOT NULL, body_sha256 text NOT NULL,
 PRIMARY KEY(project_id,request_id,request_version,capture_id),
 FOREIGN KEY(project_id,capture_id) REFERENCES m02_http_captures(project_id,capture_id),
 FOREIGN KEY(project_id,request_id,request_version,work_id) REFERENCES m02_work_items(project_id,request_id,request_version,work_id)
);
CREATE TABLE m02_discovery_consumptions (
 project_id text NOT NULL, request_id uuid NOT NULL, request_version bigint NOT NULL,
 capture_id uuid NOT NULL, input_sha256 text NOT NULL, plan_revision bigint NOT NULL,
 body jsonb NOT NULL, body_sha256 text NOT NULL,
 PRIMARY KEY(project_id,request_id,request_version,capture_id),
 FOREIGN KEY(project_id,request_id,request_version,capture_id) REFERENCES m02_discovery_pending(project_id,request_id,request_version,capture_id),
 FOREIGN KEY(project_id,request_id,request_version,plan_revision) REFERENCES m02_plan_versions(project_id,request_id,request_version,plan_revision)
);
CREATE TABLE m02_discovery_charges (
 project_id text NOT NULL, request_id uuid NOT NULL, request_version bigint NOT NULL,
 row_id text NOT NULL, logical_charge_key text NOT NULL, material_class text NOT NULL,
 body jsonb NOT NULL, body_sha256 text NOT NULL,
 PRIMARY KEY(project_id,request_id,request_version,row_id,logical_charge_key),
 FOREIGN KEY(project_id,request_id,request_version,row_id) REFERENCES m02_collection_rows(project_id,request_id,request_version,row_id)
);
CREATE TABLE m02_acquisition_events (
 project_id text NOT NULL, request_id uuid NOT NULL, request_version bigint NOT NULL,
 work_id text NOT NULL, sequence bigint NOT NULL CHECK(sequence>0), body jsonb NOT NULL, body_sha256 text NOT NULL,
 PRIMARY KEY(project_id,request_id,request_version,work_id,sequence),
 FOREIGN KEY(project_id,request_id,request_version,work_id) REFERENCES m02_work_items(project_id,request_id,request_version,work_id)
);
CREATE TABLE m02_acquisition_heads (
 project_id text NOT NULL, request_id uuid NOT NULL, request_version bigint NOT NULL,
 work_id text NOT NULL, sequence bigint NOT NULL, body jsonb NOT NULL, body_sha256 text NOT NULL,
 PRIMARY KEY(project_id,request_id,request_version,work_id),
 FOREIGN KEY(project_id,request_id,request_version,work_id,sequence) REFERENCES m02_acquisition_events(project_id,request_id,request_version,work_id,sequence)
);
CREATE TABLE m02_representation_validations (
 project_id text NOT NULL, request_id uuid NOT NULL, request_version bigint NOT NULL,
 validation_id text NOT NULL, work_id text NOT NULL, body jsonb NOT NULL, body_sha256 text NOT NULL,
 PRIMARY KEY(project_id,request_id,request_version,validation_id),
 FOREIGN KEY(project_id,request_id,request_version,work_id) REFERENCES m02_work_items(project_id,request_id,request_version,work_id)
);
CREATE TABLE m02_material_uses (
 project_id text NOT NULL, request_id uuid NOT NULL, request_version bigint NOT NULL,
 use_id text NOT NULL, work_id text NOT NULL, body jsonb NOT NULL, body_sha256 text NOT NULL,
 PRIMARY KEY(project_id,request_id,request_version,use_id),
 FOREIGN KEY(project_id,request_id,request_version,work_id) REFERENCES m02_work_items(project_id,request_id,request_version,work_id)
);
CREATE INDEX m02_discovery_pending_request ON m02_discovery_pending(project_id,request_id,request_version,work_id);
CREATE INDEX m02_work_due ON m02_work_items(project_id,request_id,request_version,not_before,work_id)
 WHERE state IN ('QUEUED','WAITING_RETRY','WAITING_DEPENDENCY');
DO $$ DECLARE t text; BEGIN
 FOREACH t IN ARRAY ARRAY['m02_discovery_addresses','m02_discovery_pending','m02_discovery_consumptions',
 'm02_discovery_charges','m02_acquisition_events','m02_representation_validations','m02_material_uses'] LOOP
  EXECUTE format('CREATE TRIGGER %I BEFORE UPDATE OR DELETE ON %I FOR EACH ROW EXECUTE FUNCTION guard_m02_immutable()',t||'_immutable',t);
 END LOOP;
 FOREACH t IN ARRAY ARRAY['m02_discovery_addresses','m02_discovery_pending','m02_discovery_consumptions',
 'm02_discovery_charges','m02_acquisition_events','m02_acquisition_heads','m02_representation_validations','m02_material_uses'] LOOP
  EXECUTE format('CREATE TRIGGER %I BEFORE TRUNCATE ON %I FOR EACH STATEMENT EXECUTE FUNCTION guard_m02_http_truncate()',t||'_truncate_guard',t);
 END LOOP;
END $$;
-- Preserve historical V1 manifests while admitting the additive V2 contract.
-- IS TRUE rejects a missing/null format as the original strict check did.
ALTER TABLE m02_package_revisions DROP CONSTRAINT m02_package_revisions_body_check;
ALTER TABLE m02_package_revisions ADD CONSTRAINT m02_package_revisions_body_check
 CHECK ((body->>'format' IN ('M02_PACKAGE_MANIFEST_V1','M02_PACKAGE_MANIFEST_V2')) IS TRUE);
INSERT INTO schema_versions(version,description) VALUES(25,'M02 durable discovery expansion, logical row quotas, acquisition attempts/hops and verified freshness material uses');
COMMIT;

