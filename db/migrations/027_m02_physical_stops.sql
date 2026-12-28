BEGIN;
-- Physical occupancy is independent of UNKNOWN consumption. No historical
-- reservation is released by this migration, by age, or by a CLOSED receipt.
CREATE UNIQUE INDEX m02_http_one_physical_stop_event
 ON m02_http_resource_events(project_id,reservation_id)
 WHERE body->>'format'='M02_RESOURCE_PHYSICAL_STOP_V1';
CREATE TABLE m02_http_physical_stops (
 project_id text NOT NULL, reservation_id uuid NOT NULL, request_id uuid NOT NULL,
 request_version bigint NOT NULL, attempt_id uuid NOT NULL, dispatch_id uuid NOT NULL,
 event_sequence bigint NOT NULL CHECK(event_sequence>0), run_id uuid NOT NULL,
 child_receipt_id uuid NOT NULL, isolation_receipt_id uuid NOT NULL,
 body jsonb NOT NULL, body_sha256 text NOT NULL CHECK(body_sha256 ~ '^[0-9a-f]{64}$'),
 PRIMARY KEY(project_id,reservation_id), UNIQUE(project_id,dispatch_id),
 FOREIGN KEY(project_id,reservation_id,request_id,request_version)
  REFERENCES m02_http_resource_reservations(project_id,reservation_id,request_id,request_version),
 FOREIGN KEY(project_id,reservation_id,event_sequence)
  REFERENCES m02_http_resource_events(project_id,reservation_id,sequence),
 FOREIGN KEY(project_id,dispatch_id) REFERENCES m02_http_dispatches(project_id,dispatch_id),
 FOREIGN KEY(run_id) REFERENCES m02_supervisor_runs(run_id),
 FOREIGN KEY(project_id,dispatch_id,child_receipt_id) REFERENCES m02_supervisor_receipts(project_id,dispatch_id,receipt_id),
 FOREIGN KEY(project_id,dispatch_id,isolation_receipt_id) REFERENCES m02_supervisor_receipts(project_id,dispatch_id,receipt_id),
 CHECK(m02_http_json_sha256(body)=body_sha256),
 CHECK(body @> jsonb_build_object('format','M02_RESOURCE_PHYSICAL_STOP_V1',
  'projectId',project_id,'reservationId',reservation_id::text,'requestId',request_id::text,
  'requestVersion',request_version,'attemptId',attempt_id::text,'dispatchId',dispatch_id::text,
  'runId',run_id::text,'childReceiptId',child_receipt_id::text,'isolationReceiptId',isolation_receipt_id::text))
);
CREATE TRIGGER m02_http_physical_stops_immutable BEFORE UPDATE OR DELETE ON m02_http_physical_stops
 FOR EACH ROW EXECUTE FUNCTION guard_m02_immutable();
CREATE TRIGGER m02_http_physical_stops_truncate_guard BEFORE TRUNCATE ON m02_http_physical_stops
 FOR EACH STATEMENT EXECUTE FUNCTION guard_m02_http_truncate();
REVOKE ALL ON m02_http_physical_stops FROM PUBLIC;

-- Bounded recovery index, populated only by retained ISOLATED evidence. This
-- replaceable discovery projection grants no stop authority; each item must
-- reopen and verify all immutable identities plus a trusted current observation.
CREATE TABLE m02_http_physical_stop_pending (
 project_id text NOT NULL, dispatch_id uuid NOT NULL, reservation_id uuid NOT NULL,
 PRIMARY KEY(project_id,dispatch_id), UNIQUE(project_id,reservation_id),
 FOREIGN KEY(project_id,dispatch_id) REFERENCES m02_http_dispatches(project_id,dispatch_id),
 FOREIGN KEY(project_id,reservation_id) REFERENCES m02_http_resource_reservations(project_id,reservation_id)
);
CREATE TRIGGER m02_http_physical_stop_pending_truncate_guard BEFORE TRUNCATE ON m02_http_physical_stop_pending
 FOR EACH STATEMENT EXECUTE FUNCTION guard_m02_http_truncate();
REVOKE ALL ON m02_http_physical_stop_pending FROM PUBLIC;
CREATE FUNCTION m02_http_track_physical_stop() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF TG_TABLE_NAME='m02_supervisor_receipts' THEN
  IF NEW.kind='ISOLATED' THEN
   INSERT INTO m02_http_physical_stop_pending(project_id,dispatch_id,reservation_id)
    SELECT d.project_id,d.dispatch_id,d.reservation_id FROM m02_http_dispatches d
    JOIN m02_http_resource_heads h USING(project_id,reservation_id)
    WHERE d.project_id=NEW.project_id AND d.dispatch_id=NEW.dispatch_id AND h.state<>'SETTLED'
     AND NOT EXISTS(SELECT 1 FROM m02_http_physical_stops p
      WHERE p.project_id=d.project_id AND p.reservation_id=d.reservation_id)
    ON CONFLICT DO NOTHING;
  END IF;
 ELSIF TG_TABLE_NAME='m02_http_physical_stops' THEN
  DELETE FROM m02_http_physical_stop_pending WHERE project_id=NEW.project_id AND reservation_id=NEW.reservation_id;
 ELSIF NEW.state='SETTLED' THEN
  DELETE FROM m02_http_physical_stop_pending WHERE project_id=NEW.project_id AND reservation_id=NEW.reservation_id;
 END IF;
 RETURN NEW;
