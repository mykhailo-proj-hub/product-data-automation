BEGIN;
ALTER TABLE m01_workflow_heads ADD COLUMN mark_revision bigint NOT NULL DEFAULT 0 CHECK(mark_revision>=0);
CREATE TABLE m01_mark_descriptors (
 project_id text NOT NULL, descriptor_id text NOT NULL,
 descriptor_sha256 text NOT NULL CHECK(descriptor_sha256 ~ '^[0-9a-f]{64}$'),
 payload jsonb NOT NULL CHECK(jsonb_typeof(payload)='object'),
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(project_id,descriptor_id), UNIQUE(project_id,descriptor_sha256),
 FOREIGN KEY(project_id) REFERENCES m01_workflow_heads(project_id)
);
CREATE TABLE m01_mark_plans (
 project_id text NOT NULL, plan_id text NOT NULL, workflow_revision bigint NOT NULL,
 snapshot_id text NOT NULL, source_descriptor_id text NOT NULL,
 plan_sha256 text NOT NULL CHECK(plan_sha256 ~ '^[0-9a-f]{64}$'),
 goal_sha256 text NOT NULL CHECK(goal_sha256 ~ '^[0-9a-f]{64}$'), restore_generation text NOT NULL,
 payload jsonb NOT NULL CHECK(jsonb_typeof(payload)='object'), created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(project_id,plan_id), UNIQUE(project_id,plan_sha256),
 FOREIGN KEY(project_id,workflow_revision) REFERENCES m01_workflow_versions(project_id,revision),
 FOREIGN KEY(project_id,source_descriptor_id) REFERENCES m01_mark_descriptors(project_id,descriptor_id),
 FOREIGN KEY(project_id,snapshot_id) REFERENCES m01_intake_snapshots(project_id,snapshot_id)
);
CREATE TABLE m01_mark_operations (
 project_id text NOT NULL, operation_id text NOT NULL, plan_id text NOT NULL,
 operation_sha256 text NOT NULL CHECK(operation_sha256 ~ '^[0-9a-f]{64}$'),
 provider_id text NOT NULL, capability_id text NOT NULL, restore_generation text NOT NULL,
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(project_id,operation_id), UNIQUE(project_id,plan_id),
 FOREIGN KEY(project_id,plan_id) REFERENCES m01_mark_plans(project_id,plan_id)
);
CREATE TABLE m01_mark_events (
 project_id text NOT NULL, operation_id text NOT NULL, sequence bigint NOT NULL CHECK(sequence>0),
 state text NOT NULL CHECK(state IN ('PLANNED','SENT','UNKNOWN','VERIFIED','STALE')),
 event_sha256 text NOT NULL CHECK(event_sha256 ~ '^[0-9a-f]{64}$'),
 evidence_writer text NOT NULL,
 payload jsonb NOT NULL CHECK(jsonb_typeof(payload)='object'), created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(project_id,operation_id,sequence),
 FOREIGN KEY(project_id,operation_id) REFERENCES m01_mark_operations(project_id,operation_id)
);
CREATE TABLE m01_mark_operation_heads (
 project_id text NOT NULL, operation_id text NOT NULL, event_sequence bigint NOT NULL,
 state text NOT NULL CHECK(state IN ('PLANNED','SENT','UNKNOWN','VERIFIED','STALE')),
 lease_token text, lease_expires_at timestamptz,
 PRIMARY KEY(project_id,operation_id),
 FOREIGN KEY(project_id,operation_id,event_sequence) REFERENCES m01_mark_events(project_id,operation_id,sequence),
 CHECK ((state='SENT' AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL) OR state<>'SENT')
);
CREATE TABLE m01_mark_receipts (
 project_id text NOT NULL, receipt_id text NOT NULL, operation_id text NOT NULL,
 verified_event_sequence bigint NOT NULL, receipt_sha256 text NOT NULL CHECK(receipt_sha256 ~ '^[0-9a-f]{64}$'),
 evidence_writer text NOT NULL,
 payload jsonb NOT NULL CHECK(jsonb_typeof(payload)='object'), created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(project_id,receipt_id), UNIQUE(project_id,operation_id),
 FOREIGN KEY(project_id,operation_id,verified_event_sequence) REFERENCES m01_mark_events(project_id,operation_id,sequence)
);
CREATE TABLE m01_mark_bindings (
 project_id text NOT NULL, binding_id text NOT NULL, workflow_revision bigint NOT NULL,
 goals_sha256 text NOT NULL CHECK(goals_sha256 ~ '^[0-9a-f]{64}$'),
 receipts_sha256 text NOT NULL CHECK(receipts_sha256 ~ '^[0-9a-f]{64}$'),
 binding_sha256 text NOT NULL CHECK(binding_sha256 ~ '^[0-9a-f]{64}$'),
 payload jsonb NOT NULL CHECK(jsonb_typeof(payload)='object'), created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(project_id,binding_id), UNIQUE(project_id,binding_sha256),
 FOREIGN KEY(project_id,workflow_revision) REFERENCES m01_workflow_versions(project_id,revision)
);
-- A physical target is globally serialized, including across project boundaries.
-- UNKNOWN and VERIFIED retain their claim; only terminal proof releases it.
CREATE TABLE m01_mark_target_claims (
 provider_id text NOT NULL, spreadsheet_id text NOT NULL, sheet_id bigint NOT NULL,
 source_row bigint NOT NULL CHECK(source_row>0), column_index integer NOT NULL CHECK(column_index>0),
 project_id text NOT NULL, operation_id text NOT NULL,
 PRIMARY KEY(provider_id,spreadsheet_id,sheet_id,source_row,column_index),
 FOREIGN KEY(project_id,operation_id) REFERENCES m01_mark_operations(project_id,operation_id)
);
-- This is an invoker-rights predicate, never SECURITY DEFINER. Broad worker
-- table/function grants do not confer the installation owner's verification
-- authority. Production has no separate verifier configured at this stage.
CREATE FUNCTION m01_mark_is_evidence_writer() RETURNS boolean LANGUAGE sql STABLE
 SET search_path=pg_catalog,public,pg_temp AS $$
 SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname=current_user AND rolsuper)
 OR current_user::regrole::oid=(SELECT relowner FROM pg_class WHERE oid='public.m01_mark_events'::regclass);
