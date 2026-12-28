BEGIN;

CREATE TABLE m02_http_never_released (
 project_id text NOT NULL,
 reservation_id uuid NOT NULL,
 dispatch_id uuid NOT NULL,
 run_id uuid,
 body jsonb NOT NULL,
 body_sha256 text NOT NULL CHECK(body_sha256 ~ '^[0-9a-f]{64}$'),
 PRIMARY KEY(project_id,reservation_id), UNIQUE(project_id,dispatch_id),
 FOREIGN KEY(project_id,reservation_id) REFERENCES m02_http_resource_reservations(project_id,reservation_id),
 FOREIGN KEY(project_id,dispatch_id) REFERENCES m02_http_dispatches(project_id,dispatch_id),
 FOREIGN KEY(run_id) REFERENCES m02_supervisor_runs(run_id),
 CHECK(m02_http_json_sha256(body)=body_sha256),
 CHECK(body @> jsonb_build_object('format','M02_HTTP_NEVER_RELEASED_V1','projectId',project_id,
    'reservationId',reservation_id::text,'dispatchId',dispatch_id::text,'runId',run_id::text)),
 CHECK(((body->>'kind'='SUPERVISED_NEVER_BOUND' AND run_id IS NOT NULL)
       OR (body->>'kind'='OWNER_ATTESTED_NEVER_RELEASED' AND run_id IS NULL)) IS TRUE)
);
REVOKE ALL ON m02_http_never_released FROM PUBLIC;
CREATE TRIGGER m02_http_never_released_immutable BEFORE UPDATE OR DELETE ON m02_http_never_released
 FOR EACH ROW EXECUTE FUNCTION guard_m02_immutable();
CREATE TRIGGER m02_http_never_released_truncate_guard BEFORE TRUNCATE ON m02_http_never_released
 FOR EACH STATEMENT EXECUTE FUNCTION guard_m02_http_truncate();

CREATE FUNCTION m02_http_never_released_valid(p m02_http_never_released) RETURNS boolean LANGUAGE sql STABLE AS $$
 SELECT EXISTS (
  SELECT 1 FROM m02_http_dispatches d
  JOIN m02_http_resource_heads h USING(project_id,reservation_id)
  JOIN m02_work_items w USING(project_id,request_id,request_version,work_id)
  JOIN m02_http_dispatch_results q USING(project_id,dispatch_id)
  LEFT JOIN m02_supervisor_runs s USING(project_id,dispatch_id)
  WHERE (d.project_id,d.reservation_id,d.dispatch_id)=(p.project_id,p.reservation_id,p.dispatch_id)
  AND m02_http_json_sha256(p.body)=p.body_sha256
  AND m02_http_json_sha256(d.body)=d.body_sha256 AND p.body->>'dispatchSha256'=d.body_sha256
  AND m02_http_json_sha256(q.body)=q.body_sha256
  AND q.body->'settlement'->'outcomeKnown'='false'::jsonb
  AND NOT q.admitted AND q.body->>'result' IS NULL AND q.body->>'observedHttpStatus' IS NULL
  AND q.body->>'captureId' IS NULL
  AND h.state='UNKNOWN' AND h.charged_requests=1
  AND w.state='RECONCILIATION_REQUIRED' AND w.lease_expires_at IS NULL
  AND w.assignment_generation>d.assignment_generation
  AND p.body->'fenceGeneration'=to_jsonb(w.assignment_generation)
  AND NOT EXISTS (SELECT 1 FROM m02_supervisor_receipts b WHERE b.project_id=d.project_id
      AND b.dispatch_id=d.dispatch_id AND (b.kind IN ('CHILD_BOUND','COMPLETION_VERIFIED','RECOVERED_SETTLEMENT')
          OR b.body->'evidence'->>'observedHttpStatus' IS NOT NULL))
  AND NOT EXISTS (SELECT 1 FROM m02_http_captures b WHERE b.project_id=d.project_id AND b.dispatch_id=d.dispatch_id)
  AND NOT EXISTS (SELECT 1 FROM m02_http_physical_stops b WHERE b.project_id=d.project_id AND b.dispatch_id=d.dispatch_id)
  AND NOT EXISTS (SELECT 1 FROM m02_http_resource_events e WHERE e.project_id=d.project_id
      AND e.reservation_id=d.reservation_id AND e.body->>'format'='M02_RESOURCE_SETTLEMENT_V1'
      AND e.body->'outcomeKnown'='true'::jsonb)
  AND CASE p.body->>'kind'
   WHEN 'SUPERVISED_NEVER_BOUND' THEN p.run_id=s.run_id AND d.body->>'supervisorRunId'=s.run_id::text
      AND m02_http_json_sha256(s.body)=s.body_sha256 AND p.body->>'runSha256'=s.body_sha256
      AND p.body->>'closure' IN ('LAUNCH_CLOSED','UNBOUND_CHILD_ISOLATED')
   WHEN 'OWNER_ATTESTED_NEVER_RELEASED' THEN s.run_id IS NULL AND p.run_id IS NULL
      AND NOT (d.body ? 'supervisorRunId')
      AND d.created_at < (SELECT applied_at FROM schema_versions WHERE version=51)
      AND (d.body->>'attemptDeadlineAt')::timestamptz < (p.body->>'acceptedAt')::timestamptz
      AND d.body->>'workerIdentity' ~ '^m02-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
      AND length(p.body->>'reason')>0 AND length(p.body->>'ownerWords')>0
      AND (p.body->>'ownerDate')::date IS NOT NULL
      AND jsonb_typeof(p.body->'evidence')='array' AND jsonb_array_length(p.body->'evidence')>0
   ELSE false END
 )
