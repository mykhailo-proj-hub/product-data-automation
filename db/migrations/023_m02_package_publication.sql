BEGIN;
CREATE TABLE m02_package_revisions (
 project_id text NOT NULL, package_id uuid NOT NULL, revision bigint NOT NULL CHECK(revision>0),
 request_id uuid NOT NULL, request_version bigint NOT NULL, content_sha256 text NOT NULL CHECK(content_sha256 ~ '^[0-9a-f]{64}$'),
 fingerprint text NOT NULL CHECK(fingerprint ~ '^[0-9a-f]{64}$'), body jsonb NOT NULL,
 previous_revision bigint, created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(project_id,package_id,revision), UNIQUE(project_id,request_id,request_version,revision),
 UNIQUE(project_id,request_id,request_version,package_id,revision),
 FOREIGN KEY(project_id,request_id,request_version) REFERENCES m02_collection_requests(project_id,request_id,request_version),
 FOREIGN KEY(project_id,package_id,previous_revision) REFERENCES m02_package_revisions(project_id,package_id,revision),
 CHECK((revision=1 AND previous_revision IS NULL) OR (revision>1 AND previous_revision IS NOT NULL AND previous_revision=revision-1)),
 CHECK((body->>'format') IS NOT DISTINCT FROM 'M02_PACKAGE_MANIFEST_V1'),
 CHECK((body->>'projectId') IS NOT DISTINCT FROM project_id),
 CHECK((body->>'packageId') IS NOT DISTINCT FROM package_id::text),
 CHECK((body->>'revision') IS NOT DISTINCT FROM revision::text),
 CHECK((body->>'requestId') IS NOT DISTINCT FROM request_id::text),
 CHECK((body->>'requestVersion') IS NOT DISTINCT FROM request_version::text),
 CHECK((body->>'fingerprint') IS NOT DISTINCT FROM fingerprint),
 CHECK((body->>'contentSha256') IS NOT DISTINCT FROM content_sha256),
 CHECK(jsonb_typeof(body->'content')='object'),
 CHECK(m02_http_json_sha256(body-'fingerprint')=fingerprint),
 CHECK(m02_http_json_sha256(body->'content')=content_sha256)
);
CREATE TABLE m02_package_heads (
 project_id text NOT NULL, request_id uuid NOT NULL, request_version bigint NOT NULL,
 package_id uuid NOT NULL, revision bigint NOT NULL CHECK(revision>0),
 PRIMARY KEY(project_id,request_id,request_version),
 FOREIGN KEY(project_id,request_id,request_version,package_id,revision)
 REFERENCES m02_package_revisions(project_id,request_id,request_version,package_id,revision)
);
CREATE TABLE m02_dependency_events (
 project_id text NOT NULL REFERENCES m02_collection_heads(project_id), event_id uuid NOT NULL,
 producer_generation bigint NOT NULL CHECK(producer_generation>0),
 request_id uuid NOT NULL, request_version bigint NOT NULL,
 body jsonb NOT NULL, body_sha256 text NOT NULL CHECK(body_sha256 ~ '^[0-9a-f]{64}$'),
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(project_id,event_id), UNIQUE(project_id,producer_generation),
 FOREIGN KEY(project_id,request_id,request_version) REFERENCES m02_collection_requests(project_id,request_id,request_version),
 CHECK(m02_http_json_sha256(body)=body_sha256)
);
CREATE TABLE m02_outbox (
 project_id text NOT NULL, event_id uuid NOT NULL,
 request_id uuid NOT NULL, request_version bigint NOT NULL, package_id uuid NOT NULL, revision bigint NOT NULL,
 body jsonb NOT NULL, body_sha256 text NOT NULL CHECK(body_sha256 ~ '^[0-9a-f]{64}$'),
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(), PRIMARY KEY(project_id,event_id),
 FOREIGN KEY(project_id,event_id) REFERENCES m02_dependency_events(project_id,event_id),
 FOREIGN KEY(project_id,request_id,request_version,package_id,revision)
 REFERENCES m02_package_revisions(project_id,request_id,request_version,package_id,revision),
 CHECK(m02_http_json_sha256(body)=body_sha256)
);
CREATE TABLE m02_command_receipts (
 project_id text NOT NULL, command_id uuid NOT NULL, command_sha256 text NOT NULL CHECK(command_sha256 ~ '^[0-9a-f]{64}$'),
 request_id uuid NOT NULL, request_version bigint NOT NULL,
 body jsonb NOT NULL, body_sha256 text NOT NULL CHECK(body_sha256 ~ '^[0-9a-f]{64}$'),
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(), PRIMARY KEY(project_id,command_id),
 FOREIGN KEY(project_id,request_id,request_version) REFERENCES m02_collection_requests(project_id,request_id,request_version),
 CHECK(m02_http_json_sha256(body)=body_sha256)
);
-- Every published reference is retained indefinitely by this slice. There is no
-- age-based GC or implicit removal API. Future GC must honor these durable pins.
CREATE TABLE m02_package_blob_pins (
 project_id text NOT NULL, package_id uuid NOT NULL, revision bigint NOT NULL,
 access_domain_hash text NOT NULL CHECK(access_domain_hash ~ '^[0-9a-f]{64}$'),
 blob_sha256 text NOT NULL CHECK(blob_sha256 ~ '^[0-9a-f]{64}$'), size_bytes bigint NOT NULL CHECK(size_bytes>=0),
 storage_key text NOT NULL, PRIMARY KEY(project_id,package_id,revision,access_domain_hash,blob_sha256),
 FOREIGN KEY(project_id,package_id,revision) REFERENCES m02_package_revisions(project_id,package_id,revision)
);
CREATE TABLE m02_integrity_incidents (
 project_id text NOT NULL REFERENCES m02_collection_heads(project_id), incident_id uuid NOT NULL,
 access_domain_hash text NOT NULL CHECK(access_domain_hash ~ '^[0-9a-f]{64}$'),
 blob_sha256 text NOT NULL CHECK(blob_sha256 ~ '^[0-9a-f]{64}$'),
 body jsonb NOT NULL, body_sha256 text NOT NULL CHECK(body_sha256 ~ '^[0-9a-f]{64}$'),
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(), PRIMARY KEY(project_id,incident_id),
 UNIQUE(project_id,access_domain_hash,blob_sha256), CHECK(m02_http_json_sha256(body)=body_sha256)
);
-- Incidents are permanent until a future explicitly audited reconciliation
-- implementation exists. Historical pins remain evidence, never implicit repair.
CREATE TABLE m02_integrity_scopes (
 project_id text NOT NULL, incident_id uuid NOT NULL, request_id uuid NOT NULL,
 request_version bigint NOT NULL, package_id uuid NOT NULL, revision bigint NOT NULL,
 row_ids jsonb NOT NULL CHECK(jsonb_typeof(row_ids)='array'),
 PRIMARY KEY(project_id,incident_id,package_id,revision),
 FOREIGN KEY(project_id,incident_id) REFERENCES m02_integrity_incidents(project_id,incident_id),
 FOREIGN KEY(project_id,request_id,request_version,package_id,revision)
 REFERENCES m02_package_revisions(project_id,request_id,request_version,package_id,revision)
);
-- No consumer is installed by migration. Outbox rows therefore remain pending;
-- ACK insertion needs a future authenticated delivery executor and exact event.
CREATE TABLE m02_delivery_receipts (
 project_id text NOT NULL, consumer_name text NOT NULL, event_id uuid NOT NULL,
 event_sha256 text NOT NULL CHECK(event_sha256 ~ '^[0-9a-f]{64}$'),
 body jsonb NOT NULL, body_sha256 text NOT NULL CHECK(body_sha256 ~ '^[0-9a-f]{64}$'),
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(), PRIMARY KEY(project_id,consumer_name,event_id),
 FOREIGN KEY(project_id,event_id) REFERENCES m02_outbox(project_id,event_id),
 CHECK(m02_http_json_sha256(body)=body_sha256)
);
DO $$ DECLARE t text; BEGIN
 FOREACH t IN ARRAY ARRAY['m02_package_revisions','m02_dependency_events','m02_outbox',
   'm02_command_receipts','m02_package_blob_pins','m02_delivery_receipts','m02_integrity_incidents','m02_integrity_scopes'] LOOP
  EXECUTE format('CREATE TRIGGER %I BEFORE UPDATE OR DELETE ON %I FOR EACH ROW EXECUTE FUNCTION guard_m02_immutable()',t||'_immutable',t);
 END LOOP;
 FOREACH t IN ARRAY ARRAY['m02_package_revisions','m02_package_heads','m02_dependency_events','m02_outbox',
   'm02_command_receipts','m02_package_blob_pins','m02_delivery_receipts','m02_integrity_incidents','m02_integrity_scopes'] LOOP
  EXECUTE format('CREATE TRIGGER %I BEFORE TRUNCATE ON %I FOR EACH STATEMENT EXECUTE FUNCTION guard_m02_http_truncate()',t||'_truncate_guard',t);
 END LOOP;
END $$;
INSERT INTO schema_versions(version,description) VALUES(23,'M02 immutable verified package revisions, atomic producer scope and pending outbox');
COMMIT;
