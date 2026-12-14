"""Registry database setup without importing the driver until C1 is enabled."""

from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError
from sqlalchemy.orm import sessionmaker


MIGRATOR_ROLE = "c1_migrator"
RUNTIME_ROLE = "c1_runtime"
IDENTITY_OVERRIDES = {"user", "role", "dbname", "service", "servicefile", "options"}
RETRIEVAL_TABLES = ("reference_retrieval_policy", "reference_retrieval_acl", "reference_policy_projects")
POLICY_WRITE_FUNCTION = (
    "reference_replace_policy(uuid, uuid, text, text, timestamptz, timestamptz, boolean, text[], bigint)"
)
MANIFEST_WRITE_FUNCTION = "reference_publish_manifest(uuid, text, text, bigint, jsonb)"
MANIFEST_READ_FUNCTION = "reference_read_comparison_manifest(uuid, text, text, text, text, uuid)"
PROJECT_ORGANIZATION_FUNCTION = "reference_project_matches_organization(uuid, uuid)"
VALIDATION_RUN_FUNCTIONS = (
    "validation_run_begin(uuid,uuid,uuid,text,uuid,bigint,text,jsonb,jsonb,integer)",
    "validation_run_read(uuid,uuid,text)",
    "validation_run_finish(uuid,uuid,uuid,text,text,text)",
)
VALIDATION_RUN_CLEANUP = "validation_run_cleanup(integer)"
PROFILE_WRITE_FUNCTION = "reference_change_profile(text, uuid, uuid, text, text, bigint, uuid, jsonb)"
PROFILE_TABLES = ("reference_project_organizations", "reference_profile_events")
MANIFEST_VIEW = "reference_comparison_requirements"
MANIFEST_TABLES = (
    "reference_comparison_manifests", "reference_comparison_revisions",
    "reference_comparison_items", "reference_comparison_versions",
)
TABLES = (
    "reference_documents", "reference_versions", "reference_extractions", "reference_parameters",
    "reference_evidence", "reference_lifecycle_events", "reference_schema_revision", *RETRIEVAL_TABLES,
)


def postgres_url(value: str, *, role: str | None = None) -> URL:
    try:
        url = make_url(value)
    except (ArgumentError, ValueError):
        raise ValueError("Invalid reference database URL.") from None
    if url.drivername != "postgresql+psycopg" or not url.database:
        raise ValueError("Reference registry requires a postgresql+psycopg DSN with a database.")
    if role and (url.username != role or IDENTITY_OVERRIDES & url.query.keys()):
        raise ValueError(f"Reference registry requires the {role} database role.")
    return url


def create_registry_engine(value: str, *, role: str | None = None):
    return create_engine(postgres_url(value, role=role), pool_pre_ping=True, hide_parameters=True)


def registry_sessions(engine):
    return sessionmaker(engine, expire_on_commit=False)


def verify_migrator(conn) -> None:
    if conn.scalar(text("SELECT current_user = :role AND session_user = current_user"), {"role": MIGRATOR_ROLE}) is not True:
        raise RuntimeError("Reference registry requires a dedicated migrator connection.")


