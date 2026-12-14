"""Fail-closed connection and cleanup guards for the PostgreSQL test fixture."""

import re
from dataclasses import dataclass
from uuid import uuid4

from sqlalchemy import event, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import SQLAlchemyError

from backend.references.database import (
    MANIFEST_READ_FUNCTION, MANIFEST_TABLES, MANIFEST_VIEW, MANIFEST_WRITE_FUNCTION, POLICY_WRITE_FUNCTION,
    PROFILE_TABLES, PROFILE_WRITE_FUNCTION, PROJECT_ORGANIZATION_FUNCTION, RUNTIME_ROLE, TABLES,
    VALIDATION_RUN_CLEANUP, VALIDATION_RUN_FUNCTIONS, postgres_url,
)


DATABASE = "inspector_refs_test"
VERSION_TABLE = "reference_schema_revision"
_TABLES = frozenset((*TABLES, *MANIFEST_TABLES, *PROFILE_TABLES, "reference_policy_operators", "validation_runs"))
_FUNCTIONS = (
    "reference_version_guard()", "reference_snapshot_guard()", "reference_profile_guard()",
    "reference_profile_rule_valid(jsonb)", MANIFEST_READ_FUNCTION, MANIFEST_WRITE_FUNCTION,
    POLICY_WRITE_FUNCTION, PROFILE_WRITE_FUNCTION, PROJECT_ORGANIZATION_FUNCTION,
    *VALIDATION_RUN_FUNCTIONS, VALIDATION_RUN_CLEANUP,
)


class FixtureSafetyError(RuntimeError):
    """Only public, credential-free diagnostics may be included."""


@dataclass(frozen=True)
class TestTarget:
    admin: URL
    runtime: URL
    system_identifier: str


@dataclass(frozen=True)
class RunObjects:
    schema: str
    label: str
    schema_oid: int
    roles: dict[str, int]
    memberships: frozenset


def parse_target(admin_dsn, runtime_dsn, system_identifier):
    if not admin_dsn or not runtime_dsn or not re.fullmatch(r"[1-9][0-9]{0,19}", system_identifier or ""):
        raise FixtureSafetyError("Set both test DSNs and C1_TEST_SYSTEM_IDENTIFIER from the trusted test server.")
    try:
        admin = postgres_url(admin_dsn)
        runtime = postgres_url(runtime_dsn, role=RUNTIME_ROLE)
    except ValueError:
        raise FixtureSafetyError("Invalid PostgreSQL fixture DSN.") from None
    if admin.username in {None, RUNTIME_ROLE, "c1_migrator"} or any(
        url.database != DATABASE or not url.host or "," in url.host or "/" in url.host
        or url.query.keys() - {"sslmode", "sslrootcert", "connect_timeout"}
        or url.query.get("sslmode") != "verify-full"
        or not isinstance(url.query.get("sslrootcert"), str) or not url.query["sslrootcert"]
        for url in (admin, runtime)
    ):
        raise FixtureSafetyError("Use explicit TCP test DSNs for inspector_refs_test with sslmode=verify-full and sslrootcert.")
    if (admin.host, admin.port or 5432, admin.query["sslrootcert"]) != (
        runtime.host, runtime.port or 5432, runtime.query["sslrootcert"]
    ):
        raise FixtureSafetyError("The test DSNs must specify the same TLS host, port and trust root.")
    return TestTarget(admin, runtime, system_identifier)


def connection_options(schema="pg_catalog"):
    return {"options": f"-csearch_path={schema}", "gssencmode": "disable"}


_CONNECTION = text("""
    SELECT current_database() AS database, current_user AS actor, session_user AS login,
           current_schema() AS schema, current_schemas(false) AS path,
           current_setting('search_path') AS raw_path, a.datid,
           host(inet_server_addr()) AS address, inet_server_port() AS port,
           pg_postmaster_start_time() AS started_at, a.pid, a.backend_start,
           (s.ssl AND s.version IN ('TLSv1.2', 'TLSv1.3')) AS tls,
           NOT pg_is_in_recovery() AND current_setting('transaction_read_only') = 'off'
             AND current_setting('session_replication_role') = 'origin' AS writable
    FROM pg_catalog.pg_stat_activity AS a
    JOIN pg_catalog.pg_stat_ssl AS s USING (pid)
    WHERE a.pid = pg_backend_pid()
""")


def _connection(conn, actor, login, schema):
    row = conn.execute(_CONNECTION).mappings().one()
    if ((row["database"], row["actor"], row["login"], row["schema"]) != (DATABASE, actor, login, schema)
            or list(row["path"]) != [schema] or row["raw_path"] != schema or not row["address"] or not row["port"]
            or row["tls"] is not True or row["writable"] is not True):
        raise FixtureSafetyError("Unexpected database, role, search_path, transport or server mode.")
    return row


