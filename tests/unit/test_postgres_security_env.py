from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml
from sqlalchemy.engine import make_url

from scripts import postgres_security as local


INSTANCE = "c" * 32
SYSTEM_ID = "7485237795942868491"
OTHER_ID = "7485237795942868492"


@pytest.fixture
def state(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "checkout with spaces"
    state = root / ".secrets" / "postgres-security"
    monkeypatch.setattr(local, "STATE", state)
    monkeypatch.setattr(local, "_generate_certificates", lambda _, server: (server.parent / "ca.pem").touch())
    root.mkdir()
    local._prepare()
    return state


def test_compose_uses_one_loopback_service_and_only_project_storage():
    model = yaml.safe_load(local.COMPOSE.read_text(encoding="utf-8"))
    assert set(model["services"]) == {local.SERVICE}
    service = model["services"][local.SERVICE]
    assert service["image"] == "postgres:16-bookworm"
    assert service["ports"] == ["127.0.0.1:55432:5432"]
    assert service["networks"] == ["security"] and model["networks"] == {"security": None}
    assert model["volumes"] == {"pgdata": None}
    assert all(mount["bind"]["create_host_path"] is False for mount in service["volumes"] if mount["type"] == "bind")
    assert service["environment"]["POSTGRES_DB"] == local.DATABASE
    assert "POSTGRES_PASSWORD" not in service["environment"]
    assert "ssl_min_protocol_version=TLSv1.2" in service["command"]
    assert "ssl_max_protocol_version=TLSv1.3" in service["command"]


def test_compose_cannot_inherit_main_project_or_remote_context(monkeypatch):
    monkeypatch.setenv("COMPOSE_FILE", "docker-compose.yml")
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "main")
    monkeypatch.setenv("COMPOSE_REMOVE_ORPHANS", "1")
    monkeypatch.setenv("DOCKER_CONTEXT", "remote")
    monkeypatch.setenv("DOCKER_HOST", "tcp://remote:2376")
    command = local._compose_command(INSTANCE)
    assert command[0:4] == ("docker", "--context", "desktop-linux", "compose")
    assert command[-4:] == ("--project-name", f"inspector-c324-security-{INSTANCE}", "--file", str(local.COMPOSE))
    env = local._docker_env()
    assert {key for key in env if key.startswith("COMPOSE_")} == {"COMPOSE_DISABLE_ENV_FILE"}
    assert {"DOCKER_CONTEXT", "DOCKER_HOST"}.isdisjoint(env)
    with pytest.raises(local.EnvironmentError):
        local._compose_command("main")


@pytest.mark.parametrize(("endpoint", "version"), [
    ("tcp://remote:2376", "29.0.0"),
    (local.DESKTOP_PIPE, "27.3.1"),
])
def test_docker_guard_rejects_remote_or_old_engine(monkeypatch, endpoint, version):
    run = Mock(side_effect=[endpoint, version])
    monkeypatch.setattr(local, "_run", run)
    with pytest.raises(local.EnvironmentError):
        local._verify_docker({})
    assert run.call_count == (1 if endpoint != local.DESKTOP_PIPE else 2)


def test_prepare_preserves_keys_passwords_and_project(state, monkeypatch):
    admin = (state / "server" / "admin.password").read_bytes()
    runtime = (state / "server" / "runtime.password").read_bytes()
    project = (state / "server" / "instance-id").read_bytes()
    generator = Mock()
    monkeypatch.setattr(local, "_generate_certificates", generator)
    local._prepare()
    generator.assert_not_called()
    assert (state / "server" / "admin.password").read_bytes() == admin != runtime
    assert (state / "server" / "instance-id").read_bytes() == project


