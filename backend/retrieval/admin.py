"""Publish a reference retrieval policy using a personal PostgreSQL login."""

import argparse
import os
from datetime import datetime
from uuid import UUID

from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError

from backend.documents.errors import DocumentError
from backend.references.database import IDENTITY_OVERRIDES, postgres_url
from backend.retrieval.policy import PublicationPolicy, replace_policy


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version-id", type=UUID, required=True)
    parser.add_argument("--project-id", type=UUID, required=True)
    parser.add_argument("--authority", required=True)
    parser.add_argument("--scope", required=True)
    parser.add_argument("--valid-from", type=datetime.fromisoformat, required=True)
    parser.add_argument("--valid-until", type=datetime.fromisoformat)
    parser.add_argument("--published", action=argparse.BooleanOptionalAction, required=True)
    parser.add_argument("--allow-subject", action="append", default=[], help="Reader to include in the replacement ACL")
    parser.add_argument("--expected-policy-revision", type=int, help="Omit to create the first revision")
    args = parser.parse_args(argv)
    if args.expected_policy_revision is not None and not 0 < args.expected_policy_revision < 2**63:
        parser.error("--expected-policy-revision must be a positive bigint")
    dsn = os.environ.get("REFERENCE_POLICY_DATABASE_URL")
    if not dsn:
        parser.error("Set REFERENCE_POLICY_DATABASE_URL for your PostgreSQL operator login")
    try:
        url = postgres_url(dsn)
    except ValueError:
        parser.error("Invalid operator database URL")
    if not url.username or IDENTITY_OVERRIDES & url.query.keys():
        parser.error("Use an explicit operator login without session identity overrides")

    policy = PublicationPolicy(
        args.project_id, args.authority, args.scope, args.valid_from, args.valid_until, args.published,
    )
    writer = create_engine(url, hide_parameters=True)
    try:
        revision = replace_policy(
            writer, args.version_id, policy, allowed_subjects=args.allow_subject,
            expected_revision=args.expected_policy_revision,
        )
    except (DocumentError, ValueError) as exc:
        raise SystemExit(str(exc)) from None
    except SQLAlchemyError:
        raise SystemExit("Policy update failed. Check the operator connection and policy values.") from None
    finally:
        writer.dispose()
    print(f"policy_revision={revision}")


if __name__ == "__main__":
    main()