def _stamp(row):
    return tuple(row[key] for key in ("datid", "address", "port", "started_at"))


def verify_admin(conn, target, expected_stamp=None):
    row = _connection(conn, target.admin.username, target.admin.username, "pg_catalog")
    if expected_stamp is not None and _stamp(row) != expected_stamp:
        raise FixtureSafetyError("The approved PostgreSQL endpoint or postmaster changed.")
    if conn.scalar(text("""
        SELECT rolsuper AND rolcanlogin FROM pg_catalog.pg_roles WHERE rolname = current_user
    """)) is not True:
        raise FixtureSafetyError("The fixture requires a dedicated test superuser.")
    actual = conn.scalar(text("SELECT system_identifier::text FROM pg_catalog.pg_control_system()"))
    if actual != target.system_identifier:
        raise FixtureSafetyError("PostgreSQL system identifier does not match the approved test instance.")
    if conn.scalar(text("""
        SELECT EXISTS (SELECT FROM pg_catalog.pg_database WHERE datname = 'inspector_refs')
            OR EXISTS (SELECT FROM pg_catalog.pg_event_trigger WHERE evtenabled <> 'D')
    """)) is not False:
        raise FixtureSafetyError("The approved cluster contains the production database or enabled DDL event triggers.")
    return _stamp(row)


def verify_peer(admin, peer, stamp, actor, login, schema):
    row = _connection(peer, actor, login, schema)
    if _stamp(row) != stamp:
        raise FixtureSafetyError("The fixture connection is on a different PostgreSQL endpoint.")
    # A local, one-use application name proves the peer backend is visible to the attested admin.
    challenge = f"test_c1_{uuid4().hex}"
    peer.scalar(text("SELECT pg_catalog.set_config('application_name', :challenge, true)"),
                {"challenge": challenge})
    admin.exec_driver_sql("SELECT pg_catalog.pg_stat_clear_snapshot()")
    if admin.scalar(text("""
        SELECT EXISTS (
            SELECT FROM pg_catalog.pg_stat_activity
            WHERE pid = :pid AND datid = :datid AND backend_start = :backend_start
              AND usename = :login AND application_name = :challenge
        )
    """), {"pid": row["pid"], "datid": row["datid"], "backend_start": row["backend_start"],
           "login": login, "challenge": challenge}) is not True:
        raise FixtureSafetyError("The approved server could not attest the fixture connection.")


def preflight(admin, runtime, target):
    stamp = verify_admin(admin, target)
    verify_peer(admin, runtime, stamp, RUNTIME_ROLE, RUNTIME_ROLE, "pg_catalog")
    if runtime.scalar(text("""
        SELECT rolcanlogin AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication
                OR rolbypassrls OR rolinherit)
            AND NOT EXISTS (SELECT FROM pg_catalog.pg_auth_members WHERE member = r.oid)
            AND NOT EXISTS (SELECT FROM pg_catalog.pg_database WHERE datdba = r.oid)
            AND NOT has_database_privilege(current_database(), 'CREATE,TEMP')
            AND NOT has_parameter_privilege('session_replication_role', 'SET,ALTER SYSTEM')
            AND NOT EXISTS (
                SELECT FROM pg_catalog.pg_namespace WHERE nspowner = r.oid OR has_schema_privilege(oid, 'CREATE')
            )
            AND NOT EXISTS (
                SELECT FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname <> 'information_schema' AND left(n.nspname, 3) <> 'pg_'
                  AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
                  AND (c.relowner = r.oid OR has_table_privilege(c.oid, 'DELETE,TRUNCATE,TRIGGER')
                       OR has_any_column_privilege(c.oid, 'INSERT,UPDATE'))
            )
            AND NOT EXISTS (
                SELECT FROM pg_catalog.pg_class c WHERE c.relkind = 'S'
                  AND (c.relowner = r.oid OR has_sequence_privilege(c.oid, 'USAGE,UPDATE'))
            )
            AND NOT EXISTS (
                SELECT FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
                WHERE n.nspname <> 'information_schema' AND left(n.nspname, 3) <> 'pg_'
                  AND (p.proowner = r.oid OR (p.prosecdef AND has_function_privilege(p.oid, 'EXECUTE')))
            )
        FROM pg_catalog.pg_roles r WHERE rolname = current_user
    """)) is not True:
        raise FixtureSafetyError("c1_runtime has unexpected privileges on the test database.")
    return stamp


