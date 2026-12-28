BEGIN;

-- Storage identity is independent of the existing semantic revision digest.
-- V1 rows and both business authorization guards remain unchanged.
ALTER TABLE operator_review_revisions
    ADD COLUMN storage_version smallint NOT NULL DEFAULT 1,
    ADD COLUMN storage_review_kind text,
    ADD COLUMN storage_canonical bytea,
    ADD COLUMN storage_sha256 bytea,
    ADD CONSTRAINT review_storage_version_ck CHECK(storage_version IN (1,2)),
    ADD CONSTRAINT review_storage_shape_ck CHECK (
        (storage_version=1 AND storage_review_kind IS NULL AND storage_canonical IS NULL AND storage_sha256 IS NULL)
        OR (storage_version=2 AND storage_review_kind IS NOT NULL AND length(storage_review_kind)>0
            AND storage_canonical IS NOT NULL AND storage_sha256 IS NOT NULL AND octet_length(storage_sha256)=32)),
    ADD CONSTRAINT review_project_run_revision_uq UNIQUE(project_id,run_id,revision_sha256);

CREATE TABLE operator_review_capsules (
    project_id text NOT NULL REFERENCES projects(id) ON DELETE RESTRICT,
    run_id text NOT NULL CHECK (
        run_id ~ '^[A-Za-z0-9_-]{1,96}$'
        OR (length(run_id) <= 169
            AND run_id ~ '^[A-Za-z0-9_-]{1,96}-release-[0-9a-f]{64}$'
            AND run_id ~ '^[A-Za-z0-9_-]+-runtime-[1-9][0-9]*-release-[0-9a-f]{64}$'
            AND run_id !~ '[^A-Za-z0-9_-]'
            AND run_id !~ '-release-[0-9a-f]{64}-runtime-')),
    review_kind text NOT NULL CHECK(length(review_kind)>0),
    kind text NOT NULL CHECK(kind IN ('root-remainder','authority-map','authority-row',
        'authority-basis-request','authority-basis-plan','authority-basis-work',
        'authority-basis-bindings','authority-basis-events')),
    sha256 bytea NOT NULL CHECK(octet_length(sha256)=32),
    canonical_bytes bytea NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(project_id,run_id,review_kind,kind,sha256),
    CHECK(pg_catalog.sha256(canonical_bytes)=sha256)
);
CREATE TABLE operator_review_revision_capsules (
    project_id text NOT NULL,
    run_id text NOT NULL,
    revision_sha256 text NOT NULL,
    review_kind text NOT NULL,
    kind text NOT NULL,
    capsule_sha256 bytea NOT NULL,
    PRIMARY KEY(run_id,revision_sha256,kind,capsule_sha256),
    FOREIGN KEY(project_id,run_id,revision_sha256)
        REFERENCES operator_review_revisions(project_id,run_id,revision_sha256)
        ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED,
    FOREIGN KEY(project_id,run_id,review_kind,kind,capsule_sha256)
        REFERENCES operator_review_capsules(project_id,run_id,review_kind,kind,sha256)
        ON DELETE RESTRICT
);
CREATE TRIGGER trg_review_capsules_immutable BEFORE UPDATE OR DELETE ON operator_review_capsules
    FOR EACH ROW EXECUTE FUNCTION reject_audit_mutation();
CREATE TRIGGER trg_review_capsules_no_truncate BEFORE TRUNCATE ON operator_review_capsules
    FOR EACH STATEMENT EXECUTE FUNCTION reject_audit_mutation();
CREATE TRIGGER trg_review_revision_capsules_immutable BEFORE UPDATE OR DELETE ON operator_review_revision_capsules
    FOR EACH ROW EXECUTE FUNCTION reject_audit_mutation();
CREATE TRIGGER trg_review_revision_capsules_no_truncate BEFORE TRUNCATE ON operator_review_revision_capsules
    FOR EACH STATEMENT EXECUTE FUNCTION reject_audit_mutation();

CREATE FUNCTION operator_review_storage_keys(value jsonb, allowed text[], subset boolean DEFAULT false)
RETURNS boolean LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE actual text[];
BEGIN
    IF jsonb_typeof(value) IS DISTINCT FROM 'object' THEN RETURN false; END IF;
    SELECT COALESCE(array_agg(key),ARRAY[]::text[]) INTO actual FROM jsonb_object_keys(value) key;
    RETURN actual <@ allowed AND (subset OR allowed <@ actual);
END;
$$;

