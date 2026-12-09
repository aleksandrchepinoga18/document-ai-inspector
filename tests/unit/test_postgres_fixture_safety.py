from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy.exc import OperationalError

import postgres_fixture_support as safety


ADMIN = "postgresql+psycopg://test_super:private@integration.example:5443/inspector_refs_test"
RUNTIME = ADMIN.replace("test_super", "c1_runtime")
TLS = "?sslmode=verify-full&sslrootcert=test-ca.pem"
SYSTEM_ID = "7485237795942868491"
SCHEMA = "test_c1_" + "1" * 32
ROLES = tuple(f"{SCHEMA}_{suffix}" for suffix in ("m", "r", "o"))
PASSWORD = "a" * 48
IDENTITIES = dict(zip(ROLES, (1, 2, 3), strict=True))


@pytest.mark.parametrize(("admin", "runtime", "system_id"), [
    (ADMIN.replace("inspector_refs_test", "inspector_refs") + TLS, RUNTIME + TLS, SYSTEM_ID),
    (ADMIN + TLS, RUNTIME + TLS + "&hostaddr=127.0.0.1", SYSTEM_ID),
    (ADMIN + TLS, RUNTIME + TLS.replace("verify-full", "require"), SYSTEM_ID),
    (ADMIN + TLS, RUNTIME + TLS.replace("test-ca.pem", "other-ca.pem"), SYSTEM_ID),
    (ADMIN + TLS, RUNTIME + TLS, None),
    (ADMIN + TLS, RUNTIME + TLS, "0100"),
])
def test_target_rejects_unpinned_or_ambiguous_connections(admin, runtime, system_id):
    with pytest.raises(safety.FixtureSafetyError) as error:
        safety.parse_target(admin, runtime, system_id)
    assert "private" not in str(error.value)


def connection(actor):
    conn = Mock()
    row = {
        "database": safety.DATABASE, "actor": actor, "login": actor, "schema": "pg_catalog", "path": ["pg_catalog"],
        "raw_path": "pg_catalog",
        "datid": 100, "address": "127.0.0.1", "port": 5432, "started_at": "start",
        "pid": 42, "backend_start": "backend", "tls": True, "writable": True,
    }
    conn.execute.return_value.mappings.return_value.one.return_value = row
    return conn, row


@pytest.mark.parametrize("failure", [
    "wrong_database", "wrong_admin", "unprivileged_admin", "different_system", "production_database_or_trigger",
    "unsafe_transport", "different_runtime_server", "wrong_runtime_login", "no_peer", "runtime_privileges",
])
def test_preflight_fails_before_fixture_ddl(failure):
    target = safety.parse_target(ADMIN + TLS, RUNTIME + TLS, SYSTEM_ID)
    administrator, admin_row = connection("test_super")
    runtime, runtime_row = connection("c1_runtime")
    admin_values = [True, SYSTEM_ID, False, True]
    runtime_values = ["application-name", True]
    if failure == "wrong_database":
        admin_row["database"] = "inspector_refs"
    elif failure == "wrong_admin":
        admin_row["actor"] = "different_admin"
    elif failure == "unprivileged_admin":
        admin_values[0] = False
    elif failure == "different_system":
        admin_values[1] = "1234"
    elif failure == "production_database_or_trigger":
        admin_values[2] = True
    elif failure == "unsafe_transport":
        runtime_row["tls"] = False
    elif failure == "different_runtime_server":
        runtime_row["started_at"] = "other start"
    elif failure == "wrong_runtime_login":
        runtime_row["login"] = "different_runtime"
    elif failure == "no_peer":
        admin_values[3] = False
    else:
        runtime_values[1] = False
    administrator.scalar.side_effect = admin_values
    runtime.scalar.side_effect = runtime_values

    with pytest.raises(safety.FixtureSafetyError):
        safety.provision_run(administrator, runtime, target, SCHEMA, ROLES, PASSWORD)
    assert all(str(call.args[0]).startswith("SELECT ") for call in administrator.exec_driver_sql.call_args_list)
    runtime.exec_driver_sql.assert_not_called()


