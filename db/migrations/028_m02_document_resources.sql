BEGIN;
-- Accounting foundation only. No document dispatch or stop authority is created;
-- every reservation retains physical occupancy until a later verified closure.
CREATE TABLE m02_document_resource_reservations (
 project_id text NOT NULL, reservation_id uuid NOT NULL, request_id uuid NOT NULL,
 request_version bigint NOT NULL, attempt_id uuid NOT NULL, job_sha256 text NOT NULL,
 body jsonb NOT NULL, body_sha256 text NOT NULL,
 PRIMARY KEY(project_id,reservation_id), UNIQUE(project_id,attempt_id),
 UNIQUE(project_id,reservation_id,request_id,request_version),
 FOREIGN KEY(project_id,request_id,request_version)
  REFERENCES m02_collection_requests(project_id,request_id,request_version),
 CHECK(job_sha256 ~ '^[0-9a-f]{64}$'), CHECK(m02_http_json_sha256(body)=body_sha256),
 CHECK(body @> jsonb_build_object('format','M02_DOCUMENT_RESOURCE_RESERVATION_V1',
  'projectId',project_id,'reservationId',reservation_id::text,'requestId',request_id::text,
  'requestVersion',request_version,'attemptId',attempt_id::text,'jobSha256',job_sha256))
);
CREATE INDEX m02_document_resource_request ON m02_document_resource_reservations(project_id,request_id,request_version);
CREATE TABLE m02_document_resource_events (
 project_id text NOT NULL, reservation_id uuid NOT NULL, sequence bigint NOT NULL CHECK(sequence>0),
 body jsonb NOT NULL, body_sha256 text NOT NULL,
 PRIMARY KEY(project_id,reservation_id,sequence),
 FOREIGN KEY(project_id,reservation_id) REFERENCES m02_document_resource_reservations(project_id,reservation_id),
 CHECK(m02_http_json_sha256(body)=body_sha256),
 CHECK(body @> jsonb_build_object('format','M02_DOCUMENT_RESOURCE_EVENT_V1',
  'projectId',project_id,'reservationId',reservation_id::text,'sequence',sequence)),
 CHECK(body->>'kind' IN ('RESERVATION','OBSERVATION','ATTACHMENT'))
);
CREATE TABLE m02_document_resource_rows (
 project_id text NOT NULL, reservation_id uuid NOT NULL, request_id uuid NOT NULL,
 request_version bigint NOT NULL, row_id text NOT NULL, event_sequence bigint NOT NULL,
 PRIMARY KEY(project_id,reservation_id,row_id),
 FOREIGN KEY(project_id,reservation_id,request_id,request_version)
  REFERENCES m02_document_resource_reservations(project_id,reservation_id,request_id,request_version),
 FOREIGN KEY(project_id,request_id,request_version,row_id)
  REFERENCES m02_collection_rows(project_id,request_id,request_version,row_id),
 FOREIGN KEY(project_id,reservation_id,event_sequence)
  REFERENCES m02_document_resource_events(project_id,reservation_id,sequence)
);
CREATE INDEX m02_document_resource_row ON m02_document_resource_rows(project_id,request_id,request_version,row_id);
CREATE TABLE m02_document_resource_heads (
 project_id text NOT NULL, reservation_id uuid NOT NULL, sequence bigint NOT NULL,
 event_sha256 text NOT NULL, state text NOT NULL CHECK(state IN ('RESERVED','UNKNOWN')),
 charges jsonb NOT NULL, occupied boolean NOT NULL CHECK(occupied),
 PRIMARY KEY(project_id,reservation_id),
 FOREIGN KEY(project_id,reservation_id,sequence)
  REFERENCES m02_document_resource_events(project_id,reservation_id,sequence)
);
DO $$ DECLARE t text; BEGIN
 FOREACH t IN ARRAY ARRAY['m02_document_resource_reservations','m02_document_resource_rows','m02_document_resource_events'] LOOP
  EXECUTE format('CREATE TRIGGER %I BEFORE UPDATE OR DELETE ON %I FOR EACH ROW EXECUTE FUNCTION guard_m02_immutable()',t||'_immutable',t);
 END LOOP;
 FOREACH t IN ARRAY ARRAY['m02_document_resource_reservations','m02_document_resource_rows','m02_document_resource_events','m02_document_resource_heads'] LOOP
  EXECUTE format('CREATE TRIGGER %I BEFORE TRUNCATE ON %I FOR EACH STATEMENT EXECUTE FUNCTION guard_m02_http_truncate()',t||'_truncate_guard',t);
  EXECUTE format('REVOKE ALL ON %I FROM PUBLIC',t);
 END LOOP;
END $$;
INSERT INTO schema_versions(version,description) VALUES(28,'M02 retained document resource accounting; occupancy release awaits typed execution closure');
COMMIT;
