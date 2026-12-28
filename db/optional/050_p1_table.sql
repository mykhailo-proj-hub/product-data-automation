-- 927. Optional administrator migration, once per dedicated installation after 051.
-- Requires PostgreSQL 17 and distinct login roles. No credentials or database defaults.
BEGIN;
CREATE ROLE p1_shadow_journal_owner NOLOGIN NOINHERIT;
CREATE ROLE p1_shadow_projector LOGIN NOINHERIT;
CREATE ROLE p1_shadow_scrubber LOGIN NOINHERIT;

CREATE SCHEMA p1_shadow;
REVOKE ALL ON SCHEMA p1_shadow FROM PUBLIC;
CREATE TABLE p1_shadow.read_change_log (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 txid bigint NOT NULL, project_id text, table_name text NOT NULL,
 UNIQUE NULLS NOT DISTINCT (txid,project_id,table_name)
);
CREATE INDEX read_change_log_scope_id ON p1_shadow.read_change_log(project_id,id);
CREATE TABLE p1_shadow.table_projection (
 projection_key bytea PRIMARY KEY CHECK(octet_length(projection_key)=32),
 project_id text NOT NULL,
 input_identity bytea NOT NULL CHECK(octet_length(input_identity)>0),
 token_sha256 bytea NOT NULL CHECK(octet_length(token_sha256)=32),
 project_count bigint NOT NULL CHECK(project_count>=0),
 project_max_id bigint NOT NULL CHECK(project_max_id>=0),
 global_count bigint NOT NULL CHECK(global_count>=0),
 global_max_id bigint NOT NULL CHECK(global_max_id>=0),
 dto_version text NOT NULL, expires_at timestamptz,
 payload bytea NOT NULL,
 payload_sha256 bytea NOT NULL CHECK(octet_length(payload_sha256)=32 AND
                                   payload_sha256=pg_catalog.sha256(payload)),
 built_at timestamptz NOT NULL DEFAULT pg_catalog.clock_timestamp()
);
CREATE INDEX table_projection_project ON p1_shadow.table_projection(project_id);
REVOKE ALL ON ALL TABLES IN SCHEMA p1_shadow FROM PUBLIC;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA p1_shadow FROM PUBLIC;

CREATE FUNCTION p1_shadow.log_source_statement() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $journal$
DECLARE
 transaction_id bigint := pg_catalog.txid_current();
 scope_column text;
 expected_scope text;
