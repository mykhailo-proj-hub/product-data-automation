BEGIN;
-- One queue, with an immutable typed index over the two executable subtypes.
LOCK TABLE m02_http_dispatches,m02_supervisor_runs,m02_supervisor_receipts IN SHARE ROW EXCLUSIVE MODE;
CREATE FUNCTION m02_document_identity(value jsonb, expected jsonb) RETURNS boolean
LANGUAGE plpgsql IMMUTABLE STRICT AS $$
DECLARE item record;
BEGIN
 FOR item IN SELECT key,val FROM jsonb_each(expected) AS e(key,val) LOOP
  IF (value->item.key)::text IS DISTINCT FROM item.val::text THEN RETURN false; END IF;
 END LOOP;
 RETURN true;
END $$;
CREATE TABLE m02_execution_dispatches (
 project_id text NOT NULL,dispatch_id uuid NOT NULL,kind text NOT NULL CHECK(kind IN ('HTTP','DOCUMENT')),
 request_id uuid NOT NULL,request_version bigint NOT NULL,work_id text NOT NULL,
 attempt_id uuid NOT NULL,reservation_id uuid NOT NULL,assignment_generation bigint NOT NULL CHECK(assignment_generation>0),
 dispatch_sha256 text NOT NULL CHECK(dispatch_sha256 ~ '^[0-9a-f]{64}$'),
 PRIMARY KEY(project_id,dispatch_id),UNIQUE(project_id,attempt_id),UNIQUE(project_id,reservation_id),
 UNIQUE(project_id,request_id,request_version,work_id,dispatch_id),
 FOREIGN KEY(project_id,request_id,request_version,work_id) REFERENCES m02_work_items(project_id,request_id,request_version,work_id)
);
DO $$ BEGIN
 IF EXISTS(SELECT 1 FROM m02_http_dispatches d WHERE m02_http_json_sha256(d.body)<>d.body_sha256 OR NOT
  m02_document_identity(d.body,jsonb_build_object('projectId',d.project_id,'dispatchId',d.dispatch_id::text,
  'requestId',d.request_id::text,'requestVersion',d.request_version,'workId',d.work_id,'attemptId',d.attempt_id::text,
  'reservationId',d.reservation_id::text,'assignmentGeneration',d.assignment_generation))) THEN
  RAISE EXCEPTION 'Corrupt historical HTTP dispatch; registry backfill refused'; END IF;
END $$;
INSERT INTO m02_execution_dispatches SELECT project_id,dispatch_id,'HTTP',request_id,request_version,work_id,
 attempt_id,reservation_id,assignment_generation,body_sha256 FROM m02_http_dispatches;
ALTER TABLE m02_supervisor_runs DROP CONSTRAINT m02_supervisor_runs_project_id_dispatch_id_fkey;
ALTER TABLE m02_supervisor_receipts DROP CONSTRAINT m02_supervisor_receipts_project_id_dispatch_id_fkey;
ALTER TABLE m02_supervisor_runs ADD FOREIGN KEY(project_id,dispatch_id) REFERENCES m02_execution_dispatches(project_id,dispatch_id);
ALTER TABLE m02_supervisor_receipts ADD FOREIGN KEY(project_id,dispatch_id) REFERENCES m02_execution_dispatches(project_id,dispatch_id);
ALTER TABLE m02_supervisor_runs ADD UNIQUE(project_id,dispatch_id,run_id);
ALTER TABLE m02_supervisor_runs DROP CONSTRAINT m02_supervisor_runs_body_check;
ALTER TABLE m02_supervisor_runs ADD CHECK((body->>'format' IN ('M02_SUPERVISOR_RUN_V1','M02_SUPERVISOR_DOCUMENT_RUN_V1')) IS TRUE);

