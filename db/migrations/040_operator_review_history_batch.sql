BEGIN;

-- Slot040: historical Phase2 shadow039 remains reserved separately.
-- Based on C5 27d8c80 and the native33-case all-checks shadow; wrapper proof is separate.
-- Existing038 guards/writers/audit/CORRECT functions are not replaced.
-- New helpers are invoker, stable, fixed-path and have no data-write statements.

CREATE FUNCTION public.operator_review_batch_assert(condition boolean, code text)
RETURNS boolean LANGUAGE plpgsql STABLE SECURITY INVOKER
SET search_path = pg_catalog, public AS $$
BEGIN
    IF condition IS DISTINCT FROM true THEN RAISE EXCEPTION '%',code; END IF;
    RETURN true;
END;
$$;

CREATE FUNCTION public.operator_review_batch_root_header(r public.operator_review_revisions)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY INVOKER
SET search_path = pg_catalog, public AS $$
DECLARE meta jsonb; ref jsonb; item record; key text; seen text[]:=ARRAY[]::text[];
BEGIN
    IF r.storage_version=1 THEN
        IF r.storage_review_kind IS NOT NULL OR r.storage_canonical IS NOT NULL OR r.storage_sha256 IS NOT NULL THEN
            RAISE EXCEPTION 'REVIEW_STORAGE_INVALID_V1';
        END IF;
        -- A non-SQL-NULL result forces V1 validation even with no manifest rows.
        RETURN '{}'::jsonb;
    END IF;
    IF r.storage_version IS DISTINCT FROM 2 THEN RAISE EXCEPTION 'REVIEW_STORAGE_UNKNOWN_VERSION'; END IF;
    IF r.storage_review_kind IS NULL OR length(r.storage_review_kind)=0
        OR r.storage_canonical IS NULL OR octet_length(r.storage_sha256) IS DISTINCT FROM 32
        OR pg_catalog.sha256(r.storage_canonical) IS DISTINCT FROM r.storage_sha256
        OR convert_from(r.storage_canonical,'UTF8')::jsonb IS DISTINCT FROM r.payload THEN
        RAISE EXCEPTION 'REVIEW_STORAGE_ROOT_HASH_OR_MIRROR';
    END IF;
    IF NOT public.operator_review_storage_keys(r.payload,ARRAY['report','reviewTargets','_revisionStorage'],true)
        OR NOT r.payload ? '_revisionStorage' THEN RAISE EXCEPTION 'REVIEW_STORAGE_INVALID_ROOT'; END IF;
    meta:=r.payload->'_revisionStorage';
    IF NOT public.operator_review_storage_keys(meta,ARRAY['format','projectId','runId','reviewKind','rootRemainder','authorityMaps','manifest'])
        OR jsonb_typeof(meta->'format') IS DISTINCT FROM 'string'
        OR jsonb_typeof(meta->'projectId') IS DISTINCT FROM 'string'
        OR jsonb_typeof(meta->'runId') IS DISTINCT FROM 'string'
        OR jsonb_typeof(meta->'reviewKind') IS DISTINCT FROM 'string'
        OR meta->>'format' IS DISTINCT FROM 'SEALED_REVIEW_V2'
        OR meta->>'projectId' IS DISTINCT FROM r.project_id OR meta->>'runId' IS DISTINCT FROM r.run_id
        OR meta->>'reviewKind' IS DISTINCT FROM r.storage_review_kind
        OR NOT public.operator_review_storage_keys(meta->'authorityMaps',
            ARRAY['_emptySourceAuthority','_rowNotFoundAuthority','_rowLeaveEmptyAuthority'],true)
        OR jsonb_typeof(meta->'manifest') IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION 'REVIEW_STORAGE_ROOT_SCOPE_OR_DOMAIN';
    END IF;
    PERFORM public.operator_review_storage_ref(meta->'rootRemainder','root-remainder');
    FOR item IN SELECT * FROM jsonb_each(meta->'authorityMaps') LOOP
        PERFORM public.operator_review_storage_ref(item.value,'authority-map');
    END LOOP;
    FOR ref IN SELECT * FROM jsonb_array_elements(meta->'manifest') LOOP
        key:=public.operator_review_storage_ref(ref);
        IF key=ANY(seen) THEN RAISE EXCEPTION 'REVIEW_STORAGE_DUPLICATE_MANIFEST'; END IF;
        seen:=array_append(seen,key);
    END LOOP;
    RETURN meta;
