"""Provision C1 roles in the dedicated reference database."""

import argparse
import os

from sqlalchemy import inspect, text

from backend.references.database import (
    IDENTITY_OVERRIDES, MANIFEST_READ_FUNCTION, MANIFEST_TABLES, MANIFEST_VIEW, MANIFEST_WRITE_FUNCTION, MIGRATOR_ROLE,
    POLICY_WRITE_FUNCTION, PROFILE_TABLES, PROFILE_WRITE_FUNCTION, PROJECT_ORGANIZATION_FUNCTION, RETRIEVAL_TABLES,
    RUNTIME_ROLE, TABLES, VALIDATION_RUN_CLEANUP, VALIDATION_RUN_FUNCTIONS,
    create_registry_engine, postgres_url, verify_migrator,
)


GUARDS = ("reference_version_guard", "reference_snapshot_guard")
AUDIT_SEQUENCE = "reference_lifecycle_events_id_seq"
GRANTS = {
    "reference_documents": "SELECT, INSERT, DELETE",
    "reference_versions": "SELECT, INSERT",
    "reference_extractions": "SELECT, INSERT",
    "reference_parameters": "SELECT, INSERT",
    "reference_evidence": "SELECT, INSERT",
    "reference_lifecycle_events": "SELECT",
    **dict.fromkeys(RETRIEVAL_TABLES, "SELECT"),
}
COLUMN_UPDATES = {
    "reference_documents": "title, document_type, external_id, updated_at",
    "reference_versions": "status, approved_at, approved_by, archived_at, archived_by",
}


def quote(conn, identifier: str) -> str:
    return conn.dialect.identifier_preparer.quote_identifier(identifier)


def grant_runtime(conn, *, role: str = RUNTIME_ROLE, schema: str = "public") -> None:
    target = quote(conn, role)
    namespace = quote(conn, schema)
    conn.exec_driver_sql(f"GRANT USAGE ON SCHEMA {namespace} TO {target}")
    for table in TABLES:
        relation = f"{namespace}.{quote(conn, table)}"
        columns = ", ".join(quote(conn, c["name"]) for c in inspect(conn).get_columns(table, schema=schema))
        conn.exec_driver_sql(f"REVOKE ALL ON TABLE {relation} FROM PUBLIC, {target}")
        conn.exec_driver_sql(f"REVOKE ALL ({columns}) ON TABLE {relation} FROM PUBLIC, {target}")
        if table in GRANTS:
            conn.exec_driver_sql(f"GRANT {GRANTS[table]} ON TABLE {relation} TO {target}")
        if table in COLUMN_UPDATES:
            conn.exec_driver_sql(f"GRANT UPDATE ({COLUMN_UPDATES[table]}) ON TABLE {relation} TO {target}")
    conn.exec_driver_sql(f"REVOKE ALL ON SEQUENCE {namespace}.{AUDIT_SEQUENCE} FROM PUBLIC, {target}")
    for function in GUARDS:
        conn.exec_driver_sql(f"REVOKE ALL ON FUNCTION {namespace}.{function}() FROM PUBLIC, {target}")
    conn.exec_driver_sql(f"REVOKE ALL ON FUNCTION {namespace}.{POLICY_WRITE_FUNCTION} FROM PUBLIC, {target}")
    conn.exec_driver_sql(f"REVOKE ALL ON {namespace}.reference_policy_operators FROM PUBLIC, {target}")
    view = f"{namespace}.{MANIFEST_VIEW}"
    if conn.scalar(text("SELECT to_regclass(:name)"), {"name": view}) is not None:
        for table in (*MANIFEST_TABLES, MANIFEST_VIEW):
            relation = f"{namespace}.{table}"
            columns = ", ".join(quote(conn, c["name"]) for c in inspect(conn).get_columns(table, schema=schema))
            conn.exec_driver_sql(f"REVOKE ALL ON TABLE {relation} FROM PUBLIC, {target}")
            conn.exec_driver_sql(f"REVOKE ALL ({columns}) ON TABLE {relation} FROM PUBLIC, {target}")
        read_function = f"{namespace}.{MANIFEST_READ_FUNCTION}"
        if conn.scalar(text("SELECT to_regprocedure(:name)"), {"name": read_function}) is not None:
            conn.exec_driver_sql(f"REVOKE ALL ON FUNCTION {read_function} FROM PUBLIC, {target}")
            conn.exec_driver_sql(f"GRANT EXECUTE ON FUNCTION {read_function} TO {target}")
        conn.exec_driver_sql(f"REVOKE ALL ON FUNCTION {namespace}.{MANIFEST_WRITE_FUNCTION} FROM PUBLIC, {target}")
    profile_write = f"{namespace}.{PROFILE_WRITE_FUNCTION}"
    if conn.scalar(text("SELECT to_regprocedure(:name)"), {"name": profile_write}) is not None:
        for table in PROFILE_TABLES:
            columns = ", ".join(quote(conn, c["name"]) for c in inspect(conn).get_columns(table, schema=schema))
            conn.exec_driver_sql(f"REVOKE ALL ON TABLE {namespace}.{table} FROM PUBLIC, {target}")
            conn.exec_driver_sql(f"REVOKE ALL ({columns}) ON TABLE {namespace}.{table} FROM PUBLIC, {target}")
        conn.exec_driver_sql(f"REVOKE ALL ON FUNCTION {profile_write} FROM PUBLIC, {target}")
    project_reader = f"{namespace}.{PROJECT_ORGANIZATION_FUNCTION}"
    if conn.scalar(text("SELECT to_regprocedure(:name)"), {"name": project_reader}) is not None:
        conn.exec_driver_sql(f"REVOKE ALL ON FUNCTION {project_reader} FROM PUBLIC, {target}")
        conn.exec_driver_sql(f"GRANT EXECUTE ON FUNCTION {project_reader} TO {target}")
    runs = f"{namespace}.validation_runs"
    if conn.scalar(text("SELECT to_regclass(:name)"), {"name": runs}) is not None:
        conn.exec_driver_sql(f"REVOKE ALL ON {runs} FROM PUBLIC, {target}")
        conn.exec_driver_sql(f"REVOKE ALL ON FUNCTION {namespace}.{VALIDATION_RUN_CLEANUP} FROM PUBLIC, {target}")
        for signature in VALIDATION_RUN_FUNCTIONS:
            conn.exec_driver_sql(f"REVOKE ALL ON FUNCTION {namespace}.{signature} FROM PUBLIC, {target}")
            conn.exec_driver_sql(f"GRANT EXECUTE ON FUNCTION {namespace}.{signature} TO {target}")


