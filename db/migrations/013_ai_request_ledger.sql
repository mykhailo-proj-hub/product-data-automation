BEGIN;
ALTER TABLE api_usage ALTER COLUMN cost_usd TYPE numeric(18,9);
CREATE TABLE ai_draft_requests (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id text NOT NULL REFERENCES projects(id) ON DELETE RESTRICT,
    product_row_id bigint NOT NULL REFERENCES product_rows(id) ON DELETE RESTRICT,
    request_key text NOT NULL CHECK (request_key ~ '^[A-Za-z0-9_-]{1,96}$'),
    fingerprint text NOT NULL CHECK (fingerprint ~ '^[0-9a-f]{64}$'),
    metadata jsonb NOT NULL,
    reserved_usd numeric(18,9) NOT NULL CHECK (reserved_usd > 0),
    status text NOT NULL CHECK (status IN ('RESERVED','SENT','UNKNOWN','REVIEW','REJECTED','STALE','OVER_BUDGET','CANCELLED')),
    usage_id bigint UNIQUE REFERENCES api_usage(id) ON DELETE RESTRICT,
    result jsonb,
    error_code text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE(project_id,request_key),
    CHECK ((status IN ('REVIEW','REJECTED','STALE','OVER_BUDGET')) = (usage_id IS NOT NULL))
);
CREATE INDEX idx_ai_requests_pending ON ai_draft_requests(status) WHERE status IN ('RESERVED','SENT','UNKNOWN','OVER_BUDGET');
CREATE TABLE ai_draft_request_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    request_id bigint NOT NULL REFERENCES ai_draft_requests(id) ON DELETE RESTRICT,
    status text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TRIGGER trg_ai_request_event_immutable BEFORE UPDATE OR DELETE ON ai_draft_request_events
FOR EACH ROW EXECUTE FUNCTION reject_audit_mutation();
CREATE FUNCTION audit_ai_request_transition() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF (NEW.project_id,NEW.product_row_id,NEW.request_key,NEW.fingerprint,NEW.metadata,NEW.reserved_usd)
           IS DISTINCT FROM (OLD.project_id,OLD.product_row_id,OLD.request_key,OLD.fingerprint,OLD.metadata,OLD.reserved_usd)
           OR NOT ((OLD.status='RESERVED' AND NEW.status IN ('SENT','CANCELLED')) OR
                   (OLD.status='SENT' AND NEW.status IN ('UNKNOWN','REVIEW','REJECTED','STALE','OVER_BUDGET'))) THEN
            RAISE EXCEPTION 'Invalid AI request transition or immutable request mutation';
        END IF;
    END IF;
    INSERT INTO ai_draft_request_events(request_id,status) VALUES (NEW.id,NEW.status);
    RETURN NEW;
END;
$$;
CREATE TRIGGER trg_ai_request_transition AFTER INSERT OR UPDATE ON ai_draft_requests
FOR EACH ROW EXECUTE FUNCTION audit_ai_request_transition();
CREATE TRIGGER trg_ai_request_no_delete BEFORE DELETE ON ai_draft_requests
FOR EACH ROW EXECUTE FUNCTION reject_audit_mutation();
INSERT INTO schema_versions(version,description) VALUES (13,'Atomic AI reservations, usage settlement and review-only runtime drafts');
COMMIT;
