"""Manage industry profiles using a personal PostgreSQL C2 operator login."""

import argparse
import json
import os
from pathlib import Path
from typing import Literal
from uuid import UUID

from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from backend.comparison.profiles import ProfileDraft
from backend.documents.errors import DocumentError
from backend.references.database import IDENTITY_OVERRIDES, postgres_url
from backend.retrieval.policy import RetrievalCriteria


MAX_PROFILE_BYTES = 1_048_576
Action = Literal["draft", "publish", "archive"]


def change_profile(writer, criteria: RetrievalCriteria, organization_id: UUID, action: Action, *,
                   expected_revision: int | None, draft_id: UUID | None = None,
                   draft: ProfileDraft | None = None, schema: str = "public") -> dict:
    if criteria.revision is not None or (expected_revision is not None and not 0 < expected_revision < 2**63):
        raise ValueError("Invalid expected revision or profile scope.")
    if action not in {"draft", "publish", "archive"} or (action == "draft") != (draft is not None):
        raise ValueError("Only the draft action accepts a profile document.")
    payload = draft.model_dump_json() if draft else None
    if payload is not None and len(payload.encode("utf-8")) > MAX_PROFILE_BYTES:
        raise ValueError("Profile exceeds the size limit.")
    try:
        with writer.connect().execution_options(isolation_level="READ COMMITTED") as conn, conn.begin():
            namespace = conn.dialect.identifier_preparer.quote_schema(schema)
            return conn.execute(text(f"""
                SELECT {namespace}.reference_change_profile(
                    CAST(:action AS text), CAST(:project AS uuid), CAST(:org AS uuid), CAST(:authority AS text),
                    CAST(:scope AS text), CAST(:revision AS bigint), CAST(:draft AS uuid), CAST(:payload AS jsonb)
                )
            """), {"action": action, "project": criteria.project_id, "org": organization_id,
                   "authority": criteria.authority, "scope": criteria.scope, "revision": expected_revision,
                   "draft": draft_id, "payload": payload}).scalar_one()
    except DBAPIError as exc:
        sqlstate = getattr(exc.orig, "sqlstate", "") or ""
        if sqlstate == "42501":
            raise DocumentError("profile_forbidden", "Недостаточно прав для управления профилем.", 403) from None
        if sqlstate == "CM409":
            raise DocumentError("profile_changed", "Ревизия или черновик профиля изменились.", 409) from None
        if sqlstate == "CM422" or sqlstate.startswith("22"):
            raise DocumentError("profile_invalid", "Профиль или его исходные версии недопустимы.", 422) from None
        raise


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("draft", "publish", "archive"))
    parser.add_argument("--project-id", required=True, type=UUID)
    parser.add_argument("--organization-id", required=True, type=UUID)
    parser.add_argument("--authority", required=True)
    parser.add_argument("--scope", required=True)
    parser.add_argument("--expected-revision", type=int)
    parser.add_argument("--draft-id", type=UUID)
    parser.add_argument("--file", type=Path)
    args = parser.parse_args(argv)
    try:
        url = postgres_url(os.environ.get("REFERENCE_POLICY_DATABASE_URL", ""))
        if not url.username or IDENTITY_OVERRIDES & url.query.keys():
            raise ValueError
    except ValueError:
        parser.error("Set an explicit operator login in REFERENCE_POLICY_DATABASE_URL.")
    try:
        draft = None
        if args.file:
            with args.file.open("rb") as source:
                payload = source.read(MAX_PROFILE_BYTES + 1)
            if len(payload) > MAX_PROFILE_BYTES:
                raise ValueError
            draft = ProfileDraft.model_validate_json(payload)
    except (OSError, ValueError):
        parser.error("Provide a valid profile JSON document up to 1 MiB.")
    writer = create_engine(url, hide_parameters=True)
    try:
        result = change_profile(writer, RetrievalCriteria(args.project_id, args.authority, args.scope),
                                args.organization_id, args.action, expected_revision=args.expected_revision,
                                draft_id=args.draft_id, draft=draft)
    except (DocumentError, ValueError) as exc:
        raise SystemExit(str(exc)) from None
    except SQLAlchemyError:
        raise SystemExit("Profile operation failed. Check the operator connection and scope.") from None
    finally:
        writer.dispose()
    print(json.dumps(result))


if __name__ == "__main__":
    main()