def provision_login(conn, role: str, password: str) -> None:
    existing = conn.execute(text("""
        SELECT rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls
            OR EXISTS (SELECT 1 FROM pg_auth_members WHERE member = r.oid) AS elevated
        FROM pg_roles r WHERE rolname = :role
    """), {"role": role}).one_or_none()
    if existing is not None and existing.elevated:
        raise ValueError("Existing C1 role has elevated rights or memberships.")
    native = conn.connection.driver_connection
    verifier = native.pgconn.encrypt_password(
        password.encode(native.info.encoding), role.encode(native.info.encoding), b"scram-sha-256",
    ).decode("ascii")
    from psycopg import sql
    statement = sql.SQL("{} {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT PASSWORD {}").format(
        sql.SQL("CREATE ROLE" if existing is None else "ALTER ROLE"), sql.Identifier(role), sql.Literal(verifier),
    )
    conn.exec_driver_sql(statement.as_string(native))


def prepare(admin_dsn: str, migrator_dsn: str, runtime_dsn: str) -> None:
    admin = postgres_url(admin_dsn)
    migrator = postgres_url(migrator_dsn, role=MIGRATOR_ROLE)
    runtime = postgres_url(runtime_dsn, role=RUNTIME_ROLE)
    targets = {(url.host, url.port or 5432, url.database) for url in (admin, migrator, runtime)}
    if (len(targets) != 1 or admin.database in {"postgres", "template0", "template1"}
            or admin.username in {MIGRATOR_ROLE, RUNTIME_ROLE} or not migrator.password or not runtime.password
            or any((IDENTITY_OVERRIDES | {"host", "hostaddr", "port", "password"}) & url.query.keys()
                   for url in (admin, migrator, runtime))):
        raise ValueError("Use three distinct credential sets for the same dedicated C1 database.")

    engine = create_registry_engine(admin_dsn)
    try:
        with engine.begin() as conn:
            if conn.scalar(text("SELECT current_database()")) != admin.database:
                raise ValueError("Bootstrap connected to an unexpected database.")
            provision_login(conn, MIGRATOR_ROLE, migrator.password)
            provision_login(conn, RUNTIME_ROLE, runtime.password)
            db = quote(conn, admin.database)
            conn.exec_driver_sql(f"REVOKE CREATE, TEMP ON DATABASE {db} FROM PUBLIC, {RUNTIME_ROLE}")
            conn.exec_driver_sql(f"REVOKE SET, ALTER SYSTEM ON PARAMETER session_replication_role FROM {RUNTIME_ROLE}")
            conn.exec_driver_sql(f"GRANT CONNECT ON DATABASE {db} TO {MIGRATOR_ROLE}, {RUNTIME_ROLE}")
            conn.exec_driver_sql(f"ALTER SCHEMA public OWNER TO {MIGRATOR_ROLE}")
            conn.exec_driver_sql(f"REVOKE CREATE ON SCHEMA public FROM PUBLIC, {RUNTIME_ROLE}")
            for role in (MIGRATOR_ROLE, RUNTIME_ROLE):
                conn.exec_driver_sql(f"ALTER ROLE {role} IN DATABASE {db} SET search_path TO public")
            for table in TABLES:
                if conn.scalar(text("SELECT to_regclass(:name)"), {"name": f"public.{table}"}):
                    conn.exec_driver_sql(f"ALTER TABLE public.{table} OWNER TO {MIGRATOR_ROLE}")
            for guard in GUARDS:
                if conn.scalar(text("SELECT to_regprocedure(:name)"), {"name": f"public.{guard}()"}):
                    conn.exec_driver_sql(f"ALTER FUNCTION public.{guard}() OWNER TO {MIGRATOR_ROLE}")
    finally:
        engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "grant-runtime"))
    action = parser.parse_args().action
    try:
        if action == "prepare":
            prepare(os.environ["REFERENCE_BOOTSTRAP_DATABASE_URL"], os.environ["REFERENCE_MIGRATION_DATABASE_URL"],
                    os.environ["REFERENCE_DATABASE_URL"])
        else:
            engine = create_registry_engine(os.environ["REFERENCE_DATABASE_URL"], role=MIGRATOR_ROLE)
            try:
                with engine.begin() as conn:
                    verify_migrator(conn)
                    grant_runtime(conn)
            finally:
                engine.dispose()
    except Exception:
        raise SystemExit(f"C1 role setup failed ({action}). Check the dedicated database and role configuration.") from None


if __name__ == "__main__":
    main()