CREATE TABLE m02_document_compositions (
 project_id text NOT NULL,composition_sha256 text NOT NULL,body jsonb NOT NULL,body_sha256 text NOT NULL,
 PRIMARY KEY(project_id,composition_sha256),CHECK(composition_sha256=body_sha256),CHECK(m02_http_json_sha256(body)=body_sha256)
);
CREATE TABLE m02_document_input_verifications (
 project_id text NOT NULL,verification_id text NOT NULL,capture_id uuid NOT NULL,body jsonb NOT NULL,body_sha256 text NOT NULL,
 PRIMARY KEY(project_id,verification_id),FOREIGN KEY(project_id,capture_id) REFERENCES m02_http_captures(project_id,capture_id),
 CHECK(verification_id=body_sha256),CHECK(m02_http_json_sha256(body)=body_sha256),
 CHECK(m02_document_identity(body,jsonb_build_object('format','M02_DOCUMENT_INPUT_VERIFICATION_V1','projectId',project_id)))
);
CREATE TABLE m02_document_inputs (
 project_id text NOT NULL,input_id text NOT NULL,request_id uuid NOT NULL,request_version bigint NOT NULL,
 source_work_id text NOT NULL,capture_id uuid NOT NULL,material_use_id text,verification_id text NOT NULL,
 body jsonb NOT NULL,body_sha256 text NOT NULL,PRIMARY KEY(project_id,input_id),
 UNIQUE(project_id,request_id,request_version,source_work_id,input_id),
 FOREIGN KEY(project_id,request_id,request_version,source_work_id) REFERENCES m02_work_items(project_id,request_id,request_version,work_id),
 FOREIGN KEY(project_id,capture_id) REFERENCES m02_http_captures(project_id,capture_id),
 FOREIGN KEY(project_id,verification_id) REFERENCES m02_document_input_verifications(project_id,verification_id),
 FOREIGN KEY(project_id,request_id,request_version,material_use_id) REFERENCES m02_material_uses(project_id,request_id,request_version,use_id),
 CHECK(m02_http_json_sha256(body)=body_sha256),CHECK(m02_document_identity(body,jsonb_build_object(
 'format','M02_DOCUMENT_INPUT_V1','projectId',project_id,'inputId',input_id,'requestId',request_id::text,
 'requestVersion',request_version,'sourceWorkId',source_work_id,'verificationId',verification_id)))
);
CREATE TABLE m02_document_authorities (
 project_id text NOT NULL,authority_id text NOT NULL,input_id text NOT NULL,composition_sha256 text NOT NULL,
 body jsonb NOT NULL,body_sha256 text NOT NULL,PRIMARY KEY(project_id,authority_id),
 FOREIGN KEY(project_id,input_id) REFERENCES m02_document_inputs(project_id,input_id),
 FOREIGN KEY(project_id,composition_sha256) REFERENCES m02_document_compositions(project_id,composition_sha256),
 CHECK(authority_id=body_sha256),CHECK(m02_http_json_sha256(body)=body_sha256),
 CHECK(m02_document_identity(body,jsonb_build_object('format','M02_DOCUMENT_AUTHORITY_V1','projectId',project_id)))
);
CREATE TABLE m02_document_page_plans (
 project_id text NOT NULL,page_plan_id text NOT NULL,input_id text NOT NULL,inventory_checkpoint_id text NOT NULL,
 body jsonb NOT NULL,body_sha256 text NOT NULL,PRIMARY KEY(project_id,page_plan_id),
 FOREIGN KEY(project_id,input_id) REFERENCES m02_document_inputs(project_id,input_id),
 CHECK(page_plan_id=body_sha256),CHECK(m02_http_json_sha256(body)=body_sha256),
 CHECK(m02_document_identity(body,jsonb_build_object('inputId',input_id,'inventoryCheckpointId',inventory_checkpoint_id))),
 CHECK((body->>'format' IN ('M02_DOCUMENT_PAGE_SELECTION_V1','M02_DOCUMENT_PAGE_SELECTION_V2')) IS TRUE)
);
CREATE TABLE m02_document_work_contexts (
 project_id text NOT NULL,request_id uuid NOT NULL,request_version bigint NOT NULL,work_id text NOT NULL,
 input_id text NOT NULL,inventory_checkpoint_id text,page_plan_id text,operation text NOT NULL,
 physical_page bigint,route text,body jsonb NOT NULL,body_sha256 text NOT NULL,
 PRIMARY KEY(project_id,request_id,request_version,work_id),
 FOREIGN KEY(project_id,request_id,request_version,work_id) REFERENCES m02_work_items(project_id,request_id,request_version,work_id),
 FOREIGN KEY(project_id,input_id) REFERENCES m02_document_inputs(project_id,input_id),
 FOREIGN KEY(project_id,page_plan_id) REFERENCES m02_document_page_plans(project_id,page_plan_id),
 CHECK((operation='DOCUMENT_INVENTORY' AND physical_page IS NULL AND route IS NULL AND inventory_checkpoint_id IS NULL AND page_plan_id IS NULL)
 OR(operation='DOCUMENT_PAGE' AND physical_page>0 AND route IN ('NATIVE','LAYOUT') AND inventory_checkpoint_id IS NOT NULL AND page_plan_id IS NOT NULL)),
 CHECK(m02_http_json_sha256(body)=body_sha256),CHECK(m02_document_identity(body,jsonb_build_object(
 'format','M02_DOCUMENT_WORK_CONTEXT_V1','projectId',project_id,'requestId',request_id::text,'requestVersion',request_version,
 'workId',work_id,'inputId',input_id,'operation',operation,'physicalPage',physical_page,'route',route,
 'inventoryCheckpointId',inventory_checkpoint_id,'pagePlanId',page_plan_id)))
);
CREATE TABLE m02_document_dispatches (
 project_id text NOT NULL,dispatch_id uuid NOT NULL,request_id uuid NOT NULL,request_version bigint NOT NULL,work_id text NOT NULL,
 attempt_id uuid NOT NULL,reservation_id uuid NOT NULL,assignment_generation bigint NOT NULL,authority_id text NOT NULL,
 job_sha256 text NOT NULL,body jsonb NOT NULL,body_sha256 text NOT NULL,PRIMARY KEY(project_id,dispatch_id),
 UNIQUE(project_id,attempt_id),UNIQUE(project_id,reservation_id),UNIQUE(project_id,request_id,request_version,work_id,dispatch_id),
 FOREIGN KEY(project_id,dispatch_id) REFERENCES m02_execution_dispatches(project_id,dispatch_id) DEFERRABLE INITIALLY DEFERRED,
 FOREIGN KEY(project_id,request_id,request_version,work_id) REFERENCES m02_document_work_contexts(project_id,request_id,request_version,work_id),
 FOREIGN KEY(project_id,authority_id) REFERENCES m02_document_authorities(project_id,authority_id),
 FOREIGN KEY(project_id,reservation_id) REFERENCES m02_document_resource_reservations(project_id,reservation_id),
 CHECK(m02_http_json_sha256(body)=body_sha256),CHECK(m02_document_identity(body,jsonb_build_object(
 'format','M02_DOCUMENT_DISPATCH_V1','kind','DOCUMENT','projectId',project_id,'dispatchId',dispatch_id::text,
 'requestId',request_id::text,'requestVersion',request_version,'workId',work_id,'attemptId',attempt_id::text,
 'reservationId',reservation_id::text,'assignmentGeneration',assignment_generation,'jobSha256',job_sha256))),
 CHECK(m02_http_json_sha256(body->'job')=job_sha256)
);
CREATE TABLE m02_document_broker_installations (
 installation_id uuid PRIMARY KEY,broker_id uuid NOT NULL,parent_id uuid NOT NULL,storage_root_id text NOT NULL,
 daemon_id text NOT NULL,policy_sha256 text NOT NULL,host_manifest_sha256 text NOT NULL,receipt_key_id text NOT NULL,
 journal_generation text NOT NULL,body jsonb NOT NULL,body_sha256 text NOT NULL,
 CHECK(m02_http_json_sha256(body)=body_sha256),CHECK(m02_document_identity(body,jsonb_build_object(
 'format','M02_DOCUMENT_BROKER_INSTALLATION_V1','installationId',installation_id::text,'brokerId',broker_id::text,
 'parentId',parent_id::text,'storageRootId',storage_root_id,'daemonId',daemon_id,'policySha256',policy_sha256,
 'hostManifestSha256',host_manifest_sha256,'receiptKeyId',receipt_key_id,'journalGeneration',journal_generation)))
);
CREATE TABLE m02_document_broker_commands (
 installation_id uuid NOT NULL,command_id uuid NOT NULL,project_id text NOT NULL,dispatch_id uuid NOT NULL,run_id uuid NOT NULL,
 verb text NOT NULL CHECK(verb IN ('PREPARE','UPLOAD_CHUNK','SEAL_INPUT','RELEASE','STATUS','STOP','ACK_RETAINED')),
 request_sha256 text NOT NULL,private_request_ref jsonb NOT NULL,body jsonb NOT NULL,body_sha256 text NOT NULL,
 PRIMARY KEY(installation_id,command_id),UNIQUE(installation_id,command_id,project_id,dispatch_id,run_id),
 FOREIGN KEY(installation_id) REFERENCES m02_document_broker_installations(installation_id),
 FOREIGN KEY(project_id,dispatch_id) REFERENCES m02_document_dispatches(project_id,dispatch_id),
 FOREIGN KEY(project_id,dispatch_id,run_id) REFERENCES m02_supervisor_runs(project_id,dispatch_id,run_id),
 CHECK(m02_http_json_sha256(body)=body_sha256),CHECK(m02_document_identity(body,jsonb_build_object(
 'format','M02_DOCUMENT_BROKER_COMMAND_V1','installationId',installation_id::text,'commandId',command_id::text,
 'projectId',project_id,'dispatchId',dispatch_id::text,'runId',run_id::text,'verb',verb,'requestSha256',request_sha256,
 'privateRequestRef',private_request_ref)))
);
CREATE TABLE m02_document_broker_receipts (
 installation_id uuid NOT NULL,journal_sequence bigint NOT NULL CHECK(journal_sequence>0),command_id uuid NOT NULL,
 project_id text NOT NULL,dispatch_id uuid NOT NULL,run_id uuid NOT NULL,receipt_sha256 text NOT NULL,previous_sha256 text NOT NULL,
 private_receipt_ref jsonb NOT NULL,body jsonb NOT NULL,body_sha256 text NOT NULL,
 PRIMARY KEY(installation_id,journal_sequence),UNIQUE(installation_id,command_id),UNIQUE(installation_id,receipt_sha256),
 UNIQUE(installation_id,receipt_sha256,project_id,dispatch_id,run_id),
 FOREIGN KEY(installation_id,command_id,project_id,dispatch_id,run_id)
 REFERENCES m02_document_broker_commands(installation_id,command_id,project_id,dispatch_id,run_id),
 CHECK(m02_http_json_sha256(body)=body_sha256),CHECK(m02_document_identity(body,jsonb_build_object(
 'format','M02_DOCUMENT_BROKER_RECEIPT_V1','installationId',installation_id::text,'journalSequence',journal_sequence,
 'commandId',command_id::text,'projectId',project_id,'dispatchId',dispatch_id::text,'runId',run_id::text,
 'receiptSha256',receipt_sha256,'previousSha256',previous_sha256,'privateReceiptRef',private_receipt_ref)))
);
CREATE TABLE m02_document_broker_heads (
 installation_id uuid PRIMARY KEY,journal_sequence bigint NOT NULL,receipt_sha256 text NOT NULL,
 FOREIGN KEY(installation_id,journal_sequence) REFERENCES m02_document_broker_receipts(installation_id,journal_sequence),
 FOREIGN KEY(installation_id,receipt_sha256) REFERENCES m02_document_broker_receipts(installation_id,receipt_sha256)
);
CREATE TABLE m02_document_completions (
 project_id text NOT NULL,dispatch_id uuid NOT NULL,completion_sha256 text NOT NULL,run_id uuid NOT NULL,
 installation_id uuid NOT NULL,broker_receipt_sha256 text NOT NULL,result_sha256 text,completion_blob_ref jsonb NOT NULL,
 body jsonb NOT NULL,body_sha256 text NOT NULL,canonical_body text NOT NULL,canonical_result text,
 PRIMARY KEY(project_id,dispatch_id,completion_sha256),
 UNIQUE(project_id,dispatch_id,completion_sha256,result_sha256),
 FOREIGN KEY(project_id,dispatch_id) REFERENCES m02_document_dispatches(project_id,dispatch_id),
 FOREIGN KEY(project_id,dispatch_id,run_id) REFERENCES m02_supervisor_runs(project_id,dispatch_id,run_id),
 FOREIGN KEY(installation_id,broker_receipt_sha256,project_id,dispatch_id,run_id)
 REFERENCES m02_document_broker_receipts(installation_id,receipt_sha256,project_id,dispatch_id,run_id),
 -- Native geometry preserves Python's exact canonical UTF8 number encoding,
 -- including fractional/scientific/negative values. HTTP's integer-only
 -- canonical function remains unchanged. Parent reopens these original bytes.
 CHECK(encode(sha256(convert_to(canonical_body,'UTF8')),'hex')=body_sha256),
 CHECK(canonical_body::jsonb=body),CHECK(completion_sha256=body_sha256),
 CHECK(m02_document_identity(completion_blob_ref,jsonb_build_object('format','M02_BLOB_REF_V1',
  'sha256',body_sha256,'sizeBytes',octet_length(convert_to(canonical_body,'UTF8'))))),
 CHECK(completion_blob_ref->>'accessDomainHash' ~ '^[0-9a-f]{64}$'),
 CHECK((completion_blob_ref->>'storageKey'='objects/'||(completion_blob_ref->>'accessDomainHash')||'/'||substring(body_sha256,1,2)||'/'||body_sha256||'.bin') IS TRUE),
 CHECK((body->'result'='null'::jsonb AND result_sha256 IS NULL AND canonical_result IS NULL)
 OR(canonical_result IS NOT NULL AND canonical_result::jsonb=body->'result'
 AND encode(sha256(convert_to(canonical_result,'UTF8')),'hex')=result_sha256))
);
CREATE TABLE m02_document_dispatch_results (
 project_id text NOT NULL,dispatch_id uuid NOT NULL,completion_sha256 text,admitted boolean NOT NULL,reason_code text NOT NULL,
 body jsonb NOT NULL,body_sha256 text NOT NULL,PRIMARY KEY(project_id,dispatch_id),
 FOREIGN KEY(project_id,dispatch_id) REFERENCES m02_document_dispatches(project_id,dispatch_id),
 FOREIGN KEY(project_id,dispatch_id,completion_sha256) REFERENCES m02_document_completions(project_id,dispatch_id,completion_sha256),
 CHECK(m02_http_json_sha256(body)=body_sha256),CHECK(m02_document_identity(body,jsonb_build_object(
 'format','M02_DOCUMENT_DISPATCH_RESULT_V1','projectId',project_id,'dispatchId',dispatch_id::text,
 'completionSha256',completion_sha256,'admitted',admitted,'reasonCode',reason_code)))
);
CREATE TABLE m02_document_accounting (
 project_id text NOT NULL,dispatch_id uuid NOT NULL,accounting_sha256 text NOT NULL,
 body jsonb NOT NULL,body_sha256 text NOT NULL,PRIMARY KEY(project_id,dispatch_id,accounting_sha256),
 FOREIGN KEY(project_id,dispatch_id) REFERENCES m02_document_dispatches(project_id,dispatch_id),
 CHECK(accounting_sha256=body_sha256),CHECK(m02_http_json_sha256(body)=body_sha256),
 CHECK(m02_document_identity(body,jsonb_build_object('format','M02_DOCUMENT_ACCOUNTING_V1','projectId',project_id,'dispatchId',dispatch_id::text)))
);
CREATE TABLE m02_document_physical_stops (
 project_id text NOT NULL,reservation_id uuid NOT NULL,dispatch_id uuid NOT NULL,run_id uuid NOT NULL,event_sequence bigint NOT NULL,
 child_receipt_id uuid NOT NULL,isolation_receipt_id uuid NOT NULL,installation_id uuid NOT NULL,broker_receipt_sha256 text NOT NULL,
 body jsonb NOT NULL,body_sha256 text NOT NULL,PRIMARY KEY(project_id,reservation_id),UNIQUE(project_id,dispatch_id),
 FOREIGN KEY(project_id,reservation_id) REFERENCES m02_document_resource_reservations(project_id,reservation_id),
 FOREIGN KEY(project_id,dispatch_id) REFERENCES m02_document_dispatches(project_id,dispatch_id),
 FOREIGN KEY(project_id,dispatch_id,run_id) REFERENCES m02_supervisor_runs(project_id,dispatch_id,run_id),
 FOREIGN KEY(project_id,reservation_id,event_sequence) REFERENCES m02_document_resource_events(project_id,reservation_id,sequence) DEFERRABLE INITIALLY DEFERRED,
 FOREIGN KEY(project_id,dispatch_id,child_receipt_id) REFERENCES m02_supervisor_receipts(project_id,dispatch_id,receipt_id),
 FOREIGN KEY(project_id,dispatch_id,isolation_receipt_id) REFERENCES m02_supervisor_receipts(project_id,dispatch_id,receipt_id),
 FOREIGN KEY(installation_id,broker_receipt_sha256,project_id,dispatch_id,run_id)
 REFERENCES m02_document_broker_receipts(installation_id,receipt_sha256,project_id,dispatch_id,run_id),
 CHECK(m02_http_json_sha256(body)=body_sha256),CHECK(m02_document_identity(body,jsonb_build_object(
 'format','M02_DOCUMENT_PHYSICAL_STOP_V1','projectId',project_id,'reservationId',reservation_id::text,
 'dispatchId',dispatch_id::text,'runId',run_id::text,'eventSequence',event_sequence,'installationId',installation_id::text,
 'brokerReceiptSha256',broker_receipt_sha256,'childReceiptId',child_receipt_id::text,'isolationReceiptId',isolation_receipt_id::text)))
);
CREATE TABLE m02_document_checkpoints (
 project_id text NOT NULL,checkpoint_id text NOT NULL,dispatch_id uuid NOT NULL,reservation_id uuid NOT NULL,input_id text NOT NULL,
 completion_sha256 text NOT NULL,result_sha256 text NOT NULL,settlement_sequence bigint NOT NULL,
 inventory_checkpoint_id text,page_plan_id text,body jsonb NOT NULL,body_sha256 text NOT NULL,
 PRIMARY KEY(project_id,checkpoint_id),FOREIGN KEY(project_id,dispatch_id) REFERENCES m02_document_dispatches(project_id,dispatch_id),
 FOREIGN KEY(project_id,input_id) REFERENCES m02_document_inputs(project_id,input_id),
 FOREIGN KEY(project_id,dispatch_id,completion_sha256,result_sha256) REFERENCES m02_document_completions(project_id,dispatch_id,completion_sha256,result_sha256),
 FOREIGN KEY(project_id,reservation_id,settlement_sequence) REFERENCES m02_document_resource_events(project_id,reservation_id,sequence),
 FOREIGN KEY(project_id,inventory_checkpoint_id) REFERENCES m02_document_checkpoints(project_id,checkpoint_id),
 FOREIGN KEY(project_id,page_plan_id) REFERENCES m02_document_page_plans(project_id,page_plan_id),
 CHECK(m02_http_json_sha256(body)=body_sha256),CHECK(body->>'checkpointId'=checkpoint_id)
);
ALTER TABLE m02_document_page_plans ADD FOREIGN KEY(project_id,inventory_checkpoint_id) REFERENCES m02_document_checkpoints(project_id,checkpoint_id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE m02_document_work_contexts ADD FOREIGN KEY(project_id,inventory_checkpoint_id) REFERENCES m02_document_checkpoints(project_id,checkpoint_id) DEFERRABLE INITIALLY DEFERRED;
CREATE TABLE m02_document_checkpoint_rows (
 project_id text NOT NULL,attachment_id text NOT NULL,request_id uuid NOT NULL,request_version bigint NOT NULL,work_id text NOT NULL,
 row_id text NOT NULL,checkpoint_id text NOT NULL,authority_id text NOT NULL,body jsonb NOT NULL,body_sha256 text NOT NULL,
 PRIMARY KEY(project_id,attachment_id),UNIQUE(project_id,request_id,request_version,work_id,row_id,checkpoint_id),
 FOREIGN KEY(project_id,request_id,request_version,work_id) REFERENCES m02_work_items(project_id,request_id,request_version,work_id),
 FOREIGN KEY(project_id,request_id,request_version,row_id) REFERENCES m02_collection_rows(project_id,request_id,request_version,row_id),
 FOREIGN KEY(project_id,checkpoint_id) REFERENCES m02_document_checkpoints(project_id,checkpoint_id),
 FOREIGN KEY(project_id,authority_id) REFERENCES m02_document_authorities(project_id,authority_id),
 CHECK(attachment_id=body_sha256),CHECK(m02_http_json_sha256(body)=body_sha256),
 CHECK(m02_document_identity(body,jsonb_build_object('format','M02_DOCUMENT_CHECKPOINT_ROW_V1','projectId',project_id,
 'requestId',request_id::text,'requestVersion',request_version,'workId',work_id,'rowId',row_id,'checkpointId',checkpoint_id,'authorityId',authority_id)))
);

-- Only newly inserted 029 reservations require execution closure. Historical
-- 028 orphans are deliberately left held and discoverable.
CREATE FUNCTION m02_execution_closure() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE p text;d uuid;r m02_execution_dispatches%ROWTYPE;h record;ctx record;res record;a record;w record;pl record;
BEGIN
 p:=NEW.project_id;
 IF TG_TABLE_NAME='m02_document_resource_reservations' THEN
  SELECT dispatch_id INTO d FROM m02_document_dispatches WHERE project_id=p AND reservation_id=NEW.reservation_id;
  IF d IS NULL THEN RAISE EXCEPTION 'New document reservation requires exact dispatch'; END IF;
 ELSE d:=NEW.dispatch_id; END IF;
 SELECT * INTO r FROM m02_execution_dispatches WHERE project_id=p AND dispatch_id=d;
 IF NOT FOUND THEN RAISE EXCEPTION 'Missing typed execution registry'; END IF;
 IF r.kind='HTTP' THEN
  SELECT * INTO h FROM m02_http_dispatches WHERE project_id=p AND dispatch_id=d;
  IF NOT FOUND OR EXISTS(SELECT 1 FROM m02_document_dispatches WHERE project_id=p AND dispatch_id=d) THEN RAISE EXCEPTION 'HTTP subtype mismatch'; END IF;
 ELSE
  SELECT * INTO h FROM m02_document_dispatches WHERE project_id=p AND dispatch_id=d;
  IF NOT FOUND OR EXISTS(SELECT 1 FROM m02_http_dispatches WHERE project_id=p AND dispatch_id=d) THEN RAISE EXCEPTION 'Document subtype mismatch'; END IF;
 END IF;
 IF (r.request_id,r.request_version,r.work_id,r.attempt_id,r.reservation_id,r.assignment_generation,r.dispatch_sha256)
 IS DISTINCT FROM (h.request_id,h.request_version,h.work_id,h.attempt_id,h.reservation_id,h.assignment_generation,h.body_sha256)
 OR m02_http_json_sha256(h.body)<>h.body_sha256 THEN RAISE EXCEPTION 'Typed execution identity mismatch'; END IF;
 IF r.kind='DOCUMENT' THEN
  SELECT * INTO ctx FROM m02_document_work_contexts WHERE (project_id,request_id,request_version,work_id)=(p,r.request_id,r.request_version,r.work_id);
  SELECT * INTO res FROM m02_document_resource_reservations WHERE project_id=p AND reservation_id=r.reservation_id;
  SELECT * INTO a FROM m02_document_authorities WHERE project_id=p AND authority_id=h.authority_id;
  SELECT * INTO w FROM m02_work_items WHERE (project_id,request_id,request_version,work_id)=(p,r.request_id,r.request_version,r.work_id);
  SELECT * INTO pl FROM m02_plan_versions WHERE (project_id,request_id,request_version,plan_revision)=(p,r.request_id,r.request_version,w.plan_revision);
  IF res.attempt_id<>r.attempt_id OR res.request_id<>r.request_id OR res.request_version<>r.request_version OR res.job_sha256<>h.job_sha256
   OR h.body->>'operation'<>ctx.operation OR h.body->'authorityRef'<>jsonb_build_object('id',h.authority_id,'sha256',a.body_sha256)
   OR a.input_id<>ctx.input_id OR h.body->'job'->>'workId'<>r.work_id
   OR NOT m02_document_identity(h.body->'job',jsonb_build_object('projectId',p,'requestId',r.request_id::text,
    'requestVersion',r.request_version,'attemptId',r.attempt_id::text,'reservationId',r.reservation_id::text,'assignmentGeneration',r.assignment_generation))
   OR h.body->>'workDefinitionSha256'<>m02_http_json_sha256(w.body)
   OR h.body->>'planRevision'<>w.plan_revision::text OR h.body->>'compatibilityDigest'<>pl.body->>'compatibilityDigest'
   OR h.body->'job'->>'planCompatibilitySha256'<>pl.body->>'compatibilityDigest'
   OR h.body->'job'->'inputBlob'<>a.body->'inputBlob' OR h.body->'job'->'captureRef'<>a.body->'captureRef'
   OR res.body->>'operation'<>ctx.operation OR res.body->'physicalPages'<>COALESCE(h.body->'job'->'physicalPages','[]'::jsonb)
   OR res.body->'route'<>COALESCE(h.body->'job'->'route','null'::jsonb)
  THEN RAISE EXCEPTION 'Document dispatch source/job/reservation closure mismatch'; END IF;
  IF ctx.operation='DOCUMENT_PAGE' AND (h.body->'job'->'physicalPages'<>jsonb_build_array(ctx.physical_page)
   OR h.body->'job'->>'route'<>ctx.route OR NOT EXISTS(SELECT 1 FROM m02_document_page_plans pp,
    jsonb_array_elements(pp.body->'selection'->'selected') e WHERE pp.project_id=p AND pp.page_plan_id=ctx.page_plan_id
    AND e->>'physicalPage'=ctx.physical_page::text AND e->>'route'=ctx.route)) THEN RAISE EXCEPTION 'Unselected page dispatch'; END IF;
 END IF;
 RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER m02_execution_registry_closure AFTER INSERT ON m02_execution_dispatches DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION m02_execution_closure();
CREATE CONSTRAINT TRIGGER m02_execution_http_closure AFTER INSERT ON m02_http_dispatches DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION m02_execution_closure();
CREATE CONSTRAINT TRIGGER m02_execution_document_closure AFTER INSERT ON m02_document_dispatches DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION m02_execution_closure();
CREATE CONSTRAINT TRIGGER m02_execution_reservation_closure AFTER INSERT ON m02_document_resource_reservations DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION m02_execution_closure();

ALTER TABLE m02_document_dispatches ADD CHECK((body ?& ARRAY['format','kind','operation','projectId','dispatchId','requestId',
 'requestVersion','requestFingerprint','workId','attemptId','reservationId','assignmentGeneration','workerIdentity','restoreGeneration',
 'workDefinitionSha256','planRevision','compatibilityDigest','authorityRef','job','jobSha256','reservationRef','executorProfileRef',
 'documentCompositionRef','attemptDeadlineAt','attemptDeadlineMonotonicMilliseconds','hostBootId'] AND
 jsonb_typeof(body->'job')='object' AND body->'job' ?& ARRAY['format','projectId','requestId','requestVersion','requestFingerprint',
 'planCompatibilitySha256','workId','attemptId','assignmentGeneration','restoreGeneration','grantRef','captureRef','reservationId',
 'inputBlob','dependencyRefs','composition','limits']) IS TRUE);
CREATE FUNCTION m02_document_authority_closure() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE a record;i record;v record;cm record;g record;action text;
BEGIN
 IF TG_TABLE_NAME='m02_document_authorities' THEN a:=NEW;
 ELSE SELECT * INTO a FROM m02_document_authorities WHERE project_id=NEW.project_id AND authority_id=NEW.authority_id; END IF;
 SELECT * INTO i FROM m02_document_inputs WHERE project_id=a.project_id AND input_id=a.input_id;
 SELECT * INTO v FROM m02_document_input_verifications WHERE project_id=a.project_id AND verification_id=i.verification_id;
 SELECT * INTO cm FROM m02_document_compositions WHERE project_id=a.project_id AND composition_sha256=a.composition_sha256;
 IF (m02_document_identity(a.body,jsonb_build_object('projectId',a.project_id,'requestId',i.request_id::text,
  'requestVersion',i.request_version,'requestFingerprint',i.body->>'requestFingerprint','sourceWorkId',i.source_work_id,
  'captureRef',i.body->'captureRef','inputBlob',i.body->'inputBlob','materialUseRef',i.body->'materialUseRef',
  'originalCapturedAt',i.body->>'originalCapturedAt','reuseBasis',i.body->'reuseBasis',
  'inputVerificationRef',jsonb_build_object('id',v.verification_id,'sha256',v.body_sha256),
  'documentCompositionRef',jsonb_build_object('id',cm.body->>'id','sha256',cm.body_sha256)))) IS NOT TRUE
 THEN RAISE EXCEPTION 'Document authority input/composition/verification mismatch'; END IF;
 FOREACH action IN ARRAY ARRAY['read','archive'] LOOP
  SELECT * INTO g FROM m02_http_access_versions WHERE project_id=a.project_id
   AND grant_id=a.body->'access'->action->>'grantId' AND version=(a.body->'access'->action->>'version')::bigint;
  IF NOT FOUND OR g.body_sha256 IS DISTINCT FROM a.body->'access'->action->>'sha256' OR
   g.body->'actions' @> to_jsonb(ARRAY[upper(action)]) IS NOT TRUE OR g.body->'materialTypes' @> '["PDF"]'::jsonb IS NOT TRUE
   THEN RAISE EXCEPTION 'Document authority requires exact retained PDF action grant'; END IF;
 END LOOP;
 RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER m02_document_authority_closure_check AFTER INSERT ON m02_document_authorities DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION m02_document_authority_closure();
CREATE CONSTRAINT TRIGGER m02_document_dispatch_authority_check AFTER INSERT ON m02_document_dispatches DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION m02_document_authority_closure();
CREATE FUNCTION m02_document_input_closure() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE i record;v record;capture record;u record;identity jsonb;
BEGIN
 i:=NEW;
 SELECT * INTO v FROM m02_document_input_verifications WHERE project_id=i.project_id AND verification_id=i.verification_id;
 SELECT * INTO capture FROM m02_http_captures WHERE project_id=i.project_id AND capture_id=i.capture_id;
 identity:=jsonb_build_object('requestFingerprint',i.body->>'requestFingerprint','sourceWorkId',i.source_work_id,
  'captureRef',jsonb_build_object('captureId',i.capture_id::text,'sha256',capture.body_sha256),
  'materialUseRef',CASE WHEN i.material_use_id IS NULL THEN 'null'::jsonb ELSE jsonb_build_object('useId',i.material_use_id,'sha256',i.material_use_id) END,
  'inputBlob',COALESCE(NULLIF(capture.body->'decodedBlob','null'::jsonb),capture.body->'rawBlob'));
 IF (i.input_id=m02_http_json_sha256(identity) AND m02_document_identity(i.body,identity)
  AND v.capture_id=i.capture_id AND v.body->'captureRef'=identity->'captureRef' AND v.body->'inputBlob'=identity->'inputBlob'
  AND v.body->>'originalCapturedAt'=capture.body->>'acquiredAt' AND i.body->>'originalCapturedAt'=capture.body->>'acquiredAt'
  AND capture.body->>'status'='200' AND capture.body->>'method'='GET' AND capture.body->'bodyComplete'='true'::jsonb
  AND capture.body->>'detectedType'='application/pdf') IS NOT TRUE THEN RAISE EXCEPTION 'Document input original capture/verifier identity mismatch'; END IF;
 IF i.material_use_id IS NULL THEN
  IF (capture.request_id=i.request_id AND capture.request_version=i.request_version AND capture.work_id=i.source_work_id
   AND i.body->'reuseBasis'=jsonb_build_object('kind','CURRENT_ACQUISITION')) IS NOT TRUE THEN RAISE EXCEPTION 'Current document acquisition scope mismatch'; END IF;
 ELSE
  SELECT * INTO u FROM m02_material_uses WHERE project_id=i.project_id AND request_id=i.request_id AND request_version=i.request_version AND use_id=i.material_use_id;
  IF (u.work_id=i.source_work_id AND u.body_sha256=i.material_use_id AND u.body->'decision'->>'disposition'='USE_VALIDATED_PRIOR'
   AND u.body->'decision'->>'code'='HTTP_304_VALIDATION' AND u.body->'decision'->'priorCaptureRef'=identity->'captureRef'
   AND i.body->'reuseBasis'->>'kind'='VALIDATED_PRIOR' AND i.body->'reuseBasis'->'cachePolicyProof'=u.body->'cachePolicyProof'
   AND i.body->'reuseBasis'->'reuseObservationSequence'=u.body->'reuseObservationSequence') IS NOT TRUE THEN RAISE EXCEPTION 'Validated prior document input scope mismatch'; END IF;
 END IF;
 RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER m02_document_input_closure_check AFTER INSERT ON m02_document_inputs DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION m02_document_input_closure();
CREATE FUNCTION m02_document_context_closure() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE w record;pp record;inp record;request record;purpose jsonb;goal jsonb;scope_goal jsonb;proof jsonb;
BEGIN
 SELECT * INTO w FROM m02_work_items WHERE (project_id,request_id,request_version,work_id)=(NEW.project_id,NEW.request_id,NEW.request_version,NEW.work_id);
 SELECT * INTO inp FROM m02_document_inputs WHERE project_id=NEW.project_id AND input_id=NEW.input_id;
 IF (w.body->>'stage'=NEW.operation AND w.body->>'inputId'=NEW.input_id AND inp.request_id=NEW.request_id AND inp.request_version=NEW.request_version
  AND w.body->>'sourceWorkId'=inp.source_work_id) IS NOT TRUE THEN RAISE EXCEPTION 'Document queued work/input context mismatch'; END IF;
 IF NEW.operation='DOCUMENT_PAGE' THEN
  SELECT * INTO pp FROM m02_document_page_plans WHERE project_id=NEW.project_id AND page_plan_id=NEW.page_plan_id;
  IF (pp.input_id=NEW.input_id AND pp.inventory_checkpoint_id=NEW.inventory_checkpoint_id
   AND w.body->'physicalPage'=to_jsonb(NEW.physical_page) AND w.body->>'route'=NEW.route
   AND EXISTS(SELECT 1 FROM jsonb_array_elements(pp.body->'selection'->'selected') e
    WHERE e->'physicalPage'=to_jsonb(NEW.physical_page) AND e->>'route'=NEW.route)) IS NOT TRUE
   THEN RAISE EXCEPTION 'Document page context not selected by original inventory plan'; END IF;
  IF pp.body->>'format'='M02_DOCUMENT_PAGE_SELECTION_V2' THEN
   SELECT e INTO purpose FROM jsonb_array_elements(pp.body->'pagePurposes') e WHERE e->'physicalPage'=to_jsonb(NEW.physical_page);
   IF (purpose->>'purpose' IN ('TECHNICAL_CONTENT','DOCUMENT_SEARCH') AND w.body->>'selectionPurpose'=purpose->>'purpose'
    AND NEW.body->>'selectionPurpose'=purpose->>'purpose' AND w.body->'goalRefs'=purpose->'goalRefs'
    AND NEW.body->'goalRefs'=purpose->'goalRefs' AND pp.body->'purposePolicy'->>'format'='M02_DOCUMENT_PAGE_PURPOSE_POLICY_V1') IS NOT TRUE
    THEN RAISE EXCEPTION 'Document purpose/current scoped goals mismatch'; END IF;
   SELECT * INTO request FROM m02_collection_requests WHERE project_id=NEW.project_id AND request_id=NEW.request_id AND request_version=NEW.request_version;
   FOR goal IN SELECT value FROM jsonb_array_elements(purpose->'goalRefs') LOOP
    IF NOT EXISTS(SELECT 1 FROM jsonb_array_elements(request.body->'rows') row_body,
     jsonb_array_elements(row_body->'goals') goal_body WHERE row_body->>'rowId'=goal->>'rowId'
     AND goal_body->>'goalId'=goal->>'goalId' AND goal_body->>'field'=goal->>'field'
     AND goal_body->'materialClasses' @> '["DOCUMENT"]'::jsonb)
     THEN RAISE EXCEPTION 'Document structural goal is outside immutable request'; END IF;
   END LOOP;
   IF NEW.route='LAYOUT' THEN
    SELECT e INTO proof FROM jsonb_array_elements(pp.body->'routeEvidenceRefs') e WHERE e->'physicalPage'=to_jsonb(NEW.physical_page);
    IF (purpose->>'purpose'='TECHNICAL_CONTENT' AND proof->>'kind'='NATIVE_TEXT_RELATIONS_UNASSESSED'
     AND EXISTS(SELECT 1 FROM m02_document_checkpoints cp JOIN m02_document_dispatches d USING(project_id,dispatch_id)
      WHERE cp.project_id=NEW.project_id AND cp.input_id=NEW.input_id AND cp.inventory_checkpoint_id=NEW.inventory_checkpoint_id
      AND cp.checkpoint_id=proof->'checkpointRef'->>'id' AND cp.body_sha256=proof->'checkpointRef'->>'sha256'
      AND cp.body->'physicalPage'=to_jsonb(NEW.physical_page) AND d.body->'job'->>'route'='NATIVE')) IS NOT TRUE
     THEN RAISE EXCEPTION 'Document LAYOUT requires admitted native purpose/signal evidence'; END IF;
   END IF;
  END IF;
 END IF;
 RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER m02_document_context_closure_check AFTER INSERT ON m02_document_work_contexts DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION m02_document_context_closure();

CREATE FUNCTION m02_document_run_closure() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE registry record;d record;installation record;
BEGIN
 SELECT * INTO registry FROM m02_execution_dispatches WHERE project_id=NEW.project_id AND dispatch_id=NEW.dispatch_id;
 IF registry.kind='HTTP' THEN
  IF NEW.body->>'format' IS DISTINCT FROM 'M02_SUPERVISOR_RUN_V1' THEN RAISE EXCEPTION 'HTTP run subtype mismatch'; END IF;
 ELSE
  SELECT * INTO d FROM m02_document_dispatches WHERE project_id=NEW.project_id AND dispatch_id=NEW.dispatch_id;
  SELECT * INTO installation FROM m02_document_broker_installations WHERE installation_id=(NEW.body->'installationRef'->>'installationId')::uuid;
  IF NOT FOUND OR (m02_document_identity(NEW.body,jsonb_build_object('format','M02_SUPERVISOR_DOCUMENT_RUN_V1',
   'projectId',d.project_id,'dispatchId',d.dispatch_id::text,'runId',NEW.run_id::text,'attemptId',d.attempt_id::text,
   'assignmentGeneration',d.assignment_generation,'workerIdentity',d.body->>'workerIdentity','hostBootId',d.body->>'hostBootId',
   'deadlineAt',d.body->>'attemptDeadlineAt','deadlineMonotonicMilliseconds',d.body->'attemptDeadlineMonotonicMilliseconds',
   'installationRef',jsonb_build_object('installationId',installation.installation_id::text,'sha256',installation.body_sha256)))) IS NOT TRUE
   THEN RAISE EXCEPTION 'Document original run/installation closure mismatch'; END IF;
 END IF;
 RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER m02_document_run_closure_check AFTER INSERT ON m02_supervisor_runs DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION m02_document_run_closure();
CREATE FUNCTION m02_document_completion_closure() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE d record;binding jsonb;
BEGIN
 SELECT * INTO d FROM m02_document_dispatches WHERE project_id=NEW.project_id AND dispatch_id=NEW.dispatch_id;
 IF (NEW.body->>'format'='M02_DOCUMENT_COMPLETION_V1' AND NEW.body->'dispatchRef'=jsonb_build_object('dispatchId',d.dispatch_id::text,'sha256',d.body_sha256)
  AND NEW.body->>'jobSha256'=d.job_sha256 AND NEW.body->'compositionReceiptRef'=d.body->'documentCompositionRef'
  AND NEW.body->>'resultKind'=CASE WHEN d.body->>'operation'='DOCUMENT_INVENTORY' THEN 'INVENTORY' ELSE 'PAGE' END) IS NOT TRUE
  THEN RAISE EXCEPTION 'Document completion dispatch/job/composition identity mismatch'; END IF;
 IF NEW.body->'result'<>'null'::jsonb THEN
  binding:=NEW.body->'result'->'bindings';
  IF (m02_document_identity(binding,jsonb_build_object('projectId',d.project_id,'requestId',d.request_id::text,'requestVersion',d.request_version,
   'workId',d.work_id,'attemptId',d.attempt_id::text,'reservationId',d.reservation_id::text,'assignmentGeneration',d.assignment_generation,
   'requestFingerprint',d.body->'job'->>'requestFingerprint','restoreGeneration',d.body->'job'->>'restoreGeneration',
   'captureRef',d.body->'job'->'captureRef','grantRef',d.body->'job'->'grantRef',
   'planCompatibilitySha256',d.body->'job'->>'planCompatibilitySha256')) AND NEW.body->'result'->>'jobSha256'=d.job_sha256) IS NOT TRUE
   THEN RAISE EXCEPTION 'Document completion result binding mismatch'; END IF;
 END IF;
 RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER m02_document_completion_closure_check AFTER INSERT ON m02_document_completions DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION m02_document_completion_closure();
CREATE FUNCTION m02_document_checkpoint_identity(value jsonb,authority jsonb) RETURNS text LANGUAGE sql IMMUTABLE STRICT AS $$
 SELECT m02_http_json_sha256(jsonb_build_object('format','M02_DOCUMENT_CHECKPOINT_IDENTITY_V1',
  'captureRef',value->'captureRef','inputBlob',value->'inputBlob','authorityRef',value->'authorityRef',
  'materialUseRef',authority->'materialUseRef','inputVerificationRef',authority->'inputVerificationRef',
  'inventoryRef',value->'inventoryRef','pagePlanRef',value->'pagePlanRef','physicalPage',value->'physicalPage',
  'route',value->'route','compositionRef',value->'compositionRef','dependencies',
  (SELECT COALESCE(jsonb_agg(e ORDER BY e->>'kind' COLLATE "C",e->>'id' COLLATE "C",e->>'sha256' COLLATE "C"),'[]'::jsonb)
   FROM jsonb_array_elements(value->'dependencies') e)));
$$;

CREATE FUNCTION m02_document_physical_stop_valid(p text,rid uuid) RETURNS boolean LANGUAGE plpgsql AS $$
DECLARE s record;d record;r record;b record;i record;br record;cmd record;ev record;proof jsonb;
BEGIN
 SELECT * INTO s FROM m02_document_physical_stops WHERE project_id=p AND reservation_id=rid;
 IF NOT FOUND THEN RETURN false; END IF;
 SELECT * INTO d FROM m02_document_dispatches WHERE project_id=p AND dispatch_id=s.dispatch_id;
 SELECT * INTO r FROM m02_supervisor_runs WHERE project_id=p AND dispatch_id=s.dispatch_id AND run_id=s.run_id;
 SELECT * INTO b FROM m02_supervisor_receipts WHERE project_id=p AND dispatch_id=s.dispatch_id AND receipt_id=s.child_receipt_id AND kind='CHILD_BOUND';
 SELECT * INTO i FROM m02_supervisor_receipts WHERE project_id=p AND dispatch_id=s.dispatch_id AND receipt_id=s.isolation_receipt_id AND kind='ISOLATED';
 SELECT * INTO br FROM m02_document_broker_receipts WHERE installation_id=s.installation_id AND receipt_sha256=s.broker_receipt_sha256;
 SELECT * INTO cmd FROM m02_document_broker_commands WHERE installation_id=br.installation_id AND command_id=br.command_id;
 SELECT * INTO ev FROM m02_document_resource_events WHERE project_id=p AND reservation_id=rid AND sequence=s.event_sequence;
 proof:=s.body->'proof'->'proof';
 IF (d.reservation_id=rid AND r.body->>'format'='M02_SUPERVISOR_DOCUMENT_RUN_V1'
  AND br.project_id=p AND br.dispatch_id=s.dispatch_id AND br.run_id=s.run_id
  AND br.body->>'state' IN ('TERMINAL','ACK_RETAINED') AND br.body->'terminalProof'=proof
  AND br.body->>'metadataSha256'=s.body->'proof'->>'metadataSha256'
  AND br.body->>'requestSha256'=cmd.request_sha256
  AND s.body->'proof'->>'runId'=s.run_id::text AND s.body->'proof'->>'dispatchSha256'=d.body_sha256
  AND s.body->'proof'->>'brokerReceiptSha256'=br.receipt_sha256
  AND m02_document_identity(b.body,jsonb_build_object('projectId',p,'dispatchId',s.dispatch_id::text,'attemptId',d.attempt_id::text,
    'assignmentGeneration',d.assignment_generation,'kind','CHILD_BOUND'))
  AND m02_document_identity(i.body,jsonb_build_object('projectId',p,'dispatchId',s.dispatch_id::text,'attemptId',d.attempt_id::text,
    'assignmentGeneration',d.assignment_generation,'kind','ISOLATED'))
  AND i.body->'evidence'->>'format'='M02_DOCUMENT_ISOLATED_V1'
  AND i.body->'evidence'->'closure'=(s.body->'proof')-'isolationReceiptId'
  AND ev.body->>'kind'='PHYSICAL_STOP' AND ev.body->'data'=jsonb_build_object('stopRef',jsonb_build_object('id',rid::text,'sha256',s.body_sha256))
  AND proof->>'runId'=s.run_id::text AND proof->>'dispatchSha256'=d.body_sha256) IS NOT TRUE THEN RETURN false; END IF;
 IF proof->>'format'='M02_DOCKER_TERMINAL_V1' THEN
  RETURN (b.body->'evidence'->>'format'='M02_DOCUMENT_CHILD_BOUND_V1' AND proof->'running'='false'::jsonb
   AND proof->'restarting'='false'::jsonb AND proof->'pid'='0'::jsonb
   AND jsonb_typeof(proof->'exitCode')='number' AND proof->'exitCode'=proof->'waitExitCode'
   AND proof->>'containerId'=b.body->'evidence'->>'containerId'
   AND proof->>'creationNonce'=b.body->'evidence'->>'creationNonce'
   AND proof->>'createdAt'=b.body->'evidence'->>'createdAt'
   AND proof->>'configSha256'=b.body->'evidence'->>'configSha256'
   AND proof->>'daemonId'=b.body->'evidence'->>'daemonId'
   AND proof->>'imageId'=b.body->'evidence'->>'imageId'
   AND proof->>'installationId'=s.installation_id::text) IS TRUE;
 ELSIF proof->>'format'='M02_BROKER_NEVER_STARTED_V1' THEN
  RETURN (proof->'releaseAuthorized'='false'::jsonb AND NOT EXISTS(SELECT 1 FROM m02_document_broker_commands
   WHERE project_id=p AND dispatch_id=s.dispatch_id AND run_id=s.run_id AND verb='RELEASE')
   AND ((proof->'createIntent'='false'::jsonb AND b.body->'evidence'->>'format'='M02_DOCUMENT_NO_CHILD_BOUND_V1')
    OR(proof->'createIntent'='true'::jsonb AND b.body->'evidence'->>'format'='M02_DOCUMENT_CHILD_BOUND_V1'
     AND proof->>'containerId'=b.body->'evidence'->>'containerId'))) IS TRUE;
 END IF;
 RETURN false;
END $$;
CREATE FUNCTION m02_document_evidence_closure() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE p text;rid uuid;s record;cp record;d record;ev record;x record;cm record;account record;candidate record;a record;inventory record;
BEGIN
 p:=NEW.project_id;
 IF TG_TABLE_NAME='m02_document_resource_events' AND NEW.body->>'kind' NOT IN ('PHYSICAL_STOP','SETTLEMENT') THEN RETURN NULL; END IF;
 IF TG_TABLE_NAME='m02_document_physical_stops' THEN
  IF NOT m02_document_physical_stop_valid(p,NEW.reservation_id) THEN RAISE EXCEPTION 'Document stop closure mismatch'; END IF;
 ELSIF TG_TABLE_NAME='m02_document_resource_events' AND NEW.body->>'kind'='PHYSICAL_STOP' THEN
  IF NOT m02_document_physical_stop_valid(p,NEW.reservation_id) THEN RAISE EXCEPTION 'Stop event has no exact physical proof'; END IF;
 ELSIF TG_TABLE_NAME='m02_document_resource_events' AND NEW.body->>'kind'='SETTLEMENT' THEN
  SELECT * INTO s FROM m02_document_physical_stops WHERE project_id=p AND reservation_id=NEW.reservation_id;
  SELECT * INTO cm FROM m02_document_completions WHERE project_id=p AND dispatch_id=s.dispatch_id AND completion_sha256=NEW.body->'data'->'completionRef'->>'sha256';
  SELECT * INTO account FROM m02_document_accounting WHERE project_id=p AND dispatch_id=s.dispatch_id AND accounting_sha256=NEW.body->'data'->'accountingRef'->>'sha256';
  IF (m02_document_physical_stop_valid(p,NEW.reservation_id) AND NEW.sequence>s.event_sequence
   AND NEW.body->'data'->'stopRef'=jsonb_build_object('id',s.reservation_id::text,'sha256',s.body_sha256)
   AND NEW.body->'data'->'completionRef'->>'id'=s.dispatch_id::text
   AND NEW.body->'data'->'accountingRef'->>'id'=s.dispatch_id::text
   AND account.body->>'clockContinuity'='SAME_BOOT_MONOTONIC' AND account.body->'actual'=NEW.body->'data'->'actual'
   AND account.body->>'terminalReceiptSha256'=s.broker_receipt_sha256 AND cm.run_id=s.run_id) IS NOT TRUE
   THEN RAISE EXCEPTION 'Document settlement requires exact completion/stop/accounting'; END IF;
 ELSIF TG_TABLE_NAME='m02_document_checkpoints' THEN
  SELECT * INTO d FROM m02_document_dispatches WHERE project_id=p AND dispatch_id=NEW.dispatch_id;
  SELECT * INTO ev FROM m02_document_resource_events WHERE project_id=p AND reservation_id=NEW.reservation_id AND sequence=NEW.settlement_sequence;
  SELECT * INTO x FROM m02_document_dispatch_results WHERE project_id=p AND dispatch_id=NEW.dispatch_id;
  SELECT * INTO candidate FROM m02_document_work_contexts WHERE (project_id,request_id,request_version,work_id)=(p,d.request_id,d.request_version,d.work_id);
  SELECT * INTO a FROM m02_document_authorities WHERE project_id=p AND authority_id=d.authority_id;
  IF (x.admitted AND x.completion_sha256=NEW.completion_sha256 AND NEW.reservation_id=d.reservation_id AND NEW.input_id=candidate.input_id
   AND NEW.inventory_checkpoint_id IS NOT DISTINCT FROM candidate.inventory_checkpoint_id AND NEW.page_plan_id IS NOT DISTINCT FROM candidate.page_plan_id
   AND ev.body->>'kind'='SETTLEMENT' AND ev.body->'data'->'completionRef'->>'sha256'=NEW.completion_sha256
   AND NEW.body->'dispatchRef'=jsonb_build_object('dispatchId',d.dispatch_id::text,'sha256',d.body_sha256)
   AND NEW.body->'resultRef'=jsonb_build_object('id',NEW.result_sha256,'sha256',NEW.result_sha256)
   AND NEW.body->'authorityRef'=d.body->'authorityRef' AND NEW.body->'compositionRef'=d.body->'documentCompositionRef'
   AND NEW.checkpoint_id=m02_document_checkpoint_identity(NEW.body,a.body)
   AND NEW.body->'resourceSettlementRef'=jsonb_build_object('id',NEW.reservation_id::text||':'||NEW.settlement_sequence::text,'sha256',ev.body_sha256)) IS NOT TRUE
   THEN RAISE EXCEPTION 'Document checkpoint lacks exact admitted result/settlement/work'; END IF;
  IF NEW.inventory_checkpoint_id IS NOT NULL THEN
   SELECT * INTO inventory FROM m02_document_checkpoints WHERE project_id=p AND checkpoint_id=NEW.inventory_checkpoint_id;
   IF (NEW.body->'inventoryRef'=inventory.body->'resultRef'
    AND NEW.body->'pagePlanRef'=jsonb_build_object('id',NEW.page_plan_id,'sha256',NEW.page_plan_id)) IS NOT TRUE
    THEN RAISE EXCEPTION 'Page checkpoint original inventory/plan reference mismatch'; END IF;
  ELSIF NEW.body->'inventoryRef' IS DISTINCT FROM NEW.body->'resultRef' THEN RAISE EXCEPTION 'Inventory checkpoint result reference mismatch';
  END IF;
 ELSIF TG_TABLE_NAME='m02_document_dispatch_results' THEN
  IF NEW.admitted THEN
   IF NOT EXISTS(SELECT 1 FROM m02_document_checkpoints WHERE project_id=p AND dispatch_id=NEW.dispatch_id AND completion_sha256=NEW.completion_sha256)
    THEN RAISE EXCEPTION 'Admitted document outcome requires checkpoint'; END IF;
  END IF;
 ELSIF TG_TABLE_NAME='m02_document_checkpoint_rows' THEN
  SELECT * INTO cp FROM m02_document_checkpoints WHERE project_id=p AND checkpoint_id=NEW.checkpoint_id;
  SELECT * INTO d FROM m02_document_dispatches WHERE project_id=p AND dispatch_id=cp.dispatch_id;
  IF (NEW.request_id=d.request_id AND NEW.request_version=d.request_version AND NEW.work_id=d.work_id AND NEW.authority_id=d.authority_id
   AND EXISTS(SELECT 1 FROM m02_http_work_bindings WHERE (project_id,request_id,request_version,work_id,row_id)=
    (p,NEW.request_id,NEW.request_version,NEW.work_id,NEW.row_id))) IS NOT TRUE THEN RAISE EXCEPTION 'Checkpoint row attribution mismatch'; END IF;
 END IF;
 RETURN NULL;
END $$;
DO $$ DECLARE t text; BEGIN
 FOREACH t IN ARRAY ARRAY['m02_document_physical_stops','m02_document_resource_events','m02_document_checkpoints','m02_document_dispatch_results','m02_document_checkpoint_rows'] LOOP
  EXECUTE format('CREATE CONSTRAINT TRIGGER %I AFTER INSERT ON %I DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION m02_document_evidence_closure()',t||'_closure',t);
 END LOOP;
END $$;

ALTER TABLE m02_document_resource_events DROP CONSTRAINT m02_document_resource_events_body_check;
ALTER TABLE m02_document_resource_events ADD CHECK((body->>'kind' IN ('RESERVATION','OBSERVATION','ATTACHMENT','PHYSICAL_STOP','SETTLEMENT')) IS TRUE);
ALTER TABLE m02_document_resource_heads DROP CONSTRAINT m02_document_resource_heads_state_check;
ALTER TABLE m02_document_resource_heads DROP CONSTRAINT m02_document_resource_heads_occupied_check;
ALTER TABLE m02_document_resource_heads ADD CHECK(state IN ('RESERVED','UNKNOWN','SETTLED'));
ALTER TABLE m02_package_revisions DROP CONSTRAINT m02_package_revisions_body_check;
ALTER TABLE m02_package_revisions ADD CONSTRAINT m02_package_revisions_body_check CHECK((body->>'format' IN ('M02_PACKAGE_MANIFEST_V1','M02_PACKAGE_MANIFEST_V2','M02_PACKAGE_MANIFEST_V3')) IS TRUE);
CREATE INDEX m02_document_ready ON m02_work_items(project_id,request_id,request_version,work_id) WHERE state IN ('QUEUED','WAITING_DEPENDENCY','WAITING_RETRY') AND body->>'stage' IN ('DOCUMENT_INVENTORY','DOCUMENT_PAGE');
CREATE INDEX m02_document_input_source ON m02_document_inputs(project_id,request_id,request_version,source_work_id,capture_id,material_use_id);
CREATE INDEX m02_document_unresolved ON m02_document_resource_heads(project_id,reservation_id) WHERE occupied OR state<>'SETTLED';
CREATE INDEX m02_document_checkpoint_input ON m02_document_checkpoints(project_id,input_id,inventory_checkpoint_id,page_plan_id);
CREATE INDEX m02_document_command_dispatch ON m02_document_broker_commands(project_id,dispatch_id,run_id);
DO $$ DECLARE t text; BEGIN
 FOREACH t IN ARRAY ARRAY['m02_execution_dispatches','m02_document_compositions','m02_document_input_verifications','m02_document_inputs',
 'm02_document_authorities','m02_document_page_plans','m02_document_work_contexts','m02_document_dispatches','m02_document_broker_installations',
 'm02_document_broker_commands','m02_document_broker_receipts','m02_document_completions','m02_document_dispatch_results',
 'm02_document_physical_stops','m02_document_accounting','m02_document_checkpoints','m02_document_checkpoint_rows'] LOOP
  EXECUTE format('CREATE TRIGGER %I BEFORE UPDATE OR DELETE ON %I FOR EACH ROW EXECUTE FUNCTION guard_m02_immutable()',t||'_immutable',t);
  EXECUTE format('CREATE TRIGGER %I BEFORE TRUNCATE ON %I FOR EACH STATEMENT EXECUTE FUNCTION guard_m02_http_truncate()',t||'_truncate_guard',t);
  EXECUTE format('REVOKE ALL ON %I FROM PUBLIC',t);
 END LOOP;
END $$;
CREATE TRIGGER m02_document_broker_heads_truncate_guard BEFORE TRUNCATE ON m02_document_broker_heads FOR EACH STATEMENT EXECUTE FUNCTION guard_m02_http_truncate();
REVOKE ALL ON m02_document_broker_heads FROM PUBLIC;
INSERT INTO schema_versions(version,description) VALUES(29,'M02 typed durable native PDF execution, retained authenticated broker closure and checkpoints');
COMMIT;
