"""Extend the C2 manifest with organization-scoped declarative profiles."""

from alembic import op

revision = "0006_industry_profiles"
down_revision = "0005_comparison_manifest"
branch_labels = None
depends_on = None


def _view(profile):
    extra = ", r.profile, i.specification" if profile else ""
    condition = """WHERE NOT m.profile_archived AND (r.profile IS NULL OR EXISTS (
        SELECT 1 FROM reference_project_organizations AS org WHERE org.project_id = m.project_id
        AND org.organization_id = (r.profile->>'organization_id')::uuid))""" if profile else ""
    op.execute(f"""
        CREATE OR REPLACE VIEW reference_comparison_requirements AS
        SELECT m.project_id, m.authority, m.scope, m.id AS manifest_id, r.revision AS manifest_revision,
            r.requirement_count, r.version_link_count, i.requirement_id, i.input_name, i.reference_name, i.kind,
            ARRAY(SELECT v.version_id FROM reference_comparison_versions AS v
                  WHERE (v.manifest_id, v.revision, v.requirement_id) =
                        (i.manifest_id, i.revision, i.requirement_id)
                  ORDER BY v.version_id) AS version_ids {extra}
        FROM reference_comparison_manifests AS m
        JOIN reference_comparison_revisions AS r
            ON (r.manifest_id, r.revision) = (m.id, m.active_revision) AND r.status = 'published'
        LEFT JOIN reference_comparison_items AS i ON (i.manifest_id, i.revision) = (r.manifest_id, r.revision)
        {condition}
    """)


