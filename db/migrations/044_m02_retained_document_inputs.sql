BEGIN;

CREATE TABLE m02_retained_document_inputs (
    project_id text NOT NULL,
    input_id text NOT NULL CHECK (input_id ~ '^[0-9a-f]{64}$'),
    request_id uuid NOT NULL,
    request_version bigint NOT NULL,
    capture_id uuid NOT NULL,
    capture_sha256 text NOT NULL CHECK (capture_sha256 ~ '^[0-9a-f]{64}$'),
    blob_sha256 text NOT NULL CHECK (blob_sha256 ~ '^[0-9a-f]{64}$'),
    authorization_id uuid NOT NULL,
    body jsonb NOT NULL,
    body_sha256 text NOT NULL CHECK (body_sha256 ~ '^[0-9a-f]{64}$'),
    PRIMARY KEY (project_id, input_id),
    UNIQUE (project_id, request_id, request_version, capture_id),
    FOREIGN KEY (project_id, input_id)
        REFERENCES m02_document_inputs(project_id, input_id) DEFERRABLE INITIALLY DEFERRED,
    FOREIGN KEY (project_id, request_id, request_version)
        REFERENCES m02_retained_successors(project_id, request_id, request_version),
    FOREIGN KEY (project_id, capture_id)
        REFERENCES m02_http_captures(project_id, capture_id),
    FOREIGN KEY (project_id, authorization_id)
        REFERENCES m02_http_admin_receipts(project_id, command_id),
    CHECK (m02_http_json_sha256(body) = body_sha256),
    CHECK (m02_document_identity(body, jsonb_build_object(
        'format', 'M02_RETAINED_DOCUMENT_INPUT_BASIS_V1',
        'projectId', project_id, 'inputId', input_id,
        'requestId', request_id::text, 'requestVersion', request_version,
        'captureId', capture_id::text, 'captureSha256', capture_sha256,
        'blobSha256', blob_sha256, 'authorizationId', authorization_id::text)) IS TRUE)
);

CREATE TRIGGER m02_retained_document_inputs_immutable
    BEFORE UPDATE OR DELETE ON m02_retained_document_inputs
    FOR EACH ROW EXECUTE FUNCTION guard_m02_immutable();
CREATE TRIGGER m02_retained_document_inputs_truncate
    BEFORE TRUNCATE ON m02_retained_document_inputs
    FOR EACH STATEMENT EXECUTE FUNCTION guard_m02_http_truncate();

CREATE FUNCTION m02_retained_document_input_closure() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    i m02_document_inputs%ROWTYPE;
    s m02_retained_successors%ROWTYPE;
    c m02_http_captures%ROWTYPE;
    p m02_package_revisions%ROWTYPE;
    a m02_http_admin_receipts%ROWTYPE;
    r m02_configuration_versions%ROWTYPE;
    e m02_configuration_versions%ROWTYPE;
    expected_rows jsonb;
    actual_rows jsonb;
    basis_ref jsonb;
    member jsonb;
