"""Publish immutable revisions of mandatory comparison requirements."""

from alembic import op

revision = "0005_comparison_manifest"
down_revision = "0004_policy_admin"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE reference_comparison_manifests (
            id uuid PRIMARY KEY DEFAULT pg_catalog.gen_random_uuid(),
            project_id uuid NOT NULL,
            authority varchar(100) NOT NULL CHECK (btrim(authority) <> ''),
            scope varchar(150) NOT NULL CHECK (btrim(scope) <> ''),
            active_revision bigint,
            UNIQUE (project_id, authority, scope)
        )
    """)
    op.execute("""
        CREATE TABLE reference_comparison_revisions (
            manifest_id uuid NOT NULL REFERENCES reference_comparison_manifests(id),
            revision bigint NOT NULL CHECK (revision > 0),
            status text NOT NULL CHECK (status = 'published'),
            published_at timestamptz NOT NULL,
            published_by name NOT NULL,
            published_by_oid oid NOT NULL,
            requirement_count integer NOT NULL CHECK (requirement_count > 0),
            version_link_count integer NOT NULL CHECK (version_link_count >= requirement_count),
            PRIMARY KEY (manifest_id, revision)
        )
    """)
    op.execute("""
        ALTER TABLE reference_comparison_manifests ADD CONSTRAINT comparison_active_revision_fk
            FOREIGN KEY (id, active_revision) REFERENCES reference_comparison_revisions(manifest_id, revision)
    """)
    op.execute("""
        CREATE TABLE reference_comparison_items (
            manifest_id uuid NOT NULL,
            revision bigint NOT NULL,
            requirement_id uuid NOT NULL,
            input_name varchar(250) NOT NULL CHECK (btrim(input_name) <> ''),
            reference_name varchar(250) NOT NULL CHECK (btrim(reference_name) <> ''),
            kind text NOT NULL CHECK (kind IN ('numeric', 'identifier')),
            PRIMARY KEY (manifest_id, revision, requirement_id),
            FOREIGN KEY (manifest_id, revision) REFERENCES reference_comparison_revisions(manifest_id, revision)
        )
    """)
    op.execute("""
        CREATE TABLE reference_comparison_versions (
            manifest_id uuid NOT NULL,
            revision bigint NOT NULL,
            requirement_id uuid NOT NULL,
            version_id uuid NOT NULL REFERENCES reference_versions(id),
            PRIMARY KEY (manifest_id, revision, requirement_id, version_id),
            FOREIGN KEY (manifest_id, revision, requirement_id)
                REFERENCES reference_comparison_items(manifest_id, revision, requirement_id)
        )
    """)
    op.execute("""
        CREATE VIEW reference_comparison_requirements AS
        SELECT m.project_id, m.authority, m.scope, m.id AS manifest_id, r.revision AS manifest_revision,
            r.requirement_count, r.version_link_count, i.requirement_id, i.input_name, i.reference_name, i.kind,
            ARRAY(SELECT v.version_id FROM reference_comparison_versions AS v
                  WHERE (v.manifest_id, v.revision, v.requirement_id) =
                        (i.manifest_id, i.revision, i.requirement_id)
                  ORDER BY v.version_id) AS version_ids
        FROM reference_comparison_manifests AS m
        JOIN reference_comparison_revisions AS r
            ON (r.manifest_id, r.revision) = (m.id, m.active_revision) AND r.status = 'published'
        LEFT JOIN reference_comparison_items AS i ON (i.manifest_id, i.revision) = (r.manifest_id, r.revision)
    """)
    op.execute("""
        REVOKE ALL ON reference_comparison_manifests, reference_comparison_revisions, reference_comparison_items,
            reference_comparison_versions, reference_comparison_requirements FROM PUBLIC
    """)
    op.execute("""
        DO $migration$
        BEGIN
            EXECUTE pg_catalog.format($ddl$
                CREATE FUNCTION %1$I.reference_publish_manifest(
                    p_project uuid, p_authority text, p_scope text, p_expected bigint, p_items jsonb
                ) RETURNS bigint
                LANGUAGE plpgsql SECURITY DEFINER
                SET search_path = pg_catalog, pg_temp
                AS $function$
                DECLARE
                    actor oid;
                    target uuid;
                    previous bigint;
                    next_revision bigint;
                    required_versions uuid[];
                    item_count integer;
                    link_count integer;
                    published_at timestamptz;
                BEGIN
                    IF current_setting('transaction_isolation') <> 'read committed' THEN
                        RAISE EXCEPTION 'Manifest writes require READ COMMITTED' USING ERRCODE = '25001';
                    END IF;
                    SELECT r.oid INTO actor
                    FROM %1$I.reference_policy_operators AS g JOIN pg_roles AS r ON r.oid = g.operator_oid
                    WHERE g.project_id = p_project AND r.rolname = session_user
                      AND r.rolname NOT IN ('c1_runtime', 'c1_migrator')
                      AND r.rolcanlogin AND NOT (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb
                                                OR r.rolreplication OR r.rolbypassrls OR r.rolinherit)
                      AND NOT EXISTS (SELECT 1 FROM pg_auth_members WHERE member = r.oid)
                    FOR SHARE OF g;
                    IF NOT FOUND THEN
                        RAISE EXCEPTION 'Manifest operator is not authorized for this project' USING ERRCODE = '42501';
                    END IF;

                    IF jsonb_typeof(p_items) IS DISTINCT FROM 'array' THEN
                        RAISE EXCEPTION 'Manifest requirements must be an array' USING ERRCODE = '22023';
                    END IF;
                    item_count := jsonb_array_length(p_items);
                    IF item_count NOT BETWEEN 1 AND 1000 OR EXISTS (
                        SELECT 1 FROM jsonb_to_recordset(p_items) AS i(
                            requirement_id uuid, input_name text, reference_name text, kind text, version_ids uuid[])
                        WHERE i.requirement_id IS NULL OR coalesce(btrim(i.input_name), '') = ''
                           OR coalesce(btrim(i.reference_name), '') = ''
                           OR length(i.input_name) > 250 OR length(i.reference_name) > 250
                           OR i.kind IS NULL OR i.kind NOT IN ('numeric', 'identifier')
                           OR coalesce(cardinality(i.version_ids), 0) = 0 OR array_ndims(i.version_ids) <> 1
                           OR array_position(i.version_ids, NULL) IS NOT NULL
                           OR cardinality(i.version_ids) <> (SELECT count(DISTINCT id) FROM unnest(i.version_ids) AS v(id))
                    ) THEN
                        RAISE EXCEPTION 'Incomplete or invalid requirements' USING ERRCODE = '22023';
                    END IF;
                    IF item_count <> (
                        SELECT count(DISTINCT i.requirement_id)
                        FROM jsonb_to_recordset(p_items) AS i(requirement_id uuid)
                    ) THEN
                        RAISE EXCEPTION 'Duplicate requirement ID' USING ERRCODE = '22023';
                    END IF;
                    SELECT array_agg(DISTINCT v.id ORDER BY v.id), count(*) INTO required_versions, link_count
                    FROM jsonb_to_recordset(p_items) AS i(version_ids uuid[])
                    CROSS JOIN LATERAL unnest(i.version_ids) AS v(id);
                    IF link_count > 1000 THEN
                        RAISE EXCEPTION 'Manifest has too many version links' USING ERRCODE = '22023';
                    END IF;

                    -- Serialize the first publication and all replacements for this scope.
                    INSERT INTO %1$I.reference_comparison_manifests (project_id, authority, scope)
                    VALUES (p_project, p_authority, p_scope) ON CONFLICT (project_id, authority, scope) DO NOTHING;
                    SELECT id, active_revision INTO STRICT target, previous FROM %1$I.reference_comparison_manifests
                    WHERE project_id = p_project AND authority = p_authority AND scope = p_scope FOR UPDATE;
                    IF previous IS DISTINCT FROM p_expected THEN
                        RAISE EXCEPTION 'Manifest revision has changed' USING ERRCODE = 'CM409';
                    END IF;

                    -- C1 archive/approval and C2 policy writes use the same document lock.
                    PERFORM 1 FROM %1$I.reference_versions AS v
                    JOIN %1$I.reference_documents AS d ON d.id = v.document_id
                    JOIN %1$I.reference_policy_projects AS p ON p.document_id = d.id AND p.project_id = p_project
                    WHERE v.id = ANY(required_versions) ORDER BY d.id FOR UPDATE OF d FOR SHARE OF p;
                    published_at := clock_timestamp();
                    IF cardinality(required_versions) <> (
                        SELECT count(*) FROM %1$I.reference_versions AS v
                        JOIN %1$I.reference_policy_projects AS p ON p.document_id = v.document_id
                        JOIN %1$I.reference_retrieval_policy AS policy ON policy.version_id = v.id
                        WHERE v.id = ANY(required_versions) AND v.status = 'approved'
                          AND p.project_id = p_project AND policy.project_id = p_project
                          AND policy.authority = p_authority AND policy.scope = p_scope AND policy.published
                          AND policy.valid_from <= published_at
                          AND (policy.valid_until IS NULL OR published_at < policy.valid_until)
                          AND EXISTS (SELECT 1 FROM %1$I.reference_retrieval_acl AS acl WHERE acl.version_id = v.id)
                    ) THEN
                        RAISE EXCEPTION 'Manifest includes an ineligible version' USING ERRCODE = 'CM422';
                    END IF;

                    next_revision := coalesce(previous, 0) + 1;
                    INSERT INTO %1$I.reference_comparison_revisions
                        VALUES (target, next_revision, 'published', published_at, session_user, actor,
                                item_count, link_count);
                    INSERT INTO %1$I.reference_comparison_items
                        SELECT target, next_revision, i.requirement_id, i.input_name, i.reference_name, i.kind
                        FROM jsonb_to_recordset(p_items) AS i(
                            requirement_id uuid, input_name text, reference_name text, kind text, version_ids uuid[]);
                    INSERT INTO %1$I.reference_comparison_versions
                        SELECT target, next_revision, i.requirement_id, v.id
                        FROM jsonb_to_recordset(p_items) AS i(requirement_id uuid, version_ids uuid[])
                        CROSS JOIN LATERAL unnest(i.version_ids) AS v(id);
                    UPDATE %1$I.reference_comparison_manifests SET active_revision = next_revision WHERE id = target;
                    RETURN next_revision;
                END;
                $function$
            $ddl$, current_schema());
            EXECUTE pg_catalog.format(
                'REVOKE ALL ON FUNCTION %I.reference_publish_manifest(uuid, text, text, bigint, jsonb) FROM PUBLIC',
                current_schema()
            );
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'c1_runtime') THEN
                EXECUTE pg_catalog.format(
                    'REVOKE ALL ON FUNCTION %I.reference_publish_manifest(uuid, text, text, bigint, jsonb) FROM c1_runtime',
                    current_schema()
                );
            END IF;
        END;
        $migration$
    """)


def downgrade():
    op.execute("DROP FUNCTION reference_publish_manifest(uuid, text, text, bigint, jsonb)")
    op.execute("DROP VIEW reference_comparison_requirements")
    op.drop_table("reference_comparison_versions")
    op.drop_table("reference_comparison_items")
    op.drop_constraint("comparison_active_revision_fk", "reference_comparison_manifests", type_="foreignkey")
    op.drop_table("reference_comparison_revisions")
    op.drop_table("reference_comparison_manifests")
