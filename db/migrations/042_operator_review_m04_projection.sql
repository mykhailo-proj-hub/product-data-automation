BEGIN;

-- M04 observations: scalar arguments and one conditional V2 object normalization.
CREATE FUNCTION public.operator_review_m04_root_shape(p jsonb,p_project_id text,p_run_id text,p_storage_version smallint,p_review_kind text,p_canonical_is_null boolean,p_sha_len integer)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY INVOKER
SET search_path = pg_catalog, public AS $$
DECLARE meta jsonb; ref jsonb; item record; key text; seen text[]:=ARRAY[]::text[];
BEGIN
    IF p_storage_version=1 THEN
        IF p_review_kind IS NOT NULL OR NOT p_canonical_is_null OR p_sha_len IS NOT NULL THEN
            RAISE EXCEPTION 'REVIEW_STORAGE_INVALID_V1';
        END IF;
        -- A non-SQL-NULL result forces V1 validation even with no manifest rows.
        RETURN '{}'::jsonb;
    END IF;
    IF p_storage_version IS DISTINCT FROM 2 THEN RAISE EXCEPTION 'REVIEW_STORAGE_UNKNOWN_VERSION'; END IF;
    IF p_review_kind IS NULL OR length(p_review_kind)=0
        OR p_canonical_is_null OR p_sha_len IS DISTINCT FROM 32 THEN
        RAISE EXCEPTION 'REVIEW_STORAGE_ROOT_COLUMNS';
    END IF;
    IF NOT public.operator_review_storage_keys(p,ARRAY['report','reviewTargets','_revisionStorage'],true)
        OR NOT p ? '_revisionStorage' THEN RAISE EXCEPTION 'REVIEW_STORAGE_INVALID_ROOT'; END IF;
    meta:=p->'_revisionStorage';
    IF NOT public.operator_review_storage_keys(meta,ARRAY['format','projectId','runId','reviewKind','rootRemainder','authorityMaps','manifest'])
        OR jsonb_typeof(meta->'format') IS DISTINCT FROM 'string'
        OR jsonb_typeof(meta->'projectId') IS DISTINCT FROM 'string'
        OR jsonb_typeof(meta->'runId') IS DISTINCT FROM 'string'
        OR jsonb_typeof(meta->'reviewKind') IS DISTINCT FROM 'string'
        OR meta->>'format' IS DISTINCT FROM 'SEALED_REVIEW_V2'
        OR meta->>'projectId' IS DISTINCT FROM p_project_id OR meta->>'runId' IS DISTINCT FROM p_run_id
        OR meta->>'reviewKind' IS DISTINCT FROM p_review_kind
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

CREATE FUNCTION public.operator_review_m04_root_target_map(p jsonb,p_project_id text,p_run_id text,p_storage_version smallint,p_review_kind text,p_canonical_is_null boolean,p_sha_len integer,p_revision_sha256 text)
RETURNS TABLE(payload_type text,targets_present boolean,review_targets jsonb)
LANGUAGE plpgsql STABLE SECURITY INVOKER
SET search_path = pg_catalog, public AS $$
BEGIN
    -- Retain one flat local JSONB value for the repeated shape/projection reads.
    -- Assignment alone can retain a TOAST pointer; this empty-path builtin is
    -- wire-identical on admitted objects. Keep the existing checks below and
    -- bypass V1, SQL/JSON null, scalars and invalid columns before normalization.
    IF p_storage_version=2 THEN
        IF p_review_kind IS NOT NULL AND length(p_review_kind)>0
            AND p_canonical_is_null=false AND p_sha_len=32 THEN
            IF jsonb_typeof(p)='object' THEN
                p:=pg_catalog.jsonb_set(p,'{}'::text[],'null'::jsonb,false);
            END IF;
        END IF;
    END IF;
    PERFORM public.operator_review_m04_root_shape(p,p_project_id,p_run_id,p_storage_version,p_review_kind,p_canonical_is_null,p_sha_len);
    IF p_storage_version=1 AND EXISTS (
        SELECT 1 FROM public.operator_review_revision_capsules e
        WHERE (e.run_id,e.revision_sha256)=(p_run_id,p_revision_sha256)
    ) THEN RAISE EXCEPTION 'REVIEW_STORAGE_INVALID_V1'; END IF;
    RETURN QUERY SELECT jsonb_typeof(p),p ? 'reviewTargets',p->'reviewTargets';
END;
$$;

-- Preserve the041 row entry point for existing SQL consumers.
CREATE OR REPLACE FUNCTION public.operator_review_root_target_map(r public.operator_review_revisions)
RETURNS TABLE(payload_type text,targets_present boolean,review_targets jsonb)
LANGUAGE plpgsql STABLE SECURITY INVOKER
SET search_path = pg_catalog, public AS $$
BEGIN
    RETURN QUERY SELECT * FROM public.operator_review_m04_root_target_map(r.payload,r.project_id,r.run_id,r.storage_version,r.storage_review_kind,r.storage_canonical IS NULL,octet_length(r.storage_sha256),r.revision_sha256);
END;
$$;

CREATE OR REPLACE FUNCTION public.operator_review_history_root_batch(p_run_id text)
RETURNS TABLE(record_kind integer,id bigint,target_key text,action text,
    revision_sha256 text,payload_type text,targets_present boolean,review_targets jsonb)
LANGUAGE sql STABLE SECURITY INVOKER
SET search_path = pg_catalog, public AS $root$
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
    SELECT r.revision_sha256,p.payload_type,p.targets_present,p.review_targets
    FROM public.operator_review_revisions r JOIN selected_roots s USING(run_id,revision_sha256)
    CROSS JOIN LATERAL public.operator_review_m04_root_target_map(r.payload,r.project_id,r.run_id,r.storage_version,r.storage_review_kind,r.storage_canonical IS NULL,octet_length(r.storage_sha256),r.revision_sha256) p
), header_barrier AS MATERIALIZED (
    -- Consume a non-NULL type for every selected root, including absent/null targets.
    -- SQL-NULL payload retains041 ROOT_NOT_CHECKED; JSON null has type text 'null'.
    SELECT public.operator_review_batch_assert(
        count(*)=(SELECT count(*) FROM selected_roots) AND count(*)=count(payload_type),
        'REVIEW_STORAGE_ROOT_NOT_CHECKED') AS ok FROM checked_roots
)
SELECT 0 AS record_kind,e.id,e.target_key,e.action,e.revision_sha256,
    NULL::text AS payload_type,NULL::boolean AS targets_present,NULL::jsonb AS review_targets
FROM scoped_m04 e CROSS JOIN header_barrier b WHERE b.ok
UNION ALL
SELECT 1 AS record_kind,NULL::bigint AS id,NULL::text AS target_key,NULL::text AS action,
    r.revision_sha256,r.payload_type,r.targets_present,r.review_targets
FROM checked_roots r CROSS JOIN header_barrier b WHERE b.ok
ORDER BY record_kind,id,revision_sha256
$root$;

INSERT INTO public.schema_versions(version,description)
VALUES(42,'Narrow M04 scalar shape-checked projection with conditional JSONB normalization');
COMMIT;