BEGIN
 SELECT value->>0 INTO expected_scope FROM pg_catalog.jsonb_each('{"adapter_row_runs": [""], "adapter_runs": ["project_id"], "ai_draft_requests": [""], "api_usage": [""], "assets": [""], "bridge_row_bindings": [""], "candidate_identity_decisions": [""], "evidence": [""], "field_candidates": [""], "input_snapshots": ["project_id"], "installation_restore_guard": [""], "job_runs": [""], "m01_dependency_events": [""], "m01_final_version_heads": [""], "m01_final_versions": [""], "m01_intake_snapshots": ["project_id"], "m01_mark_bindings": [""], "m01_mark_descriptors": [""], "m01_mark_events": [""], "m01_mark_operation_heads": [""], "m01_mark_operations": [""], "m01_mark_plans": [""], "m01_mark_receipts": [""], "m01_mark_target_claims": [""], "m01_prepared_tasks": ["project_id"], "m01_workflow_heads": ["project_id"], "m01_workflow_receipts": [""], "m01_workflow_versions": ["project_id"], "m02_acquisition_events": [""], "m02_acquisition_heads": [""], "m02_authority_heads": ["project_id"], "m02_collection_heads": ["project_id"], "m02_collection_requests": ["project_id"], "m02_collection_rows": ["project_id"], "m02_configuration_versions": ["project_id"], "m02_discovery_addresses": [""], "m02_discovery_consumptions": [""], "m02_discovery_pending": [""], "m02_document_authorities": [""], "m02_document_dispatch_results": [""], "m02_document_dispatches": [""], "m02_document_resource_rows": [""], "m02_execution_dispatches": [""], "m02_http_access_heads": ["project_id"], "m02_http_access_versions": ["project_id"], "m02_http_admin_receipts": [""], "m02_http_captures": ["project_id"], "m02_http_clock_head": [""], "m02_http_dispatch_results": ["project_id"], "m02_http_dispatches": ["project_id"], "m02_http_never_released": ["project_id"], "m02_http_origin_circuit_events": [""], "m02_http_physical_stops": ["project_id"], "m02_http_private_inputs": ["project_id"], "m02_http_resource_events": ["project_id"], "m02_http_resource_heads": ["project_id"], "m02_http_resource_reservations": ["project_id"], "m02_http_resource_rows": ["project_id"], "m02_http_source_heads": ["project_id"], "m02_http_source_versions": ["project_id"], "m02_http_work_bindings": ["project_id"], "m02_integrity_incidents": [""], "m02_integrity_scopes": [""], "m02_package_heads": [""], "m02_package_revisions": [""], "m02_plan_versions": ["project_id"], "m02_retained_document_inputs": [""], "m02_retained_successors": [""], "m02_supervisor_receipts": ["project_id"], "m02_supervisor_runs": ["project_id"], "m02_work_events": ["project_id"], "m02_work_items": ["project_id"], "operator_review_capsules": [""], "operator_review_events": [""], "operator_review_groups": [""], "operator_review_queue_events": [""], "operator_review_revision_capsules": [""], "operator_review_revisions": [""], "operator_row_leave_empty_events": [""], "operator_row_not_found_events": [""], "product_candidates": [""], "product_rows": ["project_id"], "project_context_versions": ["project_id"], "project_fields": ["project_id"], "projects": ["id"], "row_state_events": [""], "rule_sets": [""], "runtime_accessories_collections": [""], "runtime_pdf_fallbacks": [""], "source_snapshots": [""], "validation_issues": [""], "writeback_plans": [""], "writeback_receipts": [""]}'::jsonb)
 WHERE key=TG_TABLE_NAME;
 IF TG_TABLE_SCHEMA <> 'public' OR TG_WHEN <> 'AFTER' OR TG_LEVEL <> 'STATEMENT'
    OR TG_NARGS <> 1 OR expected_scope IS NULL OR TG_ARGV[0] <> expected_scope THEN
   RAISE EXCEPTION 'P1 journal trigger declaration is invalid';
 END IF;
 scope_column := NULLIF(expected_scope,'');
 IF TG_OP='TRUNCATE' OR scope_column IS NULL THEN
   INSERT INTO p1_shadow.read_change_log(txid,project_id,table_name)
   VALUES(transaction_id,NULL,TG_TABLE_NAME)
   ON CONFLICT(txid,project_id,table_name) DO NOTHING;
 ELSIF TG_OP='INSERT' THEN
   INSERT INTO p1_shadow.read_change_log(txid,project_id,table_name)
   SELECT DISTINCT transaction_id,NULLIF(to_jsonb(t)->>scope_column,''),TG_TABLE_NAME
   FROM inserted_rows t WHERE true ON CONFLICT(txid,project_id,table_name) DO NOTHING;
 ELSIF TG_OP='DELETE' THEN
   INSERT INTO p1_shadow.read_change_log(txid,project_id,table_name)
   SELECT DISTINCT transaction_id,NULLIF(to_jsonb(t)->>scope_column,''),TG_TABLE_NAME
   FROM deleted_rows t WHERE true ON CONFLICT(txid,project_id,table_name) DO NOTHING;
 ELSIF TG_OP='UPDATE' THEN
   INSERT INTO p1_shadow.read_change_log(txid,project_id,table_name)
   SELECT transaction_id,scope.project_id,TG_TABLE_NAME FROM (
     SELECT NULLIF(to_jsonb(t)->>scope_column,'') AS project_id FROM deleted_rows t
     UNION SELECT NULLIF(to_jsonb(t)->>scope_column,'') FROM inserted_rows t
   ) scope WHERE true ON CONFLICT(txid,project_id,table_name) DO NOTHING;
 ELSE
   RAISE EXCEPTION 'Unsupported P1 journal operation %',TG_OP;
 END IF;
 RETURN NULL;