END; $$;
CREATE TRIGGER m02_supervisor_track_physical_stop AFTER INSERT ON m02_supervisor_receipts
 FOR EACH ROW EXECUTE FUNCTION m02_http_track_physical_stop();
CREATE TRIGGER m02_http_stopped_pending AFTER INSERT ON m02_http_physical_stops
 FOR EACH ROW EXECUTE FUNCTION m02_http_track_physical_stop();
CREATE TRIGGER m02_http_settled_pending AFTER UPDATE OF state ON m02_http_resource_heads
 FOR EACH ROW EXECUTE FUNCTION m02_http_track_physical_stop();
-- Eligible legacy CLOSED/UNKNOWN reservations are discoverable, without
-- fabricating proof or changing any cost/occupancy state during upgrade.
INSERT INTO m02_http_physical_stop_pending(project_id,dispatch_id,reservation_id)
 SELECT d.project_id,d.dispatch_id,d.reservation_id FROM m02_http_dispatches d
 JOIN m02_http_resource_heads h USING(project_id,reservation_id)
 WHERE h.state<>'SETTLED' AND EXISTS(SELECT 1 FROM m02_supervisor_receipts e
  WHERE e.project_id=d.project_id AND e.dispatch_id=d.dispatch_id AND e.kind='ISOLATED');