CREATE FUNCTION operator_review_storage_ref(value jsonb, expected_kind text DEFAULT NULL)
RETURNS text LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE kind text; sha text;
BEGIN
    IF NOT operator_review_storage_keys(value,ARRAY['kind','sha256'])
        OR jsonb_typeof(value->'kind') IS DISTINCT FROM 'string'
        OR jsonb_typeof(value->'sha256') IS DISTINCT FROM 'string' THEN
        RAISE EXCEPTION 'REVIEW_STORAGE_INVALID_REF';
    END IF;
    kind:=value->>'kind'; sha:=value->>'sha256';
    IF kind NOT IN ('root-remainder','authority-map','authority-row',
        'authority-basis-request','authority-basis-plan','authority-basis-work',
        'authority-basis-bindings','authority-basis-events')
        OR (expected_kind IS NOT NULL AND kind<>expected_kind)
        OR sha !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'REVIEW_STORAGE_INVALID_REF_KIND_OR_DIGEST';
    END IF;
    RETURN kind||':'||sha;
END;
$$;

-- The only graph edges are two levels deep. Original leaf JSON is opaque.
CREATE FUNCTION operator_review_storage_map_children(value jsonb)
RETURNS SETOF text LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE row_recipe jsonb; basis jsonb; part jsonb; row_id text; basis_key text;
    row_ids text[]:=ARRAY[]::text[]; basis_keys text[];
BEGIN
    IF NOT operator_review_storage_keys(value,ARRAY['rows'])
        OR jsonb_typeof(value->'rows') IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION 'REVIEW_STORAGE_INVALID_MAP';
    END IF;
    FOR row_recipe IN SELECT * FROM jsonb_array_elements(value->'rows') LOOP
        IF jsonb_typeof(row_recipe) IS DISTINCT FROM 'array' THEN
            RAISE EXCEPTION 'REVIEW_STORAGE_INVALID_ROW_RECIPE';
        END IF;
        IF jsonb_array_length(row_recipe)<>3
            OR jsonb_typeof(row_recipe->0) IS DISTINCT FROM 'string'
            OR jsonb_typeof(row_recipe->2) IS DISTINCT FROM 'array' THEN
            RAISE EXCEPTION 'REVIEW_STORAGE_INVALID_ROW_RECIPE';
        END IF;
        row_id:=row_recipe->>0;
        IF row_id=ANY(row_ids) THEN RAISE EXCEPTION 'REVIEW_STORAGE_DUPLICATE_ROW'; END IF;
        row_ids:=array_append(row_ids,row_id);
        RETURN NEXT operator_review_storage_ref(row_recipe->1,'authority-row');
        basis:=row_recipe->2; basis_keys:=ARRAY[]::text[];
        FOR part IN SELECT * FROM jsonb_array_elements(basis) LOOP
            IF jsonb_typeof(part) IS DISTINCT FROM 'array' THEN
                RAISE EXCEPTION 'REVIEW_STORAGE_INVALID_BASIS_RECIPE';
            END IF;
            IF jsonb_array_length(part)<>2 OR jsonb_typeof(part->0) IS DISTINCT FROM 'string' THEN
                RAISE EXCEPTION 'REVIEW_STORAGE_INVALID_BASIS_RECIPE';
            END IF;
            basis_key:=part->>0;
            IF basis_key NOT IN ('request','plan','work','bindings','events') OR basis_key=ANY(basis_keys) THEN
                RAISE EXCEPTION 'REVIEW_STORAGE_DUPLICATE_OR_UNKNOWN_BASIS';
            END IF;
            basis_keys:=array_append(basis_keys,basis_key);
            RETURN NEXT operator_review_storage_ref(part->1,'authority-basis-'||basis_key);
        END LOOP;
    END LOOP;
END;
$$;

CREATE FUNCTION operator_review_storage_capsule_value(c operator_review_capsules)
RETURNS jsonb LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE body jsonb; value jsonb;
BEGIN
    IF octet_length(c.sha256) IS DISTINCT FROM 32 OR pg_catalog.sha256(c.canonical_bytes) IS DISTINCT FROM c.sha256 THEN
        RAISE EXCEPTION 'REVIEW_STORAGE_CAPSULE_HASH';
    END IF;
    body:=convert_from(c.canonical_bytes,'UTF8')::jsonb;
    IF NOT operator_review_storage_keys(body,ARRAY['format','projectId','runId','reviewKind','kind','value'])
        OR jsonb_typeof(body->'format') IS DISTINCT FROM 'string'
        OR jsonb_typeof(body->'projectId') IS DISTINCT FROM 'string'
        OR jsonb_typeof(body->'runId') IS DISTINCT FROM 'string'
        OR jsonb_typeof(body->'reviewKind') IS DISTINCT FROM 'string'
        OR jsonb_typeof(body->'kind') IS DISTINCT FROM 'string'
        OR body->>'format' IS DISTINCT FROM 'SEALED_REVIEW_CAPSULE_V2'
        OR body->>'projectId' IS DISTINCT FROM c.project_id
        OR body->>'runId' IS DISTINCT FROM c.run_id
        OR body->>'reviewKind' IS DISTINCT FROM c.review_kind
        OR body->>'kind' IS DISTINCT FROM c.kind THEN
        RAISE EXCEPTION 'REVIEW_STORAGE_CAPSULE_SCOPE_OR_DOMAIN';
    END IF;
    value:=body->'value';
    IF c.kind IN ('root-remainder','authority-row') AND jsonb_typeof(value) IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION 'REVIEW_STORAGE_INVALID_REMAINDER';
    END IF;
    IF c.kind='authority-row' AND value ?| ARRAY['request','plan','work','bindings','events'] THEN
        RAISE EXCEPTION 'REVIEW_STORAGE_ROW_BASIS_OVERLAP';
    END IF;
    IF c.kind='authority-map' THEN PERFORM operator_review_storage_map_children(value); END IF;
    RETURN value;
