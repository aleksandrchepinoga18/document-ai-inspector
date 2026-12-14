"""Operate only the local C3.2.4 PostgreSQL security Compose project."""

import argparse
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from sqlalchemy import create_engine
from sqlalchemy.engine import URL
from sqlalchemy.exc import SQLAlchemyError


ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / ".secrets" / "postgres-security"
COMPOSE = ROOT / "docker-compose.postgres-security.yml"
SERVICE = "security-postgres"
DOCKER = ("docker", "--context", "desktop-linux")
DESKTOP_PIPE = "npipe:////./pipe/dockerDesktopLinuxEngine"
HOST, PORT = "127.0.0.1", 55432
DATABASE = "inspector_refs_test"
ADMIN, RUNTIME = "c324_admin", "c1_runtime"
ID_PATTERN = r"[1-9][0-9]{0,19}"

OPENSSL_CONFIG = """
[req]
distinguished_name = subject
prompt = no
[subject]
CN = Inspector C3.2.4 loopback
[ca_ext]
basicConstraints = critical,CA:TRUE,pathlen:0
keyUsage = critical,keyCertSign,cRLSign
subjectKeyIdentifier = hash
[server_ext]
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature,keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = IP:127.0.0.1
"""


class EnvironmentError(RuntimeError):
    """Public diagnostics. No command output or credentials are attached."""


def _write_private(path, value):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    with os.fdopen(os.open(path, flags, 0o600), "w", encoding="ascii", newline="\n") as stream:
        stream.write(f"{value}\n")


def _read_token(path, pattern):
    if path.is_symlink() or path.resolve() != path or not path.is_file() or path.stat().st_size > 128:
        raise EnvironmentError(f"Missing or invalid local security file {path.name}.")
    try:
        value = path.read_text(encoding="ascii").strip()
    except UnicodeError:
        raise EnvironmentError(f"Invalid local security file {path.name}.") from None
    if not re.fullmatch(pattern, value):
        raise EnvironmentError(f"Invalid local security file {path.name}.")
    return value


def _run(arguments, message, *, env=None, capture=True):
    try:
        return subprocess.run(arguments, cwd=ROOT, env=env, check=True, text=True, capture_output=capture).stdout
    except (OSError, subprocess.CalledProcessError):
        raise EnvironmentError(message) from None


def _generate_certificates(directory, server):
    config = directory / "openssl.cnf"
    config.write_text(OPENSSL_CONFIG, encoding="ascii")
    ca_key, ca_cert = directory / "ca.key", server.parent / "ca.pem"
    request, key, certificate = directory / "server.csr", server / "server.key", server / "server.crt"
    invocations = [
        ("req", "-new", "-x509", "-newkey", "rsa:2048", "-nodes", "-sha256", "-days", "730",
         "-config", config, "-extensions", "ca_ext", "-subj", "/CN=Inspector C324 test CA",
         "-keyout", ca_key, "-out", ca_cert),
        ("req", "-new", "-newkey", "rsa:2048", "-nodes", "-sha256", "-config", config, "-keyout", key, "-out", request),
        ("x509", "-req", "-sha256", "-days", "365", "-in", request, "-CA", ca_cert, "-CAkey", ca_key,
         "-set_serial", f"0x{secrets.token_hex(16)}", "-extfile", config, "-extensions", "server_ext",
         "-out", certificate),
        ("verify", "-purpose", "sslserver", "-verify_ip", HOST, "-CAfile", ca_cert, certificate),
    ]
    for arguments in invocations:
        _run(("openssl", *arguments), "OpenSSL could not generate or verify the local TLS certificate.")
    key.chmod(0o600)


def _prepare():
    if STATE.resolve() != STATE:
        raise EnvironmentError("The local PostgreSQL security directory must stay inside this checkout.")
    if STATE.exists():
        return
    STATE.parent.mkdir(mode=0o700, exist_ok=True)
    with TemporaryDirectory(prefix="c324-", dir=STATE.parent) as scratch:
        directory = Path(scratch)
        material = directory / "material"
        server = material / "server"
        server.mkdir(parents=True, mode=0o700)
        material.chmod(0o700)
        _write_private(server / "instance-id", uuid4().hex)
        _write_private(server / "admin.password", secrets.token_hex(32))
        _write_private(server / "runtime.password", secrets.token_hex(32))
        _generate_certificates(directory, server)
        material.rename(STATE)