def test_preflight_attests_the_live_peer_and_allows_setup(monkeypatch):
    administrator, _ = connection("test_super")
    runtime, runtime_row = connection("c1_runtime")
    target = safety.parse_target(ADMIN + TLS, RUNTIME + TLS, SYSTEM_ID)
    administrator.scalar.side_effect = [True, SYSTEM_ID, False, True]
    runtime.scalar.side_effect = ["application-name", True]
    create = Mock(return_value="created-run")
    monkeypatch.setattr(safety, "create_run", create)
    stamp, run = safety.provision_run(administrator, runtime, target, SCHEMA, ROLES, PASSWORD)
    assert stamp == (100, "127.0.0.1", 5432, "start")
    assert run == "created-run"
    challenge = runtime.scalar.call_args_list[0].args[1]["challenge"]
    assert administrator.scalar.call_args.args[1] == {
        "pid": runtime_row["pid"], "datid": 100, "backend_start": "backend",
        "login": "c1_runtime", "challenge": challenge,
    }
    create.assert_called_once_with(administrator, SCHEMA, ROLES, PASSWORD)


@pytest.mark.parametrize("attested", [True, False])
def test_pooled_connection_is_bound_before_elevated_login_can_be_used(monkeypatch, attested):
    engine, admin_engine, admin, conn = (Mock() for _ in range(4))
    admin_engine.connect.return_value = nullcontext(admin)
    callback = Mock()
    monkeypatch.setattr(safety.event, "listens_for", lambda *_: callback)
    verified = Mock()
    monkeypatch.setattr(safety, "verify_admin", verified)
    scoped = Mock()
    monkeypatch.setattr(safety, "verify_schema", scoped)
    peer = Mock(side_effect=None if attested else safety.FixtureSafetyError("Unexpected peer"))
    monkeypatch.setattr(safety, "verify_peer", peer)
    run = safety.RunObjects(SCHEMA, "marker", 100, IDENTITIES, frozenset())
    target = safety.parse_target(ADMIN + TLS, RUNTIME + TLS, SYSTEM_ID)
    stamp = (100, "127.0.0.1", 5432, "start")
    conn.execute.return_value.one.return_value = (ROLES[0], target.admin.username)
    safety.bind_engine(engine, admin_engine, target, stamp, ROLES[0], target.admin.username, run)
    handler = callback.call_args.args[0]
    if attested:
        handler(conn)
        assert [call.args[0] for call in conn.exec_driver_sql.call_args_list] == ["RESET ROLE", f"SET ROLE {ROLES[0]}"]
        conn.commit.assert_called_once()
    else:
        with pytest.raises(safety.FixtureSafetyError):
            handler(conn)
        conn.exec_driver_sql.assert_called_once_with("RESET ROLE")
        conn.commit.assert_not_called()
        conn.rollback.assert_called_once()
    verified.assert_called_once_with(admin, target, stamp)
    scoped.assert_called_once_with(admin, run)
    peer.assert_called_once_with(admin, conn, stamp, target.admin.username, target.admin.username, SCHEMA)


@pytest.mark.parametrize("collision", ["schema", "role"])
def test_existing_schema_or_role_is_never_reused(collision):
    conn = Mock()
    result = conn.execute.return_value
    result.first.return_value = object() if collision == "schema" else None
    result.tuples.return_value.all.return_value = [(ROLES[1], 900)] if collision == "role" else []
    with pytest.raises(safety.FixtureSafetyError, match="already exists"):
        safety.create_run(conn, SCHEMA, ROLES, PASSWORD)
    conn.exec_driver_sql.assert_not_called()


def test_creation_records_oid_owner_marker_and_role_memberships():
    conn = Mock()
    scope = Mock()
    scope.first.return_value = None
    roles = Mock()
    roles.tuples.return_value.all.side_effect = [[], list(IDENTITIES.items())]
    conn.execute.side_effect = [scope, roles, scope, roles]
    conn.scalars.return_value.all.return_value = ["membership"]
    conn.connection.driver_connection.pgconn.encrypt_password.return_value = b"SCRAM-SHA-256$4096:salt$stored:server"
    scope.one.side_effect = lambda: SimpleNamespace(
        oid=900, nspowner=1, marker=conn.exec_driver_sql.call_args.args[0].split("'")[1],
    )
    run = safety.create_run(conn, SCHEMA, ROLES, PASSWORD)
    assert run.schema_oid == 900 and run.roles == IDENTITIES and run.memberships == {"membership"}
    ddl = [call.args[0] for call in conn.exec_driver_sql.call_args_list]
    assert ddl[-2] == f"CREATE SCHEMA {SCHEMA} AUTHORIZATION {ROLES[0]}"
    assert PASSWORD not in " ".join(ddl)