END;
$$;
CREATE FUNCTION guard_operator_review_capsule() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM operator_review_storage_capsule_value(NEW);
    RETURN NEW;
END;
$$;
CREATE TRIGGER trg_guard_operator_review_capsule BEFORE INSERT ON operator_review_capsules
    FOR EACH ROW EXECUTE FUNCTION guard_operator_review_capsule();

CREATE FUNCTION guard_operator_review_capsule_edge() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended(NEW.run_id,11));
    IF EXISTS(SELECT 1 FROM operator_review_revisions WHERE run_id=NEW.run_id AND revision_sha256=NEW.revision_sha256) THEN
        RAISE EXCEPTION 'REVIEW_STORAGE_ALREADY_SEALED';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER trg_guard_operator_review_capsule_edge BEFORE INSERT ON operator_review_revision_capsules
    FOR EACH ROW EXECUTE FUNCTION guard_operator_review_capsule_edge();

-- Validate a compact root without reconstructing or aggregating a full V1 frame.
-- SQL proves raw SHA + parsed JSONB equality. Python proves canonical rendering.
CREATE FUNCTION operator_review_storage_valid(r operator_review_revisions)
RETURNS boolean LANGUAGE plpgsql STABLE AS $$
DECLARE meta jsonb; ref jsonb; item record; c operator_review_capsules; value jsonb;
    key text; child text; map_name text; manifest text[]:=ARRAY[]::text[];
    reachable text[]:=ARRAY[]::text[]; edges text[]:=ARRAY[]::text[];
