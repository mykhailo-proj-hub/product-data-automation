BEGIN;

-- Immutable complete collection per row run; a later evidence revision needs a new run.
CREATE TABLE runtime_accessories_collections (
    adapter_row_run_id bigint PRIMARY KEY REFERENCES adapter_row_runs(id) ON DELETE RESTRICT,
    created_by_job_run_id bigint NOT NULL REFERENCES job_runs(id) ON DELETE RESTRICT,
    payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    payload_sha256 text NOT NULL CHECK (payload_sha256 ~ '^[0-9a-f]{64}$'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX ix_accessories_collection_job ON runtime_accessories_collections(created_by_job_run_id);
CREATE TRIGGER trg_immutable_accessories_collection BEFORE UPDATE OR DELETE ON runtime_accessories_collections
FOR EACH ROW EXECUTE FUNCTION reject_audit_mutation();

CREATE FUNCTION guard_accessories_collection() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE binding record; scope jsonb; n integer; cell jsonb;
BEGIN
    SELECT run.id AS run_id, run.project_id, run.input_snapshot_id, ctx.context_sha256,
           ctx.context_payload, row.part_number, row.input_snapshot
    INTO binding
    FROM adapter_row_runs rr JOIN adapter_runs run ON run.id=rr.adapter_run_id
    JOIN project_context_versions ctx ON ctx.id=run.project_context_version_id
    JOIN product_rows row ON row.id=rr.product_row_id
    JOIN job_runs job ON job.id=NEW.created_by_job_run_id AND job.adapter_row_run_id=rr.id
        AND job.adapter_run_id=run.id AND job.project_context_version_id=ctx.id AND job.product_row_id=row.id
    WHERE rr.id=NEW.adapter_row_run_id AND rr.status='RUNNING' AND run.status='RUNNING'
      AND rr.lease_expires_at > clock_timestamp() AND job.status='RUNNING' AND job.stage_code='EXTRACTION';
    scope := NEW.payload->'scope';
    IF binding.run_id IS NULL
       OR NEW.payload->>'version' IS DISTINCT FROM 'ACCESSORIES_RUNTIME_V1'
       OR NEW.payload_sha256 IS DISTINCT FROM encode(sha256(convert_to(canonical_jsonb(NEW.payload),'UTF8')),'hex')
       OR scope->>'run_id' IS DISTINCT FROM binding.project_id || '-runtime-' || binding.run_id::text
       OR scope->>'row_id' IS DISTINCT FROM 'runtime-row-' || NEW.adapter_row_run_id::text
       OR scope->>'context_sha256' IS DISTINCT FROM binding.context_sha256
       OR scope->>'part_number' IS DISTINCT FROM binding.part_number
       OR scope->>'identity_status' IS DISTINCT FROM 'EXACT'
       OR scope->>'selected' IS DISTINCT FROM 'true' OR scope->>'action' IS DISTINCT FROM 'FILL_BLANK'
       OR NEW.payload->>'inputSnapshotId' IS DISTINCT FROM binding.input_snapshot_id::text
       OR NEW.payload->'sourcePolicy' IS DISTINCT FROM binding.context_payload->'sourcePolicy'
       OR jsonb_typeof(NEW.payload->'fields') IS DISTINCT FROM 'array'
       OR jsonb_typeof(NEW.payload->'manifest') IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION 'Accessories collection requires matching live row/job/context binding';
    END IF;
    SELECT count(*) INTO n FROM project_fields
      WHERE input_snapshot_id=binding.input_snapshot_id AND canonical_field='Accessories';
    IF n <> 1 THEN RAISE EXCEPTION 'Accessories destination must be unambiguous'; END IF;
    SELECT item INTO cell FROM project_fields pf, jsonb_array_elements(binding.input_snapshot->'cells') item
      WHERE pf.input_snapshot_id=binding.input_snapshot_id AND pf.canonical_field='Accessories'
        AND pf.selection_mode='yes' AND NOT pf.immutable AND pf.can_propose AND pf.automation_mode='S'
        AND item->>'columnIndex'=pf.column_index::text;
    IF cell IS NULL OR COALESCE(cell->>'value','') <> '' OR COALESCE(cell->>'valueType','blank') <> 'blank'
       OR cell->'value' IS DISTINCT FROM scope->'input_value'
       OR NOT EXISTS (SELECT 1 FROM jsonb_array_elements(binding.context_payload->'fields') f
                      WHERE f->>'name'='Accessories' AND f->>'automation'='S') THEN
        RAISE EXCEPTION 'Accessories collection requires selected blank S destination';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM candidate_identity_decisions d JOIN source_snapshots s ON s.id=d.source_snapshot_id
                   WHERE d.adapter_row_run_id=NEW.adapter_row_run_id AND d.decision='APPROVED'
                     AND s.content_sha256=NEW.payload->>'seedSha256' AND s.source_url=NEW.payload->>'seedUrl') THEN
        RAISE EXCEPTION 'Accessories seed requires persisted exact primary identity';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER trg_guard_accessories_collection BEFORE INSERT ON runtime_accessories_collections
FOR EACH ROW EXECUTE FUNCTION guard_accessories_collection();
INSERT INTO schema_versions(version, description) VALUES (14, 'Immutable run-bound Accessories collections');
COMMIT;
