"""Read the published comparison manifest from the trusted registry schema."""

from contextlib import nullcontext
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from backend.comparison.normalization import ValueKind
from backend.documents.errors import DocumentError
from backend.retrieval.policy import RetrievalCriteria


@dataclass(frozen=True)
class Requirement:
    id: UUID
    input_name: str
    reference_name: str
    kind: ValueKind
    version_ids: frozenset[UUID]


@dataclass(frozen=True)
class Manifest:
    revision: int
    requirements: tuple[Requirement, ...]
    id: UUID | None = None


def load_manifest(primary: Engine | Connection, criteria: RetrievalCriteria) -> Manifest | None:
    """Read one published snapshot. The registry runtime role must lack schema CREATE."""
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
        name = f'{connection.dialect.identifier_preparer.quote_schema(schema)}.reference_comparison_requirements'
        if connection.scalar(text("SELECT pg_catalog.to_regclass(:relation)"), {"relation": name}) is None:
            return None
        rows = connection.execute(text(f"""
            SELECT manifest_id, manifest_revision, requirement_count, version_link_count,
                   requirement_id, input_name, reference_name, kind, version_ids
            FROM {name}
            WHERE project_id = :project AND authority = :authority AND scope = :scope
            ORDER BY requirement_id
        """), {"project": criteria.project_id, "authority": criteria.authority, "scope": criteria.scope}).mappings().all()
    if not rows:
        return None
    heads = {(row["manifest_id"], row["manifest_revision"], row["requirement_count"], row["version_link_count"])
             for row in rows}
    requirements = tuple(Requirement(row["requirement_id"], row["input_name"], row["reference_name"], row["kind"],
                                     frozenset(row["version_ids"] or ())) for row in rows)
    if len(heads) != 1:
        raise DocumentError("comparison_manifest_invalid", "Манифест обязательных требований некорректен.", 503)
    manifest_id, revision, count, links = heads.pop()
    if (not isinstance(manifest_id, UUID) or type(revision) is not int or revision < 1
            or count != len(requirements) or links != sum(len(req.version_ids) for req in requirements)
            or len({req.id for req in requirements}) != len(requirements)
            or any(not isinstance(req.id, UUID) or not req.input_name or not req.input_name.strip()
                   or not req.reference_name or not req.reference_name.strip()
                   or req.kind not in {"numeric", "identifier"} or not req.version_ids
                   or not all(isinstance(version, UUID) for version in req.version_ids) for req in requirements)):
        raise DocumentError("comparison_manifest_invalid", "Манифест обязательных требований некорректен.", 503)
    return Manifest(revision, requirements, manifest_id)