@pytest.mark.parametrize(("schema", "path", "version_ok"), [
    ("public", ["public"], True),
    (SCHEMA, [SCHEMA, "public"], True),
    (SCHEMA, [SCHEMA], False),
])
def test_alembic_refuses_wrong_scope_or_version_table(schema, path, version_ok):
    conn = Mock()
    conn.execute.return_value.one.return_value = (schema, path, schema, ROLES[0], safety.DATABASE, True)
    conn.scalar.return_value = version_ok
    with pytest.raises(safety.FixtureSafetyError):
        safety.check_migration_scope(conn, SCHEMA, ROLES[0], require_table=True)
    conn.exec_driver_sql.assert_not_called()
    if schema == SCHEMA and path == [SCHEMA]:
        assert conn.scalar.call_args.args[1]["qualified_name"] == f"{SCHEMA}.reference_schema_revision"
        assert conn.scalar.call_args.args[1]["required"] is True


def test_alembic_accepts_pinned_schema_only():
    conn = Mock()
    conn.execute.return_value.one.return_value = (SCHEMA, [SCHEMA], SCHEMA, ROLES[0], safety.DATABASE, True)
    conn.scalar.return_value = True
    safety.check_migration_scope(conn, SCHEMA, ROLES[0])
    assert conn.scalar.call_args.args[1] == {
        "short_name": "reference_schema_revision", "qualified_name": f"{SCHEMA}.reference_schema_revision",
        "schema": SCHEMA, "required": False,
    }


def cleanup_connection():
    conn = Mock()
    result = conn.execute.return_value
    result.one_or_none.return_value = SimpleNamespace(oid=900, nspowner=1, marker="marker")
    result.tuples.return_value.all.return_value = list(IDENTITIES.items())
    result.all.return_value = [("reference_documents", "r", 1), ("reference_versions", "r", 1)]
    conn.scalars.return_value.all.return_value = []
    conn.scalar.side_effect = [False, False, False]
    return conn, safety.RunObjects(SCHEMA, "marker", 900, IDENTITIES, frozenset())


@pytest.mark.parametrize("failure", ["schema_oid", "owner", "marker", "role_oid", "membership", "settings", "dependent"])
def test_cleanup_refuses_unowned_schema_roles_and_dependencies(failure):
    conn, run = cleanup_connection()
    scope = conn.execute.return_value.one_or_none.return_value
    if failure == "schema_oid":
        scope.oid += 1
    elif failure == "owner":
        scope.nspowner += 1
    elif failure == "marker":
        scope.marker = "foreign"
    elif failure == "role_oid":
        conn.execute.return_value.tuples.return_value.all.return_value = [(ROLES[0], 500)]
    elif failure == "membership":
        conn.scalars.return_value.all.return_value = ["foreign"]
    elif failure == "settings":
        conn.scalar.side_effect = [True]
    else:
        conn.scalar.side_effect = [False, True]
    with pytest.raises(safety.FixtureSafetyError, match="retained"):
        safety.cleanup_run(conn, run)
    conn.exec_driver_sql.assert_not_called()


def test_cleanup_only_uses_restrict_and_drops_roles_last():
    conn, run = cleanup_connection()
    safety.cleanup_run(conn, run)
    ddl = [call.args[0] for call in conn.exec_driver_sql.call_args_list]
    assert ddl[-4] == f"DROP SCHEMA {SCHEMA} RESTRICT"
    assert all(statement.endswith(" RESTRICT") for statement in ddl[:-3])
    assert ddl[-3:] == [f"DROP ROLE {role}" for role in ROLES]
    assert {"CASCADE", "DROP OWNED"}.isdisjoint(" ".join(ddl).split())


def test_cleanup_does_not_retry_restrict_failure_or_expose_driver_text():
    conn, run = cleanup_connection()
    failure = OperationalError("private query", {}, SimpleNamespace(sqlstate="2BP01"))
    conn.exec_driver_sql.side_effect = [None, failure]
    with pytest.raises(OperationalError) as raised:
        safety.cleanup_run(conn, run)
    assert conn.exec_driver_sql.call_count == 2
    assert safety.safe_diagnostic(raised.value) == "PostgreSQL operation failed (SQLSTATE 2BP01)."
