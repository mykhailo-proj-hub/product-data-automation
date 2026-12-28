BEGIN;
-- Newest-first exact-address lookup is bounded to 32 candidates, including
-- pre-migration captures. UTC capture instants are written by the executor.
CREATE INDEX m02_http_prior_revalidation ON m02_http_captures
 (project_id,(body->'requestedAddress'->>'exactSha256'),(body->>'acquiredAt') DESC,capture_id DESC)
 WHERE body->>'status'='200' AND body->>'method'='GET' AND body->>'bodyComplete'='true';
-- Admission order is shared with immutable material-use acceptance. The
-- project authority lock orders commits; sequence gaps carry no freshness.
CREATE SEQUENCE m02_cache_observation_sequence AS bigint;
ALTER TABLE m02_http_captures ADD COLUMN cache_observation_sequence bigint NOT NULL
 DEFAULT nextval('m02_cache_observation_sequence');
CREATE UNIQUE INDEX m02_http_cache_observation_order ON m02_http_captures(cache_observation_sequence);
-- Pre26 responses have no complete indexed restriction lineage. Do not
-- invent a historical HTTP policy: require a fresh capture, preserving archive.
CREATE TABLE m02_cache_policy_installation (
 singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton), body jsonb NOT NULL, body_sha256 text NOT NULL,
 CHECK(m02_http_json_sha256(body)=body_sha256)
);
INSERT INTO m02_cache_policy_installation(singleton,body,body_sha256)
 SELECT true,body,m02_http_json_sha256(body) FROM (SELECT jsonb_build_object(
 'format','M02_CACHE_POLICY_INSTALLATION_V1','legacyCaptureCutoff',COALESCE(max(cache_observation_sequence),0)) AS body
 FROM m02_http_captures) AS installed;
CREATE TRIGGER m02_cache_policy_installation_immutable BEFORE UPDATE OR DELETE ON m02_cache_policy_installation
 FOR EACH ROW EXECUTE FUNCTION guard_m02_immutable();
CREATE TRIGGER m02_cache_policy_installation_truncate_guard BEFORE TRUNCATE ON m02_cache_policy_installation
 FOR EACH STATEMENT EXECUTE FUNCTION guard_m02_http_truncate();
REVOKE ALL ON m02_cache_policy_installation FROM PUBLIC;
CREATE TABLE m02_cache_reuse_restrictions (
 project_id text NOT NULL, restriction_id text NOT NULL,
 representation_sha256 text NOT NULL, observation_sequence bigint NOT NULL,
 capture_id uuid NOT NULL, body jsonb NOT NULL, body_sha256 text NOT NULL,
 PRIMARY KEY(project_id,restriction_id), UNIQUE(project_id,capture_id),
 FOREIGN KEY(project_id,capture_id) REFERENCES m02_http_captures(project_id,capture_id),
 CHECK(restriction_id=body_sha256 AND body_sha256 ~ '^[0-9a-f]{64}$'),
 CHECK(m02_http_json_sha256(body)=body_sha256), CHECK(observation_sequence>0)
);
CREATE INDEX m02_cache_restriction_lookup ON m02_cache_reuse_restrictions
 (project_id,representation_sha256,observation_sequence DESC);
CREATE UNIQUE INDEX m02_material_use_dispatch ON m02_material_uses
 (project_id,request_id,request_version,work_id,(body->>'dispatchId')) WHERE body ? 'dispatchId';
CREATE TRIGGER m02_cache_reuse_restrictions_immutable BEFORE UPDATE OR DELETE ON m02_cache_reuse_restrictions
 FOR EACH ROW EXECUTE FUNCTION guard_m02_immutable();
CREATE TRIGGER m02_cache_reuse_restrictions_truncate_guard BEFORE TRUNCATE ON m02_cache_reuse_restrictions
 FOR EACH STATEMENT EXECUTE FUNCTION guard_m02_http_truncate();
REVOKE ALL ON m02_cache_reuse_restrictions FROM PUBLIC;
CREATE TABLE m02_revalidation_pending (
 project_id text NOT NULL, dispatch_id uuid NOT NULL, request_id uuid NOT NULL,
 request_version bigint NOT NULL, completed boolean NOT NULL DEFAULT false,
 PRIMARY KEY(project_id,dispatch_id),
 FOREIGN KEY(project_id,dispatch_id) REFERENCES m02_http_dispatches(project_id,dispatch_id),
 FOREIGN KEY(project_id,request_id,request_version) REFERENCES m02_collection_requests(project_id,request_id,request_version)
);
CREATE INDEX m02_revalidation_recovery ON m02_revalidation_pending(project_id,request_id,request_version,dispatch_id)
 WHERE NOT completed;
CREATE TRIGGER m02_revalidation_pending_truncate_guard BEFORE TRUNCATE ON m02_revalidation_pending
 FOR EACH STATEMENT EXECUTE FUNCTION guard_m02_http_truncate();
REVOKE ALL ON m02_revalidation_pending FROM PUBLIC;
INSERT INTO schema_versions(version,description) VALUES(26,'M02 immutable conditional HTTP intent, bounded prior lookup and recoverable validation');
COMMIT;