$$;

-- The no-op write serializes competing rows even at repeatable-read isolation.
-- No charged field, revision, or origin timer is changed.
CREATE FUNCTION m02_http_never_released_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE target uuid; marker text;
BEGIN
 SELECT d.reservation_id,d.body->>'supervisorRunId' INTO target,marker FROM m02_http_dispatches d
 WHERE d.project_id=NEW.project_id AND d.dispatch_id=NEW.dispatch_id;
 IF target IS NULL THEN RETURN NEW; END IF;
 UPDATE m02_http_resource_heads SET active_ms=active_ms
  WHERE project_id=NEW.project_id AND reservation_id=target;
 IF TG_TABLE_NAME='m02_http_never_released' THEN
  IF NEW.body->>'kind'='OWNER_ATTESTED_NEVER_RELEASED' AND NOT EXISTS (
    SELECT 1 FROM pg_roles r CROSS JOIN pg_class c WHERE r.rolname=current_user
    AND c.oid='m02_authority_heads'::regclass AND (r.rolsuper OR r.oid=c.relowner)
  ) THEN RAISE EXCEPTION 'Installation owner role required'; END IF;
  IF NOT m02_http_never_released_valid(NEW) THEN RAISE EXCEPTION 'Never-released receipt is not authorized'; END IF;
 ELSIF EXISTS(SELECT 1 FROM m02_http_never_released p
     WHERE p.project_id=NEW.project_id AND p.reservation_id=target) THEN
  RAISE EXCEPTION 'HTTP reservation has a never-released receipt';
 END IF;
 IF TG_TABLE_NAME='m02_supervisor_runs' THEN
  IF marker IS NOT NULL AND marker<>NEW.run_id::text THEN
   RAISE EXCEPTION 'HTTP supervisor run does not match the dispatch route';
  END IF;
 END IF;
 RETURN NEW;
END
$$;
CREATE TRIGGER m02_http_never_released_insert BEFORE INSERT ON m02_http_never_released
 FOR EACH ROW EXECUTE FUNCTION m02_http_never_released_guard();
CREATE TRIGGER m02_http_never_released_child BEFORE INSERT ON m02_supervisor_receipts
 FOR EACH ROW WHEN (NEW.kind='CHILD_BOUND') EXECUTE FUNCTION m02_http_never_released_guard();
CREATE TRIGGER m02_http_never_released_run BEFORE INSERT ON m02_supervisor_runs
 FOR EACH ROW EXECUTE FUNCTION m02_http_never_released_guard();

INSERT INTO schema_versions(version,description)
VALUES (51,'Permit never-released proof and historical attestation for HTTP concurrency');
COMMIT;
