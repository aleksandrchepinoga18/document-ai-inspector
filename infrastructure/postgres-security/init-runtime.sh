#!/usr/bin/env bash
(
set -euo pipefail

psql_args=(-X -w -v ON_ERROR_STOP=1 --username=c324_admin --dbname=inspector_refs_test)
psql "${psql_args[@]}" <<'SQL'
CREATE ROLE c1_runtime LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
REVOKE CREATE, TEMP ON DATABASE inspector_refs_test FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
SQL

# psql hashes the password before sending the role change to PostgreSQL.
{ cat /run/c324/runtime.password; cat /run/c324/runtime.password; } |
    psql "${psql_args[@]}" -c '\password c1_runtime' >/dev/null
)
