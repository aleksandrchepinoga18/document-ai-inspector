from datetime import datetime
from unittest.mock import Mock
from uuid import uuid4

import pytest

from backend.documents.errors import DocumentError
from backend.references.service import Identity
from backend.retrieval.policy import (
    PublicationPolicy, RetrievalCriteria, VersionRevision, check_eligible_versions, list_eligible_versions, replace_policy,
)


@pytest.mark.parametrize(("identity", "status"), [
    (None, 401),
    (Identity("manager", may_manage_references=True), 403),
    (Identity(" ", may_read_references=True), 403),
])
def test_unverified_or_nonreader_is_rejected_before_sql(identity, status):
    primary = Mock()
    criteria = RetrievalCriteria(uuid4(), "contract", "controller")
    with pytest.raises(DocumentError) as error:
        list_eligible_versions(primary, identity, criteria)
    assert error.value.status_code == status
    with pytest.raises(DocumentError) as error:
        check_eligible_versions(primary, identity, criteria, ())
    assert error.value.status_code == status
    primary.connect.assert_not_called()


def test_batch_check_bounds_work_before_sql():
    primary = Mock()
    reader = Identity("reader", may_read_references=True)
    criteria = RetrievalCriteria(uuid4(), "contract", "controller")
    assert check_eligible_versions(primary, reader, criteria, ()) == ()
    with pytest.raises(ValueError, match="1000"):
        check_eligible_versions(primary, reader, criteria, [VersionRevision(uuid4(), 1)] * 1001)
    primary.connect.assert_not_called()


def test_policy_rejects_timezone_naive_validity_before_sql():
    writer = Mock()
    policy = PublicationPolicy(uuid4(), "contract", "controller", datetime(2000, 1, 1))
    with pytest.raises(ValueError, match="time zone"):
        replace_policy(writer, uuid4(), policy, allowed_subjects=("reader",), expected_revision=None)
    writer.connect.assert_not_called()