$$;
CREATE FUNCTION validate_m01_mark_event() RETURNS trigger LANGUAGE plpgsql
 SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE previous m01_mark_operation_heads%ROWTYPE;
        operation m01_mark_operations%ROWTYPE;
        plan jsonb;
        proof jsonb;
        expected_cells jsonb;
BEGIN
 SELECT * INTO operation FROM m01_mark_operations
  WHERE project_id=NEW.project_id AND operation_id=NEW.operation_id;
 SELECT * INTO previous FROM m01_mark_operation_heads
  WHERE project_id=NEW.project_id AND operation_id=NEW.operation_id FOR UPDATE;
 IF NEW.payload->>'state' IS DISTINCT FROM NEW.state
  OR NEW.payload->>'sequence' IS DISTINCT FROM NEW.sequence::text
  OR NEW.payload->>'operationId' IS DISTINCT FROM NEW.operation_id
 THEN RAISE EXCEPTION 'Mark event payload does not match identity'; END IF;
 IF previous.operation_id IS NULL THEN
  IF NEW.sequence<>1 OR NEW.state<>'PLANNED'
  THEN RAISE EXCEPTION 'First mark event must be PLANNED'; END IF;
 ELSE
  IF NEW.sequence<>previous.event_sequence+1 OR NOT (
    (previous.state='PLANNED' AND NEW.state IN ('SENT','STALE')) OR
    (previous.state='SENT' AND NEW.state IN ('UNKNOWN','VERIFIED','STALE')) OR
    (previous.state='UNKNOWN' AND NEW.state IN ('VERIFIED','STALE')) OR
    (previous.state='VERIFIED' AND NEW.state='STALE'))
  THEN RAISE EXCEPTION 'Invalid mark event transition'; END IF;
  IF NEW.payload->>'previousState' IS DISTINCT FROM previous.state
  THEN RAISE EXCEPTION 'Mark previous state does not match locked head'; END IF;
 END IF;
 IF NEW.state='VERIFIED' THEN
  IF NOT m01_mark_is_evidence_writer()
  THEN RAISE EXCEPTION 'Verified mark evidence requires installation verifier authority' USING ERRCODE='42501'; END IF;
  SELECT payload INTO plan FROM m01_mark_plans
   WHERE project_id=NEW.project_id AND plan_id=operation.plan_id;
  proof:=NEW.payload->'evidence';
  SELECT jsonb_agg(CASE WHEN (entry.value->>'columnIndex')::integer=(plan->>'columnIndex')::integer
      THEN jsonb_set(entry.value,'{cell}',plan->'postimage') ELSE entry.value END ORDER BY entry.ordinality)
    INTO expected_cells FROM jsonb_array_elements(plan->'preimageRow'->'cells') WITH ORDINALITY AS entry(value,ordinality);
  IF proof->>'format' IS DISTINCT FROM 'M01_VERIFIED_MARK_EVIDENCE_V1'
   OR proof->>'planHash' IS DISTINCT FROM plan->>'planHash'
   OR proof->'capability'->>'providerId' IS DISTINCT FROM operation.provider_id
   OR proof->'capability'->>'capabilityId' IS DISTINCT FROM operation.capability_id
   OR COALESCE(proof->'capability'->>'implementationId','')=''
   OR COALESCE(proof->'capability'->>'configurationHash','')=''
   OR COALESCE(proof->'capability'->>'testAttestationId','')=''
   OR NOT COALESCE(proof->'capability'->'guarantees' @> '["atomicSourceCAS","narrowTypedPatch","stableOperationLookup","coherentReadback","authorizationValidation","externalRestoreFence"]'::jsonb,false)
   OR proof->'commit'->>'state' IS DISTINCT FROM 'COMMITTED'
   OR proof->'commit'->>'operationKey' IS DISTINCT FROM NEW.operation_id
   OR proof->'commit'->>'planHash' IS DISTINCT FROM plan->>'planHash'
   OR proof->'commit'->>'providerId' IS DISTINCT FROM operation.provider_id
   OR proof->'commit'->>'capabilityId' IS DISTINCT FROM operation.capability_id
   OR proof->'commit'->'executionFence'->>'leaseToken' IS DISTINCT FROM previous.lease_token
   OR proof->'commit'->'executionFence'->>'operationId' IS DISTINCT FROM NEW.operation_id
   OR proof->'commit'->'executionFence'->>'providerId' IS DISTINCT FROM operation.provider_id
   OR proof->'commit'->'executionFence'->>'restoreGeneration' IS DISTINCT FROM operation.restore_generation
   OR proof->'readback'->'executionFence' IS DISTINCT FROM proof->'commit'->'executionFence'
   OR proof->'readback'->'revision' IS NULL
   OR proof->'readback'->'revision' IS DISTINCT FROM proof->'commit'->'commitRevision'
   OR proof->'readback'->>'operationKey' IS DISTINCT FROM NEW.operation_id
   OR proof->'readback'->>'planHash' IS DISTINCT FROM plan->>'planHash'
   OR proof->'readback'->>'providerId' IS DISTINCT FROM operation.provider_id
   OR proof->'readback'->>'capabilityId' IS DISTINCT FROM operation.capability_id
   OR proof->'readback'->'predicateHash' IS DISTINCT FROM proof->'commit'->'predicateHash'
   OR proof->'readback'->'source' IS DISTINCT FROM plan->'source'
   OR proof->'readback'->'structureSignature' IS DISTINCT FROM plan->'structureSignature'
   OR proof->'readback'->'row'->'rowId' IS DISTINCT FROM plan->'preimageRow'->'rowId'
   OR proof->'readback'->'row'->'sourceRow' IS DISTINCT FROM plan->'preimageRow'->'sourceRow'
   OR proof->'readback'->'row'->'cells' IS DISTINCT FROM expected_cells
  THEN RAISE EXCEPTION 'Incomplete or inconsistent verified mark proof'; END IF;
 END IF;
 NEW.evidence_writer:=current_user;
 RETURN NEW;
