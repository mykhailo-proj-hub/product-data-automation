BEGIN;

-- Raw captures remain immutable. Approvals are resolved from the current review
-- revision at read time, never copied to a permanently approved cached value.
CREATE TABLE runtime_pdf_fallbacks (
    adapter_row_run_id bigint PRIMARY KEY REFERENCES adapter_row_runs(id) ON DELETE RESTRICT,
    payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    capture_sha256 text NOT NULL CHECK (capture_sha256 ~ '^[0-9a-f]{64}$'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TRIGGER trg_immutable_runtime_pdf_fallbacks BEFORE UPDATE OR DELETE ON runtime_pdf_fallbacks
FOR EACH ROW EXECUTE FUNCTION reject_audit_mutation();

CREATE FUNCTION guard_runtime_pdf_fallback() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE official jsonb; ctx text; part text; project text; run_id bigint;
BEGIN
    SELECT job.output, context.context_sha256, row.part_number, run.project_id, run.id
      INTO official, ctx, part, project, run_id
    FROM adapter_row_runs rr
    JOIN adapter_runs run ON run.id = rr.adapter_run_id
    JOIN project_context_versions context ON context.id = run.project_context_version_id
    JOIN product_rows row ON row.id = rr.product_row_id
    JOIN job_runs job ON job.adapter_row_run_id = rr.id
    WHERE rr.id = NEW.adapter_row_run_id AND rr.status = 'SUCCEEDED'
      AND job.stage_code = 'IDENTITY' AND job.status = 'SUCCEEDED'
    ORDER BY job.id DESC LIMIT 1;
    IF official IS NULL OR official->>'identityStatus' IS DISTINCT FROM 'NO_SOURCE'
       OR official->>'proofVersion' IS DISTINCT FROM 'MERRILL_OFFICIAL_DISCOVERY_V2'
       OR (official->>'candidateCount')::int IS DISTINCT FROM 0
       OR NEW.payload->>'contextSha256' IS DISTINCT FROM ctx
       OR NEW.payload->>'partNumber' IS DISTINCT FROM part
       OR NEW.payload->>'projectId' IS DISTINCT FROM project
       OR NEW.payload->>'officialRunId' IS DISTINCT FROM project || '-runtime-' || run_id::text
       OR NEW.payload->'officialDiscovery' IS DISTINCT FROM official THEN
        RAISE EXCEPTION 'Fallback requires a matching successful official NO_SOURCE and context';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER trg_guard_runtime_pdf_fallback BEFORE INSERT ON runtime_pdf_fallbacks
FOR EACH ROW EXECUTE FUNCTION guard_runtime_pdf_fallback();

CREATE OR REPLACE FUNCTION guard_operator_review_event() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE target jsonb; mapping jsonb; destination jsonb;
BEGIN
    SELECT payload->'reviewTargets'->NEW.target_key INTO target
    FROM operator_review_revisions
    WHERE run_id = NEW.run_id AND revision_sha256 = NEW.revision_sha256;
    IF target IS NULL THEN RAISE EXCEPTION 'Review target is absent from sealed run revision'; END IF;
    IF NEW.action = 'APPROVE' AND NOT COALESCE((target->>'canApprove')::boolean, false) THEN
        RAISE EXCEPTION 'Unsupported or conflicted target cannot be approved';
    END IF;
    IF NEW.action = 'CORRECT' AND target->>'kind' NOT IN ('FIELD', 'PDF_CELL') THEN
        RAISE EXCEPTION 'Only a field or PDF cell can be corrected';
    END IF;
    IF NEW.action = 'APPROVE' AND target->>'kind' = 'PDF_CELL' THEN
        mapping := NEW.request_payload->'pdf_mapping';
        IF mapping IS NULL OR mapping->>'basis' IS DISTINCT FROM 'PRODUCT' THEN
            RAISE EXCEPTION 'Explicit product-scope PDF mapping is required';
        END IF;
        SELECT item INTO destination FROM jsonb_array_elements(target->'mappingOptions') item
        WHERE item->>'fieldName' = mapping->>'fieldName'
          AND item->>'columnIndex' = mapping->>'columnIndex';
        IF destination IS NULL THEN RAISE EXCEPTION 'PDF mapping target is not in this input template'; END IF;
    END IF;
    RETURN NEW;
END;
$$;
INSERT INTO schema_versions(version, description) VALUES (12, 'Runtime PDF fallback capture and explicit column review');
COMMIT;