BEGIN
    IF r.storage_version=1 THEN
        IF r.storage_review_kind IS NOT NULL OR r.storage_canonical IS NOT NULL OR r.storage_sha256 IS NOT NULL
            OR EXISTS(SELECT 1 FROM operator_review_revision_capsules
                WHERE run_id=r.run_id AND revision_sha256=r.revision_sha256) THEN
            RAISE EXCEPTION 'REVIEW_STORAGE_INVALID_V1';
        END IF;
        RETURN true;
    END IF;
    IF r.storage_version IS DISTINCT FROM 2 THEN RAISE EXCEPTION 'REVIEW_STORAGE_UNKNOWN_VERSION'; END IF;
    IF r.storage_review_kind IS NULL OR length(r.storage_review_kind)=0
        OR r.storage_canonical IS NULL OR octet_length(r.storage_sha256) IS DISTINCT FROM 32
        OR pg_catalog.sha256(r.storage_canonical) IS DISTINCT FROM r.storage_sha256
        OR convert_from(r.storage_canonical,'UTF8')::jsonb IS DISTINCT FROM r.payload THEN
        RAISE EXCEPTION 'REVIEW_STORAGE_ROOT_HASH_OR_MIRROR';
    END IF;
    IF NOT operator_review_storage_keys(r.payload,ARRAY['report','reviewTargets','_revisionStorage'],true)
        OR NOT r.payload ? '_revisionStorage' THEN RAISE EXCEPTION 'REVIEW_STORAGE_INVALID_ROOT'; END IF;
    meta:=r.payload->'_revisionStorage';
    IF NOT operator_review_storage_keys(meta,ARRAY['format','projectId','runId','reviewKind','rootRemainder','authorityMaps','manifest'])
        OR jsonb_typeof(meta->'format') IS DISTINCT FROM 'string'
        OR jsonb_typeof(meta->'projectId') IS DISTINCT FROM 'string'
        OR jsonb_typeof(meta->'runId') IS DISTINCT FROM 'string'
        OR jsonb_typeof(meta->'reviewKind') IS DISTINCT FROM 'string'
        OR meta->>'format' IS DISTINCT FROM 'SEALED_REVIEW_V2'
        OR meta->>'projectId' IS DISTINCT FROM r.project_id OR meta->>'runId' IS DISTINCT FROM r.run_id
        OR meta->>'reviewKind' IS DISTINCT FROM r.storage_review_kind
        OR NOT operator_review_storage_keys(meta->'authorityMaps',
            ARRAY['_emptySourceAuthority','_rowNotFoundAuthority','_rowLeaveEmptyAuthority'],true)
        OR jsonb_typeof(meta->'manifest') IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION 'REVIEW_STORAGE_ROOT_SCOPE_OR_DOMAIN';
    END IF;
    reachable:=array_append(reachable,operator_review_storage_ref(meta->'rootRemainder','root-remainder'));
    FOR item IN SELECT * FROM jsonb_each(meta->'authorityMaps') LOOP
        key:=operator_review_storage_ref(item.value,'authority-map');
        IF NOT key=ANY(reachable) THEN reachable:=array_append(reachable,key); END IF;
    END LOOP;
    FOR ref IN SELECT * FROM jsonb_array_elements(meta->'manifest') LOOP
        key:=operator_review_storage_ref(ref);
        IF key=ANY(manifest) THEN RAISE EXCEPTION 'REVIEW_STORAGE_DUPLICATE_MANIFEST'; END IF;
        manifest:=array_append(manifest,key);
        SELECT * INTO c FROM operator_review_capsules
            WHERE project_id=r.project_id AND run_id=r.run_id AND review_kind=r.storage_review_kind
                AND kind=ref->>'kind' AND sha256=decode(ref->>'sha256','hex');
        IF NOT FOUND THEN RAISE EXCEPTION 'REVIEW_STORAGE_MISSING_CAPSULE'; END IF;
        value:=operator_review_storage_capsule_value(c);
        IF c.kind='root-remainder' THEN
            IF value ?| ARRAY['report','reviewTargets'] THEN RAISE EXCEPTION 'REVIEW_STORAGE_ROOT_OVERLAP'; END IF;
            FOR map_name IN SELECT jsonb_object_keys(meta->'authorityMaps') LOOP
                IF value ? map_name THEN RAISE EXCEPTION 'REVIEW_STORAGE_MAP_OVERLAP'; END IF;
            END LOOP;
        ELSIF c.kind='authority-map' THEN
            FOR child IN SELECT * FROM operator_review_storage_map_children(value) LOOP
                IF NOT child=ANY(reachable) THEN reachable:=array_append(reachable,child); END IF;
            END LOOP;
        END IF;
    END LOOP;
    FOR item IN SELECT * FROM operator_review_revision_capsules
        WHERE run_id=r.run_id AND revision_sha256=r.revision_sha256 LOOP
        IF item.project_id IS DISTINCT FROM r.project_id OR item.review_kind IS DISTINCT FROM r.storage_review_kind THEN
            RAISE EXCEPTION 'REVIEW_STORAGE_EDGE_SCOPE';
        END IF;
        edges:=array_append(edges,item.kind||':'||encode(item.capsule_sha256,'hex'));
    END LOOP;
    IF NOT (manifest <@ edges AND edges <@ manifest AND manifest <@ reachable AND reachable <@ manifest) THEN
        RAISE EXCEPTION 'REVIEW_STORAGE_MANIFEST_CLOSURE';
    END IF;
    RETURN true;
END;
$$;

CREATE FUNCTION guard_operator_review_storage() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE existing operator_review_revisions;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended(NEW.run_id,11));
    SELECT * INTO existing FROM operator_review_revisions
        WHERE run_id=NEW.run_id AND revision_sha256=NEW.revision_sha256;
    IF FOUND THEN
        -- Old ON CONFLICT DO NOTHING writers may replay a V2 winner as V1.
        -- Only the first stored representation is authoritative.
        PERFORM operator_review_storage_valid(existing);
        RETURN NEW;
    END IF;
    PERFORM operator_review_storage_valid(NEW);
    RETURN NEW;
END;
$$;
CREATE TRIGGER trg_guard_operator_review_storage BEFORE INSERT ON operator_review_revisions
    FOR EACH ROW EXECUTE FUNCTION guard_operator_review_storage();

CREATE FUNCTION operator_review_storage_projection(r operator_review_revisions)
RETURNS jsonb LANGUAGE plpgsql STABLE AS $$
BEGIN
    PERFORM operator_review_storage_valid(r);
    RETURN r.payload;
END;
$$;

-- Narrow M04 transport: validate once and return only the three old observations.
CREATE FUNCTION operator_review_storage_target_map(r operator_review_revisions)
RETURNS TABLE(payload_type text,targets_present boolean,review_targets jsonb)
LANGUAGE plpgsql STABLE AS $$
BEGIN
    PERFORM operator_review_storage_valid(r);
    RETURN QUERY SELECT jsonb_typeof(r.payload),r.payload ? 'reviewTargets',r.payload->'reviewTargets';
END;
$$;

INSERT INTO schema_versions(version,description)
VALUES(38,'Versioned immutable sealed review capsules with exact replay bytes');
COMMIT;

