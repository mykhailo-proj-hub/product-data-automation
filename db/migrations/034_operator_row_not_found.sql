BEGIN;
CREATE TABLE operator_row_not_found_events (
    id uuid PRIMARY KEY,
    project_id text NOT NULL REFERENCES projects(id),
    adapter_run_id bigint NOT NULL REFERENCES adapter_runs(id),
    adapter_row_run_id bigint NOT NULL REFERENCES adapter_row_runs(id),
    product_row_id bigint NOT NULL REFERENCES product_rows(id),
    m01_row_id text NOT NULL CHECK(length(m01_row_id)>0),
    action text NOT NULL DEFAULT 'ROW_NOT_FOUND' CHECK(action='ROW_NOT_FOUND'),
    request_id uuid NOT NULL,
    request_payload jsonb NOT NULL CHECK(jsonb_typeof(request_payload)='object'),
    session_sha256 text NOT NULL CHECK(session_sha256 ~ '^[0-9a-f]{64}$'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    revision_before text NOT NULL CHECK(revision_before ~ '^[0-9a-f]{64}$'),
    revision_after text NOT NULL CHECK(revision_after ~ '^[0-9a-f]{64}$'),
    cascade_digest text NOT NULL CHECK(cascade_digest ~ '^[0-9a-f]{64}$'),
    authority_payload jsonb NOT NULL CHECK(jsonb_typeof(authority_payload)='object'),
    response_payload jsonb NOT NULL CHECK(jsonb_typeof(response_payload)='object'),
    UNIQUE(project_id,request_id),
    UNIQUE(project_id,adapter_run_id,adapter_row_run_id),
    CHECK(request_payload ?& ARRAY['requestId','rowId','runtimeRunId','expectedRevision']
        AND request_payload - ARRAY['requestId','rowId','runtimeRunId','expectedRevision']='{}'::jsonb
        AND jsonb_typeof(request_payload->'requestId')='string'
        AND jsonb_typeof(request_payload->'rowId')='string'
        AND jsonb_typeof(request_payload->'expectedRevision')='string'
        AND request_payload->>'requestId'=request_id::text
        AND request_payload->>'rowId'='runtime-row-'||adapter_row_run_id
        AND jsonb_typeof(request_payload->'runtimeRunId')='number'
        AND request_payload->>'runtimeRunId'=adapter_run_id::text
        AND request_payload->>'expectedRevision'=revision_before),
    CHECK(response_payload ?& ARRAY['requestId','projectId','rowId','runtimeRunId','decisionId',
        'rowState','canMarkNotFound','revisionBefore','revisionAfter','cascadeDigest','decidedAt']
        AND response_payload->'canMarkNotFound'='false'::jsonb
        AND jsonb_typeof(response_payload->'runtimeRunId')='number'
        AND response_payload->>'runtimeRunId'=adapter_run_id::text
        AND (response_payload->>'decidedAt')::timestamptz=created_at
        AND response_payload->>'decisionId'=id::text AND response_payload->>'projectId'=project_id
        AND response_payload->>'requestId'=request_id::text
        AND response_payload->>'rowId'='runtime-row-'||adapter_row_run_id
        AND response_payload->>'rowState'='notFound'
        AND response_payload->>'revisionBefore'=revision_before
        AND response_payload->>'revisionAfter'=revision_after
        AND response_payload->>'cascadeDigest'=cascade_digest)
);
CREATE FUNCTION guard_operator_row_not_found() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS(SELECT 1 FROM adapter_row_runs rr JOIN adapter_runs r ON r.id=rr.adapter_run_id
        JOIN product_rows p ON p.id=rr.product_row_id
        WHERE rr.id=NEW.adapter_row_run_id AND rr.adapter_run_id=NEW.adapter_run_id
        AND rr.product_row_id=NEW.product_row_id AND r.project_id=NEW.project_id
        AND r.scope->>'orchestrator'='m02-bridge-v1' AND p.input_snapshot->'m01'->>'rowId'=NEW.m01_row_id)
    THEN RAISE EXCEPTION 'ROW_NOT_FOUND requires exact project/runtime/row identity'; END IF;
    RETURN NEW;
END; $$;
CREATE TRIGGER operator_row_not_found_identity BEFORE INSERT ON operator_row_not_found_events
    FOR EACH ROW EXECUTE FUNCTION guard_operator_row_not_found();
CREATE TRIGGER operator_row_not_found_immutable BEFORE UPDATE OR DELETE ON operator_row_not_found_events
    FOR EACH ROW EXECUTE FUNCTION reject_audit_mutation();
CREATE TRIGGER operator_row_not_found_no_truncate BEFORE TRUNCATE ON operator_row_not_found_events
    FOR EACH STATEMENT EXECUTE FUNCTION reject_audit_mutation();
INSERT INTO schema_versions(version,description) VALUES(34,'Explicit immutable operator ROW_NOT_FOUND commands and saved responses');
COMMIT;