def bind_engine(engine, admin_engine, target, stamp, actor, login, run):
    switch_role = actor != login

    @event.listens_for(engine, "engine_connect")
    def attest(conn):
        try:
            if switch_role:
                # The authenticated login can inspect its own pg_stat_activity row.
                conn.exec_driver_sql("RESET ROLE")
            with admin_engine.connect() as admin:
                verify_admin(admin, target, stamp)
                verify_schema(admin, run)
                verify_peer(admin, conn, stamp, login, login, run.schema)
            if switch_role:
                conn.exec_driver_sql(f"SET ROLE {actor}")
                if tuple(conn.execute(text("SELECT current_user, session_user")).one()) != (actor, login):
                    raise FixtureSafetyError("The generated fixture role could not be activated.")
                conn.commit()
            else:
                conn.rollback()
        except Exception:
            conn.rollback()
            raise


def _roles(conn, names):
    return dict(conn.execute(text("SELECT rolname, oid FROM pg_catalog.pg_roles WHERE rolname = ANY(:names)"),
                             {"names": list(names)}).tuples().all())


def _memberships(conn, role_oids):
    return frozenset(conn.scalars(text("""
        SELECT to_jsonb(m)::text FROM pg_catalog.pg_auth_members m
        WHERE roleid = ANY(CAST(:oids AS oid[])) OR member = ANY(CAST(:oids AS oid[]))
           OR grantor = ANY(CAST(:oids AS oid[]))
    """), {"oids": list(role_oids)}).all())


_SCHEMA = text("""
    SELECT oid, nspowner, pg_catalog.obj_description(oid, 'pg_namespace') AS marker
    FROM pg_catalog.pg_namespace WHERE nspname = :schema
""")


def verify_schema(conn, run):
    found = conn.execute(_SCHEMA, {"schema": run.schema}).one_or_none()
    owner_oid = run.roles[f"{run.schema}_m"]
    if found is None or (found.oid, found.nspowner, found.marker) != (run.schema_oid, owner_oid, run.label):
        raise FixtureSafetyError("Fixture schema ownership changed. Fixture objects were retained.")
    return owner_oid


def create_run(conn, schema, roles, password):
    if (not re.fullmatch(r"test_c1_[0-9a-f]{32}", schema)
            or tuple(roles) != tuple(f"{schema}_{suffix}" for suffix in ("m", "r", "o"))
            or not re.fullmatch(r"[0-9a-f]{48}", password)):
        raise FixtureSafetyError("Invalid generated PostgreSQL fixture names.")
    if conn.execute(_SCHEMA, {"schema": schema}).first() is not None or _roles(conn, roles):
        raise FixtureSafetyError("Fixture schema or role name already exists.")
    migrator, runtime, operator = roles
    driver = conn.connection.driver_connection
    verifier = driver.pgconn.encrypt_password(password.encode("ascii"), operator.encode("ascii"), b"scram-sha-256")
    if not re.fullmatch(rb"SCRAM-SHA-256\$[0-9]+:[A-Za-z0-9+/=]+\$[A-Za-z0-9+/=]+:[A-Za-z0-9+/=]+", verifier):
        raise FixtureSafetyError("The test operator requires a SCRAM password verifier.")
    for role in (migrator, runtime):
        conn.exec_driver_sql(f"CREATE ROLE {role} NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE")
    conn.exec_driver_sql(f"CREATE ROLE {operator} LOGIN NOINHERIT PASSWORD '{verifier.decode('ascii')}'")
    conn.exec_driver_sql(f"CREATE SCHEMA {schema} AUTHORIZATION {migrator}")
    marker = f"fixture-{uuid4().hex}"
    conn.exec_driver_sql(f"COMMENT ON SCHEMA {schema} IS '{marker}'")
    found = conn.execute(_SCHEMA, {"schema": schema}).one()
    identities = _roles(conn, roles)
    if (set(identities) != set(roles) or found.nspowner != identities[migrator] or found.marker != marker):
        raise FixtureSafetyError("Could not establish ownership of the new PostgreSQL fixture.")
    return RunObjects(schema, marker, found.oid, identities, _memberships(conn, identities.values()))


def provision_run(admin, runtime, target, schema, roles, password):
    stamp = preflight(admin, runtime, target)
    return stamp, create_run(admin, schema, roles, password)


def check_migration_scope(conn, schema, owner, *, require_table=False):
    actual = conn.execute(text("""
        SELECT current_schema(), current_schemas(false), current_setting('search_path'),
               current_user, current_database(), pg_my_temp_schema() = 0
    """)).one()
    if tuple(actual) != (schema, [schema], schema, owner, DATABASE, True):
        raise FixtureSafetyError("Alembic connection is outside the fixture schema or role.")
    if conn.scalar(text("""
        SELECT to_regclass(:short_name) IS NOT DISTINCT FROM to_regclass(:qualified_name)
            AND (NOT :required OR to_regclass(:qualified_name) IS NOT NULL)
            AND NOT EXISTS (
                SELECT FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = :schema AND c.relname = :short_name
                  AND (c.relkind <> 'r' OR c.relowner <> current_user::regrole)
            )
    """), {"short_name": VERSION_TABLE, "qualified_name": f"{schema}.{VERSION_TABLE}", "schema": schema,
           "required": require_table}) is not True:
        raise FixtureSafetyError("Alembic version table resolves outside the fixture scope or has unexpected ownership.")