END;
$$;

CREATE FUNCTION public.operator_review_batch_capsule_value(c public.operator_review_capsules)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY INVOKER
SET search_path = pg_catalog, public AS $$
BEGIN
    -- LEFT JOIN sentinel must raise, never silently remove the bad root/ref.
    IF c.project_id IS NULL THEN RAISE EXCEPTION 'REVIEW_STORAGE_MISSING_CAPSULE'; END IF;
    RETURN public.operator_review_storage_capsule_value(c);
END;
$$;

CREATE FUNCTION public.operator_review_batch_root_relations(version smallint,no_edges boolean,
    root_partition_ok boolean,map_partition_ok boolean,edge_scope_ok boolean,closure_ok boolean)
RETURNS boolean LANGUAGE plpgsql STABLE SECURITY INVOKER
SET search_path = pg_catalog, public AS $$
BEGIN
    IF version=1 THEN
        IF no_edges IS DISTINCT FROM true THEN RAISE EXCEPTION 'REVIEW_STORAGE_INVALID_V1'; END IF;
        RETURN true;
    END IF;
    IF root_partition_ok IS DISTINCT FROM true THEN RAISE EXCEPTION 'REVIEW_STORAGE_ROOT_OVERLAP'; END IF;
    IF map_partition_ok IS DISTINCT FROM true THEN RAISE EXCEPTION 'REVIEW_STORAGE_MAP_OVERLAP'; END IF;
    IF edge_scope_ok IS DISTINCT FROM true THEN RAISE EXCEPTION 'REVIEW_STORAGE_EDGE_SCOPE'; END IF;
    IF closure_ok IS DISTINCT FROM true THEN RAISE EXCEPTION 'REVIEW_STORAGE_MANIFEST_CLOSURE'; END IF;
    RETURN true;
END;
$$;

CREATE FUNCTION public.operator_review_history_batch(p_run_id text)
RETURNS TABLE(record_kind integer,id bigint,target_key text,action text,
    revision_sha256 text,payload_type text,targets_present boolean,review_targets jsonb)