END;
$journal$;
REVOKE ALL ON FUNCTION p1_shadow.log_source_statement() FROM PUBLIC;

-- Registry arguments match the sealed current92 function above.
DO $install$
DECLARE item record;
BEGIN
 FOR item IN SELECT key AS rel, value->>0 AS col FROM pg_catalog.jsonb_each('{"adapter_row_runs": [""], "adapter_runs": ["project_id"], "ai_draft_requests": [""], "api_usage": [""], "assets": [""], "bridge_row_bindings": [""], "candidate_identity_decisions": [""], "evidence": [""], "field_candidates": [""], "input_snapshots": ["project_id"], "installation_restore_guard": [""], "job_runs": [""], "m01_dependency_events": [""], "m01_final_version_heads": [""], "m01_final_versions": [""], "m01_intake_snapshots": ["project_id"], "m01_mark_bindings": [""], "m01_mark_descriptors": [""], "m01_mark_events": [""], "m01_mark_operation_heads": [""], "m01_mark_operations": [""], "m01_mark_plans": [""], "m01_mark_receipts": [""], "m01_mark_target_claims": [""], "m01_prepared_tasks": ["project_id"], "m01_workflow_heads": ["project_id"], "m01_workflow_receipts": [""], "m01_workflow_versions": ["project_id"], "m02_acquisition_events": [""], "m02_acquisition_heads": [""], "m02_authority_heads": ["project_id"], "m02_collection_heads": ["project_id"], "m02_collection_requests": ["project_id"], "m02_collection_rows": ["project_id"], "m02_configuration_versions": ["project_id"], "m02_discovery_addresses": [""], "m02_discovery_consumptions": [""], "m02_discovery_pending": [""], "m02_document_authorities": [""], "m02_document_dispatch_results": [""], "m02_document_dispatches": [""], "m02_document_resource_rows": [""], "m02_execution_dispatches": [""], "m02_http_access_heads": ["project_id"], "m02_http_access_versions": ["project_id"], "m02_http_admin_receipts": [""], "m02_http_captures": ["project_id"], "m02_http_clock_head": [""], "m02_http_dispatch_results": ["project_id"], "m02_http_dispatches": ["project_id"], "m02_http_origin_circuit_events": [""], "m02_http_never_released": ["project_id"], "m02_http_physical_stops": ["project_id"], "m02_http_private_inputs": ["project_id"], "m02_http_resource_events": ["project_id"], "m02_http_resource_heads": ["project_id"], "m02_http_resource_reservations": ["project_id"], "m02_http_resource_rows": ["project_id"], "m02_http_source_heads": ["project_id"], "m02_http_source_versions": ["project_id"], "m02_http_work_bindings": ["project_id"], "m02_integrity_incidents": [""], "m02_integrity_scopes": [""], "m02_package_heads": [""], "m02_package_revisions": [""], "m02_plan_versions": ["project_id"], "m02_retained_document_inputs": [""], "m02_retained_successors": [""], "m02_supervisor_receipts": ["project_id"], "m02_supervisor_runs": ["project_id"], "m02_work_events": ["project_id"], "m02_work_items": ["project_id"], "operator_review_capsules": [""], "operator_review_events": [""], "operator_review_groups": [""], "operator_review_queue_events": [""], "operator_review_revision_capsules": [""], "operator_review_revisions": [""], "operator_row_leave_empty_events": [""], "operator_row_not_found_events": [""], "product_candidates": [""], "product_rows": ["project_id"], "project_context_versions": ["project_id"], "project_fields": ["project_id"], "projects": ["id"], "row_state_events": [""], "rule_sets": [""], "runtime_accessories_collections": [""], "runtime_pdf_fallbacks": [""], "source_snapshots": [""], "validation_issues": [""], "writeback_plans": [""], "writeback_receipts": [""]}'::jsonb)
 LOOP
  IF item.col <> '' AND NOT EXISTS (
   SELECT 1 FROM pg_catalog.pg_attribute
   WHERE attrelid=format('public.%I',item.rel)::regclass AND attname=item.col AND NOT attisdropped
  ) THEN RAISE EXCEPTION 'Missing P1 scope column on %',item.rel; END IF;
  EXECUTE format('CREATE TRIGGER p1_read_change_insert AFTER INSERT ON public.%I REFERENCING NEW TABLE AS inserted_rows FOR EACH STATEMENT EXECUTE FUNCTION p1_shadow.log_source_statement(%L)',item.rel,item.col);
  EXECUTE format('CREATE TRIGGER p1_read_change_update AFTER UPDATE ON public.%I REFERENCING OLD TABLE AS deleted_rows NEW TABLE AS inserted_rows FOR EACH STATEMENT EXECUTE FUNCTION p1_shadow.log_source_statement(%L)',item.rel,item.col);
  EXECUTE format('CREATE TRIGGER p1_read_change_delete AFTER DELETE ON public.%I REFERENCING OLD TABLE AS deleted_rows FOR EACH STATEMENT EXECUTE FUNCTION p1_shadow.log_source_statement(%L)',item.rel,item.col);
  EXECUTE format('CREATE TRIGGER p1_read_change_truncate AFTER TRUNCATE ON public.%I  FOR EACH STATEMENT EXECUTE FUNCTION p1_shadow.log_source_statement(%L)',item.rel,item.col);

 END LOOP;