BEGIN
    SELECT * INTO STRICT i FROM m02_document_inputs
      WHERE (project_id, input_id) = (NEW.project_id, NEW.input_id);
    SELECT * INTO STRICT s FROM m02_retained_successors
      WHERE (project_id, request_id, request_version) =
            (NEW.project_id, NEW.request_id, NEW.request_version);
    SELECT * INTO STRICT c FROM m02_http_captures
      WHERE (project_id, capture_id) = (NEW.project_id, NEW.capture_id);
    SELECT * INTO STRICT p FROM m02_package_revisions
      WHERE (project_id, request_id, request_version, package_id, revision) =
            (s.project_id, s.request_id, s.request_version, s.package_id, s.package_revision);
    SELECT * INTO STRICT a FROM m02_http_admin_receipts
      WHERE (project_id, command_id) = (s.project_id, s.authorization_id);
    SELECT * INTO STRICT r FROM m02_configuration_versions
      WHERE project_id = s.project_id AND kind = 'RESOURCE'
        AND config_id = NEW.body->'documentResourceRef'->>'id'
        AND version = (NEW.body->'documentResourceRef'->>'version')::bigint
        AND body_sha256 = NEW.body->'documentResourceRef'->>'sha256';
    SELECT * INTO STRICT e FROM m02_configuration_versions
      WHERE project_id = s.project_id AND kind = 'EXECUTOR'
        AND config_id = NEW.body->'documentExecutorRef'->>'id'
        AND version = (NEW.body->'documentExecutorRef'->>'version')::bigint
        AND body_sha256 = NEW.body->'documentExecutorRef'->>'sha256';

    basis_ref := jsonb_build_object('kind', 'RETAINED_PROCESSING',
        'inputId', NEW.input_id, 'sha256', NEW.body_sha256);
    member := jsonb_build_object('requestId', c.request_id::text, 'requestVersion', c.request_version,
        'captureId', c.capture_id::text, 'captureSha256', c.body_sha256,
        'blobSha256', c.body->'rawBlob'->>'sha256');
    SELECT jsonb_agg(package_row.value->>'rowId' ORDER BY (package_row.value->>'rowId') COLLATE "C") INTO expected_rows
      FROM jsonb_array_elements(p.body->'content'->'rows') AS package_row(value)
     WHERE package_row.value->'captureIds' @> jsonb_build_array(c.capture_id::text);
    SELECT jsonb_agg(row_id ORDER BY row_id COLLATE "C") INTO actual_rows
      FROM m02_collection_rows
     WHERE (project_id, request_id, request_version) = (s.project_id, s.request_id, s.request_version)
       AND expected_rows @> jsonb_build_array(row_id);

    IF (i.request_id = s.request_id AND i.request_version = s.request_version
        AND i.body->>'requestFingerprint' = s.body->'successorRequestRef'->>'fingerprint'
        AND i.capture_id = c.capture_id AND i.material_use_id IS NULL AND i.body->'reuseBasis' = basis_ref
        AND c.request_id = s.predecessor_request_id AND c.request_version = s.predecessor_request_version
        AND c.body_sha256 = NEW.capture_sha256 AND c.body->'rawBlob'->>'sha256' = NEW.blob_sha256
        AND i.body->'inputBlob' = c.body->'rawBlob'
        AND (c.body->'decodedBlob' IS NULL OR c.body->'decodedBlob' = 'null'::jsonb
             OR c.body->'decodedBlob' = c.body->'rawBlob')
        AND c.body->>'status' = '200' AND c.body->>'method' = 'GET'
        AND c.body->'bodyComplete' = 'true'::jsonb AND c.body->>'detectedType' = 'application/pdf'
        AND EXISTS (SELECT 1 FROM jsonb_array_elements(p.body->'content'->'materials') m
             WHERE m->>'captureId' = c.capture_id::text AND m->>'workId' = c.work_id
               AND m->>'materialClass' = 'PDF')
        AND a.command_id = NEW.authorization_id AND a.body->>'format' = 'M02_RETAINED_PROCESSING_V1'
        AND a.body_sha256 = s.body->'authorizationRef'->>'sha256'
        AND a.body->'members' @> jsonb_build_array(member)
        AND NEW.body->'authorizationRef' = s.body->'authorizationRef'
        AND NEW.body->'captureRef' = member
        AND NEW.body->'packageRef' = s.body->'successorPackageRef'
        AND NEW.body->'predecessorPackageRef' = s.body->'predecessorPackageRef'
        AND NEW.body->>'successorSha256' = s.body_sha256
        AND NEW.body->>'contextSha256' = s.context_sha256
        AND r.body->>'format' = 'M02_RESOURCE_PROFILE_V2'
        AND e.body->>'format' = 'M02_HTTP_DOCUMENT_EXECUTOR_PROFILE_V2'
        AND jsonb_array_length(expected_rows) > 0 AND actual_rows = expected_rows
        AND NEW.body->'rowIds' = expected_rows
        AND EXISTS (
            SELECT 1 FROM m02_document_work_contexts x JOIN m02_work_items w
                   USING (project_id, request_id, request_version, work_id)
             WHERE (x.project_id, x.request_id, x.request_version, x.work_id) =
                   (i.project_id, i.request_id, i.request_version, i.source_work_id)
               AND x.operation = 'DOCUMENT_INVENTORY' AND x.input_id = i.input_id
               AND w.body->'rowIds' = expected_rows
               AND w.body->'parents' = '[]'::jsonb
               AND w.body->'dependencyRefs' = '[]'::jsonb
        )) IS NOT TRUE
    THEN RAISE EXCEPTION 'Retained document input lineage mismatch'; END IF;
    RETURN NULL;
END $$;

CREATE CONSTRAINT TRIGGER m02_retained_document_input_closure_check
    AFTER INSERT ON m02_retained_document_inputs
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION m02_retained_document_input_closure();

CREATE FUNCTION m02_retained_document_work_rows_closure() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    b m02_retained_document_inputs%ROWTYPE;
    retained_input_id text;
    work_rows jsonb;
    actual_rows jsonb;
BEGIN
    IF TG_TABLE_NAME = 'm02_document_work_contexts' THEN
        retained_input_id := NEW.input_id;
    ELSE
        SELECT input_id INTO retained_input_id FROM m02_document_work_contexts
         WHERE (project_id, request_id, request_version, work_id) =
               (NEW.project_id, NEW.request_id, NEW.request_version, NEW.work_id);
    END IF;
    SELECT * INTO b FROM m02_retained_document_inputs
      WHERE (project_id, input_id) = (NEW.project_id, retained_input_id);
    IF NOT FOUND THEN RETURN NULL; END IF;
    SELECT body->'rowIds' INTO STRICT work_rows FROM m02_work_items
     WHERE (project_id, request_id, request_version, work_id) =
           (NEW.project_id, NEW.request_id, NEW.request_version, NEW.work_id);
    SELECT jsonb_agg(row_id ORDER BY row_id COLLATE "C") INTO actual_rows
      FROM m02_http_work_bindings
     WHERE (project_id, request_id, request_version, work_id) =
           (NEW.project_id, NEW.request_id, NEW.request_version, NEW.work_id);
    IF work_rows IS DISTINCT FROM b.body->'rowIds'
       OR actual_rows IS DISTINCT FROM b.body->'rowIds' THEN
        RAISE EXCEPTION 'Retained document work has different row bindings';
    END IF;
    RETURN NULL;
