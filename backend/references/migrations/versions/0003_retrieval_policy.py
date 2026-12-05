"""Add publication policy and subject grants for reference retrieval."""

from alembic import op

revision = "0003_retrieval_policy"
down_revision = "0002_audit_owner"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE reference_retrieval_policy (
            version_id uuid PRIMARY KEY REFERENCES reference_versions(id) ON DELETE RESTRICT,
            project_id uuid NOT NULL,
            authority varchar(100) NOT NULL CHECK (btrim(authority) <> ''),
            scope varchar(150) NOT NULL CHECK (btrim(scope) <> ''),
            published boolean NOT NULL DEFAULT false,
            valid_from timestamptz NOT NULL,
            valid_until timestamptz,
            policy_revision bigint NOT NULL DEFAULT 1 CHECK (policy_revision > 0),
            CHECK (valid_until IS NULL OR valid_from < valid_until)
        )
    """)
    op.execute("""
        CREATE TABLE reference_retrieval_acl (
            version_id uuid NOT NULL REFERENCES reference_retrieval_policy(version_id) ON DELETE RESTRICT,
            subject varchar(250) NOT NULL CHECK (btrim(subject) <> ''),
            PRIMARY KEY (version_id, subject)
        )
    """)
    op.execute("""
        CREATE INDEX ix_reference_retrieval_project
        ON reference_retrieval_policy (project_id, authority, scope) WHERE published
    """)
    op.execute("REVOKE ALL ON reference_retrieval_policy, reference_retrieval_acl FROM PUBLIC")


def downgrade():
    op.drop_table("reference_retrieval_acl")
    op.drop_table("reference_retrieval_policy")
