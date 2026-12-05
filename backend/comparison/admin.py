"""Publish a complete comparison manifest with a personal C2 operator login."""

import argparse
import json
import os
from pathlib import Path
from uuid import UUID

from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from backend.comparison.catalog import Requirement
from backend.documents.errors import DocumentError
from backend.references.database import IDENTITY_OVERRIDES, postgres_url
from backend.retrieval.policy import RetrievalCriteria


def publish_manifest(writer, criteria: RetrievalCriteria, requirements: tuple[Requirement, ...], *,
                     expected_revision: int | None, schema: str = "public") -> int:
    if criteria.revision is not None:
        raise ValueError("A manifest selects exact versions per requirement, independently of retrieval revision filters.")
    if expected_revision is not None and not 0 < expected_revision < 2**63:
        raise ValueError("Expected manifest revision must be a positive bigint.")
    items = [{"requirement_id": str(req.id), "input_name": req.input_name, "reference_name": req.reference_name,
              "kind": req.kind, "version_ids": sorted(map(str, req.version_ids))} for req in requirements]
    try:
        with writer.connect().execution_options(isolation_level="READ COMMITTED") as conn, conn.begin():
            namespace = conn.dialect.identifier_preparer.quote_schema(schema)
            return conn.execute(text(f"""
                SELECT {namespace}.reference_publish_manifest(
                    CAST(:project AS uuid), CAST(:authority AS text), CAST(:scope AS text),
                    CAST(:expected AS bigint), CAST(:items AS jsonb)
                )
            """), {"project": criteria.project_id, "authority": criteria.authority, "scope": criteria.scope,
                   "expected": expected_revision, "items": json.dumps(items)}).scalar_one()
    except DBAPIError as exc:
        errors = {
            "42501": ("comparison_manifest_forbidden", "Недостаточно прав для публикации манифеста.", 403),
            "CM409": ("comparison_manifest_changed", "Ревизия манифеста изменилась.", 409),
            "CM422": ("comparison_manifest_ineligible_version", "В манифесте есть недопустимая версия.", 422),
            "22023": ("comparison_manifest_invalid", "Перечень требований неполон или некорректен.", 422),
        }
        error = errors.get(getattr(exc.orig, "sqlstate", None))
        if error is not None:
            raise DocumentError(*error) from None
        raise


def _read_items(path: Path) -> tuple[Requirement, ...]:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, list):
        raise ValueError("Expected a JSON array of requirements.")
    items = []
    for row in data:
        if not isinstance(row, dict) or set(row) != {"requirement_id", "input_name", "reference_name", "kind", "version_ids"}:
            raise ValueError("Invalid manifest entry.")
        if not isinstance(row["version_ids"], list) or not all(isinstance(row[key], str) for key in
                                                               ("requirement_id", "input_name", "reference_name", "kind")):
            raise ValueError("Invalid manifest entry.")
        versions = frozenset(UUID(value) for value in row["version_ids"])
        if len(versions) != len(row["version_ids"]):
            raise ValueError("Duplicate mandatory version in a requirement.")
        items.append(Requirement(UUID(row["requirement_id"]), row["input_name"], row["reference_name"],
                                 row["kind"], versions))
    return tuple(items)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-id", required=True, type=UUID)
    parser.add_argument("--authority", required=True)
    parser.add_argument("--scope", required=True)
    parser.add_argument("--requirements", required=True, type=Path)
    parser.add_argument("--expected-manifest-revision", type=int)
    args = parser.parse_args(argv)
    try:
        url = postgres_url(os.environ.get("REFERENCE_POLICY_DATABASE_URL", ""))
        if not url.username or IDENTITY_OVERRIDES & url.query.keys():
            raise ValueError
    except ValueError:
        parser.error("Set REFERENCE_POLICY_DATABASE_URL to your explicit C2 operator login.")
    try:
        items = _read_items(args.requirements)
    except (OSError, ValueError, TypeError, AttributeError):
        parser.error("Provide a valid JSON manifest file with requirement and version UUIDs.")
    writer = create_engine(url, hide_parameters=True)
    try:
        revision = publish_manifest(writer, RetrievalCriteria(args.project_id, args.authority, args.scope),
                                    items, expected_revision=args.expected_manifest_revision)
    except (DocumentError, ValueError) as exc:
        raise SystemExit(str(exc)) from None
    except SQLAlchemyError:
        raise SystemExit("Manifest publication failed. Check the operator connection and scoped values.") from None
    finally:
        writer.dispose()
    print(f"manifest_revision={revision}")


if __name__ == "__main__":
    main()
