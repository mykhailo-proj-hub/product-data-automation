BEGIN;

-- Preserve every historical generic identifier exactly. Only canonical final
-- references extend that domain: a legal <=96 runtime plus9 separator+64 SHA.
-- Event/queue foreign keys, sealed payloads, audit triggers and command-ID limits
-- remain unchanged; no stored IDs or review data are rewritten.
ALTER TABLE operator_review_revisions DROP CONSTRAINT operator_review_revisions_run_id_check;
ALTER TABLE operator_review_revisions ADD CONSTRAINT operator_review_revisions_run_id_check CHECK (
    run_id ~ '^[A-Za-z0-9_-]{1,96}$'
    OR (length(run_id) <= 169
        AND run_id ~ '^[A-Za-z0-9_-]{1,96}-release-[0-9a-f]{64}$'
        AND run_id ~ '^[A-Za-z0-9_-]+-runtime-[1-9][0-9]*-release-[0-9a-f]{64}$'
        AND run_id !~ '[^A-Za-z0-9_-]'
        AND run_id !~ '-release-[0-9a-f]{64}-runtime-')
);

ALTER TABLE operator_review_groups DROP CONSTRAINT operator_review_groups_run_id_check;
ALTER TABLE operator_review_groups ADD CONSTRAINT operator_review_groups_run_id_check CHECK (
    run_id ~ '^[A-Za-z0-9_-]{1,96}$'
    OR (length(run_id) <= 169
        AND run_id ~ '^[A-Za-z0-9_-]{1,96}-release-[0-9a-f]{64}$'
        AND run_id ~ '^[A-Za-z0-9_-]+-runtime-[1-9][0-9]*-release-[0-9a-f]{64}$'
        AND run_id !~ '[^A-Za-z0-9_-]'
        AND run_id !~ '-release-[0-9a-f]{64}-runtime-')
);

INSERT INTO schema_versions(version,description)
VALUES(36,'Canonical bounded final-release references in immutable operator review ledgers');
COMMIT;