END;
$install$;

-- Only committed journal changes wake listeners. No row data crosses the channel.
CREATE FUNCTION p1_shadow.wake_review() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $wake$
BEGIN
 PERFORM pg_catalog.pg_notify('p1_review_commit','');
 RETURN NULL;
END;
$wake$;
CREATE TRIGGER p1_review_commit AFTER INSERT ON p1_shadow.read_change_log
 FOR EACH ROW WHEN (NEW.table_name = 'operator_review_events')
 EXECUTE FUNCTION p1_shadow.wake_review();
GRANT USAGE ON SCHEMA public TO p1_shadow_projector, p1_shadow_scrubber;
GRANT SELECT ON
 public.adapter_row_runs,
 public.adapter_runs,
 public.ai_draft_request_events,
 public.ai_draft_requests,
 public.api_usage,
 public.assets,
 public.bridge_row_bindings,
 public.candidate_identity_decisions,
 public.evidence,
 public.export_cells,
 public.export_runs,
 public.field_candidate_assets,
 public.field_candidate_evidence,
 public.field_candidates,
 public.input_snapshots,
 public.installation_restore_guard,
 public.job_runs,
 public.m01_dependency_events,
 public.m01_final_version_heads,
 public.m01_final_versions,
 public.m01_intake_requests,
 public.m01_intake_snapshots,
 public.m01_mark_bindings,
 public.m01_mark_descriptors,
 public.m01_mark_events,
 public.m01_mark_operation_heads,
 public.m01_mark_operations,
 public.m01_mark_plans,
 public.m01_mark_receipts,
 public.m01_mark_target_claims,
 public.m01_prepared_tasks,
 public.m01_workflow_heads,
 public.m01_workflow_outbox,
 public.m01_workflow_receipts,
 public.m01_workflow_versions,
 public.m02_acquisition_events,
 public.m02_acquisition_heads,
 public.m02_admission_receipts,
 public.m02_authority_heads,
 public.m02_cache_policy_installation,
 public.m02_cache_reuse_restrictions,
 public.m02_collection_heads,
 public.m02_collection_requests,
 public.m02_collection_rows,
 public.m02_command_receipts,
 public.m02_configuration_versions,
 public.m02_delivery_receipts,
 public.m02_dependency_events,
 public.m02_discovery_addresses,
 public.m02_discovery_charges,
 public.m02_discovery_consumptions,
 public.m02_discovery_pending,
 public.m02_document_accounting,
 public.m02_document_authorities,
 public.m02_document_broker_commands,
 public.m02_document_broker_heads,
 public.m02_document_broker_installations,
 public.m02_document_broker_receipts,
 public.m02_document_checkpoint_rows,
 public.m02_document_checkpoints,
 public.m02_document_completions,
 public.m02_document_compositions,
 public.m02_document_dispatch_results,
 public.m02_document_dispatches,
 public.m02_document_input_verifications,
 public.m02_document_inputs,
 public.m02_document_page_plans,
 public.m02_document_physical_stops,
 public.m02_document_resource_events,
 public.m02_document_resource_heads,
 public.m02_document_resource_reservations,
 public.m02_document_resource_rows,
 public.m02_document_work_contexts,
 public.m02_execution_dispatches,
 public.m02_http_access_heads,
 public.m02_http_access_versions,
 public.m02_http_admin_receipts,
 public.m02_http_authority_events,
 public.m02_http_captures,
 public.m02_http_clock_events,
 public.m02_http_clock_head,
 public.m02_http_dispatch_results,
 public.m02_http_dispatches,
 public.m02_http_origin_blocks,
 public.m02_http_origin_circuit_events,
 public.m02_http_origin_events,
 public.m02_http_origin_heads,
 public.m02_http_physical_stop_pending,
 public.m02_http_never_released,
 public.m02_http_physical_stops,
 public.m02_http_private_inputs,
 public.m02_http_resource_events,
 public.m02_http_resource_heads,
 public.m02_http_resource_reservations,
 public.m02_http_resource_rows,
 public.m02_http_row_clock_events,
 public.m02_http_row_clocks,
 public.m02_http_source_heads,
 public.m02_http_source_versions,
 public.m02_http_work_bindings,
 public.m02_integrity_incidents,
 public.m02_integrity_scopes,
 public.m02_material_uses,
 public.m02_outbox,
 public.m02_package_blob_pins,
 public.m02_package_heads,
 public.m02_package_revisions,
 public.m02_plan_versions,
 public.m02_prepared_inbox,
 public.m02_representation_validations,
 public.m02_retained_document_inputs,
 public.m02_retained_successors,
 public.m02_revalidation_pending,
 public.m02_supervisor_receipts,
 public.m02_supervisor_runs,
 public.m02_work_events,
 public.m02_work_items,
 public.operator_review_capsules,
 public.operator_review_events,
 public.operator_review_groups,
 public.operator_review_queue_events,
 public.operator_review_revision_capsules,
 public.operator_review_revisions,
 public.operator_row_leave_empty_events,
 public.operator_row_not_found_events,
 public.product_candidates,
 public.product_rows,
 public.project_context_versions,
 public.project_fields,
 public.projects,
 public.review_decisions,
 public.row_gate_results,
 public.row_state_events,
 public.rule_sets,
 public.runtime_accessories_collections,
 public.runtime_pdf_fallbacks,
 public.schema_versions,
 public.source_applicability_decisions,
 public.source_snapshots,
 public.transition_approvals,
 public.validation_issues,
 public.workflow_states,
 public.workflow_transitions,
 public.writeback_plans,
 public.writeback_receipts
 TO p1_shadow_projector;
