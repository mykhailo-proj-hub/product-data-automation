BEGIN;

-- Historical reviewer strings were labels, never agent credentials. Preserve
-- their HUMAN attribution even when a label happened to say AI_AGENT.
ALTER TABLE operator_review_events ADD COLUMN actor_kind text NOT NULL DEFAULT 'HUMAN';
ALTER TABLE operator_review_events ADD COLUMN actor_id text;
ALTER TABLE operator_review_events DISABLE TRIGGER trg_immutable_operator_review_events;
UPDATE operator_review_events SET actor_id = btrim(reviewer);
ALTER TABLE operator_review_events ENABLE TRIGGER trg_immutable_operator_review_events;
ALTER TABLE operator_review_events ALTER COLUMN actor_id SET NOT NULL;
ALTER TABLE operator_review_events ADD CONSTRAINT operator_review_actor_kind
    CHECK (actor_kind IN ('HUMAN', 'AI_AGENT'));
ALTER TABLE operator_review_events ADD CONSTRAINT operator_review_actor_id
    CHECK (actor_id = btrim(actor_id) AND length(actor_id) BETWEEN 1 AND 120);

CREATE FUNCTION guard_operator_review_actor() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    -- Old HUMAN insert callers retain their existing protocol. New agent
    -- inserts must explicitly bind both durable columns and request identity.
    IF NEW.actor_id IS NULL AND NEW.actor_kind = 'HUMAN' THEN
        NEW.actor_id := btrim(NEW.reviewer);
    END IF;
    IF NEW.request_payload ? 'actor_kind' OR NEW.request_payload ? 'actor_id' THEN
        IF NEW.request_payload->>'actor_kind' IS DISTINCT FROM NEW.actor_kind
           OR NEW.request_payload->>'actor_id' IS DISTINCT FROM NEW.actor_id THEN
            RAISE EXCEPTION 'Review principal must match its immutable request';
        END IF;
    ELSIF NEW.actor_kind <> 'HUMAN' OR NEW.actor_id IS DISTINCT FROM btrim(NEW.reviewer) THEN
        RAISE EXCEPTION 'Agent review requires explicit principal in immutable request';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER trg_guard_operator_review_actor BEFORE INSERT ON operator_review_events
FOR EACH ROW EXECUTE FUNCTION guard_operator_review_actor();

INSERT INTO schema_versions(version, description)
VALUES (49, 'Immutable human and local worker agent review attribution');
COMMIT;
