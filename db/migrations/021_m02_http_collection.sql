BEGIN;
-- Disabled is still the only installation default. No grant is provisioned.
ALTER TABLE m02_authority_heads DROP CONSTRAINT m02_authority_heads_status_check;
ALTER TABLE m02_authority_heads ADD CONSTRAINT m02_authority_heads_status_check CHECK(status IN ('DISABLED','ENABLED'));

-- Canonical M02 contract objects contain integer scalars (source numbers are
-- raw strings). Explicit C collation matches Python's Unicode key ordering.
CREATE FUNCTION m02_http_canonical_json(value jsonb) RETURNS text
LANGUAGE plpgsql IMMUTABLE STRICT AS $$
DECLARE result text;
BEGIN
 CASE jsonb_typeof(value)
 WHEN 'object' THEN
  SELECT '{'||COALESCE(string_agg(to_json(key)::text||':'||m02_http_canonical_json(item),',' ORDER BY key COLLATE "C"),'')||'}'
   INTO result FROM jsonb_each(value) entry(key,item);
 WHEN 'array' THEN
  SELECT '['||COALESCE(string_agg(m02_http_canonical_json(item),',' ORDER BY ordinal),'')||']'
   INTO result FROM jsonb_array_elements(value) WITH ORDINALITY entry(item,ordinal);
 WHEN 'number' THEN
  IF value::text !~ '^-?(0|[1-9][0-9]*)$' THEN RAISE EXCEPTION 'M02 contract numbers must be integers'; END IF;
  result:=value::text;
 ELSE result:=value::text;
 END CASE;
 RETURN result;
END; $$;
CREATE FUNCTION m02_http_json_sha256(value jsonb) RETURNS text
LANGUAGE sql IMMUTABLE STRICT AS $$
 SELECT encode(sha256(convert_to(m02_http_canonical_json(value),'UTF8')),'hex');
$$;

CREATE TABLE m02_http_admin_receipts (
 project_id text NOT NULL REFERENCES m01_workflow_heads(project_id), command_id uuid NOT NULL,
 command_sha256 text NOT NULL CHECK(command_sha256 ~ '^[0-9a-f]{64}$'), body jsonb NOT NULL,
 body_sha256 text NOT NULL CHECK(body_sha256 ~ '^[0-9a-f]{64}$'), created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(project_id,command_id)
);
CREATE TABLE m02_http_access_versions (
 project_id text NOT NULL REFERENCES m01_workflow_heads(project_id), grant_id text NOT NULL,
 version bigint NOT NULL CHECK(version>0), body jsonb NOT NULL,
 body_sha256 text NOT NULL CHECK(body_sha256 ~ '^[0-9a-f]{64}$'),
 PRIMARY KEY(project_id,grant_id,version),
 CHECK(body ?& ARRAY['format','grantId','version'] AND body->>'format'='M02_ACCESS_GRANT_V1'
       AND body->>'grantId'=grant_id AND (body->>'version')::bigint=version)
);
CREATE TABLE m02_http_access_heads (
 project_id text NOT NULL, grant_id text NOT NULL, version bigint NOT NULL,
 PRIMARY KEY(project_id,grant_id), FOREIGN KEY(project_id,grant_id,version) REFERENCES m02_http_access_versions(project_id,grant_id,version)
);
CREATE TABLE m02_http_source_versions (
 project_id text NOT NULL REFERENCES m01_workflow_heads(project_id), source_id text NOT NULL,
 version bigint NOT NULL CHECK(version>0), body jsonb NOT NULL,
 body_sha256 text NOT NULL CHECK(body_sha256 ~ '^[0-9a-f]{64}$'),
 PRIMARY KEY(project_id,source_id,version),
 CHECK(body ?& ARRAY['format','sourceId','version'] AND body->>'format'='M02_SOURCE_DECISION_V1'
       AND body->>'sourceId'=source_id AND (body->>'version')::bigint=version)
);
CREATE TABLE m02_http_source_heads (
 project_id text NOT NULL, source_id text NOT NULL, version bigint NOT NULL,
 PRIMARY KEY(project_id,source_id), FOREIGN KEY(project_id,source_id,version) REFERENCES m02_http_source_versions(project_id,source_id,version)
);
CREATE TABLE m02_http_authority_events (
 project_id text NOT NULL REFERENCES m01_workflow_heads(project_id), generation bigint NOT NULL,
 body jsonb NOT NULL, body_sha256 text NOT NULL CHECK(body_sha256 ~ '^[0-9a-f]{64}$'),
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(), PRIMARY KEY(project_id,generation)
);

