BEGIN;

-- Migration 002 was already applied to existing local volumes. Re-declare the
-- trigger function so legacy (non-snapshot) fields remain deletable while
-- snapshot-linked schema stays append-only.
CREATE OR REPLACE FUNCTION guard_snapshot_project_field_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF OLD.input_snapshot_id IS NOT NULL THEN
        RAISE EXCEPTION 'Snapshot project field is append-only';
    END IF;
    IF TG_OP = 'UPDATE'
       AND NEW.input_snapshot_id IS DISTINCT FROM OLD.input_snapshot_id THEN
        RAISE EXCEPTION 'Project field input snapshot reference is immutable';
    END IF;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END;
$$;

INSERT INTO schema_versions (version, description)
VALUES (3, 'Preserve legacy field deletes under snapshot append-only guard')
ON CONFLICT (version) DO NOTHING;

COMMIT;