LANGUAGE sql STABLE SECURITY INVOKER
SET search_path = pg_catalog, public AS $batch$
WITH scoped_m04 AS MATERIALIZED (
    SELECT e.id,e.target_key,e.action,e.run_id,e.revision_sha256
    FROM public.operator_review_events e JOIN public.operator_review_revisions r
      ON r.run_id=e.run_id AND r.revision_sha256=e.revision_sha256
    WHERE e.run_id=p_run_id
), selected_roots AS MATERIALIZED (
    SELECT r.run_id,r.revision_sha256 FROM public.operator_review_revisions r JOIN (
        SELECT DISTINCT run_id,revision_sha256 FROM scoped_m04
    ) e USING(run_id,revision_sha256)
), checked_roots AS MATERIALIZED (
    SELECT r.project_id,r.run_id,r.revision_sha256,r.storage_version,r.storage_review_kind,
        jsonb_typeof(r.payload) AS payload_type,r.payload ? 'reviewTargets' AS targets_present,
        r.payload->'reviewTargets' AS review_targets,public.operator_review_batch_root_header(ROW(r.run_id,r.revision_sha256,r.project_id,r.payload,r.created_at,r.storage_version,r.storage_review_kind,r.storage_canonical,r.storage_sha256)::public.operator_review_revisions) AS header
    FROM public.operator_review_revisions r JOIN selected_roots s USING(run_id,revision_sha256)
), header_barrier AS MATERIALIZED (
    SELECT count(*) AS root_count,
        public.operator_review_batch_assert(count(*)=count(header),'R5_SHADOW_HEADER_NOT_CHECKED') AS ok
    FROM checked_roots
), manifest_rows AS MATERIALIZED (
    SELECT r.project_id,r.run_id,r.revision_sha256,r.storage_review_kind AS review_kind,
        ref->>'kind' AS kind,decode(ref->>'sha256','hex') AS sha256,
        public.operator_review_storage_ref(ref) AS ref_key
    FROM checked_roots r CROSS JOIN LATERAL jsonb_array_elements(
        CASE WHEN r.storage_version=2 THEN r.header->'manifest' ELSE '[]'::jsonb END) m(ref)
), needed_capsule_keys AS MATERIALIZED (
    SELECT DISTINCT project_id,run_id,review_kind,kind,sha256 FROM manifest_rows
), checked_capsules AS MATERIALIZED (
    SELECT k.*,public.operator_review_batch_capsule_value(ROW(c.project_id,c.run_id,c.review_kind,c.kind,c.sha256,c.canonical_bytes,c.created_at)::public.operator_review_capsules) AS value
    FROM needed_capsule_keys k LEFT JOIN public.operator_review_capsules c
      ON (c.project_id,c.run_id,c.review_kind,c.kind,c.sha256)=
         (k.project_id,k.run_id,k.review_kind,k.kind,k.sha256)
), capsule_barrier AS MATERIALIZED (
    SELECT public.operator_review_batch_assert(
        count(*)=count(value) AND count(*)=(SELECT count(*) FROM needed_capsule_keys),
        'REVIEW_STORAGE_MISSING_CAPSULE') AS ok FROM checked_capsules
), checked_maps AS MATERIALIZED (
    SELECT * FROM checked_capsules WHERE kind='authority-map'
), checked_map_children AS MATERIALIZED (
    SELECT c.project_id,c.run_id,c.review_kind,c.kind,c.sha256,child.ref_key
    FROM checked_maps c CROSS JOIN LATERAL public.operator_review_storage_map_children(c.value) child(ref_key)
), map_barrier AS MATERIALIZED (
    SELECT public.operator_review_batch_assert(count(*)=count(ref_key),'R5_SHADOW_MAP_CHILD_NOT_CHECKED') AS ok
    FROM checked_map_children
), root_anchors AS MATERIALIZED (
    SELECT r.project_id,r.run_id,r.revision_sha256,r.storage_review_kind AS review_kind,
        public.operator_review_storage_ref(r.header->'rootRemainder','root-remainder') AS ref_key
    FROM checked_roots r WHERE r.storage_version=2
    UNION
    SELECT r.project_id,r.run_id,r.revision_sha256,r.storage_review_kind AS review_kind,
        public.operator_review_storage_ref(m.value,'authority-map') AS ref_key
    FROM checked_roots r CROSS JOIN LATERAL jsonb_each(
        CASE WHEN r.storage_version=2 THEN r.header->'authorityMaps' ELSE '{}'::jsonb END) m
), root_reachable AS MATERIALIZED (
    SELECT project_id,run_id,revision_sha256,review_kind,ref_key FROM root_anchors
    UNION
    SELECT a.project_id,a.run_id,a.revision_sha256,a.review_kind,c.ref_key
    FROM root_anchors a JOIN checked_map_children c
      ON (a.project_id,a.run_id,a.review_kind)=(c.project_id,c.run_id,c.review_kind)
      AND a.ref_key=c.kind||':'||encode(c.sha256,'hex')
), revision_edges AS MATERIALIZED (
    -- Preserve wrong-scope edges for rejection; never prefilter them away.
    SELECT e.* FROM public.operator_review_revision_capsules e JOIN (
        SELECT run_id,revision_sha256 FROM checked_roots
    ) r USING(run_id,revision_sha256)
), verified_roots AS MATERIALIZED (
    SELECT r.*,public.operator_review_batch_root_relations(r.storage_version,
        NOT EXISTS(SELECT 1 FROM revision_edges e
            WHERE (e.run_id,e.revision_sha256)=(r.run_id,r.revision_sha256)),
        NOT EXISTS(SELECT 1 FROM manifest_rows m JOIN checked_capsules c
            ON (m.project_id,m.run_id,m.review_kind,m.kind,m.sha256)=
               (c.project_id,c.run_id,c.review_kind,c.kind,c.sha256)
            WHERE (m.run_id,m.revision_sha256)=(r.run_id,r.revision_sha256)
                AND c.kind='root-remainder' AND c.value ?| ARRAY['report','reviewTargets']),
        NOT EXISTS(SELECT 1 FROM manifest_rows m JOIN checked_capsules c
            ON (m.project_id,m.run_id,m.review_kind,m.kind,m.sha256)=
               (c.project_id,c.run_id,c.review_kind,c.kind,c.sha256)
            CROSS JOIN LATERAL jsonb_object_keys(
                CASE WHEN r.storage_version=2 THEN r.header->'authorityMaps' ELSE '{}'::jsonb END) family(name)
            WHERE (m.run_id,m.revision_sha256)=(r.run_id,r.revision_sha256)
                AND c.kind='root-remainder' AND c.value ? family.name),
        NOT EXISTS(SELECT 1 FROM revision_edges e
            WHERE (e.run_id,e.revision_sha256)=(r.run_id,r.revision_sha256)
                AND (e.project_id IS DISTINCT FROM r.project_id
                     OR e.review_kind IS DISTINCT FROM r.storage_review_kind)),
        NOT EXISTS((SELECT m.ref_key FROM manifest_rows m
                WHERE (m.run_id,m.revision_sha256)=(r.run_id,r.revision_sha256))
            EXCEPT (SELECT e.kind||':'||encode(e.capsule_sha256,'hex') FROM revision_edges e
                WHERE (e.run_id,e.revision_sha256)=(r.run_id,r.revision_sha256)))
        AND NOT EXISTS((SELECT e.kind||':'||encode(e.capsule_sha256,'hex') FROM revision_edges e
                WHERE (e.run_id,e.revision_sha256)=(r.run_id,r.revision_sha256))
            EXCEPT (SELECT m.ref_key FROM manifest_rows m
                WHERE (m.run_id,m.revision_sha256)=(r.run_id,r.revision_sha256)))
        AND NOT EXISTS((SELECT m.ref_key FROM manifest_rows m
                WHERE (m.run_id,m.revision_sha256)=(r.run_id,r.revision_sha256))
            EXCEPT (SELECT a.ref_key FROM root_reachable a
                WHERE (a.run_id,a.revision_sha256)=(r.run_id,r.revision_sha256)))
        AND NOT EXISTS((SELECT a.ref_key FROM root_reachable a
                WHERE (a.run_id,a.revision_sha256)=(r.run_id,r.revision_sha256))
            EXCEPT (SELECT m.ref_key FROM manifest_rows m
                WHERE (m.run_id,m.revision_sha256)=(r.run_id,r.revision_sha256)))
    ) AS ok FROM checked_roots r CROSS JOIN capsule_barrier c CROSS JOIN map_barrier m
    WHERE c.ok AND m.ok
), verification_barrier AS MATERIALIZED (
    -- Consume header/value/ok, not only keys or count(*). No display filter precedes this.
    SELECT public.operator_review_batch_assert(h.ok AND c.ok AND m.ok
        AND v.total=h.root_count AND v.checked=h.root_count,
        'REVIEW_STORAGE_MANIFEST_CLOSURE') AS ok
    FROM header_barrier h CROSS JOIN capsule_barrier c CROSS JOIN map_barrier m
    CROSS JOIN (SELECT count(*) AS total,count(ok) FILTER(WHERE ok) AS checked FROM verified_roots) v
)
SELECT 0 AS record_kind,e.id,e.target_key,e.action,e.revision_sha256,
    NULL::text AS payload_type,NULL::boolean AS targets_present,NULL::jsonb AS review_targets
FROM scoped_m04 e CROSS JOIN verification_barrier b WHERE b.ok
UNION ALL
SELECT 1 AS record_kind,NULL::bigint AS id,NULL::text AS target_key,NULL::text AS action,
    r.revision_sha256,r.payload_type,r.targets_present,r.review_targets
FROM verified_roots r CROSS JOIN verification_barrier b WHERE r.ok AND b.ok
ORDER BY record_kind,id,revision_sha256
$batch$;

INSERT INTO public.schema_versions(version,description)
VALUES(40,'Statement-local full-graph capsule verification for narrow M04 history reads');
COMMIT;