-- One installation-wide clock and lock domain. UTC never ages quota alone.
CREATE TABLE m02_http_clock_head (
 singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton), boot_id text NOT NULL,
 monotonic_ms bigint NOT NULL CHECK(monotonic_ms>=0), usage_tick_ms bigint NOT NULL CHECK(usage_tick_ms>=0),
 elapsed_tick_ms bigint NOT NULL CHECK(elapsed_tick_ms>=0), wall_highwater timestamptz NOT NULL,
 last_wall_sample timestamptz NOT NULL, revision bigint NOT NULL CHECK(revision>0),
 policy_version text NOT NULL CHECK(policy_version='M02_DURABLE_CLOCK_V1')
);
CREATE TABLE m02_http_clock_events (
 event_id uuid PRIMARY KEY, body jsonb NOT NULL, body_sha256 text NOT NULL CHECK(body_sha256 ~ '^[0-9a-f]{64}$'),
 created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE m02_http_origin_heads (
 origin_group text PRIMARY KEY, next_start_tick_ms bigint NOT NULL DEFAULT 0 CHECK(next_start_tick_ms>=0),
 retry_after_tick_ms bigint NOT NULL DEFAULT 0 CHECK(retry_after_tick_ms>=0), revision bigint NOT NULL DEFAULT 1
);
CREATE TABLE m02_http_row_clocks (
 project_id text NOT NULL, request_id uuid NOT NULL, request_version bigint NOT NULL, row_id text NOT NULL,
 first_start_tick_ms bigint NOT NULL CHECK(first_start_tick_ms>=0), paused_at_tick_ms bigint,
 human_pause_ms bigint NOT NULL DEFAULT 0 CHECK(human_pause_ms>=0), pause_proof_ref text,
 PRIMARY KEY(project_id,request_id,request_version,row_id),
 FOREIGN KEY(project_id,request_id,request_version,row_id) REFERENCES m02_collection_rows(project_id,request_id,request_version,row_id),
 CHECK((paused_at_tick_ms IS NULL)=(pause_proof_ref IS NULL))
);
CREATE TABLE m02_http_resource_reservations (
 project_id text NOT NULL, reservation_id uuid NOT NULL, request_id uuid NOT NULL, request_version bigint NOT NULL,
 attempt_id uuid NOT NULL, origin_group text NOT NULL REFERENCES m02_http_origin_heads(origin_group),
 byte_allowance bigint NOT NULL CHECK(byte_allowance>0), active_ms bigint NOT NULL CHECK(active_ms>0),
 usage_tick_ms bigint NOT NULL CHECK(usage_tick_ms>=0), elapsed_tick_ms bigint NOT NULL CHECK(elapsed_tick_ms>=0),
 body jsonb NOT NULL, body_sha256 text NOT NULL CHECK(body_sha256 ~ '^[0-9a-f]{64}$'),
 PRIMARY KEY(project_id,reservation_id),
 FOREIGN KEY(project_id,request_id,request_version) REFERENCES m02_collection_requests(project_id,request_id,request_version),
 UNIQUE(project_id,reservation_id,request_id,request_version)
);
CREATE INDEX m02_http_resource_rolling ON m02_http_resource_reservations(usage_tick_ms);
CREATE INDEX m02_http_resource_request ON m02_http_resource_reservations(project_id,request_id,request_version);
CREATE TABLE m02_http_resource_rows (
 project_id text NOT NULL, reservation_id uuid NOT NULL, request_id uuid NOT NULL, request_version bigint NOT NULL, row_id text NOT NULL,
 PRIMARY KEY(project_id,reservation_id,row_id),
 FOREIGN KEY(project_id,reservation_id,request_id,request_version) REFERENCES m02_http_resource_reservations(project_id,reservation_id,request_id,request_version),
 FOREIGN KEY(project_id,request_id,request_version,row_id) REFERENCES m02_collection_rows(project_id,request_id,request_version,row_id)
);
CREATE TABLE m02_http_resource_heads (
 project_id text NOT NULL, reservation_id uuid NOT NULL, revision bigint NOT NULL DEFAULT 1,
 state text NOT NULL CHECK(state IN ('RESERVED','UNKNOWN','SETTLED')),
 charged_requests integer NOT NULL DEFAULT 1 CHECK(charged_requests BETWEEN 0 AND 1),
 transferred_bytes bigint NOT NULL CHECK(transferred_bytes>=0), expanded_bytes bigint NOT NULL CHECK(expanded_bytes>=0),
 active_ms bigint NOT NULL CHECK(active_ms>=0), settlement_sha256 text,
 PRIMARY KEY(project_id,reservation_id), FOREIGN KEY(project_id,reservation_id) REFERENCES m02_http_resource_reservations(project_id,reservation_id)
);
CREATE TABLE m02_http_resource_events (
 project_id text NOT NULL, reservation_id uuid NOT NULL, sequence bigint NOT NULL CHECK(sequence>0),
 body jsonb NOT NULL, body_sha256 text NOT NULL CHECK(body_sha256 ~ '^[0-9a-f]{64}$'),
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(), PRIMARY KEY(project_id,reservation_id,sequence),
 FOREIGN KEY(project_id,reservation_id) REFERENCES m02_http_resource_reservations(project_id,reservation_id)
);
CREATE INDEX m02_http_latest_settlement ON m02_http_resource_events(project_id,reservation_id,sequence DESC)
 WHERE body->>'format'='M02_RESOURCE_SETTLEMENT_V1';
CREATE INDEX m02_http_resource_origin ON m02_http_resource_reservations(origin_group,usage_tick_ms DESC);
CREATE TABLE m02_http_row_clock_events (
 project_id text NOT NULL, request_id uuid NOT NULL, request_version bigint NOT NULL, row_id text NOT NULL,
 sequence bigint NOT NULL CHECK(sequence>0), body jsonb NOT NULL,
 body_sha256 text NOT NULL CHECK(body_sha256 ~ '^[0-9a-f]{64}$'),
 PRIMARY KEY(project_id,request_id,request_version,row_id,sequence),
 FOREIGN KEY(project_id,request_id,request_version,row_id) REFERENCES m02_collection_rows(project_id,request_id,request_version,row_id)
);
ALTER TABLE m02_http_row_clocks ADD COLUMN event_sequence bigint NOT NULL CHECK(event_sequence>0);
ALTER TABLE m02_http_row_clocks ADD COLUMN event_sha256 text NOT NULL CHECK(event_sha256 ~ '^[0-9a-f]{64}$');
ALTER TABLE m02_http_row_clocks ADD FOREIGN KEY(project_id,request_id,request_version,row_id,event_sequence)
 REFERENCES m02_http_row_clock_events(project_id,request_id,request_version,row_id,sequence);
CREATE TABLE m02_http_origin_events (
 origin_group text NOT NULL, sequence bigint NOT NULL CHECK(sequence>0), body jsonb NOT NULL,
 body_sha256 text NOT NULL CHECK(body_sha256 ~ '^[0-9a-f]{64}$'), PRIMARY KEY(origin_group,sequence)
);
ALTER TABLE m02_http_origin_heads ADD COLUMN event_sha256 text NOT NULL CHECK(event_sha256 ~ '^[0-9a-f]{64}$');
ALTER TABLE m02_http_origin_heads ADD FOREIGN KEY(origin_group,revision) REFERENCES m02_http_origin_events(origin_group,sequence);
CREATE INDEX m02_http_clock_row_history ON m02_http_clock_events
 ((body->>'projectId'),(body->>'requestId'),(body->>'requestVersion'),(body->>'rowId'))
 WHERE body->>'format'='M02_ROW_HUMAN_WAIT_V1';
CREATE INDEX m02_http_clock_origin_history ON m02_http_clock_events((body->>'originGroup'))
 WHERE body->>'format'='M02_ORIGIN_RETRY_AFTER_V1';

-- Append-only records are separate from replaceable CAS projections.
DO $$ DECLARE t text; BEGIN
 FOREACH t IN ARRAY ARRAY['m02_http_admin_receipts','m02_http_access_versions','m02_http_source_versions',
 'm02_http_authority_events','m02_http_clock_events','m02_http_resource_reservations','m02_http_resource_rows','m02_http_resource_events',
 'm02_http_row_clock_events','m02_http_origin_events'] LOOP
  EXECUTE format('CREATE TRIGGER %I BEFORE UPDATE OR DELETE ON %I FOR EACH ROW EXECUTE FUNCTION guard_m02_immutable()',t||'_immutable',t);
 END LOOP;
 FOREACH t IN ARRAY ARRAY['m02_http_admin_receipts','m02_http_access_versions','m02_http_access_heads',
 'm02_http_source_versions','m02_http_source_heads','m02_http_authority_events'] LOOP
  EXECUTE format('CREATE TRIGGER %I BEFORE INSERT OR UPDATE OR DELETE ON %I FOR EACH ROW EXECUTE FUNCTION guard_m02_administrator()',t||'_admin',t);
 END LOOP;
END $$;
-- Row triggers do not see TRUNCATE, including cascades from an upstream table.
-- Runtime GRANT ALL therefore cannot erase evidence or reset projections.
CREATE FUNCTION guard_m02_http_truncate() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'M02 evidence and authority cannot be truncated' USING ERRCODE='42501'; END; $$;
DO $$ DECLARE t text; BEGIN
 FOR t IN SELECT relname FROM pg_class WHERE relnamespace='public'::regnamespace
  AND relkind='r' AND left(relname,4)='m02_' LOOP
  EXECUTE format('CREATE TRIGGER %I BEFORE TRUNCATE ON %I FOR EACH STATEMENT EXECUTE FUNCTION guard_m02_http_truncate()',t||'_truncate_guard',t);
 END LOOP;
END $$;
INSERT INTO schema_versions(version,description) VALUES(21,'M02 strict production HTTP authority, scoped grants/source roles, durable resource reservations and clock policy');
COMMIT;
