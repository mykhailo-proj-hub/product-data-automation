BEGIN;
CREATE TABLE m02_http_origin_circuit_events (
    origin text NOT NULL CHECK (length(origin) BETWEEN 9 AND 512 AND origin LIKE 'https://%'),
    revision bigint NOT NULL CHECK (revision > 0),
    kind text NOT NULL CHECK (kind IN ('DENIAL','RATE_LIMIT','RESET_STREAK','ADMIN_RESUME')),
    usage_tick_ms bigint NOT NULL CHECK (usage_tick_ms >= 0),
    project_id text,
    dispatch_id uuid,
    command_id uuid UNIQUE,
    body jsonb NOT NULL CHECK (jsonb_typeof(body) = 'object'),
    body_sha256 text NOT NULL CHECK (body_sha256 ~ '^[0-9a-f]{64}$'),
    PRIMARY KEY (origin, revision),
    UNIQUE (project_id, dispatch_id),
    FOREIGN KEY (project_id, dispatch_id)
        REFERENCES m02_http_dispatch_results(project_id, dispatch_id),
    CHECK (m02_http_json_sha256(body) = body_sha256),
    CHECK ((kind = 'ADMIN_RESUME' AND command_id IS NOT NULL
            AND project_id IS NULL AND dispatch_id IS NULL)
        OR (kind <> 'ADMIN_RESUME' AND command_id IS NULL
            AND project_id IS NOT NULL AND dispatch_id IS NOT NULL))
);
CREATE TRIGGER m02_http_origin_circuit_immutable
    BEFORE UPDATE OR DELETE ON m02_http_origin_circuit_events
    FOR EACH ROW EXECUTE FUNCTION guard_m02_immutable();
CREATE TRIGGER m02_http_origin_circuit_truncate_guard
    BEFORE TRUNCATE ON m02_http_origin_circuit_events
    FOR EACH STATEMENT EXECUTE FUNCTION guard_m02_http_truncate();
INSERT INTO schema_versions(version, description)
VALUES (46, 'M02 HTTP origin circuit breaker events');
COMMIT;
