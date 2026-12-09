"""Use the protected project assignment when admitting C2 readers."""

from alembic import op

revision = "0008_project_organization_acl"
down_revision = "0007_profile_read_access"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        DO $migration$
        DECLARE
            namespace name := current_schema();
        BEGIN
            EXECUTE pg_catalog.format($ddl$
                CREATE FUNCTION %1$I.reference_project_matches_organization(p_project uuid, p_organization uuid)
                RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER
                SET search_path = pg_catalog, pg_temp
                AS $function$
                    SELECT p_project IS NOT NULL AND ((
                        SELECT organization_id FROM %1$I.reference_project_organizations WHERE project_id = p_project
                    ) IS NOT DISTINCT FROM p_organization)
                $function$
            $ddl$, namespace);
            EXECUTE pg_catalog.format(
                'REVOKE ALL ON FUNCTION %I.reference_project_matches_organization(uuid,uuid) FROM PUBLIC',
                namespace
            );
            IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'c1_runtime') THEN
                EXECUTE pg_catalog.format(
                    'GRANT EXECUTE ON FUNCTION %I.reference_project_matches_organization(uuid,uuid) TO c1_runtime',
                    namespace
                );
            END IF;
        END;
        $migration$
    """)


def downgrade():
    op.execute("DROP FUNCTION reference_project_matches_organization(uuid,uuid)")