def verify_runtime_role(engine) -> None:
    """Refuse an elevated or unprovisioned runtime connection."""
    try:
        with engine.connect() as conn:
            allowed = conn.scalar(text("""
                SELECT current_user = :role AND session_user = current_user
                    AND NOT (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication
                        OR r.rolbypassrls OR r.rolinherit)
                    AND NOT EXISTS (SELECT 1 FROM pg_auth_members WHERE member = r.oid)
                    AND current_setting('session_replication_role') = 'origin'
                    AND NOT has_parameter_privilege('session_replication_role', 'SET,ALTER SYSTEM')
                    AND NOT has_database_privilege(current_database(), 'CREATE,TEMP')
                    AND NOT has_function_privilege(to_regprocedure(:policy_write_function), 'EXECUTE')
                    AND NOT coalesce(has_function_privilege(to_regprocedure(:manifest_write_function), 'EXECUTE'), false)
                    AND NOT coalesce(has_function_privilege(to_regprocedure(:profile_write_function), 'EXECUTE'), false)
                    AND coalesce(has_function_privilege(to_regprocedure(:manifest_read_function), 'EXECUTE'), false)
                    AND coalesce(has_function_privilege(to_regprocedure(:project_organization_function), 'EXECUTE'), false)
                    AND NOT coalesce(has_function_privilege(to_regprocedure(:validation_cleanup), 'EXECUTE'), false)
                    AND NOT EXISTS (
                        SELECT 1 FROM unnest(CAST(:validation_functions AS text[])) AS f(signature)
                        LEFT JOIN pg_proc p ON p.oid = to_regprocedure(f.signature)
                        LEFT JOIN pg_roles owner ON owner.oid = p.proowner
                        WHERE NOT coalesce(p.prosecdef AND owner.rolname = :migrator
                                           AND has_function_privilege(p.oid, 'EXECUTE'), false)
                    )
                    AND EXISTS (
                        SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                        JOIN pg_roles owner ON owner.oid = c.relowner
                        WHERE n.nspname = 'public' AND c.relname = 'validation_runs' AND owner.rolname = :migrator
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE n.nspname = 'public' AND CAST(c.relname AS text) = ANY(:manifest_relations)
                        AND (c.relowner = r.oid OR has_table_privilege(c.oid, 'DELETE,TRUNCATE,TRIGGER')
                             OR has_any_column_privilege(c.oid, 'INSERT,UPDATE')
                             OR has_any_column_privilege(c.oid, 'SELECT,REFERENCES'))
                    )
                    AND NOT EXISTS (SELECT 1 FROM pg_namespace WHERE has_schema_privilege(oid, 'CREATE'))
                    AND EXISTS (
                        SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                        JOIN pg_roles owner ON owner.oid = p.proowner
                        WHERE n.nspname = 'public' AND p.proname = 'reference_version_guard'
                            AND p.prosecdef AND owner.rolname = :migrator AND n.nspowner = owner.oid
                    )
                    AND (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE n.nspname = 'public' AND CAST(c.relname AS text) = ANY(:tables)) = :table_count
                    AND NOT EXISTS (
                        SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE n.nspname = 'public' AND CAST(c.relname AS text) = ANY(:tables)
                        AND (c.relowner = r.oid OR has_table_privilege(c.oid, 'TRUNCATE,TRIGGER')
                            OR (c.relname <> 'reference_schema_revision' AND NOT has_table_privilege(c.oid, 'SELECT'))
                            OR (CAST(c.relname AS text) = ANY(:no_insert_tables)
                                AND has_any_column_privilege(c.oid, 'INSERT'))
                            OR (c.relname NOT IN ('reference_documents', 'reference_versions')
                                AND (has_any_column_privilege(c.oid, 'UPDATE') OR has_table_privilege(c.oid, 'DELETE'))))
                    )
                FROM pg_roles r WHERE r.rolname = current_user
            """), {"role": RUNTIME_ROLE, "migrator": MIGRATOR_ROLE, "tables": list(TABLES),
                   "table_count": len(TABLES), "policy_write_function": f"public.{POLICY_WRITE_FUNCTION}",
                   "manifest_write_function": f"public.{MANIFEST_WRITE_FUNCTION}",
                   "manifest_read_function": f"public.{MANIFEST_READ_FUNCTION}",
                   "project_organization_function": f"public.{PROJECT_ORGANIZATION_FUNCTION}",
                   "validation_functions": [f"public.{signature}" for signature in VALIDATION_RUN_FUNCTIONS],
                   "validation_cleanup": f"public.{VALIDATION_RUN_CLEANUP}",
                   "manifest_relations": [*MANIFEST_TABLES, *PROFILE_TABLES, MANIFEST_VIEW,
                                          "reference_policy_operators", "validation_runs"],
                   "profile_write_function": f"public.{PROFILE_WRITE_FUNCTION}",
                   "no_insert_tables": ["reference_lifecycle_events", "reference_schema_revision", *RETRIEVAL_TABLES]})
    except SQLAlchemyError:
        raise RuntimeError("Reference registry runtime validation failed.") from None
    if not allowed:
        raise RuntimeError("Reference registry requires a migrated database and a restricted runtime role.")