def _docker_env():
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith("COMPOSE_") and key.upper() not in {
               "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH",
           }}
    return {**env, "COMPOSE_DISABLE_ENV_FILE": "1"}


def _verify_docker(env, *, require_loopback_guard=True):
    endpoint = _run(("docker", "context", "inspect", "desktop-linux", "--format", "{{.Endpoints.docker.Host}}"),
                    "The local Docker Desktop desktop-linux context is unavailable.", env=env)
    if endpoint.strip().casefold() != DESKTOP_PIPE.casefold():
        raise EnvironmentError("desktop-linux must use the local Docker Desktop Linux engine named pipe.")
    if not require_loopback_guard:
        return
    version = _run((*DOCKER, "version", "--format", "{{.Server.Version}}"),
                   "The local Docker Desktop Linux engine is unavailable.", env=env)
    major = re.match(r"[0-9]+", version.strip())
    if major is None or int(major[0]) < 28:
        raise EnvironmentError("Docker Engine 28 or newer is required for loopback port isolation.")


def _compose_command(project_id):
    if not re.fullmatch(r"[0-9a-f]{32}", project_id):
        raise EnvironmentError("Invalid PostgreSQL security project identifier.")
    return (*DOCKER, "compose", "--project-name", f"inspector-c324-security-{project_id}", "--file", str(COMPOSE))


def _container_identifier(compose, env):
    value = _run(
        (*compose, "exec", "-T", "--user", "postgres", SERVICE, "psql", "-X", "-w", "-A", "-t",
         "--host=/var/run/postgresql", f"--dbname={DATABASE}", f"--username={ADMIN}", "--command",
         """
         SELECT system_identifier::text FROM pg_catalog.pg_control_system()
         WHERE current_database() = 'inspector_refs_test' AND current_user = 'c324_admin'
           AND current_setting('server_version_num')::integer BETWEEN 160000 AND 169999
           AND NOT EXISTS (
               SELECT FROM pg_catalog.pg_database WHERE NOT datistemplate
                 AND datname NOT IN ('postgres', 'inspector_refs_test')
           )
         """),
        "The PostgreSQL security container is not ready. Check its status.", env=env,
    ).strip()
    if not re.fullmatch(ID_PATTERN, value):
        raise EnvironmentError("The PostgreSQL security container did not return a valid system identifier.")
    return value


def _fixture_environment(identifier):
    ca = STATE / "ca.pem"
    if ca.resolve() != ca or not ca.is_file():
        raise EnvironmentError("Missing or invalid local CA certificate.")
    query = {"sslmode": "verify-full", "sslrootcert": ca.as_posix(), "connect_timeout": "5"}

    def dsn(user, password_file):
        password = _read_token(STATE / "server" / password_file, r"[0-9a-f]{64}")
        return URL.create("postgresql+psycopg", username=user, password=password, host=HOST, port=PORT,
                          database=DATABASE, query=query).render_as_string(hide_password=False)

    return {
        "C1_TEST_DATABASE_URL": dsn(ADMIN, "admin.password"),
        "C1_RUNTIME_TEST_DATABASE_URL": dsn(RUNTIME, "runtime.password"),
        "C1_TEST_SYSTEM_IDENTIFIER": identifier,
    }


