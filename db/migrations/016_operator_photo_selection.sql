BEGIN;

ALTER TABLE operator_review_queue_events DROP CONSTRAINT operator_review_queue_events_action_check;
ALTER TABLE operator_review_queue_events ADD CONSTRAINT operator_review_queue_events_action_check
    CHECK (action IN ('DEFER','RESUME','EXCLUDE','RESTORE'));

CREATE OR REPLACE FUNCTION guard_review_queue_event() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE target jsonb; snapshot jsonb; previous_id bigint; photo_action text; photo_revision text;
BEGIN
    -- Same lock as the application: CAS also holds for direct ledger callers.
    PERFORM pg_advisory_xact_lock(hashtextextended(NEW.run_id, 11));
    SELECT payload INTO snapshot FROM operator_review_revisions
      WHERE run_id=NEW.run_id AND revision_sha256=NEW.revision_sha256;
    target := snapshot->'reviewTargets'->NEW.target_key;
    IF target IS NULL OR COALESCE((target->>'automaticAccepted')::boolean,false)
       OR COALESCE((target->>'optionalOmission')::boolean,false) THEN
        RAISE EXCEPTION 'Queue action requires a current nonautomatic target';
    END IF;
    SELECT id INTO previous_id FROM operator_review_queue_events
      WHERE run_id=NEW.run_id AND target_key=NEW.target_key ORDER BY id DESC LIMIT 1;
    IF NEW.request_payload->>'action' IS DISTINCT FROM NEW.action
       OR NEW.request_payload->>'target_key' IS DISTINCT FROM NEW.target_key
       OR NEW.request_payload->>'expected_revision' IS DISTINCT FROM NEW.revision_sha256
       OR (NEW.request_payload->>'expected_queue_event_id')::bigint IS DISTINCT FROM previous_id THEN
        RAISE EXCEPTION 'Queue request or latest event changed';
    END IF;
    SELECT action,revision_sha256 INTO photo_action,photo_revision FROM operator_review_queue_events
      WHERE run_id=NEW.run_id AND target_key=NEW.target_key AND action IN ('EXCLUDE','RESTORE') ORDER BY id DESC LIMIT 1;
    IF NEW.action IN ('EXCLUDE','RESTORE') THEN
        IF target->>'kind' IS DISTINCT FROM 'ASSET'
           OR snapshot->'report'->>'reportKind' = 'FINAL_REVIEW'
           OR COALESCE(target->'value'->>'mimeType','') NOT LIKE 'image/%' THEN
            RAISE EXCEPTION 'Photo selection requires a source image asset';
        END IF;
        IF NEW.action='RESTORE' AND (photo_action IS DISTINCT FROM 'EXCLUDE' OR photo_revision IS DISTINCT FROM NEW.revision_sha256) THEN
            RAISE EXCEPTION 'Only a current explicit exclusion can be restored';
        END IF;
        IF NEW.action='EXCLUDE' AND photo_action='EXCLUDE' AND photo_revision=NEW.revision_sha256 THEN
            RAISE EXCEPTION 'Photo is already explicitly excluded';
        END IF;
    ELSIF EXISTS (
        SELECT 1 FROM (
            SELECT DISTINCT ON (target_key) target_key,action,revision_sha256
              FROM operator_review_queue_events WHERE run_id=NEW.run_id AND action IN ('EXCLUDE','RESTORE')
              ORDER BY target_key,id DESC
        ) e JOIN LATERAL (SELECT snapshot->'reviewTargets'->e.target_key AS value) twin ON true
        WHERE e.action='EXCLUDE' AND e.revision_sha256=NEW.revision_sha256
          AND (e.target_key=NEW.target_key OR target->>'kind'='ASSET'
            AND twin.value->>'rowId'=target->>'rowId'
            AND twin.value->'value'->>'sha256' ~ '^[0-9a-f]{64}$'
            AND twin.value->'value'->>'sha256'=target->'value'->>'sha256'
            AND twin.value->'value'->>'mimeType' LIKE 'image/%'
            AND twin.value->'value'->>'mimeType'=target->'value'->>'mimeType'
            AND twin.value->'value'->>'validationStatus'='VALID'
            AND target->'value'->>'validationStatus'='VALID')
    ) THEN
        RAISE EXCEPTION 'Excluded photos cannot be deferred or resumed';
    END IF;
    RETURN NEW;
END;
$$;

INSERT INTO schema_versions(version,description) VALUES (16,'Reversible revision-bound photo selection and safe optional gallery omission');
COMMIT;
