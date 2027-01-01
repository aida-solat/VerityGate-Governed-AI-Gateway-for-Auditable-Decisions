#!/bin/sh
# Runs once, when the PostgreSQL volume is created. The owner (POSTGRES_USER)
# migrates the schema. The API connects as veritygate_app, which owns nothing
# and is subject to row-level security.
set -eu
psql -v ON_ERROR_STOP=1 -v password="$APP_DB_PASSWORD" \
  --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
CREATE ROLE veritygate_app LOGIN PASSWORD :'password'
  NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
CREATE EXTENSION IF NOT EXISTS vector;
SQL
