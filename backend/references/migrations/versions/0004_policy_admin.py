"""Authorize policy changes by database login and assigned project."""

from alembic import op

revision = "0004_policy_admin"
down_revision = "0003_retrieval_policy"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE reference_policy_projects (
            document_id uuid PRIMARY KEY REFERENCES reference_documents(id) ON DELETE CASCADE,
            project_id uuid NOT NULL
        )
    """)
    op.execute("""
        INSERT INTO reference_policy_projects (document_id, project_id)
        SELECT DISTINCT v.document_id, p.project_id
        FROM reference_retrieval_policy AS p JOIN reference_versions AS v ON v.id = p.version_id
    """)
    op.execute("""
        CREATE TABLE reference_policy_operators (
            project_id uuid NOT NULL,
            operator_oid oid NOT NULL,
            PRIMARY KEY (project_id, operator_oid)
        )
    """)
    op.execute("REVOKE ALL ON reference_policy_projects, reference_policy_operators FROM PUBLIC")
    op.execute("""
        DO $migration$
        BEGIN
            EXECUTE pg_catalog.format($ddl$
                CREATE FUNCTION %1$I.reference_replace_policy(
                    p_version uuid, p_project uuid, p_authority text, p_scope text,
                    p_valid_from timestamptz, p_valid_until timestamptz, p_published boolean,
                    p_subjects text[], p_expected bigint
                ) RETURNS bigint
                LANGUAGE plpgsql SECURITY DEFINER
                SET search_path = pg_catalog, pg_temp
                AS $function$
                DECLARE
                    old_revision bigint;
                    old_project uuid;
                    next_revision bigint;
                BEGIN
                    IF current_setting('transaction_isolation') <> 'read committed' THEN
                        RAISE EXCEPTION 'Policy writes require READ COMMITTED' USING ERRCODE = '25001';
                    END IF;

                    PERFORM 1 FROM %1$I.reference_policy_operators AS g
                    JOIN pg_roles AS r ON r.oid = g.operator_oid
                    WHERE g.project_id = p_project AND r.rolname = session_user
                      AND r.rolname NOT IN ('c1_runtime', 'c1_migrator')
                      AND r.rolcanlogin AND NOT (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb
                                                OR r.rolreplication OR r.rolbypassrls OR r.rolinherit)
                      AND NOT EXISTS (SELECT 1 FROM pg_auth_members WHERE member = r.oid)
                    FOR SHARE OF g;
                    IF NOT FOUND THEN
                        RAISE EXCEPTION 'Policy operator is not authorized for this project' USING ERRCODE = '42501';
                    END IF;

                    -- Use the same logical document lock as C1 approval and archive.
                    PERFORM 1 FROM %1$I.reference_versions AS v
                    JOIN %1$I.reference_documents AS d ON d.id = v.document_id
                    JOIN %1$I.reference_policy_projects AS p ON p.document_id = d.id
                    WHERE v.id = p_version AND p.project_id = p_project
                    FOR UPDATE OF d FOR SHARE OF p;
                    IF NOT FOUND THEN
                        RAISE EXCEPTION 'Document is not assigned to this project' USING ERRCODE = '42501';
                    END IF;

                    SELECT policy_revision, project_id INTO old_revision, old_project
                    FROM %1$I.reference_retrieval_policy WHERE version_id = p_version;
                    IF old_project IS NOT NULL AND old_project <> p_project THEN
                        RAISE EXCEPTION 'Existing policy belongs to a different project' USING ERRCODE = '42501';
                    END IF;
                    IF old_revision IS DISTINCT FROM p_expected THEN
                        RAISE EXCEPTION 'Policy revision has changed' USING ERRCODE = 'CP409';
                    END IF;

                    IF p_subjects IS NULL OR EXISTS (
                        SELECT 1 FROM unnest(p_subjects) AS s(subject)
                        WHERE subject IS NULL OR subject !~ '[^[:space:]]' OR char_length(subject) > 250
                    ) THEN
                        RAISE EXCEPTION 'Invalid ACL subjects' USING ERRCODE = '22023';
                    END IF;

                    next_revision := coalesce(old_revision, 0) + 1;
                    INSERT INTO %1$I.reference_retrieval_policy (
                        version_id, project_id, authority, scope, valid_from, valid_until, published, policy_revision
                    ) VALUES (
                        p_version, p_project, p_authority, p_scope, p_valid_from, p_valid_until, p_published, next_revision
                    )
                    ON CONFLICT (version_id) DO UPDATE SET
                        authority = EXCLUDED.authority, scope = EXCLUDED.scope,
                        valid_from = EXCLUDED.valid_from, valid_until = EXCLUDED.valid_until,
                        published = EXCLUDED.published, policy_revision = EXCLUDED.policy_revision;

                    DELETE FROM %1$I.reference_retrieval_acl WHERE version_id = p_version;
                    INSERT INTO %1$I.reference_retrieval_acl (version_id, subject)
                    SELECT DISTINCT p_version, subject FROM unnest(p_subjects) AS s(subject);
                    RETURN next_revision;
                END;
                $function$
            $ddl$, current_schema());
            EXECUTE pg_catalog.format(
                'REVOKE ALL ON FUNCTION %I.reference_replace_policy(uuid, uuid, text, text, timestamptz, timestamptz, boolean, text[], bigint) FROM PUBLIC',
                current_schema()
            );
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'c1_runtime') THEN
                EXECUTE pg_catalog.format(
                    'REVOKE ALL ON FUNCTION %I.reference_replace_policy(uuid, uuid, text, text, timestamptz, timestamptz, boolean, text[], bigint) FROM c1_runtime',
                    current_schema()
                );
            END IF;
        END;
        $migration$
    """)


def downgrade():
    op.execute("DROP FUNCTION reference_replace_policy(uuid, uuid, text, text, timestamptz, timestamptz, boolean, text[], bigint)")
    op.drop_table("reference_policy_operators")
    op.drop_table("reference_policy_projects")