GRANT SELECT ON
 public.adapter_runs,
 public.ai_draft_request_events,
 public.export_cells,
 public.export_runs,
 public.field_candidate_assets,
 public.field_candidate_evidence,
 public.installation_restore_guard,
 public.m01_intake_requests,
 public.m01_workflow_heads,
 public.m01_workflow_outbox,
 public.m02_admission_receipts,
 public.m02_cache_policy_installation,
 public.m02_cache_reuse_restrictions,
 public.m02_collection_heads,
 public.m02_command_receipts,
 public.m02_delivery_receipts,
 public.m02_dependency_events,
 public.m02_discovery_charges,
 public.m02_document_accounting,
 public.m02_document_broker_commands,
 public.m02_document_broker_heads,
 public.m02_document_broker_installations,
 public.m02_document_broker_receipts,
 public.m02_document_checkpoint_rows,
 public.m02_document_checkpoints,
 public.m02_document_completions,
 public.m02_document_compositions,
 public.m02_document_input_verifications,
 public.m02_document_inputs,
 public.m02_document_page_plans,
 public.m02_document_physical_stops,
 public.m02_document_resource_events,
 public.m02_document_resource_heads,
 public.m02_document_resource_reservations,
 public.m02_document_work_contexts,
 public.m02_http_authority_events,
 public.m02_http_clock_events,
 public.m02_http_origin_blocks,
 public.m02_http_origin_events,
 public.m02_http_origin_heads,
 public.m02_http_physical_stop_pending,
 public.m02_http_row_clock_events,
 public.m02_http_row_clocks,
 public.m02_material_uses,
 public.m02_outbox,
 public.m02_package_blob_pins,
 public.m02_prepared_inbox,
 public.m02_representation_validations,
 public.m02_revalidation_pending,
 public.project_context_versions,
 public.review_decisions,
 public.row_gate_results,
 public.schema_versions,
 public.source_applicability_decisions,
 public.transition_approvals,
 public.workflow_states,
 public.workflow_transitions
 TO p1_shadow_scrubber;
