"""Use the trigger owner for audit writes without granting direct log writes."""

from alembic import op

revision = "0002_audit_owner"
down_revision = "0001_reference_registry"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        DO $$
        DECLARE target_schema text := current_schema();
        BEGIN
            EXECUTE 'ALTER FUNCTION ' || quote_ident(target_schema) ||
                '.reference_version_guard() SECURITY DEFINER SET search_path TO pg_catalog, ' ||
                quote_ident(target_schema) || ', pg_temp';
            EXECUTE 'REVOKE EXECUTE ON FUNCTION ' || quote_ident(target_schema) ||
                '.reference_version_guard() FROM PUBLIC';
        END;
        $$
    """)


def downgrade():
    op.execute("ALTER FUNCTION reference_version_guard() SECURITY INVOKER RESET search_path")
    op.execute("GRANT EXECUTE ON FUNCTION reference_version_guard() TO PUBLIC")
