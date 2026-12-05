from unittest.mock import Mock
from uuid import uuid4

import pytest

from backend.retrieval import admin


@pytest.fixture
def publish_args():
    return [
        "--version-id", str(uuid4()), "--project-id", str(uuid4()),
        "--authority", "contract", "--scope", "controller",
        "--valid-from", "2026-01-01T00:00:00Z", "--published",
    ]


@pytest.mark.parametrize("dsn", [None, "postgresql+psycopg://localhost/test",
                                 "postgresql+psycopg://writer@localhost/test?options=-crole%3Dadmin"])
def test_admin_cli_rejects_missing_or_overridden_database_identity(monkeypatch, publish_args, dsn):
    create_engine = Mock()
    monkeypatch.setattr(admin, "create_engine", create_engine)
    if dsn is None:
        monkeypatch.delenv("REFERENCE_POLICY_DATABASE_URL", raising=False)
    else:
        monkeypatch.setenv("REFERENCE_POLICY_DATABASE_URL", dsn)
    with pytest.raises(SystemExit) as exc:
        admin.main(publish_args)
    assert exc.value.code == 2
    create_engine.assert_not_called()


def test_admin_cli_rejects_caller_supplied_subject(monkeypatch, publish_args):
    create_engine = Mock()
    monkeypatch.setattr(admin, "create_engine", create_engine)
    with pytest.raises(SystemExit) as exc:
        admin.main([*publish_args, "--subject", "admin"])
    assert exc.value.code == 2
    create_engine.assert_not_called()


def test_admin_cli_passes_acl_and_expected_revision_without_operator_subject(monkeypatch, publish_args, capsys):
    writer = Mock()
    replace_policy = Mock(return_value=4)
    monkeypatch.setenv("REFERENCE_POLICY_DATABASE_URL", "postgresql+psycopg://writer@localhost/test")
    monkeypatch.setattr(admin, "create_engine", Mock(return_value=writer))
    monkeypatch.setattr(admin, "replace_policy", replace_policy)
    admin.main([*publish_args, "--expected-policy-revision", "3", "--allow-subject", "reader"])
    assert replace_policy.call_args.kwargs == {"allowed_subjects": ["reader"], "expected_revision": 3}
    writer.dispose.assert_called_once()
    assert capsys.readouterr().out.strip() == "policy_revision=4"
