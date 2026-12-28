#!/usr/bin/env bash
# Runs once, on an empty data volume, as the Postgres superuser.
# Creates least-privilege login roles. Passwords come from the container
# environment (.env at runtime), never from this file.
#
# Passwords are passed as psql variables (:'var'), which psql quotes
# safely, so a password containing quotes cannot inject SQL.
# NOTE: no `set -u`; if this file is sourced (no exec bit, e.g. Windows
# checkout) `-u` would leak into the postgres entrypoint and break it.
set -eo pipefail

# Fail fast if any required role credential environment variable is unset or empty.
: "${AGENT_DB_USER:?}" "${AGENT_DB_PASSWORD:?}"
: "${ERP_DB_USER:?}" "${ERP_DB_PASSWORD:?}"
: "${READER_DB_USER:?}" "${READER_DB_PASSWORD:?}"

# Create login roles, lock down public, create schemas, and configure search_path/read-only defaults.
psql -v ON_ERROR_STOP=1 \
     --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
     -v agent_user="$AGENT_DB_USER"   -v agent_pw="$AGENT_DB_PASSWORD" \
     -v erp_user="$ERP_DB_USER"       -v erp_pw="$ERP_DB_PASSWORD" \
     -v reader_user="$READER_DB_USER" -v reader_pw="$READER_DB_PASSWORD" <<'SQL'
CREATE ROLE :"agent_user"  LOGIN PASSWORD :'agent_pw';
CREATE ROLE :"erp_user"    LOGIN PASSWORD :'erp_pw';
CREATE ROLE :"reader_user" LOGIN PASSWORD :'reader_pw';

-- Nobody gets anything from PUBLIC by default.
REVOKE ALL ON SCHEMA public FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;

-- Schemas. agent schema is OWNED by the agent role because the LangGraph
-- PostgresSaver creates its own tables there on first start (setup()).
CREATE SCHEMA agent AUTHORIZATION :"agent_user";
CREATE SCHEMA erp;
CREATE SCHEMA audit;

GRANT USAGE ON SCHEMA erp   TO :"erp_user";
GRANT USAGE ON SCHEMA audit TO :"agent_user", :"reader_user";

-- Role-level defaults so every connection lands in the right schema.
ALTER ROLE :"agent_user"  SET search_path = audit;   -- checkpointer pool overrides to `agent` in code
ALTER ROLE :"erp_user"    SET search_path = erp;
ALTER ROLE :"reader_user" SET search_path = audit;

-- The reader is used for LLM-generated SQL: make it read-only and bounded
-- at the role level, so a bad query cannot write or run forever.
ALTER ROLE :"reader_user" SET default_transaction_read_only = on;
ALTER ROLE :"reader_user" SET statement_timeout = '5s';
SQL


echo "roles created: $AGENT_DB_USER, $ERP_DB_USER, $READER_DB_USER"