END $$;

CREATE CONSTRAINT TRIGGER m02_retained_document_work_rows_check
    AFTER INSERT ON m02_document_work_contexts
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION m02_retained_document_work_rows_closure();
CREATE CONSTRAINT TRIGGER m02_retained_document_binding_rows_check
    AFTER INSERT ON m02_http_work_bindings
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION m02_retained_document_work_rows_closure();
CREATE CONSTRAINT TRIGGER m02_retained_document_work_body_rows_check
    AFTER UPDATE OF body ON m02_work_items
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION m02_retained_document_work_rows_closure();

-- FULL REPLACEMENT DEFINITIONS generated from 029 at the two indicated seams.
CREATE OR REPLACE FUNCTION m02_document_input_closure() RETURNS trigger LANGUAGE plpgsql AS $$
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
 IF i.body->'reuseBasis'->>'kind'='RETAINED_PROCESSING' THEN
  IF NOT EXISTS (
      SELECT 1 FROM m02_retained_document_inputs b
       WHERE (b.project_id,b.input_id,b.request_id,b.request_version,b.capture_id)=
             (i.project_id,i.input_id,i.request_id,i.request_version,i.capture_id)
         AND i.material_use_id IS NULL AND b.capture_sha256=capture.body_sha256
         AND i.body->'reuseBasis'=jsonb_build_object(
              'kind','RETAINED_PROCESSING','inputId',b.input_id,'sha256',b.body_sha256)
  ) THEN RAISE EXCEPTION 'Retained document input requires exact PROCESS basis'; END IF;
  RETURN NULL;
 END IF;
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

CREATE OR REPLACE FUNCTION m02_document_authority_closure() RETURNS trigger LANGUAGE plpgsql AS $$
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
 IF i.body->'reuseBasis'->>'kind'='RETAINED_PROCESSING' THEN
  IF (a.body->'access'='null'::jsonb AND EXISTS (
      SELECT 1 FROM m02_retained_document_inputs b
       WHERE (b.project_id,b.input_id,b.request_id,b.request_version,b.capture_id)=
             (i.project_id,i.input_id,i.request_id,i.request_version,i.capture_id)
         AND a.body->'reuseBasis'=jsonb_build_object(
             'kind','RETAINED_PROCESSING','inputId',b.input_id,'sha256',b.body_sha256)
  )) IS NOT TRUE THEN RAISE EXCEPTION 'Retained document authority requires exact PROCESS basis'; END IF;
  IF TG_TABLE_NAME='m02_document_dispatches' THEN
   IF (NEW.body->'job'->'grantRef'='null'::jsonb
       AND NEW.body->'job'->'retainedBasisRef'=a.body->'reuseBasis'
       AND EXISTS (
          SELECT 1 FROM m02_retained_document_inputs b
          JOIN m02_document_resource_reservations dr
            ON (dr.project_id,dr.request_id,dr.request_version,dr.reservation_id)=
               (NEW.project_id,NEW.request_id,NEW.request_version,NEW.reservation_id)
         WHERE (b.project_id,b.input_id)=(a.project_id,a.input_id)
           AND dr.body->'rowIds'=b.body->'rowIds'
           AND (SELECT jsonb_agg(rr.row_id ORDER BY rr.row_id COLLATE "C")
                  FROM m02_document_resource_rows rr
                 WHERE (rr.project_id,rr.reservation_id)=(dr.project_id,dr.reservation_id)
               )=b.body->'rowIds'
       )) IS NOT TRUE
   THEN RAISE EXCEPTION 'Retained document job requires PROCESS and forbids HTTP grant'; END IF;
  END IF;
  RETURN NULL;
 END IF;
 FOREACH action IN ARRAY ARRAY['read','archive'] LOOP
  SELECT * INTO g FROM m02_http_access_versions WHERE project_id=a.project_id
   AND grant_id=a.body->'access'->action->>'grantId' AND version=(a.body->'access'->action->>'version')::bigint;
  IF NOT FOUND OR g.body_sha256 IS DISTINCT FROM a.body->'access'->action->>'sha256' OR
   g.body->'actions' @> to_jsonb(ARRAY[upper(action)]) IS NOT TRUE OR g.body->'materialTypes' @> '["PDF"]'::jsonb IS NOT TRUE
   THEN RAISE EXCEPTION 'Document authority requires exact retained PDF action grant'; END IF;
 END LOOP;
 RETURN NULL;
END $$;

INSERT INTO public.schema_versions(version,description)
VALUES (44,'Retained PROCESS document input basis');
COMMIT;
