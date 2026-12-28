BEGIN;

CREATE TABLE operator_review_groups (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id text NOT NULL CHECK (run_id ~ '^[A-Za-z0-9_-]{1,96}$'),
    idempotency_key text NOT NULL CHECK (idempotency_key ~ '^[A-Za-z0-9_-]{1,64}$'),
    request_payload jsonb NOT NULL CHECK (jsonb_typeof(request_payload) = 'object'),
    receipt jsonb NOT NULL CHECK (jsonb_typeof(receipt) = 'object'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE(run_id,idempotency_key)
);
CREATE TRIGGER trg_immutable_review_groups BEFORE UPDATE OR DELETE ON operator_review_groups
FOR EACH ROW EXECUTE FUNCTION reject_audit_mutation();

CREATE TABLE operator_review_queue_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id text NOT NULL,
    revision_sha256 text NOT NULL,
    target_key text NOT NULL CHECK (target_key ~ '^[0-9a-f]{64}$'),
    action text NOT NULL CHECK (action IN ('DEFER','RESUME')),
    reviewer text NOT NULL CHECK (length(btrim(reviewer)) BETWEEN 1 AND 120),
    reason text NOT NULL CHECK (length(btrim(reason)) BETWEEN 1 AND 2000),
    idempotency_key text NOT NULL CHECK (idempotency_key ~ '^[A-Za-z0-9_-]{1,96}$'),
    request_payload jsonb NOT NULL CHECK (jsonb_typeof(request_payload) = 'object'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (run_id,revision_sha256) REFERENCES operator_review_revisions(run_id,revision_sha256) ON DELETE RESTRICT,
    UNIQUE(run_id,idempotency_key)
);
CREATE INDEX ix_review_queue_target ON operator_review_queue_events(run_id,target_key,id DESC);
CREATE TRIGGER trg_immutable_review_queue BEFORE UPDATE OR DELETE ON operator_review_queue_events
FOR EACH ROW EXECUTE FUNCTION reject_audit_mutation();

CREATE OR REPLACE FUNCTION guard_operator_review_event() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE target jsonb; mapping jsonb; destination jsonb; parent record;
BEGIN
    SELECT payload->'reviewTargets'->NEW.target_key INTO target
    FROM operator_review_revisions WHERE run_id=NEW.run_id AND revision_sha256=NEW.revision_sha256;
    IF target IS NULL THEN RAISE EXCEPTION 'Review target is absent from sealed run revision'; END IF;
    IF NEW.action='APPROVE' AND NOT COALESCE((target->>'canApprove')::boolean,false) THEN
        RAISE EXCEPTION 'Unsupported or conflicted target cannot be approved';
    END IF;
    IF NEW.action='CORRECT' AND target->>'kind' NOT IN ('FIELD','PDF_CELL') THEN
        RAISE EXCEPTION 'Only a field or PDF cell can be corrected';
    END IF;
    IF NEW.action='APPROVE' AND target->>'kind'='PDF_CELL' THEN
        mapping := NEW.request_payload->'pdf_mapping';
        IF mapping IS NULL OR mapping->>'basis' IS DISTINCT FROM 'PRODUCT' THEN
            RAISE EXCEPTION 'Explicit product-scope PDF mapping is required';
        END IF;
        SELECT item INTO destination FROM jsonb_array_elements(target->'mappingOptions') item
          WHERE item->>'fieldName'=mapping->>'fieldName' AND item->>'columnIndex'=mapping->>'columnIndex';
        IF destination IS NULL THEN RAISE EXCEPTION 'PDF mapping target is not in this input template'; END IF;
    END IF;
    IF NEW.action='APPROVE' AND target->>'kind'='SOURCE_APPLICABILITY' THEN
        IF NEW.request_payload->'source_applicability'->>'exact_item_confirmed' IS DISTINCT FROM 'true'
           OR length(btrim(COALESCE(NEW.request_payload->'source_applicability'->>'locator',''))) < 8
           OR length(btrim(COALESCE(NEW.request_payload->'source_applicability'->>'explanation',''))) < 8 THEN
            RAISE EXCEPTION 'Explicit source applicability proof is required';
        END IF;
    END IF;
    IF NEW.action='APPROVE' AND target->>'kind'='SOURCE_FACT' THEN
        SELECT id,action,revision_sha256 INTO parent FROM operator_review_events
          WHERE run_id=NEW.run_id AND target_key=target->>'sourceTargetKey' ORDER BY id DESC LIMIT 1;
        IF parent.id IS NULL OR parent.action <> 'APPROVE'
           OR parent.id::text IS DISTINCT FROM target->>'sourceApprovalId'
           OR parent.revision_sha256 IS DISTINCT FROM target->>'sourceRevisionSha256'
           OR target->>'label' NOT IN ('Name','Description','Specification') THEN
            RAISE EXCEPTION 'Source fact requires its exact current source approval';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;

CREATE FUNCTION guard_review_queue_event() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE target jsonb;
BEGIN
    SELECT payload->'reviewTargets'->NEW.target_key INTO target FROM operator_review_revisions
      WHERE run_id=NEW.run_id AND revision_sha256=NEW.revision_sha256;
    IF target IS NULL OR COALESCE((target->>'automaticAccepted')::boolean,false) THEN
        RAISE EXCEPTION 'Queue action requires a current nonautomatic question';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER trg_guard_review_queue BEFORE INSERT ON operator_review_queue_events
FOR EACH ROW EXECUTE FUNCTION guard_review_queue_event();

INSERT INTO schema_versions(version,description) VALUES (15,'Explicit retained source review, atomic selected groups and independent durable queue');
COMMIT;