END;
$$;
CREATE TRIGGER m01_mark_event_authority BEFORE INSERT ON m01_mark_events
 FOR EACH ROW EXECUTE FUNCTION validate_m01_mark_event();
CREATE FUNCTION validate_m01_mark_head() RETURNS trigger LANGUAGE plpgsql
 SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
 IF NEW.state='VERIFIED' AND NOT m01_mark_is_evidence_writer()
 THEN RAISE EXCEPTION 'Verified mark head requires installation verifier authority' USING ERRCODE='42501'; END IF;
 IF NOT EXISTS(SELECT 1 FROM m01_mark_events WHERE project_id=NEW.project_id
   AND operation_id=NEW.operation_id AND sequence=NEW.event_sequence AND state=NEW.state)
 THEN RAISE EXCEPTION 'Mark head must reference its exact event state'; END IF;
 IF TG_OP='INSERT' AND (NEW.event_sequence<>1 OR NEW.state<>'PLANNED')
 THEN RAISE EXCEPTION 'Mark head must begin PLANNED'; END IF;
 IF TG_OP='UPDATE' AND (NEW.project_id IS DISTINCT FROM OLD.project_id
   OR NEW.operation_id IS DISTINCT FROM OLD.operation_id OR NEW.event_sequence<>OLD.event_sequence+1)
 THEN RAISE EXCEPTION 'Mark head must advance exactly one immutable event'; END IF;
 RETURN NEW;
END;
$$;
CREATE TRIGGER m01_mark_head_authority BEFORE INSERT OR UPDATE ON m01_mark_operation_heads
 FOR EACH ROW EXECUTE FUNCTION validate_m01_mark_head();
