"""Restrict catalog reads to the authenticated application's scoped query."""

from alembic import op

revision = "0007_profile_read_access"
down_revision = "0006_industry_profiles"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        DO $migration$
        DECLARE
            namespace name := current_schema();
            columns text;
        BEGIN
            EXECUTE pg_catalog.format($ddl$
                CREATE FUNCTION %1$I.reference_read_comparison_manifest(
                    p_project uuid, p_authority text, p_scope text, p_revision text,
                    p_subject text, p_organization uuid
                ) RETURNS TABLE (
                    manifest_id uuid, manifest_revision bigint, requirement_count integer, version_link_count integer,
                    requirement_id uuid, input_name text, reference_name text, kind text, version_ids uuid[],
                    profile jsonb, specification jsonb
                )
                LANGUAGE sql STABLE SECURITY DEFINER
                SET search_path = pg_catalog, pg_temp
                AS $function$
                    SELECT i.manifest_id, i.manifest_revision, i.requirement_count, i.version_link_count,
                           i.requirement_id, i.input_name::text, i.reference_name::text, i.kind, i.version_ids,
                           i.profile, i.specification
                    FROM %1$I.reference_comparison_requirements AS i
                    WHERE i.project_id = p_project AND i.authority = p_authority AND i.scope = p_scope
                      AND btrim(p_subject) <> '' AND length(p_subject) <= 250
                      AND EXISTS (
                          SELECT FROM %1$I.reference_retrieval_acl AS acl
                          JOIN %1$I.reference_retrieval_policy AS policy ON policy.version_id = acl.version_id
                          JOIN %1$I.reference_versions AS v ON v.id = acl.version_id
                          JOIN %1$I.reference_policy_projects AS project ON project.document_id = v.document_id
                          WHERE acl.subject = p_subject AND policy.project_id = p_project
                            AND project.project_id = p_project
                      )
                      AND (i.profile IS NULL OR (
                          (i.profile->>'organization_id')::uuid = p_organization
                          AND NOT EXISTS (
                              SELECT FROM %1$I.reference_comparison_versions AS required
                              WHERE (required.manifest_id, required.revision) =
                                    (i.manifest_id, i.manifest_revision)
                                AND NOT EXISTS (
                                    SELECT FROM %1$I.reference_versions AS v
                                    JOIN %1$I.reference_policy_projects AS project ON project.document_id = v.document_id
                                    JOIN %1$I.reference_retrieval_policy AS policy ON policy.version_id = v.id
                                    JOIN %1$I.reference_retrieval_acl AS acl ON acl.version_id = v.id
                                    WHERE v.id = required.version_id AND v.status = 'approved'
                                      AND project.project_id = p_project AND policy.project_id = p_project
                                      AND policy.authority = p_authority AND policy.scope = p_scope
                                      AND policy.published AND policy.valid_from <= statement_timestamp()
                                      AND (policy.valid_until IS NULL OR statement_timestamp() < policy.valid_until)
                                      AND (p_revision IS NULL OR v.version_number = p_revision)
                                      AND acl.subject = p_subject
                                )
                          )
                      ))
                    ORDER BY i.requirement_id
                $function$
            $ddl$, namespace);
            EXECUTE pg_catalog.format(
                'REVOKE ALL ON FUNCTION %I.reference_read_comparison_manifest(uuid,text,text,text,text,uuid) FROM PUBLIC',
                namespace
            );
            SELECT string_agg(quote_ident(attname), ', ' ORDER BY attnum) INTO columns
            FROM pg_catalog.pg_attribute
            WHERE attrelid = pg_catalog.to_regclass(pg_catalog.format('%I.reference_comparison_requirements', namespace))
              AND attnum > 0 AND NOT attisdropped;
            EXECUTE pg_catalog.format('REVOKE ALL ON %I.reference_comparison_requirements FROM PUBLIC', namespace);
            EXECUTE pg_catalog.format('REVOKE ALL (%s) ON %I.reference_comparison_requirements FROM PUBLIC', columns, namespace);
            IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'c1_runtime') THEN
                EXECUTE pg_catalog.format(
                    'REVOKE ALL ON %I.reference_comparison_requirements FROM c1_runtime', namespace
                );
                EXECUTE pg_catalog.format(
                    'REVOKE ALL (%s) ON %I.reference_comparison_requirements FROM c1_runtime', columns, namespace
                );
                EXECUTE pg_catalog.format(
                    'GRANT EXECUTE ON FUNCTION %I.reference_read_comparison_manifest(uuid,text,text,text,text,uuid) TO c1_runtime',
                    namespace
                );
            END IF;
        END;
        $migration$
    """)


def downgrade():
    op.execute("DROP FUNCTION reference_read_comparison_manifest(uuid,text,text,text,text,uuid)")
    # Keep raw catalog access closed. The older runtime requires explicit reprovisioning after downgrade.
