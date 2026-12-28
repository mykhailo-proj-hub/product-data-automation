BEGIN;

ALTER TABLE public.m02_document_broker_commands
    DROP CONSTRAINT m02_document_broker_commands_verb_check,
    ADD CONSTRAINT m02_document_broker_commands_verb_check
        CHECK (verb IN (
            'PREPARE', 'UPLOAD_CHUNK', 'SEAL_INPUT', 'RELEASE',
            'STATUS', 'STOP', 'ACK_RETAINED', 'ACK_NEVER_STARTED'
        ));

INSERT INTO public.schema_versions(version, description)
VALUES (45, 'Exact broker acknowledgement for a never-started run');

COMMIT;