_EXTERNAL_DEPENDENCIES = text("""
    WITH RECURSIVE owned(classid, objid) AS (
        SELECT 'pg_catalog.pg_namespace'::regclass::oid, CAST(:oid AS oid)
        UNION
        SELECT d.classid, d.objid
        FROM owned o JOIN pg_catalog.pg_depend d ON (d.refclassid, d.refobjid) = (o.classid, o.objid)
        WHERE o.classid = 'pg_catalog.pg_namespace'::regclass OR d.deptype IN ('a', 'i', 'P', 'S')
    )
    SELECT EXISTS (
        SELECT FROM owned o
        CROSS JOIN LATERAL pg_catalog.pg_identify_object(o.classid, o.objid, 0) AS obj
        WHERE obj.schema IS NOT NULL AND obj.schema NOT IN (:schema, 'pg_toast')
        UNION ALL
        SELECT FROM owned o JOIN pg_catalog.pg_depend d ON (d.refclassid, d.refobjid) = (o.classid, o.objid)
        WHERE NOT EXISTS (SELECT FROM owned local WHERE (local.classid, local.objid) = (d.classid, d.objid))
    )
""")


def cleanup_run(conn, run):
    owner_oid = verify_schema(conn, run)
    if (_roles(conn, run.roles) != run.roles or _memberships(conn, run.roles.values()) != run.memberships):
        raise FixtureSafetyError("Ownership or membership changed. Fixture objects were retained.")
    if conn.scalar(text("""
        SELECT EXISTS (SELECT FROM pg_catalog.pg_db_role_setting WHERE setrole = ANY(CAST(:oids AS oid[])))
    """), {"oids": list(run.roles.values())}) is not False:
        raise FixtureSafetyError("Unexpected settings on the fixture roles. Fixture objects were retained.")
    if conn.scalar(_EXTERNAL_DEPENDENCIES, {"oid": run.schema_oid, "schema": run.schema}) is not False:
        raise FixtureSafetyError("External dependencies were found. Fixture objects were retained.")
    relations = conn.execute(text("""
        SELECT relname, relkind, relowner FROM pg_catalog.pg_class WHERE relnamespace = :oid
          AND relkind NOT IN ('i', 'I', 't')
    """), {"oid": run.schema_oid}).all()
    tables = []
    for name, kind, owner in relations:
        if owner != owner_oid:
            raise FixtureSafetyError("Unexpected relation owner. Fixture objects were retained.")
        if kind == "r" and name in _TABLES:
            tables.append(f"{run.schema}.{name}")
        elif (kind, name) not in {("v", MANIFEST_VIEW), ("S", "reference_lifecycle_events_id_seq")}:
            raise FixtureSafetyError("Unexpected relation in the fixture schema. Fixture objects were retained.")
    if conn.scalar(text("""
        SELECT EXISTS (SELECT FROM pg_catalog.pg_proc WHERE pronamespace = :oid AND proowner <> :owner)
    """), {"oid": run.schema_oid, "owner": owner_oid}) is not False:
        raise FixtureSafetyError("Unexpected function owner. Fixture objects were retained.")
    conn.exec_driver_sql(f"DROP VIEW IF EXISTS {run.schema}.{MANIFEST_VIEW} RESTRICT")
    if tables:
        conn.exec_driver_sql(f"DROP TABLE {', '.join(sorted(tables))} RESTRICT")
    conn.exec_driver_sql(f"DROP SEQUENCE IF EXISTS {run.schema}.reference_lifecycle_events_id_seq RESTRICT")
    functions = ", ".join(f"{run.schema}.{signature}" for signature in _FUNCTIONS)
    conn.exec_driver_sql(f"DROP FUNCTION IF EXISTS {functions} RESTRICT")
    conn.exec_driver_sql(f"DROP SCHEMA {run.schema} RESTRICT")
    for role in run.roles:
        conn.exec_driver_sql(f"DROP ROLE {role}")


def safe_diagnostic(exc):
    if isinstance(exc, FixtureSafetyError):
        return str(exc)
    if isinstance(exc, SQLAlchemyError):
        state = getattr(getattr(exc, "orig", None), "sqlstate", "") or ""
        if re.fullmatch(r"[0-9A-Z]{5}", state):
            return f"PostgreSQL operation failed (SQLSTATE {state})."
    return "PostgreSQL fixture operation failed."
