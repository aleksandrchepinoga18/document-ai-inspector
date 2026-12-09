from alembic import context
from sqlalchemy.exc import SQLAlchemyError

from backend.core.config import get_settings
from backend.references.database import MIGRATOR_ROLE, create_registry_engine, postgres_url, verify_migrator


def migrate(connection):
    context.configure(connection=connection, version_table="reference_schema_revision",
                      version_table_schema=context.config.attributes.get("version_table_schema"))
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    dsn = get_settings().reference_database_url.get_secret_value()
    context.configure(url=postgres_url(dsn), literal_binds=True, version_table="reference_schema_revision")
    with context.begin_transaction():
        context.run_migrations()
elif "connection" in context.config.attributes:
    migrate(context.config.attributes["connection"])
else:
    dsn = get_settings().reference_database_url.get_secret_value()
    engine = create_registry_engine(dsn, role=MIGRATOR_ROLE)
    try:
        with engine.begin() as connection:
            verify_migrator(connection)
            migrate(connection)
    except SQLAlchemyError:
        raise RuntimeError("Reference registry migration failed.") from None
    finally:
        engine.dispose()
