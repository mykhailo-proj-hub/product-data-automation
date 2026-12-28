#!/bin/sh
set -eu

: "${POSTGRES_USER:?POSTGRES_USER is required}"
: "${POSTGRES_DB:?POSTGRES_DB is required}"
: "${WORKER_DB_USER:?WORKER_DB_USER is required}"
: "${N8N_DB_USER:?N8N_DB_USER is required}"

psql --set ON_ERROR_STOP=1 \
  --username "$POSTGRES_USER" \
  --dbname "$POSTGRES_DB" \
  --set admin_user="$POSTGRES_USER" \
  --set db_name="$POSTGRES_DB" \
  --set worker_user="$WORKER_DB_USER" \
  --set n8n_user="$N8N_DB_USER" <<'SQL'
GRANT CONNECT ON DATABASE :"db_name" TO :"worker_user";
GRANT USAGE ON SCHEMA public TO :"worker_user";
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO :"worker_user";
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO :"worker_user";
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO :"worker_user";
-- Closure records are immutable evidence; discovery keys are replaceable hints.
REVOKE UPDATE, DELETE ON m02_http_physical_stops, m02_http_never_released FROM :"worker_user";
REVOKE UPDATE ON m02_http_physical_stop_pending FROM :"worker_user";
REVOKE UPDATE, DELETE ON m02_document_resource_reservations,
  m02_document_resource_rows,m02_document_resource_events FROM :"worker_user";
REVOKE DELETE ON m02_document_resource_heads FROM :"worker_user";
REVOKE UPDATE, DELETE ON m02_execution_dispatches,m02_document_compositions,
 m02_document_input_verifications,m02_document_inputs,m02_document_authorities,
 m02_document_page_plans,m02_document_work_contexts,m02_document_dispatches,
 m02_document_broker_installations,m02_document_broker_commands,m02_document_broker_receipts,
 m02_document_completions,m02_document_dispatch_results,m02_document_physical_stops,
 m02_document_checkpoints,m02_document_checkpoint_rows,m02_document_accounting FROM :"worker_user";

ALTER DEFAULT PRIVILEGES FOR ROLE :"admin_user" IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO :"worker_user";
ALTER DEFAULT PRIVILEGES FOR ROLE :"admin_user" IN SCHEMA public
  GRANT USAGE, SELECT ON SEQUENCES TO :"worker_user";
ALTER DEFAULT PRIVILEGES FOR ROLE :"admin_user" IN SCHEMA public
  GRANT EXECUTE ON FUNCTIONS TO :"worker_user";

GRANT CONNECT ON DATABASE :"db_name" TO :"n8n_user";
GRANT CREATE ON DATABASE :"db_name" TO :"n8n_user";
GRANT USAGE, CREATE ON SCHEMA n8n TO :"n8n_user";
SQL