GRANT EXECUTE ON FUNCTION public.m02_http_physical_stop_valid(text,uuid) TO p1_shadow_projector;


ALTER TABLE p1_shadow.table_projection ADD COLUMN publication_sha256 bytea
    CHECK (publication_sha256 IS NULL OR octet_length(publication_sha256) = 32);

CREATE TABLE p1_shadow.archive_scrub_receipts (
    scope_key bytea PRIMARY KEY CHECK (octet_length(scope_key) = 32),
    project_id text NOT NULL CHECK (length(project_id) BETWEEN 1 AND 256),
    inventory_sha256 bytea NOT NULL CHECK (octet_length(inventory_sha256) = 32),
    evidence_sha256 bytea NOT NULL CHECK (octet_length(evidence_sha256) = 32),
    started_at timestamptz NOT NULL,
    -- Scrub cadence is 60 seconds; the lease overlaps the next healthy pass.
    expires_at timestamptz NOT NULL CHECK (expires_at = started_at + interval '120 seconds')
);
REVOKE ALL ON p1_shadow.archive_scrub_receipts FROM PUBLIC;

CREATE TABLE p1_shadow.archive_scrub_failures (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id text CHECK (project_id IS NULL OR length(project_id) BETWEEN 1 AND 256),
    root text NOT NULL CHECK (length(root) BETWEEN 1 AND 1024),
    manifest_ref text NOT NULL CHECK (manifest_ref ~ '^captures/[0-9a-f]{2}/[0-9a-f]{64}\.json$'),
    detected_at timestamptz NOT NULL DEFAULT pg_catalog.clock_timestamp(),
    reason text NOT NULL CHECK (reason IN ('ARCHIVE_INTEGRITY_FAILED', 'ARCHIVE_READ_FAILED')),
    UNIQUE NULLS NOT DISTINCT (project_id, root, manifest_ref, reason)
);
CREATE INDEX archive_scrub_failures_scope_id ON p1_shadow.archive_scrub_failures (project_id,id);
REVOKE ALL ON p1_shadow.archive_scrub_failures FROM PUBLIC;
REVOKE ALL ON SEQUENCE p1_shadow.archive_scrub_failures_id_seq FROM PUBLIC;

CREATE FUNCTION p1_shadow.record_archive_scrub_failure(text,text,text,text) RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
    INSERT INTO p1_shadow.archive_scrub_failures(project_id,root,manifest_ref,reason)
    VALUES ($1,$2,$3,$4)
    ON CONFLICT (project_id,root,manifest_ref,reason) DO NOTHING;
$$;
REVOKE ALL ON FUNCTION p1_shadow.record_archive_scrub_failure(text,text,text,text) FROM PUBLIC;

CREATE FUNCTION p1_shadow.log_ddl() RETURNS event_trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    INSERT INTO p1_shadow.read_change_log(txid,project_id,table_name)
    VALUES (pg_catalog.txid_current(),NULL,'__ddl__:' || TG_TAG)
    ON CONFLICT (txid,project_id,table_name) DO NOTHING;
END;
$$;
REVOKE ALL ON FUNCTION p1_shadow.log_ddl() FROM PUBLIC;

-- Owner and runtime grants are deliberately excluded from this review migration.
-- Install the approved owner/grant block before exposing the schema to workers.
CREATE EVENT TRIGGER p1_shadow674_ddl_end ON ddl_command_end EXECUTE FUNCTION p1_shadow.log_ddl();
CREATE EVENT TRIGGER p1_shadow674_sql_drop ON sql_drop EXECUTE FUNCTION p1_shadow.log_ddl();



