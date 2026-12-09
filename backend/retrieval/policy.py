"""Authoritative admission checks against the reference PostgreSQL primary."""

from collections.abc import Collection
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger, Boolean, DateTime, String, Uuid, column, func, or_, select, table, text, tuple_,
)
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import DBAPIError

from backend.documents.errors import DocumentError
from backend.references.models import DocumentVersion
from backend.references.service import Identity, trusted_subject


_policy = table(
    "reference_retrieval_policy",
    column("version_id", Uuid),
    column("project_id", Uuid),
    column("authority", String),
    column("scope", String),
    column("published", Boolean),
    column("valid_from", DateTime(timezone=True)),
    column("valid_until", DateTime(timezone=True)),
    column("policy_revision", BigInteger),
)
_acl = table("reference_retrieval_acl", column("version_id", Uuid), column("subject", String))
_projects = table("reference_policy_projects", column("document_id", Uuid), column("project_id", Uuid))
_MAX_CANDIDATES = 1000


@dataclass(frozen=True)
class RetrievalCriteria:
    project_id: UUID
    authority: str
    scope: str
    revision: str | None = None


@dataclass(frozen=True)
class VersionRevision:
    version_id: UUID
    policy_revision: int


@dataclass(frozen=True)
class EligibleVersion:
    version_id: UUID
    policy_revision: int
    document_id: UUID
    project_id: UUID
    authority: str
    scope: str
    revision: str
    source_hash: str
    valid_from: datetime
    valid_until: datetime | None


@dataclass(frozen=True)
class PublicationPolicy:
    project_id: UUID
    authority: str
    scope: str
    valid_from: datetime
    valid_until: datetime | None = None
    published: bool = False


def _published_versions(project_id: UUID):
    policy = _policy.c
    now = func.statement_timestamp()
    return (
        select(
            policy.version_id, policy.policy_revision, DocumentVersion.document_id,
            policy.project_id, policy.authority, policy.scope,
            DocumentVersion.version_number.label("revision"), DocumentVersion.sha256.label("source_hash"),
            policy.valid_from, policy.valid_until,
        )
        .join_from(_policy, DocumentVersion, DocumentVersion.id == policy.version_id)
        .join(_projects, _projects.c.document_id == DocumentVersion.document_id)
        .where(
            DocumentVersion.status == "approved",
            policy.published.is_(True),
            policy.project_id == project_id,
            _projects.c.project_id == policy.project_id,
            policy.valid_from <= now,
            or_(policy.valid_until.is_(None), now < policy.valid_until),
        )
        .order_by(policy.version_id)
    )


def list_indexable_versions(primary: Connection, project_id: UUID) -> tuple[EligibleVersion, ...]:
    """Service-only corpus view. At least one explicit reader grant must exist."""
    query = _published_versions(project_id).where(
        select(1).where(_acl.c.version_id == _policy.c.version_id).exists(),
    )
    return tuple(EligibleVersion(**row) for row in primary.execute(query).mappings())


def _read_eligible(
    primary: Engine | Connection, subject: str, criteria: RetrievalCriteria,
    candidates: Collection[VersionRevision] | None, *, organization_id: UUID | None,
    version_ids: Collection[UUID] | None = None,
) -> tuple[EligibleVersion, ...]:
    policy = _policy.c
    query = _published_versions(criteria.project_id).where(
        policy.authority == criteria.authority,
        policy.scope == criteria.scope,
        func.reference_project_matches_organization(criteria.project_id, organization_id),
        select(1).where(_acl.c.version_id == policy.version_id, _acl.c.subject == subject).exists(),
    )
    if criteria.revision is not None:
        query = query.where(DocumentVersion.version_number == criteria.revision)
    if candidates is not None:
        query = query.where(tuple_(policy.version_id, policy.policy_revision).in_(
            [(candidate.version_id, candidate.policy_revision) for candidate in candidates],
        ))
    if version_ids is not None:
        query = query.where(policy.version_id.in_(version_ids))

    with _read_connection(primary) as conn:
        return tuple(EligibleVersion(**row) for row in conn.execute(query).mappings())


