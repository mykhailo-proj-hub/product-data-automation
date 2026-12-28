BEGIN;

-- Expand only the allowed status vocabulary; no stored data is rewritten.
ALTER TABLE writeback_plans DROP CONSTRAINT writeback_plans_status_check;
ALTER TABLE writeback_plans ADD CONSTRAINT writeback_plans_status_check
    CHECK (status IN ('PLANNED','PRECHECKED','APPLIED','PARTIAL_CONFLICTS',
        'BLOCKED_STRUCTURE','UNKNOWN','VERIFIED','NOT_APPLIED'));

CREATE FUNCTION guard_writeback_receipt_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'Writeback receipts are append-only';
END $$;
CREATE TRIGGER writeback_receipts_immutable BEFORE UPDATE OR DELETE ON writeback_receipts
    FOR EACH ROW EXECUTE FUNCTION guard_writeback_receipt_mutation();
CREATE TRIGGER writeback_receipts_no_truncate BEFORE TRUNCATE ON writeback_receipts
    FOR EACH STATEMENT EXECUTE FUNCTION guard_writeback_receipt_mutation();

CREATE FUNCTION guard_writeback_plan_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF (to_jsonb(NEW) - ARRAY['status','send_cells','check_result','result','updated_at'])
            IS NOT DISTINCT FROM
           (to_jsonb(OLD) - ARRAY['status','send_cells','check_result','result','updated_at']) THEN
            RETURN NEW;
        END IF;
    END IF;
    RAISE EXCEPTION 'Writeback plan identity and payload are immutable';
END $$;
CREATE TRIGGER writeback_plans_immutable BEFORE UPDATE OR DELETE ON writeback_plans
    FOR EACH ROW EXECUTE FUNCTION guard_writeback_plan_mutation();
CREATE TRIGGER writeback_plans_no_truncate BEFORE TRUNCATE ON writeback_plans
    FOR EACH STATEMENT EXECUTE FUNCTION guard_writeback_plan_mutation();

INSERT INTO schema_versions(version,description)
VALUES(33,'Immutable writeback plans and append-only verified receipts; terminal NOT_APPLIED');
COMMIT;