DO $check_roles$
BEGIN
    IF (SELECT count(*) FROM pg_catalog.pg_roles
        WHERE rolname IN ('p1_shadow_journal_owner', 'p1_shadow_projector', 'p1_shadow_scrubber')
          AND rolcanlogin = (rolname <> 'p1_shadow_journal_owner')
          AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)) <> 3
       OR EXISTS (
           SELECT 1 FROM pg_catalog.pg_auth_members AS m
           JOIN pg_catalog.pg_roles AS r ON r.oid IN (m.roleid, m.member)
           WHERE r.rolname IN ('p1_shadow_journal_owner', 'p1_shadow_projector', 'p1_shadow_scrubber')
       ) THEN
        RAISE EXCEPTION 'P1 roles are missing, privileged, or have memberships';
    END IF;
END;
$check_roles$;

REVOKE ALL ON SCHEMA p1_shadow FROM PUBLIC, p1_shadow_projector, p1_shadow_scrubber;
REVOKE ALL ON ALL TABLES IN SCHEMA p1_shadow FROM PUBLIC, p1_shadow_projector, p1_shadow_scrubber;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA p1_shadow FROM PUBLIC, p1_shadow_projector, p1_shadow_scrubber;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA p1_shadow FROM PUBLIC, p1_shadow_projector, p1_shadow_scrubber;

ALTER SCHEMA p1_shadow OWNER TO p1_shadow_journal_owner;
ALTER TABLE p1_shadow.read_change_log OWNER TO p1_shadow_journal_owner;
ALTER TABLE p1_shadow.table_projection OWNER TO p1_shadow_journal_owner;
ALTER TABLE p1_shadow.archive_scrub_failures OWNER TO p1_shadow_journal_owner;
ALTER TABLE p1_shadow.archive_scrub_receipts OWNER TO p1_shadow_journal_owner;
GRANT USAGE, CREATE ON SCHEMA p1_shadow TO p1_shadow_journal_owner;
ALTER FUNCTION p1_shadow.log_source_statement() OWNER TO p1_shadow_journal_owner;
ALTER FUNCTION p1_shadow.log_ddl() OWNER TO p1_shadow_journal_owner;
ALTER FUNCTION p1_shadow.record_archive_scrub_failure(text, text, text, text)
    OWNER TO p1_shadow_journal_owner;
-- The owner retains the INSERT privileges used by the SECURITY DEFINER functions.
REVOKE CREATE ON SCHEMA p1_shadow FROM p1_shadow_journal_owner;
REVOKE UPDATE, DELETE, TRUNCATE ON p1_shadow.read_change_log FROM p1_shadow_journal_owner;
REVOKE UPDATE, DELETE, TRUNCATE ON p1_shadow.archive_scrub_failures FROM p1_shadow_journal_owner;

GRANT USAGE ON SCHEMA p1_shadow TO p1_shadow_projector, p1_shadow_scrubber;
GRANT SELECT, INSERT, UPDATE ON p1_shadow.table_projection TO p1_shadow_projector;
GRANT SELECT ON p1_shadow.read_change_log, p1_shadow.archive_scrub_receipts TO p1_shadow_projector;
GRANT INSERT, UPDATE ON p1_shadow.archive_scrub_receipts TO p1_shadow_scrubber;
GRANT EXECUTE ON FUNCTION p1_shadow.record_archive_scrub_failure(text, text, text, text)
    TO p1_shadow_scrubber;

-- Column reads approved in letter 681 for the existing sticky and lease checks.
-- Projector sticky-failure count/max and scope EXISTS:
GRANT SELECT (id, project_id) ON p1_shadow.archive_scrub_failures TO p1_shadow_projector;
-- Scrub positive-receipt upsert conflict, freshness and RETURNING scope_key:
GRANT SELECT (scope_key, started_at) ON p1_shadow.archive_scrub_receipts TO p1_shadow_scrubber;
-- Scrub positive-receipt upsert's sticky-failure predicate:
GRANT SELECT (project_id) ON p1_shadow.archive_scrub_failures TO p1_shadow_scrubber;

COMMIT;
