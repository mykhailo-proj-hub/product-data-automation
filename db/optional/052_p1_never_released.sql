-- Upgrade only the canonical pre-051 optional 050 installation. Run once as DBA.
-- No default migration entry. Keep readers and writers stopped during deployment.
BEGIN;
SET LOCAL search_path = pg_catalog, pg_temp;
LOCK TABLE public.m02_http_never_released IN ACCESS EXCLUSIVE MODE;

DO $upgrade$
DECLARE
 journal pg_proc%ROWTYPE;
 ddl_logger pg_proc%ROWTYPE;
 old_sources jsonb;
 new_body text;
 owner_role oid := 'p1_shadow_journal_owner'::regrole;
 projector oid := 'p1_shadow_projector'::regrole;
 scrubber oid := 'p1_shadow_scrubber'::regrole;
BEGIN
 SELECT * INTO STRICT journal FROM pg_proc WHERE oid='p1_shadow.log_source_statement()'::regprocedure;
 SELECT * INTO STRICT ddl_logger FROM pg_proc WHERE oid='p1_shadow.log_ddl()'::regprocedure;

 -- Pin the exact installed 050 body (8856f887 and 902b7005), including formatting.
 IF NOT EXISTS (SELECT FROM public.schema_versions WHERE version=51)
    OR current_setting('session_replication_role') <> 'origin'
    OR encode(sha256(convert_to(journal.prosrc,'UTF8')),'hex') <>
       'd378e2ccf455adcbad3639e7aabfe9d281656924fbc5a5c9475262d9689ac52f'
 THEN RAISE EXCEPTION '052 requires the canonical pre-051 P1 journal and applied 051'; END IF;

 IF EXISTS (
     SELECT FROM pg_proc p
     WHERE p.oid IN (journal.oid,ddl_logger.oid)
       AND (p.proowner <> owner_role OR NOT p.prosecdef
            OR p.provolatile <> 'v' OR p.proparallel <> 'u' OR p.proisstrict OR p.proleakproof
            OR p.proconfig IS DISTINCT FROM ARRAY['search_path=pg_catalog, pg_temp']
            OR p.prolang <> (SELECT oid FROM pg_language WHERE lanname='plpgsql')
            OR p.proacl::text IS DISTINCT FROM '{p1_shadow_journal_owner=X/p1_shadow_journal_owner}')
    )
    OR encode(sha256(convert_to(ddl_logger.prosrc,'UTF8')),'hex') <>
       'b42f42e61a0766d13a3008db30015e8e437288c3b792d853d2881b45a42db1aa'
    OR NOT EXISTS (SELECT FROM pg_namespace WHERE nspname='p1_shadow' AND nspowner=owner_role
        AND nspacl::text='{p1_shadow_journal_owner=U/p1_shadow_journal_owner,p1_shadow_projector=U/p1_shadow_journal_owner,p1_shadow_scrubber=U/p1_shadow_journal_owner}')
    OR NOT EXISTS (SELECT FROM pg_class WHERE oid='p1_shadow.read_change_log'::regclass
        AND relowner=owner_role AND NOT relrowsecurity AND NOT relforcerowsecurity
        AND relacl::text='{p1_shadow_journal_owner=arxtm/p1_shadow_journal_owner,p1_shadow_projector=r/p1_shadow_journal_owner}')
    OR (SELECT count(*) FROM pg_roles WHERE oid IN (owner_role,projector,scrubber)
          AND rolcanlogin=(oid<>owner_role) AND NOT rolinherit
          AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)) <> 3
    OR EXISTS (SELECT FROM pg_auth_members
                WHERE roleid IN (owner_role,projector,scrubber) OR member IN (owner_role,projector,scrubber))
    OR has_parameter_privilege(projector,'session_replication_role','SET')
    OR has_parameter_privilege(scrubber,'session_replication_role','SET')
 THEN RAISE EXCEPTION '052 P1 journal owner, configuration or privilege differs'; END IF;

 old_sources := substring(journal.prosrc FROM $pattern$jsonb_each\('([^']+)'::jsonb\)$pattern$)::jsonb;
 IF EXISTS (
  WITH wanted AS (
   SELECT 'public' AS ns, src.key AS rel, op.name, op.kind, op.old_rows, op.new_rows,
     encode(convert_to(src.value->>0,'UTF8'),'hex')||'00' AS args,
     'O' AS mode, journal.oid AS handler, true AS plain
   FROM jsonb_each(old_sources) src CROSS JOIN (VALUES
      ('p1_read_change_insert',4,NULL,'inserted_rows'),
      ('p1_read_change_update',16,'deleted_rows','inserted_rows'),
      ('p1_read_change_delete',8,'deleted_rows',NULL),
      ('p1_read_change_truncate',32,NULL,NULL)
   ) op(name,kind,old_rows,new_rows)
  ), observed AS (
   SELECT n.nspname::text,c.relname::text,t.tgname::text,t.tgtype::int,
      t.tgoldtable::text,t.tgnewtable::text,encode(t.tgargs,'hex'),
      t.tgenabled::text,t.tgfoid,
      (c.relkind='r' AND NOT t.tgisinternal AND t.tgqual IS NULL
       AND t.tgattr::text='' AND t.tgnargs=1 AND t.tgconstraint=0
       AND NOT t.tgdeferrable AND NOT t.tginitdeferred)
   FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
   JOIN pg_namespace n ON n.oid=c.relnamespace
   WHERE t.tgfoid=journal.oid OR left(t.tgname,15)='p1_read_change_'
  )
  (SELECT * FROM wanted EXCEPT SELECT * FROM observed)
  UNION ALL
  (SELECT * FROM observed EXCEPT SELECT * FROM wanted)
 )
 OR (SELECT count(*) FROM pg_event_trigger
       WHERE evtfoid=ddl_logger.oid OR evtname IN ('p1_shadow674_ddl_end','p1_shadow674_sql_drop')) <> 2
 OR (SELECT count(*) FROM pg_event_trigger
       WHERE evtfoid=ddl_logger.oid AND evtenabled='O' AND evttags IS NULL
         AND (evtname,evtevent) IN (('p1_shadow674_ddl_end','ddl_command_end'),('p1_shadow674_sql_drop','sql_drop'))) <> 2
 THEN RAISE EXCEPTION '052 P1 pre-051 journal hook set differs'; END IF;

 IF EXISTS (
     SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
     WHERE n.nspname='public' AND (old_sources ? c.relname::text OR c.relname='m02_http_never_released')
      AND (pg_has_role(projector,c.relowner,'MEMBER') OR pg_has_role(scrubber,c.relowner,'MEMBER')
           OR has_table_privilege(projector,c.oid,'TRIGGER,TRUNCATE')
           OR has_table_privilege(scrubber,c.oid,'TRIGGER,TRUNCATE'))
    )
    OR EXISTS (
      WITH receipt AS (
        SELECT relnamespace,relowner,relacl FROM pg_class
        WHERE oid='public.m02_http_never_released'::regclass
      ), defaults AS (
        SELECT r.relowner AS grantor, a.grantee, a.privilege_type, bool_or(a.is_grantable) AS grantable
        FROM receipt r
        LEFT JOIN pg_default_acl d ON d.defaclrole=r.relowner AND d.defaclnamespace=0 AND d.defaclobjtype='r'
        LEFT JOIN pg_default_acl s ON s.defaclrole=r.relowner AND s.defaclnamespace=r.relnamespace AND s.defaclobjtype='r'
        CROSS JOIN LATERAL aclexplode(COALESCE(d.defaclacl,acldefault('r',r.relowner))
            || COALESCE(s.defaclacl,ARRAY[]::aclitem[])) a
        WHERE a.grantee<>0
        GROUP BY r.relowner,a.grantee,a.privilege_type
      ), actual AS (
        SELECT a.* FROM receipt r CROSS JOIN LATERAL aclexplode(COALESCE(r.relacl,acldefault('r',r.relowner))) a
      )
      (SELECT * FROM actual EXCEPT SELECT * FROM defaults)
      UNION ALL
      (SELECT * FROM defaults EXCEPT SELECT * FROM actual)
    )
    OR has_table_privilege(projector,'public.m02_http_never_released','SELECT,INSERT,UPDATE,DELETE,REFERENCES,MAINTAIN')
    OR has_table_privilege(scrubber,'public.m02_http_never_released','SELECT,INSERT,UPDATE,DELETE,REFERENCES,MAINTAIN')
    OR EXISTS (
      SELECT FROM pg_attribute a CROSS JOIN LATERAL aclexplode(a.attacl) x
      WHERE a.attrelid='public.m02_http_never_released'::regclass
    )
 THEN RAISE EXCEPTION '052 P1 source or new receipt privilege differs'; END IF;

 new_body := replace(journal.prosrc, '"m02_http_origin_circuit_events":',
    '"m02_http_never_released": ["project_id"], "m02_http_origin_circuit_events":');
 IF encode(sha256(convert_to(new_body,'UTF8')),'hex') <>
    '568a57217093223a40ca5ec2ee84e63dfaa0ea4d906f72d79b1401403c7c0f85'
 THEN RAISE EXCEPTION '052 could not form the canonical current P1 journal'; END IF;
 EXECUTE format('CREATE OR REPLACE FUNCTION p1_shadow.log_source_statement() RETURNS trigger
 LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS %L',new_body);
END;
$upgrade$;

CREATE TRIGGER p1_read_change_insert AFTER INSERT ON public.m02_http_never_released
 REFERENCING NEW TABLE AS inserted_rows FOR EACH STATEMENT EXECUTE FUNCTION p1_shadow.log_source_statement('project_id');
CREATE TRIGGER p1_read_change_update AFTER UPDATE ON public.m02_http_never_released
 REFERENCING OLD TABLE AS deleted_rows NEW TABLE AS inserted_rows
 FOR EACH STATEMENT EXECUTE FUNCTION p1_shadow.log_source_statement('project_id');
CREATE TRIGGER p1_read_change_delete AFTER DELETE ON public.m02_http_never_released
 REFERENCING OLD TABLE AS deleted_rows FOR EACH STATEMENT EXECUTE FUNCTION p1_shadow.log_source_statement('project_id');
CREATE TRIGGER p1_read_change_truncate AFTER TRUNCATE ON public.m02_http_never_released
 FOR EACH STATEMENT EXECUTE FUNCTION p1_shadow.log_source_statement('project_id');

GRANT SELECT ON public.m02_http_never_released TO p1_shadow_projector;

-- Writes during the 051-to-052 gap cannot be reconstructed from the old hooks.
-- Advance the global journal vector in this same commit so no stored token crosses the gap.
INSERT INTO p1_shadow.read_change_log(txid,project_id,table_name)
VALUES (txid_current(),NULL,'__p1_upgrade_052__');
COMMIT;
