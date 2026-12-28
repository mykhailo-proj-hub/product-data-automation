BEGIN;

-- Prevent an existing legacy field from being attached to an immutable
-- snapshot after that snapshot was created.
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
VALUES (4, 'Make project field snapshot references immutable')
ON CONFLICT (version) DO NOTHING;

COMMIT;