def _read_connection(primary: Engine | Connection):
    if isinstance(primary, Connection):
        return nullcontext(primary)
    return primary.connect().execution_options(isolation_level="READ COMMITTED")


def list_eligible_versions(
    primary: Engine | Connection, identity: Identity | None, criteria: RetrievalCriteria,
    *, version_ids: Collection[UUID] | None = None,
) -> tuple[EligibleVersion, ...]:
    """Resolve the versions this verified reader may search in the requested scope."""
    if version_ids is not None and len(version_ids) > _MAX_CANDIDATES:
        raise ValueError(f"At most {_MAX_CANDIDATES} version IDs may be resolved at once.")
    subject = trusted_subject(identity, write=False)
    return _read_eligible(primary, subject, criteria, None, organization_id=identity.organization_id,
                          version_ids=version_ids)


def has_project_grant(primary: Engine | Connection, identity: Identity | None, project_id: UUID) -> bool:
    """Read membership from explicit grants even if no version is currently searchable."""
    subject = trusted_subject(identity, write=False)
    query = select(1).select_from(_acl).join(
        _policy, _policy.c.version_id == _acl.c.version_id,
    ).join(DocumentVersion, DocumentVersion.id == _acl.c.version_id).join(
        _projects, _projects.c.document_id == DocumentVersion.document_id,
    ).where(_acl.c.subject == subject, _policy.c.project_id == project_id, _projects.c.project_id == project_id,
            func.reference_project_matches_organization(project_id, identity.organization_id))
    with _read_connection(primary) as conn:
        return bool(conn.scalar(select(query.exists())))


def check_eligible_versions(
    primary: Engine, identity: Identity | None, criteria: RetrievalCriteria, candidates: Collection[VersionRevision],
) -> tuple[EligibleVersion, ...]:
    """Revalidate exact candidate pairs together against a fresh statement snapshot."""
    subject = trusted_subject(identity, write=False)
    if not candidates:
        return ()
    if len(candidates) > _MAX_CANDIDATES:
        raise ValueError(f"At most {_MAX_CANDIDATES} version/revision pairs may be checked at once.")
    return _read_eligible(primary, subject, criteria, candidates, organization_id=identity.organization_id)


def replace_policy(
    writer: Engine, version_id: UUID, policy: PublicationPolicy, *,
    allowed_subjects: Collection[str], expected_revision: int | None, schema: str = "public",
) -> int:
    """Apply policy as the authenticated database login. None means create only."""
    for boundary in (policy.valid_from, policy.valid_until):
        if boundary is not None and boundary.utcoffset() is None:
            raise ValueError("Publication timestamps must include a time zone.")
    subjects = sorted(set(allowed_subjects))
    if any(not subject.strip() or len(subject) > 250 or "\0" in subject for subject in subjects):
        raise ValueError("ACL subjects must be valid verified identity identifiers.")

    try:
        with writer.connect().execution_options(isolation_level="READ COMMITTED") as conn, conn.begin():
            namespace = conn.dialect.identifier_preparer.quote_schema(schema)
            return conn.execute(text(f"""
                SELECT {namespace}.reference_replace_policy(
                    CAST(:version_id AS uuid), CAST(:project_id AS uuid), CAST(:authority AS text), CAST(:scope AS text),
                    CAST(:valid_from AS timestamptz), CAST(:valid_until AS timestamptz), CAST(:published AS boolean),
                    CAST(:subjects AS text[]), CAST(:expected AS bigint)
                )
            """), {
                "version_id": version_id, "project_id": policy.project_id,
                "authority": policy.authority, "scope": policy.scope,
                "valid_from": policy.valid_from, "valid_until": policy.valid_until,
                "published": policy.published, "subjects": subjects, "expected": expected_revision,
            }).scalar_one()
    except DBAPIError as exc:
        sqlstate = getattr(exc.orig, "sqlstate", None)
        if sqlstate == "42501":
            raise DocumentError("reference_policy_forbidden", "Недостаточно прав для изменения политики.", 403) from None
        if sqlstate == "CP409":
            raise DocumentError("reference_policy_changed", "Политика допуска уже изменилась.", 409) from None
        raise
