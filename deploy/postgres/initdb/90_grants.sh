#!/usr/bin/env bash
# Grants run AFTER all tables exist. Least privilege:
#   agent_app    : read/write audit (no UPDATE/DELETE on append-only tables
#                  is enforced by triggers), owns agent schema, NO erp access
#   erp_service  : read-only erp
#   audit_reader : read-only audit (dashboard + LLM-generated SQL)
# NOTE: no `set -u`; if this file is sourced (no exec bit, e.g. Windows
# checkout) `-u` would leak into the postgres entrypoint and break it.
set -eo pipefail

# Apply least-privilege table/sequence grants across erp and audit schemas via psql variables.
psql -v ON_ERROR_STOP=1 \
     --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
     -v agent_user="$AGENT_DB_USER" \
     -v erp_user="$ERP_DB_USER" \
     -v reader_user="$READER_DB_USER" <<'SQL'
GRANT SELECT ON ALL TABLES IN SCHEMA erp TO :"erp_user";

GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA audit TO :"agent_user";
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA audit TO :"agent_user";

GRANT SELECT ON ALL TABLES IN SCHEMA audit TO :"reader_user";

-- explicit: the agent must never read ERP tables directly (spec 3.4)
REVOKE ALL ON SCHEMA erp FROM :"agent_user";
SQL
echo "grants applied"
