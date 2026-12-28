BEGIN;
CREATE TABLE m02_retained_successors (
    project_id text NOT NULL,
    request_id uuid NOT NULL,
    request_version bigint NOT NULL,
    package_id uuid NOT NULL,
    package_revision bigint NOT NULL,
    predecessor_request_id uuid NOT NULL,
    predecessor_request_version bigint NOT NULL,
    predecessor_package_id uuid NOT NULL,
    predecessor_package_revision bigint NOT NULL,
    authorization_id uuid NOT NULL,
    context_sha256 text NOT NULL,
    predecessor_run_id bigint NOT NULL REFERENCES adapter_runs(id),
    successor_run_id bigint NOT NULL UNIQUE REFERENCES adapter_runs(id),
    body jsonb NOT NULL,
    body_sha256 text NOT NULL,
    PRIMARY KEY (project_id, request_id, request_version),
    UNIQUE (project_id, package_id, package_revision),
    FOREIGN KEY (project_id, request_id, request_version, package_id, package_revision)
        REFERENCES m02_package_revisions(project_id, request_id, request_version, package_id, revision),
    FOREIGN KEY (project_id, predecessor_request_id, predecessor_request_version,
                 predecessor_package_id, predecessor_package_revision)
        REFERENCES m02_package_revisions(project_id, request_id, request_version, package_id, revision),
    FOREIGN KEY (project_id, authorization_id)
        REFERENCES m02_http_admin_receipts(project_id, command_id),
    FOREIGN KEY (project_id, context_sha256)
        REFERENCES project_context_versions(project_id, context_sha256),
    CHECK ((request_id, request_version) <>
           (predecessor_request_id, predecessor_request_version)),
    CHECK (predecessor_run_id <> successor_run_id),
    CHECK (jsonb_typeof(body) = 'object'),
    CHECK ((body->>'format') IS NOT DISTINCT FROM 'M02_RETAINED_SUCCESSOR_V1'),
    CHECK (m02_http_json_sha256(body) = body_sha256)
);
CREATE TRIGGER m02_retained_successor_immutable
    BEFORE UPDATE OR DELETE ON m02_retained_successors
    FOR EACH ROW EXECUTE FUNCTION guard_m02_immutable();
CREATE TRIGGER m02_retained_successor_insert
    BEFORE INSERT ON m02_retained_successors
    FOR EACH ROW EXECUTE FUNCTION guard_m02_administrator();
CREATE TRIGGER m02_retained_successor_truncate
    BEFORE TRUNCATE ON m02_retained_successors
    FOR EACH STATEMENT EXECUTE FUNCTION guard_m02_http_truncate();
INSERT INTO public.schema_versions(version,description)
VALUES(43,'Retained collection successor lineage');
COMMIT;
