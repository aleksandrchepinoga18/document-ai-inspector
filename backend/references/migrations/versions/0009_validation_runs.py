"""Store bounded validation reports behind scoped SQL functions."""

from alembic import op


revision = "0009_validation_runs"
down_revision = "0008_project_organization_acl"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE validation_runs (
            run_id uuid PRIMARY KEY,
            organization_id uuid NOT NULL,
            project_id uuid NOT NULL,
            owner_subject varchar(250) NOT NULL,
            profile_id uuid NOT NULL,
            profile_revision bigint NOT NULL CHECK (profile_revision > 0),
            storage_version smallint NOT NULL DEFAULT 1 CHECK (storage_version = 1),
            fingerprint text NOT NULL CHECK (fingerprint ~ '^[0-9a-f]{64}$'),
            request jsonb NOT NULL CHECK (jsonb_typeof(request) = 'object'),
            pins jsonb NOT NULL CHECK (jsonb_typeof(pins) = 'object'),
            status text NOT NULL DEFAULT 'running',
            started_at timestamptz NOT NULL DEFAULT statement_timestamp(),
            finished_at timestamptz,
            retain_until timestamptz NOT NULL,
            error_code text,
            report jsonb,
            CHECK (retain_until > started_at AND (finished_at IS NULL OR finished_at >= started_at)),
            CHECK (
                (status = 'running' AND finished_at IS NULL AND error_code IS NULL AND report IS NULL)
                OR (status = 'completed' AND finished_at IS NOT NULL AND error_code IS NULL
                    AND report IS NOT NULL AND jsonb_typeof(report) = 'object')
                OR (status = 'failed' AND finished_at IS NOT NULL AND error_code IS NOT NULL
                    AND error_code IN ('validation_failed', 'validation_interrupted') AND report IS NULL)
            )
        );
        CREATE INDEX validation_runs_retention ON validation_runs (retain_until, run_id);
        CREATE INDEX validation_runs_unfinished ON validation_runs (started_at, run_id) WHERE status = 'running';
        REVOKE ALL ON TABLE validation_runs FROM PUBLIC;
    """)
    op.execute("""
        DO $migration$
        DECLARE
            namespace name := current_schema();
            signature text;
        BEGIN
            EXECUTE pg_catalog.format($ddl$
                CREATE FUNCTION %1$I.validation_run_begin(
                    p_run uuid, p_org uuid, p_project uuid, p_owner text, p_profile uuid, p_revision bigint,
                    p_fingerprint text, p_request jsonb, p_pins jsonb, p_days integer
                ) RETURNS void LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
                AS $function$
                    INSERT INTO %1$I.validation_runs (
                        run_id, organization_id, project_id, owner_subject, profile_id, profile_revision,
                        fingerprint, request, pins, retain_until
                    )
                    SELECT p_run, p_org, p_project, p_owner, p_profile, p_revision, p_fingerprint, p_request, p_pins,
                           statement_timestamp() + make_interval(days => p_days)
                    WHERE p_days BETWEEN 1 AND 3650
                      AND %1$I.reference_project_matches_organization(p_project, p_org)
                    ON CONFLICT (run_id) DO NOTHING;
                $function$
            $ddl$, namespace);
            EXECUTE pg_catalog.format($ddl$
                CREATE FUNCTION %1$I.validation_run_read(p_run uuid, p_org uuid, p_owner text)
                RETURNS TABLE (
                    status text, storage_version smallint, project_id uuid, fingerprint text,
                    request_json text, report_json text
                ) LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
                AS $function$
                    SELECT r.status, r.storage_version, r.project_id, r.fingerprint,
                           r.request::text, CASE WHEN r.finished_at + interval '900 seconds' > statement_timestamp()
                                                 THEN r.report::text END
                    FROM %1$I.validation_runs r
                    WHERE r.run_id = p_run AND r.organization_id = p_org AND r.owner_subject = p_owner
                      AND r.retain_until > statement_timestamp();
                $function$
            $ddl$, namespace);
            EXECUTE pg_catalog.format($ddl$
                CREATE FUNCTION %1$I.validation_run_finish(
                    p_run uuid, p_org uuid, p_project uuid, p_owner text, p_fingerprint text, p_report text
                ) RETURNS boolean LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
                AS $function$
                    WITH finished AS (
                        UPDATE %1$I.validation_runs r
                        SET status = CASE WHEN p_report IS NULL THEN 'failed' ELSE 'completed' END,
                            finished_at = statement_timestamp(),
                            error_code = CASE WHEN p_report IS NULL THEN 'validation_failed' END,
                            report = p_report::jsonb
                        WHERE r.run_id = p_run AND r.organization_id = p_org AND r.project_id = p_project
                          AND r.owner_subject = p_owner AND r.fingerprint = p_fingerprint
                          AND r.status = 'running' AND r.retain_until > statement_timestamp()
                          AND (p_report IS NULL OR (
                              octet_length(p_report) <= 524288
                              AND r.started_at + interval '1 hour' > statement_timestamp()
                          ))
                        RETURNING 1
                    )
                    SELECT EXISTS (SELECT 1 FROM finished);
                $function$
            $ddl$, namespace);
            EXECUTE pg_catalog.format($ddl$
                CREATE FUNCTION %1$I.validation_run_cleanup(p_limit integer)
                RETURNS TABLE (interrupted bigint, deleted bigint)
                LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
                AS $function$
                    WITH expired AS (
                        SELECT r.run_id FROM %1$I.validation_runs r
                        WHERE r.retain_until <= statement_timestamp()
                        ORDER BY r.retain_until, r.run_id
                        LIMIT greatest(0, least(coalesce(p_limit, 0), 1000))
                        FOR UPDATE SKIP LOCKED
                    ), deleted_rows AS (
                        DELETE FROM %1$I.validation_runs r USING expired e WHERE r.run_id = e.run_id RETURNING 1
                    ), abandoned AS (
                        SELECT r.run_id FROM %1$I.validation_runs r
                        WHERE r.status = 'running' AND r.started_at <= statement_timestamp() - interval '1 hour'
                          AND r.retain_until > statement_timestamp()
                        ORDER BY r.started_at, r.run_id
                        LIMIT greatest(0, least(coalesce(p_limit, 0), 1000))
                            - (SELECT count(*) FROM deleted_rows)
                        FOR UPDATE SKIP LOCKED
                    ), failed_rows AS (
                        UPDATE %1$I.validation_runs r
                        SET status = 'failed', finished_at = statement_timestamp(), error_code = 'validation_interrupted'
                        FROM abandoned a WHERE r.run_id = a.run_id RETURNING 1
                    )
                    SELECT (SELECT count(*) FROM failed_rows), (SELECT count(*) FROM deleted_rows);
                $function$
            $ddl$, namespace);

            FOREACH signature IN ARRAY ARRAY[
                'validation_run_begin(uuid,uuid,uuid,text,uuid,bigint,text,jsonb,jsonb,integer)',
                'validation_run_read(uuid,uuid,text)',
                'validation_run_finish(uuid,uuid,uuid,text,text,text)'
            ] LOOP
                EXECUTE pg_catalog.format('REVOKE ALL ON FUNCTION %I.%s FROM PUBLIC', namespace, signature);
                IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'c1_runtime') THEN
                    EXECUTE pg_catalog.format('GRANT EXECUTE ON FUNCTION %I.%s TO c1_runtime', namespace, signature);
                END IF;
            END LOOP;
            EXECUTE pg_catalog.format('REVOKE ALL ON FUNCTION %I.validation_run_cleanup(integer) FROM PUBLIC',
                                      namespace);
            IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'c1_runtime') THEN
                EXECUTE pg_catalog.format('REVOKE ALL ON %I.validation_runs FROM c1_runtime', namespace);
                EXECUTE pg_catalog.format('REVOKE ALL ON FUNCTION %I.validation_run_cleanup(integer) FROM c1_runtime',
                                          namespace);
            END IF;
        END;
        $migration$
    """)


def downgrade():
    op.execute("""
        DROP FUNCTION validation_run_cleanup(integer);
        DROP FUNCTION validation_run_finish(uuid,uuid,uuid,text,text,text);
        DROP FUNCTION validation_run_read(uuid,uuid,text);
        DROP FUNCTION validation_run_begin(uuid,uuid,uuid,text,uuid,bigint,text,jsonb,jsonb,integer);
        DROP TABLE validation_runs;
    """)