CREATE FUNCTION validate_m01_mark_receipt() RETURNS trigger LANGUAGE plpgsql
 SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
 IF NOT m01_mark_is_evidence_writer()
 THEN RAISE EXCEPTION 'Mark receipt requires installation verifier authority' USING ERRCODE='42501'; END IF;
 IF NOT EXISTS (SELECT 1 FROM m01_mark_events WHERE project_id=NEW.project_id
   AND operation_id=NEW.operation_id AND sequence=NEW.verified_event_sequence AND state='VERIFIED'
   AND payload->'evidence'=NEW.payload->'evidence'
   AND payload->'evidence'->>'planHash'=NEW.payload->>'planHash')
 THEN RAISE EXCEPTION 'Mark receipt requires VERIFIED event'; END IF;
 NEW.evidence_writer:=current_user;
 RETURN NEW;
END;
$$;
CREATE TRIGGER m01_mark_receipt_verified BEFORE INSERT ON m01_mark_receipts
 FOR EACH ROW EXECUTE FUNCTION validate_m01_mark_receipt();
-- Revocation retains the physical claim. Only an internal verifier may move
-- that same row atomically to a new plan; ordinary broad DML cannot open a gap.
CREATE FUNCTION validate_m01_mark_target_change() RETURNS trigger LANGUAGE plpgsql
 SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE previous_state text;
BEGIN
 IF NOT m01_mark_is_evidence_writer()
 THEN RAISE EXCEPTION 'Target claim mutation requires installation verifier authority' USING ERRCODE='42501'; END IF;
 SELECT state INTO previous_state FROM m01_mark_operation_heads
  WHERE project_id=OLD.project_id AND operation_id=OLD.operation_id;
 IF TG_OP='DELETE' THEN
  IF previous_state IS DISTINCT FROM 'STALE'
  THEN RAISE EXCEPTION 'Uncertain or active mark target cannot be released'; END IF;
  RETURN OLD;
 END IF;
 IF NEW.provider_id IS DISTINCT FROM OLD.provider_id OR NEW.spreadsheet_id IS DISTINCT FROM OLD.spreadsheet_id
  OR NEW.sheet_id IS DISTINCT FROM OLD.sheet_id OR NEW.source_row IS DISTINCT FROM OLD.source_row
  OR NEW.column_index IS DISTINCT FROM OLD.column_index OR NEW.project_id IS DISTINCT FROM OLD.project_id
 THEN RAISE EXCEPTION 'Target claim cannot move to another source or authority'; END IF;
 IF previous_state NOT IN ('VERIFIED','STALE') OR NOT EXISTS(
   SELECT 1 FROM m01_mark_receipts r JOIN m01_mark_events e
    ON e.project_id=r.project_id AND e.operation_id=r.operation_id AND e.sequence=r.verified_event_sequence
   WHERE r.project_id=OLD.project_id AND r.operation_id=OLD.operation_id AND e.state='VERIFIED')
  OR NOT EXISTS(SELECT 1 FROM m01_mark_operation_heads WHERE project_id=NEW.project_id
    AND operation_id=NEW.operation_id AND state='PLANNED')
 THEN RAISE EXCEPTION 'Target transfer needs a proven terminal predecessor and a fresh planned operation'; END IF;
 RETURN NEW;
END;
$$;
CREATE TRIGGER m01_mark_target_authority BEFORE UPDATE OR DELETE ON m01_mark_target_claims
 FOR EACH ROW EXECUTE FUNCTION validate_m01_mark_target_change();
CREATE TRIGGER m01_mark_plans_immutable BEFORE UPDATE OR DELETE ON m01_mark_plans
 FOR EACH ROW EXECUTE FUNCTION guard_m01_workflow_immutable();
CREATE TRIGGER m01_mark_descriptors_immutable BEFORE UPDATE OR DELETE ON m01_mark_descriptors
 FOR EACH ROW EXECUTE FUNCTION guard_m01_workflow_immutable();
CREATE TRIGGER m01_mark_operations_immutable BEFORE UPDATE OR DELETE ON m01_mark_operations
 FOR EACH ROW EXECUTE FUNCTION guard_m01_workflow_immutable();
CREATE TRIGGER m01_mark_events_immutable BEFORE UPDATE OR DELETE ON m01_mark_events
 FOR EACH ROW EXECUTE FUNCTION guard_m01_workflow_immutable();
CREATE TRIGGER m01_mark_receipts_immutable BEFORE UPDATE OR DELETE ON m01_mark_receipts
 FOR EACH ROW EXECUTE FUNCTION guard_m01_workflow_immutable();
CREATE TRIGGER m01_mark_bindings_immutable BEFORE UPDATE OR DELETE ON m01_mark_bindings
 FOR EACH ROW EXECUTE FUNCTION guard_m01_workflow_immutable();
INSERT INTO schema_versions(version,description)
 VALUES(19,'M01 conditional Comment plans, durable uncertain operations, receipts and dependency bindings');
COMMIT;