def _verify_fixture(values):
    # The CLI is invoked as a module from the repository root.
    sys.path.insert(0, str(ROOT / "tests"))
    try:
        from postgres_fixture_support import FixtureSafetyError, connection_options, parse_target, preflight, safe_diagnostic
    finally:
        sys.path.pop(0)
    admin = runtime = None
    try:
        target = parse_target(values["C1_TEST_DATABASE_URL"], values["C1_RUNTIME_TEST_DATABASE_URL"],
                              values["C1_TEST_SYSTEM_IDENTIFIER"])
        admin = create_engine(target.admin, connect_args=connection_options(), hide_parameters=True)
        runtime = create_engine(target.runtime, connect_args=connection_options(), hide_parameters=True)
        with admin.connect() as control, runtime.connect() as peer:
            preflight(control, peer, target)
    except (FixtureSafetyError, SQLAlchemyError) as exc:
        raise EnvironmentError(safe_diagnostic(exc)) from None
    finally:
        if runtime is not None:
            runtime.dispose()
        if admin is not None:
            admin.dispose()


def _verified_environment(compose, env, *, initialize_pin=False):
    identifier = _container_identifier(compose, env)
    pin = STATE / "system-identifier"
    pinned = pin.exists() or pin.is_symlink()
    if not pinned and not initialize_pin:
        raise EnvironmentError("Run start to establish the local PostgreSQL security pin.")
    if pinned and _read_token(pin, ID_PATTERN) != identifier:
        raise EnvironmentError("The container system identifier differs from the saved pin.")
    values = _fixture_environment(identifier)
    _verify_fixture(values)
    if not pinned:
        _write_private(pin, identifier)
    return values


def _test_environment(values):
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("PG")
           and key.upper() not in {"PYTEST_ADDOPTS", "PYTEST_PLUGINS"}}
    return {**env, **values, "REFERENCE_DATABASE_URL": "", "PYTHONDONTWRITEBYTECODE": "1"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     epilog="Use 'test -- -s -k EXPRESSION' to select tests and show their output.")
    parser.add_argument("action", choices=("start", "status", "check", "test", "stop"))
    args = list(sys.argv[1:] if argv is None else argv)
    split = args.index("--") if "--" in args else len(args)
    action = parser.parse_args(args[:split]).action
    pytest_args = args[split + 1:]
    if split < len(args):
        if action != "test":
            parser.error("pytest arguments after -- are only supported for test.")
        # Keep test paths, marker, configuration and plugin selection fixed.
        options = argparse.ArgumentParser(prog=f"{parser.prog} test --", add_help=False, allow_abbrev=False)
        options.add_argument("-k", metavar="EXPRESSION")
        for flag in ("-s", "-q", "-v", "-x"):
            options.add_argument(flag, action="count")
        options.add_argument("--maxfail", type=int)
        options.parse_args(pytest_args)
    env = _docker_env()
    try:
        _verify_docker(env, require_loopback_guard=action not in {"status", "stop"})
        if action == "start":
            _prepare()
        project_id = _read_token(STATE / "server" / "instance-id", r"[0-9a-f]{32}")
        compose = _compose_command(project_id)
        if action == "status":
            _run((*compose, "ps", "--all", SERVICE), "Could not read the security project status.", env=env, capture=False)
            return 0
        if action == "stop":
            _run((*compose, "stop", SERVICE), "Could not stop the security project.", env=env)
            print("PostgreSQL security container stopped. Its data volume was retained.")
            return 0
        if action == "start":
            _run((*compose, "up", "-d", "--wait", "--wait-timeout", "90", SERVICE),
                 "Could not start the security project. Check Docker Desktop, port 55432 and the project status.", env=env)
        # Prevent inherited libpq settings such as PGHOSTADDR from redirecting host connections.
        for key in tuple(os.environ):
            if key.upper().startswith("PG"):
                del os.environ[key]
        values = _verified_environment(compose, env, initialize_pin=action == "start")
        print("PostgreSQL security instance verified over TLS. Database, roles and system identifier match.", flush=True)
        if action == "test":
            return subprocess.call(
                (sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-m", "external and postgres_security",
                 "tests/integration/test_reference_postgres.py", *pytest_args),
                cwd=ROOT, env=_test_environment(values),
            )
        return 0
    except (EnvironmentError, OSError) as exc:
        message = str(exc) if isinstance(exc, EnvironmentError) else "Local PostgreSQL security files could not be accessed."
        print(message, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
