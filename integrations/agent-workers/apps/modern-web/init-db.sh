#!/bin/sh
# The official Postgres image runs this once, while initializing a fresh PGDATA.
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
\getenv role_password APP_PASSWORD
CREATE ROLE modern_app LOGIN PASSWORD :'role_password';
GRANT USAGE, CREATE ON SCHEMA public TO modern_app;
SQL