def test_tls_identity_is_checked_before_first_pin(state, monkeypatch):
    monkeypatch.setattr(local, "_container_identifier", Mock(return_value=SYSTEM_ID))
    verify = Mock(side_effect=local.EnvironmentError("TLS check failed"))
    monkeypatch.setattr(local, "_verify_fixture", verify)
    with pytest.raises(local.EnvironmentError, match="TLS check failed"):
        local._verified_environment((), {}, initialize_pin=True)
    assert not (state / "system-identifier").exists()
    verify.side_effect = None
    values = local._verified_environment((), {}, initialize_pin=True)
    assert (state / "system-identifier").read_text().strip() == SYSTEM_ID
    for key, user in (("C1_TEST_DATABASE_URL", local.ADMIN), ("C1_RUNTIME_TEST_DATABASE_URL", local.RUNTIME)):
        url = make_url(values[key])
        assert (url.username, url.host, url.port, url.database) == (user, local.HOST, local.PORT, local.DATABASE)
        assert url.query["sslmode"] == "verify-full" and Path(url.query["sslrootcert"]) == state / "ca.pem"


def test_existing_pin_cannot_be_replaced_by_start(state, monkeypatch):
    pin = state / "system-identifier"
    pin.write_text(SYSTEM_ID)
    monkeypatch.setattr(local, "_container_identifier", Mock(return_value=OTHER_ID))
    verify = Mock()
    monkeypatch.setattr(local, "_verify_fixture", verify)
    with pytest.raises(local.EnvironmentError, match="differs"):
        local._verified_environment((), {}, initialize_pin=True)
    verify.assert_not_called()
    assert pin.read_text() == SYSTEM_ID


@pytest.mark.parametrize("pytest_args", [[], ["-s", "-k", "durable_report_matches_baseline_and_measures_sql"]])
def test_test_command_sets_verified_values_only_in_the_child(state, monkeypatch, capsys, pytest_args):
    monkeypatch.setattr(local, "_verify_docker", Mock())
    values = local._fixture_environment(SYSTEM_ID)
    monkeypatch.setattr(local, "_verified_environment", Mock(return_value=values))
    monkeypatch.setattr(local, "os", SimpleNamespace(environ={
        "PYTEST_ADDOPTS": "--showlocals", "PGHOSTADDR": "192.0.2.1", "C1_TEST_DATABASE_URL": "untrusted",
    }))
    call = Mock(return_value=7)
    monkeypatch.setattr(local.subprocess, "call", call)
    assert local.main(["test", "--", *pytest_args] if pytest_args else ["test"]) == 7
    assert call.call_args.args[0][-2 - len(pytest_args):] == (
        "external and postgres_security", "tests/integration/test_reference_postgres.py", *pytest_args,
    )
    child = call.call_args.kwargs["env"]
    assert child["REFERENCE_DATABASE_URL"] == ""
    assert child["C1_TEST_DATABASE_URL"] == values["C1_TEST_DATABASE_URL"]
    assert {"PYTEST_ADDOPTS", "PGHOSTADDR"}.isdisjoint(child)
    assert local.os.environ["C1_TEST_DATABASE_URL"] == "untrusted"
    assert values["C1_TEST_DATABASE_URL"] not in capsys.readouterr().out


@pytest.mark.parametrize("args", [
    ["check", "--", "-s"], ["test", "-s"], ["test", "--", "-m", "external"],
    ["test", "--", "tests/integration/test_llm_external.py"], ["test", "--", "-p", "plugin"],
])
def test_rejects_arguments_outside_the_fixed_test_scope(args, monkeypatch):
    preflight = Mock()
    monkeypatch.setattr(local, "_verify_docker", preflight)
    with pytest.raises(SystemExit) as exc:
        local.main(args)
    assert exc.value.code == 2
    preflight.assert_not_called()


def test_stop_never_deletes_resources(state, monkeypatch):
    monkeypatch.setattr(local, "_verify_docker", Mock())
    run = Mock()
    monkeypatch.setattr(local, "_run", run)
    assert local.main(["stop"]) == 0
    assert run.call_count == 1
    args = run.call_args.args[0]
    assert args[-2:] == ("stop", local.SERVICE)
    assert {"down", "rm", "-v", "--volumes"}.isdisjoint(args)
