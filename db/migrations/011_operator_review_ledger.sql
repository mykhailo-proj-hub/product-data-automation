BEGIN;

-- Operator acknowledgements are not READY/export approvals. Consumers must use
-- the current revision and latest decision, never existence of an old approval.
CREATE TABLE operator_review_revisions (
    run_id text NOT NULL CHECK (run_id ~ '^[A-Za-z0-9_-]{1,96}$'),
    revision_sha256 text NOT NULL CHECK (revision_sha256 ~ '^[0-9a-f]{64}$'),
    project_id text NOT NULL REFERENCES projects(id) ON DELETE RESTRICT,
    payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (run_id, revision_sha256)
);

CREATE TABLE operator_review_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id text NOT NULL,
    revision_sha256 text NOT NULL,
    target_key text NOT NULL CHECK (target_key ~ '^[0-9a-f]{64}$'),
    action text NOT NULL CHECK (action IN ('APPROVE', 'REJECT', 'CORRECT', 'STOP', 'FAMILY_ONLY')),
    reviewer text NOT NULL CHECK (length(btrim(reviewer)) BETWEEN 1 AND 120),
    reason text NOT NULL CHECK (length(btrim(reason)) BETWEEN 1 AND 2000),
    idempotency_key text NOT NULL CHECK (idempotency_key ~ '^[A-Za-z0-9_-]{1,96}$'),
    request_payload jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (run_id, revision_sha256) REFERENCES operator_review_revisions(run_id, revision_sha256) ON DELETE RESTRICT,
    UNIQUE (run_id, idempotency_key)
);
CREATE INDEX idx_operator_review_target_history ON operator_review_events(run_id, target_key, id DESC);
CREATE INDEX idx_operator_review_revision ON operator_review_events(run_id, revision_sha256);

CREATE TRIGGER trg_immutable_operator_review_revisions BEFORE UPDATE OR DELETE ON operator_review_revisions
FOR EACH ROW EXECUTE FUNCTION reject_audit_mutation();
CREATE TRIGGER trg_immutable_operator_review_events BEFORE UPDATE OR DELETE ON operator_review_events
FOR EACH ROW EXECUTE FUNCTION reject_audit_mutation();

CREATE FUNCTION guard_operator_review_event() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE target jsonb;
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
    RETURN NEW;
END;
$$;
CREATE TRIGGER trg_guard_operator_review_event BEFORE INSERT ON operator_review_events
FOR EACH ROW EXECUTE FUNCTION guard_operator_review_event();

INSERT INTO schema_versions(version, description) VALUES (11, 'Immutable revision-bound operator review ledger');
COMMIT;