-- Indexed exact closure validation used by global/origin/request/row accounting.
-- Hashes alone never replace correspondence to the retained source identities.
CREATE FUNCTION m02_http_physical_stop_valid(p_project text,p_reservation uuid) RETURNS boolean
LANGUAGE sql STABLE AS $$
 SELECT EXISTS(SELECT 1 FROM m02_http_physical_stops p
 JOIN m02_http_resource_reservations r USING(project_id,reservation_id)
 JOIN m02_http_resource_events e ON e.project_id=p.project_id AND e.reservation_id=p.reservation_id AND e.sequence=p.event_sequence
 JOIN m02_http_dispatches d ON d.project_id=p.project_id AND d.dispatch_id=p.dispatch_id
 JOIN m02_supervisor_runs s ON s.project_id=p.project_id AND s.dispatch_id=p.dispatch_id AND s.run_id=p.run_id
 JOIN m02_supervisor_receipts b ON b.project_id=p.project_id AND b.dispatch_id=p.dispatch_id AND b.receipt_id=p.child_receipt_id
 JOIN m02_supervisor_receipts i ON i.project_id=p.project_id AND i.dispatch_id=p.dispatch_id AND i.receipt_id=p.isolation_receipt_id
 WHERE p.project_id=p_project AND p.reservation_id=p_reservation
 AND m02_http_json_sha256(p.body)=p.body_sha256 AND p.body=e.body AND e.body_sha256=p.body_sha256
 AND m02_http_json_sha256(r.body)=r.body_sha256 AND m02_http_json_sha256(d.body)=d.body_sha256
 AND m02_http_json_sha256(s.body)=s.body_sha256 AND m02_http_json_sha256(b.body)=b.body_sha256
 AND m02_http_json_sha256(i.body)=i.body_sha256
 AND (r.request_id,r.request_version,r.attempt_id)=(p.request_id,p.request_version,p.attempt_id)
 AND (d.reservation_id,d.request_id,d.request_version,d.attempt_id)=(p.reservation_id,p.request_id,p.request_version,p.attempt_id)
 AND p.body @> jsonb_build_object('format','M02_RESOURCE_PHYSICAL_STOP_V1','projectId',p.project_id,
  'reservationId',p.reservation_id::text,'requestId',p.request_id::text,'requestVersion',p.request_version,
  'attemptId',p.attempt_id::text,'dispatchId',p.dispatch_id::text,'dispatchSha256',d.body_sha256,
  'workerIdentity',d.body->'workerIdentity','assignmentGeneration',d.assignment_generation,
  'hostBootId',d.body->'hostBootId','runId',s.run_id::text,'runSha256',s.body_sha256,
  'hostIdentity',s.body->'hostIdentity','installationId',s.body->'composition'->'storageRootId',
  'childReceiptId',b.receipt_id::text,'childReceiptSha256',b.body_sha256,'childIdentity',b.body->'evidence',
  'isolationReceiptId',i.receipt_id::text,'isolationReceiptSha256',i.body_sha256)
 AND d.body @> jsonb_build_object('projectId',p.project_id,'dispatchId',p.dispatch_id::text,
  'reservationId',p.reservation_id::text,'requestId',p.request_id::text,'requestVersion',p.request_version,
  'attemptId',p.attempt_id::text,'assignmentGeneration',d.assignment_generation)
 AND s.body @> jsonb_build_object('format','M02_SUPERVISOR_RUN_V1','projectId',p.project_id,
  'dispatchId',p.dispatch_id::text,'runId',s.run_id::text,'attemptId',p.attempt_id::text,
  'assignmentGeneration',d.assignment_generation,'workerIdentity',d.body->'workerIdentity','hostBootId',d.body->'hostBootId')
 AND b.kind='CHILD_BOUND' AND i.kind='ISOLATED'
 AND b.body @> jsonb_build_object('format','M02_SUPERVISOR_RECEIPT_V1','projectId',p.project_id,
  'dispatchId',p.dispatch_id::text,'attemptId',p.attempt_id::text,'assignmentGeneration',d.assignment_generation,'kind','CHILD_BOUND')
 AND i.body @> jsonb_build_object('format','M02_SUPERVISOR_RECEIPT_V1','projectId',p.project_id,
  'dispatchId',p.dispatch_id::text,'attemptId',p.attempt_id::text,'assignmentGeneration',d.assignment_generation,'kind','ISOLATED')
 AND b.body->'evidence' ?& ARRAY['pid','startTicks','processGroupId','sessionId','pidNamespace','networkNamespace']
 AND jsonb_typeof(b.body->'evidence'->'pid')='number'
 AND jsonb_typeof(b.body->'evidence'->'startTicks')='number'
 AND b.body->'evidence'->>'pid' ~ '^[1-9][0-9]{0,18}$'
 AND b.body->'evidence'->>'startTicks' ~ '^[1-9][0-9]{0,18}$'
 AND b.body->'evidence'->'pid'<=to_jsonb(9223372036854775807::bigint)
 AND b.body->'evidence'->'startTicks'<=to_jsonb(9223372036854775807::bigint)
 AND jsonb_typeof(b.body->'evidence'->'pidNamespace')='string'
 AND jsonb_typeof(b.body->'evidence'->'networkNamespace')='string'
 AND COALESCE(b.body->'evidence'->>'pidNamespace','')<>''
 AND COALESCE(b.body->'evidence'->>'networkNamespace','')<>''
 AND b.body->'evidence'->'pid'=b.body->'evidence'->'processGroupId'
 AND b.body->'evidence'->'pid'=b.body->'evidence'->'sessionId'
 AND i.body->'evidence'->'isolated'='true'::jsonb AND i.body->'evidence'->'identity'=b.body->'evidence'
 AND i.body->'evidence'->>'proof' IN ('LINUX_PROCESS_GROUP_EMPTY','CHANGED_HOST_BOOT')
 AND p.body->'observation' @> jsonb_build_object('format','M02_PHYSICAL_STOP_OBSERVATION_V1',
  'isolated',true,'identity',b.body->'evidence','installationId',s.body->'composition'->'storageRootId')
 AND (NOT (i.body->'evidence' ? 'physicalStopObservation')
  OR p.body->'observation'=i.body->'evidence'->'physicalStopObservation')
 AND COALESCE(s.body->'composition'->>'storageRootId','')<>''
 AND ((p.body->'observation'->>'proof'='LINUX_PROCESS_GROUP_EMPTY'
   AND p.body->'observation'->>'hostBootId'=s.body->>'hostBootId'
   AND (s.body->>'hostIdentity' IS NULL OR p.body->'observation'->>'hostIdentity'=s.body->>'hostIdentity'))
  OR (p.body->'observation'->>'proof'='CHANGED_HOST_BOOT'
   AND COALESCE(s.body->>'hostIdentity','')<>''
   AND p.body->'observation'->>'hostIdentity'=s.body->>'hostIdentity'
   AND COALESCE(p.body->'observation'->>'hostBootId','')<>''
   AND p.body->'observation'->>'hostBootId'<>s.body->>'hostBootId'))
 );
$$;
REVOKE ALL ON FUNCTION m02_http_physical_stop_valid(text,uuid) FROM PUBLIC;
-- Respect already configured worker default privileges on upgrade. Fresh
-- installations receive the same rights from 999_grants.sh after migrations.
DO $$ DECLARE worker_role record; BEGIN
 FOR worker_role IN SELECT grantee FROM information_schema.role_table_grants
  WHERE table_schema='public' AND table_name='m02_http_resource_events' AND privilege_type='INSERT'
   AND grantee<>current_user AND grantee<>'PUBLIC' LOOP
  EXECUTE format('GRANT SELECT,INSERT ON m02_http_physical_stops TO %I',worker_role.grantee);
  EXECUTE format('GRANT SELECT,INSERT,DELETE ON m02_http_physical_stop_pending TO %I',worker_role.grantee);
  EXECUTE format('GRANT EXECUTE ON FUNCTION m02_http_physical_stop_valid(text,uuid) TO %I',worker_role.grantee);
 END LOOP;
END $$;
INSERT INTO schema_versions(version,description) VALUES(27,'M02 exact physical-stop closure independent of unknown consumption');
COMMIT;
