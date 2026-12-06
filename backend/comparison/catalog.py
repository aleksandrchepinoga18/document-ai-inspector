"""Read the published comparison manifest from the trusted registry schema."""

from contextlib import nullcontext
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine
from pydantic import ValidationError

from backend.comparison.normalization import ValueKind
from backend.comparison.profiles import ProfileInfo, Rule
from backend.documents.errors import DocumentError
from backend.references.database import MANIFEST_READ_FUNCTION
from backend.references.service import Identity, trusted_subject
from backend.retrieval.policy import RetrievalCriteria


@dataclass(frozen=True)
class Requirement:
    id: UUID
    input_name: str
    reference_name: str
    kind: ValueKind
    version_ids: frozenset[UUID]
    specification: Rule | None = None


@dataclass(frozen=True)
class Manifest:
    revision: int
    requirements: tuple[Requirement, ...]
    id: UUID | None = None
    profile: ProfileInfo | None = None


def load_manifest(primary: Engine | Connection, criteria: RetrievalCriteria, identity: Identity | None) -> Manifest | None:
    """Read a scoped snapshot for an identity verified by the application."""
    subject = trusted_subject(identity, write=False)
    reader = nullcontext(primary) if isinstance(primary, Connection) else primary.connect().execution_options(
        isolation_level="READ COMMITTED",
    )
    with reader as connection:
        # Resolve against the schema containing C1, never against a client-supplied name
        # or a temporary table shadowing the manifest relation.
        schema = connection.scalar(text("""
            SELECT n.nspname
            FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE c.oid = pg_catalog.to_regclass('reference_versions')
              AND n.nspname = pg_catalog.current_schema()
        """))
        if schema is None:
            raise DocumentError("comparison_registry_schema_unavailable", "Схема реестра недоступна.", 503)
        namespace = connection.dialect.identifier_preparer.quote_schema(schema)
        function = f"{namespace}.{MANIFEST_READ_FUNCTION}"
        if connection.scalar(text("SELECT pg_catalog.to_regprocedure(:function)"), {"function": function}) is None:
            raise DocumentError("comparison_registry_schema_unavailable", "Схема реестра недоступна.", 503)
        rows = connection.execute(text(f"""
            SELECT * FROM {namespace}.reference_read_comparison_manifest(
                :project, :authority, :scope, :revision, :subject, :organization)
        """), {"project": criteria.project_id, "authority": criteria.authority, "scope": criteria.scope,
               "revision": criteria.revision, "subject": subject,
               "organization": identity.organization_id}).mappings().all()
    if not rows:
        return None
    heads = {(row["manifest_id"], row["manifest_revision"], row["requirement_count"], row["version_link_count"])
             for row in rows}
    try:
        profile = ProfileInfo.model_validate(rows[0]["profile"], strict=False) if rows[0]["profile"] else None
        requirements = tuple(
            Requirement(row["requirement_id"], row["input_name"], row["reference_name"], row["kind"],
                        frozenset(row["version_ids"] or ()),
                        Rule.model_validate(row["specification"]) if row["specification"] is not None else None)
            for row in rows
        )
    except ValidationError:
        raise DocumentError("comparison_manifest_invalid", "Манифест обязательных требований некорректен.", 503) from None
    if len(heads) != 1:
        raise DocumentError("comparison_manifest_invalid", "Манифест обязательных требований некорректен.", 503)
    manifest_id, revision, count, links = heads.pop()
    if (not isinstance(manifest_id, UUID) or type(revision) is not int or revision < 1
            or count != len(requirements) or links != sum(len(req.version_ids) for req in requirements)
            or any(row["profile"] != rows[0]["profile"] for row in rows)
            or any((req.specification is None) != (profile is None) for req in requirements)
            or any(req.specification and req.kind != (
                "numeric" if req.specification.data_type == "decimal" else "identifier"
            ) for req in requirements)
            or len({req.id for req in requirements}) != len(requirements)
            or any(not isinstance(req.id, UUID) or not req.input_name or not req.input_name.strip()
                   or not req.reference_name or not req.reference_name.strip()
                   or req.kind not in {"numeric", "identifier"} or not req.version_ids
                   or not all(isinstance(version, UUID) for version in req.version_ids) for req in requirements)):
        raise DocumentError("comparison_manifest_invalid", "Манифест обязательных требований некорректен.", 503)
    return Manifest(revision, requirements, manifest_id, profile)
