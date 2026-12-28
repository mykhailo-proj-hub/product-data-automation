BEGIN;

-- Keep the 051 locks, triggers and proof kinds. Only extend the supervised closure predicate.
CREATE OR REPLACE FUNCTION m02_http_never_released_valid(p m02_http_never_released) RETURNS boolean LANGUAGE sql STABLE AS $$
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
      AND (p.body->>'closure' IN ('LAUNCH_CLOSED','UNBOUND_CHILD_ISOLATED')
        OR (p.body->>'closure' IN ('FENCED_UNBOUND_AFTER_DEADLINE','FENCED_UNBOUND_PRIOR_BOOT')
          AND s.body->>'hostBootId'=d.body->>'hostBootId'
          AND s.body->'deadlineMonotonicMilliseconds'=d.body->'attemptDeadlineMonotonicMilliseconds'
          AND jsonb_typeof(p.body->'observedMonotonicMilliseconds')='number'
          AND CASE p.body->>'closure'
            WHEN 'FENCED_UNBOUND_AFTER_DEADLINE' THEN p.body->>'observedBootId'=d.body->>'hostBootId'
              AND (p.body->>'observedMonotonicMilliseconds')::bigint >=
                  (d.body->>'attemptDeadlineMonotonicMilliseconds')::bigint
            WHEN 'FENCED_UNBOUND_PRIOR_BOOT' THEN p.body->>'observedBootId'<>d.body->>'hostBootId'
            ELSE false END
          AND EXISTS (SELECT 1 FROM m02_supervisor_receipts f
              WHERE f.project_id=d.project_id AND f.dispatch_id=d.dispatch_id AND f.kind='FENCED'
                AND m02_http_json_sha256(f.body)=f.body_sha256
                AND f.body @> jsonb_build_object('projectId',d.project_id,'dispatchId',d.dispatch_id::text,
                    'attemptId',d.attempt_id::text,'assignmentGeneration',d.assignment_generation,'kind','FENCED'))))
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

CREATE OR REPLACE FUNCTION m02_http_never_released_guard() RETURNS trigger LANGUAGE plpgsql AS $$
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
  IF NEW.body->>'closure' IN ('FENCED_UNBOUND_AFTER_DEADLINE','FENCED_UNBOUND_PRIOR_BOOT') AND NOT EXISTS (
    SELECT 1 FROM m02_http_clock_head h WHERE h.singleton
      AND h.boot_id=NEW.body->>'observedBootId'
      AND h.monotonic_ms=(NEW.body->>'observedMonotonicMilliseconds')::bigint
      AND h.revision=(NEW.body->>'clockRevision')::bigint
      AND (NEW.body->>'closure'='FENCED_UNBOUND_AFTER_DEADLINE' OR EXISTS (
        SELECT 1 FROM m02_http_clock_events e
        WHERE e.body->>'format'='M02_CLOCK_RECONCILIATION_V1'
          AND e.body->'clock'->>'bootId'=h.boot_id
          AND (e.body->>'expectedRevision')::bigint<h.revision
          AND m02_http_json_sha256(e.body)=e.body_sha256))
  ) THEN RAISE EXCEPTION 'Never-released receipt requires the current continuous clock sample'; END IF;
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
INSERT INTO schema_versions(version,description)
VALUES (53,'Recover fenced unbound HTTP attempts after a continuous deadline or reconciled reboot');
COMMIT;