def upgrade():
    op.execute("""
        CREATE TABLE reference_project_organizations (
            project_id uuid PRIMARY KEY, organization_id uuid NOT NULL,
            assigned_at timestamptz NOT NULL DEFAULT clock_timestamp(), assigned_by name NOT NULL DEFAULT session_user
        );
        CREATE TABLE reference_profile_events (
            event_id uuid PRIMARY KEY DEFAULT pg_catalog.gen_random_uuid(),
            manifest_id uuid NOT NULL REFERENCES reference_comparison_manifests(id),
            action text NOT NULL CHECK (action IN ('draft', 'archive')),
            revision bigint, draft_id uuid, actor name NOT NULL, actor_oid oid NOT NULL,
            occurred_at timestamptz NOT NULL DEFAULT clock_timestamp()
        );
        ALTER TABLE reference_comparison_manifests ADD COLUMN profile_managed boolean NOT NULL DEFAULT false,
            ADD COLUMN profile_archived boolean NOT NULL DEFAULT false,
            ADD COLUMN profile_publishing boolean NOT NULL DEFAULT false,
            ADD COLUMN profile_draft_id uuid, ADD COLUMN profile_draft jsonb,
            ADD CHECK ((profile_draft_id IS NULL) = (profile_draft IS NULL));
        ALTER TABLE reference_comparison_revisions ADD COLUMN profile jsonb;
        ALTER TABLE reference_comparison_items ADD COLUMN specification jsonb;
        REVOKE ALL ON reference_project_organizations, reference_profile_events FROM PUBLIC;
    """)
    _view(True)
    op.execute("""
        CREATE FUNCTION reference_profile_guard() RETURNS trigger LANGUAGE plpgsql
        SET search_path = pg_catalog, pg_temp AS $guard$
        BEGIN
            IF OLD.profile_managed AND NOT OLD.profile_publishing
                    AND NEW.active_revision IS DISTINCT FROM OLD.active_revision THEN
                RAISE EXCEPTION 'Publish the profile draft through its lifecycle function' USING ERRCODE = '42501';
            END IF;
            RETURN NEW;
        END;
        $guard$;
        CREATE TRIGGER reference_profile_guard BEFORE UPDATE ON reference_comparison_manifests
            FOR EACH ROW EXECUTE FUNCTION reference_profile_guard();
        REVOKE ALL ON FUNCTION reference_profile_guard() FROM PUBLIC;
    """)
    # Database validation also covers callers that use the operator SQL function directly.
    op.execute("""
        CREATE FUNCTION reference_profile_rule_valid(rule jsonb) RETURNS boolean LANGUAGE plpgsql IMMUTABLE
        SET search_path = pg_catalog, pg_temp AS $validate$
        DECLARE
            typ text := rule->>'data_type';
            operation text := rule->>'operation';
            scalar text := rule->>'expected';
            lower_bound text := rule->>'minimum';
            upper_bound text := rule->>'maximum';
            unit text := rule->>'unit';
            number_pattern text := '^-?[0-9]{1,14}([.][0-9]{1,12})?$';
        BEGIN
            IF jsonb_typeof(rule) IS DISTINCT FROM 'object'
               OR rule - ARRAY['data_type','operation','expected','minimum','maximum','unit','required'] <> '{}'::jsonb
               OR jsonb_typeof(rule->'required') IS DISTINCT FROM 'boolean'
               OR typ IS NULL OR operation IS NULL THEN RETURN false; END IF;
            IF typ = 'decimal' THEN
                IF unit IS NOT NULL AND unit NOT IN ('V','A','W','Hz','%','°C') THEN RETURN false; END IF;
                IF operation = 'exact' THEN
                    RETURN coalesce(jsonb_typeof(rule->'expected') = 'string' AND scalar ~ number_pattern
                                    AND lower_bound IS NULL AND upper_bound IS NULL, false);
                END IF;
                IF scalar IS NOT NULL THEN RETURN false; END IF;
                IF operation = 'minimum' THEN
                    RETURN coalesce(jsonb_typeof(rule->'minimum') = 'string' AND lower_bound ~ number_pattern
                                    AND upper_bound IS NULL, false);
                ELSIF operation = 'maximum' THEN
                    RETURN coalesce(jsonb_typeof(rule->'maximum') = 'string' AND upper_bound ~ number_pattern
                                    AND lower_bound IS NULL, false);
                ELSIF operation = 'range' AND jsonb_typeof(rule->'minimum') = 'string'
                       AND jsonb_typeof(rule->'maximum') = 'string'
                       AND lower_bound ~ number_pattern AND upper_bound ~ number_pattern THEN
                    RETURN lower_bound::numeric <= upper_bound::numeric;
                END IF;
                RETURN false;
            END IF;
            IF operation <> 'exact' OR lower_bound IS NOT NULL OR upper_bound IS NOT NULL OR unit IS NOT NULL
                THEN RETURN false; END IF;
            IF typ = 'boolean' THEN RETURN coalesce(jsonb_typeof(rule->'expected') = 'boolean', false); END IF;
            IF jsonb_typeof(rule->'expected') IS DISTINCT FROM 'string' OR length(scalar) NOT BETWEEN 1 AND 250
               OR scalar !~ '[^[:space:]]'
                THEN RETURN false; END IF;
            IF typ = 'text' THEN RETURN btrim(scalar) NOT IN ('-', '–', '—'); END IF;
            IF typ = 'date' THEN RETURN scalar ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$' AND scalar::date IS NOT NULL; END IF;
            RETURN typ = 'identifier' AND scalar ~ '[0-9]'
               AND scalar ~ '^((ГОСТ( Р)?|GOST|ISO|IEC|DIN) )?[A-Za-zА-Яа-яЁё0-9]+([/_.×–-][A-Za-zА-Яа-яЁё0-9]+)*$';
        END;
        $validate$;
        REVOKE ALL ON FUNCTION reference_profile_rule_valid(jsonb) FROM PUBLIC;
    """)
    op.execute("""
        DO $migration$
        BEGIN
            EXECUTE pg_catalog.format($ddl$
                CREATE FUNCTION %1$I.reference_change_profile(
                    p_action text, p_project uuid, p_org uuid, p_authority text, p_scope text,
                    p_expected bigint, p_draft_id uuid, p_payload jsonb
                ) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER
                SET search_path = pg_catalog, pg_temp AS $function$
                DECLARE
                    actor oid;
                    head %1$I.reference_comparison_manifests;
                    draft_id uuid;
                    next_revision bigint;
                    items jsonb;
                BEGIN
                    IF current_setting('transaction_isolation') <> 'read committed' THEN
                        RAISE EXCEPTION 'Profile writes require READ COMMITTED' USING ERRCODE = '25001';
                    END IF;
                    SELECT r.oid INTO actor
                    FROM %1$I.reference_policy_operators AS g JOIN pg_roles AS r ON r.oid = g.operator_oid
                    JOIN %1$I.reference_project_organizations AS org ON org.project_id = g.project_id
                    WHERE g.project_id = p_project AND org.organization_id = p_org AND r.rolname = session_user
                      AND r.rolname NOT IN ('c1_runtime', 'c1_migrator') AND r.rolcanlogin
                      AND NOT (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication
                               OR r.rolbypassrls OR r.rolinherit)
                      AND NOT EXISTS (SELECT 1 FROM pg_auth_members WHERE member = r.oid)
                    FOR SHARE OF g, org;
                    IF NOT FOUND THEN RAISE EXCEPTION 'Profile operator is not authorized' USING ERRCODE = '42501'; END IF;
                    IF p_action IS NULL OR p_action NOT IN ('draft','publish','archive')
                       OR (p_action <> 'draft' AND p_payload IS NOT NULL) THEN
                        RAISE EXCEPTION 'Invalid profile action' USING ERRCODE = '22023';
                    END IF;
                    IF p_action = 'draft' THEN
                        IF coalesce(octet_length(p_payload::text), 0) NOT BETWEEN 1 AND 1048576
                           OR jsonb_typeof(p_payload) IS DISTINCT FROM 'object'
                           OR p_payload - ARRAY['profile','requirements'] <> '{}'::jsonb
                           OR jsonb_typeof(p_payload->'profile') IS DISTINCT FROM 'object'
                           OR (p_payload->'profile') - ARRAY['organization_id','industry','name'] <> '{}'::jsonb
                           OR (p_payload->'profile'->>'organization_id')::uuid IS DISTINCT FROM p_org
                           OR coalesce(p_payload->'profile'->>'industry','') NOT IN ('engineering','procurement','hr')
                           OR jsonb_typeof(p_payload->'profile'->'name') IS DISTINCT FROM 'string'
                           OR length(btrim(p_payload->'profile'->>'name')) NOT BETWEEN 1 AND 150
                           OR jsonb_typeof(p_payload->'requirements') IS DISTINCT FROM 'array' THEN
                            RAISE EXCEPTION 'Invalid profile payload' USING ERRCODE = '22023';
                        END IF;
                        IF jsonb_array_length(p_payload->'requirements') NOT BETWEEN 1 AND 1000 OR EXISTS (
                            SELECT 1 FROM jsonb_array_elements(p_payload->'requirements') AS r(item)
                            WHERE jsonb_typeof(item) IS DISTINCT FROM 'object'
                               OR item - ARRAY['requirement_id','input_name','reference_name','version_ids','specification'] <> '{}'::jsonb
                               OR jsonb_typeof(item->'requirement_id') IS DISTINCT FROM 'string'
                               OR jsonb_typeof(item->'input_name') IS DISTINCT FROM 'string'
                               OR jsonb_typeof(item->'reference_name') IS DISTINCT FROM 'string'
                               OR jsonb_typeof(item->'version_ids') IS DISTINCT FROM 'array'
                               OR NOT coalesce(%1$I.reference_profile_rule_valid(item->'specification'), false)
                        ) THEN RAISE EXCEPTION 'Invalid profile requirement' USING ERRCODE = '22023'; END IF;
                        IF EXISTS (
                            SELECT 1 FROM jsonb_to_recordset(p_payload->'requirements') AS i(
                                requirement_id uuid, input_name text, reference_name text, version_ids uuid[])
                            WHERE i.requirement_id IS NULL OR coalesce(length(btrim(i.input_name)),0) NOT BETWEEN 1 AND 250
                               OR coalesce(length(btrim(i.reference_name)),0) NOT BETWEEN 1 AND 250
                               OR coalesce(cardinality(i.version_ids),0) = 0 OR array_ndims(i.version_ids) <> 1
                               OR cardinality(i.version_ids) <> (SELECT count(DISTINCT id) FROM unnest(i.version_ids) AS v(id))
                        ) OR (SELECT count(DISTINCT i.requirement_id)
                              FROM jsonb_to_recordset(p_payload->'requirements') AS i(requirement_id uuid))
                             <> jsonb_array_length(p_payload->'requirements')
                          OR (SELECT sum(cardinality(i.version_ids))
                              FROM jsonb_to_recordset(p_payload->'requirements') AS i(version_ids uuid[])) > 1000 THEN
                            RAISE EXCEPTION 'Invalid profile requirement sources' USING ERRCODE = '22023';
                        END IF;
                        INSERT INTO %1$I.reference_comparison_manifests (project_id, authority, scope)
                        VALUES (p_project, p_authority, p_scope) ON CONFLICT (project_id, authority, scope) DO NOTHING;
                    END IF;
                    SELECT * INTO head FROM %1$I.reference_comparison_manifests
                    WHERE project_id = p_project AND authority = p_authority AND scope = p_scope FOR UPDATE;
                    IF NOT FOUND OR head.active_revision IS DISTINCT FROM p_expected
                       OR head.profile_draft_id IS DISTINCT FROM p_draft_id THEN
                        RAISE EXCEPTION 'Profile revision or draft changed' USING ERRCODE = 'CM409';
                    END IF;
                    IF p_action = 'draft' THEN
                        draft_id := gen_random_uuid();
                        UPDATE %1$I.reference_comparison_manifests
                        SET profile_managed = true, profile_draft_id = draft_id, profile_draft = p_payload WHERE id = head.id;
                    ELSIF p_action = 'publish' AND head.profile_draft_id IS NOT NULL THEN
                        SELECT jsonb_agg((req - 'specification') || jsonb_build_object('kind',
                            CASE WHEN req->'specification'->>'data_type' = 'decimal' THEN 'numeric' ELSE 'identifier' END))
                        INTO items FROM jsonb_array_elements(head.profile_draft->'requirements') AS r(req);
                        UPDATE %1$I.reference_comparison_manifests SET profile_publishing = true WHERE id = head.id;
                        next_revision := %1$I.reference_publish_manifest(p_project, p_authority, p_scope, p_expected, items);
                        UPDATE %1$I.reference_comparison_revisions SET profile = head.profile_draft->'profile'
                        WHERE manifest_id = head.id AND revision = next_revision;
                        UPDATE %1$I.reference_comparison_items AS i SET specification = req->'specification'
                        FROM jsonb_array_elements(head.profile_draft->'requirements') AS r(req)
                        WHERE i.manifest_id = head.id AND i.revision = next_revision
                          AND i.requirement_id = (req->>'requirement_id')::uuid;
                        UPDATE %1$I.reference_comparison_manifests SET profile_publishing = false, profile_archived = false,
                            profile_draft_id = NULL, profile_draft = NULL WHERE id = head.id;
                    ELSIF p_action = 'archive' AND head.profile_managed AND NOT head.profile_archived
                      AND head.profile_draft_id IS NULL AND EXISTS (
                        SELECT 1 FROM %1$I.reference_comparison_revisions
                        WHERE manifest_id = head.id AND revision = p_expected AND profile IS NOT NULL
                    ) THEN
                        UPDATE %1$I.reference_comparison_manifests SET profile_archived = true WHERE id = head.id;
                    ELSE
                        RAISE EXCEPTION 'Invalid profile lifecycle transition' USING ERRCODE = 'CM409';
                    END IF;
                    IF p_action IN ('draft','archive') THEN
                        INSERT INTO %1$I.reference_profile_events (manifest_id, action, revision, draft_id, actor, actor_oid)
                        VALUES (head.id, p_action, p_expected, draft_id, session_user, actor);
                    END IF;
                    RETURN jsonb_build_object('profile_id', head.id, 'revision', coalesce(next_revision, head.active_revision),
                                              'draft_id', draft_id, 'status', CASE p_action WHEN 'publish' THEN 'published'
                                                  WHEN 'archive' THEN 'archived' ELSE 'draft' END);
                END;
                $function$
            $ddl$, current_schema());
            EXECUTE pg_catalog.format(
                'REVOKE ALL ON FUNCTION %I.reference_change_profile(text,uuid,uuid,text,text,bigint,uuid,jsonb) FROM PUBLIC',
                current_schema()
            );
        END;
        $migration$
    """)


def downgrade():
    op.execute("""
        DO $guard$ BEGIN
            IF EXISTS (SELECT 1 FROM reference_comparison_manifests WHERE profile_managed)
               OR EXISTS (SELECT 1 FROM reference_project_organizations) THEN
                RAISE EXCEPTION 'Preserve the profile catalog and organization assignments before downgrade';
            END IF;
        END $guard$;
        DROP FUNCTION reference_change_profile(text,uuid,uuid,text,text,bigint,uuid,jsonb);
        DROP FUNCTION reference_profile_rule_valid(jsonb);
        DROP TRIGGER reference_profile_guard ON reference_comparison_manifests;
        DROP FUNCTION reference_profile_guard();
        DROP VIEW reference_comparison_requirements;
    """)
    _view(False)
    op.execute("REVOKE ALL ON reference_comparison_requirements FROM PUBLIC")
    op.drop_column("reference_comparison_items", "specification")
    op.drop_column("reference_comparison_revisions", "profile")
    for column in ("profile_draft", "profile_draft_id", "profile_publishing", "profile_archived", "profile_managed"):
        op.drop_column("reference_comparison_manifests", column)
    op.drop_table("reference_profile_events")
    op.drop_table("reference_project_organizations")
