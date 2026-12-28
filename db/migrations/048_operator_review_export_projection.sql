BEGIN;

CREATE OR REPLACE FUNCTION public.operator_review_run_storage_batch(p_run_id text)
RETURNS TABLE(project_id text,run_id text,revision_sha256 text,verified boolean)
LANGUAGE sql STABLE SECURITY INVOKER
SET search_path = pg_catalog, public AS $batch$
WITH selected_roots AS MATERIALIZED (
    -- Every stored revision, including queue-only and sealed-without-event roots.
    SELECT r.run_id,r.revision_sha256 FROM public.operator_review_revisions r
    WHERE r.run_id=p_run_id
), checked_roots AS MATERIALIZED (
    SELECT r.project_id,r.run_id,r.revision_sha256,r.storage_version,r.storage_review_kind,
        public.operator_review_batch_root_header(r) AS header
    FROM public.operator_review_revisions r JOIN selected_roots s USING(run_id,revision_sha256)
), header_barrier AS MATERIALIZED (
    SELECT count(*) AS root_count,
        public.operator_review_batch_assert(count(*)=count(header),'REVIEW_STORAGE_HEADER_NOT_CHECKED') AS ok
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
    SELECT k.*,public.operator_review_batch_capsule_value(c) AS value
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
    SELECT public.operator_review_batch_assert(count(*)=count(ref_key),'REVIEW_STORAGE_MAP_CHILD_NOT_CHECKED') AS ok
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
), remainder_capsules AS MATERIALIZED (
    SELECT project_id,run_id,review_kind,kind,sha256,value
    FROM checked_capsules WHERE kind='root-remainder'
), authority_map_overlaps AS MATERIALIZED (
    SELECT m.run_id,m.revision_sha256
    FROM manifest_rows m
    JOIN remainder_capsules c
      ON (m.project_id,m.run_id,m.review_kind,m.kind,m.sha256)=
         (c.project_id,c.run_id,c.review_kind,c.kind,c.sha256)
    JOIN checked_roots r
      ON (m.run_id,m.revision_sha256)=(r.run_id,r.revision_sha256)
    CROSS JOIN LATERAL jsonb_object_keys(
        CASE WHEN r.storage_version=2 THEN r.header->'authorityMaps' ELSE '{}'::jsonb END) family(name)
    WHERE c.value ? family.name
), verified_roots AS MATERIALIZED (
    SELECT r.project_id,r.run_id,r.revision_sha256,
        public.operator_review_batch_root_relations(r.storage_version,
        NOT EXISTS(SELECT 1 FROM revision_edges e
            WHERE (e.run_id,e.revision_sha256)=(r.run_id,r.revision_sha256)),
        NOT EXISTS(SELECT 1 FROM manifest_rows m JOIN checked_capsules c
            ON (m.project_id,m.run_id,m.review_kind,m.kind,m.sha256)=
               (c.project_id,c.run_id,c.review_kind,c.kind,c.sha256)
            WHERE (m.run_id,m.revision_sha256)=(r.run_id,r.revision_sha256)
                AND c.kind='root-remainder' AND c.value ?| ARRAY['report','reviewTargets']),
        NOT EXISTS(SELECT 1 FROM authority_map_overlaps overlap
            WHERE (overlap.run_id,overlap.revision_sha256)=(r.run_id,r.revision_sha256)),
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
SELECT r.project_id,r.run_id,r.revision_sha256,r.ok
FROM verified_roots r CROSS JOIN verification_barrier b WHERE r.ok AND b.ok
ORDER BY r.revision_sha256
$batch$;

INSERT INTO public.schema_versions(version,description)
VALUES(48,'Narrow all-run review storage verification projections');
COMMIT;
