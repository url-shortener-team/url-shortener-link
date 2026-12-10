import os

from alembic import context
from sqlalchemy import create_engine, inspect, pool
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateSchema

SCHEMA = "links"


def run_migrations() -> None:
    dsn = os.environ.get("LINK_DATABASE_URL")
    if not dsn:
        raise SystemExit("Set LINK_DATABASE_URL before running Alembic.")
    url = make_url(dsn)
    if url.drivername != "postgresql+psycopg":
        raise SystemExit("LINK_DATABASE_URL must use postgresql+psycopg.")

    if context.is_offline_mode():
        context.configure(url=url, version_table_schema=SCHEMA, literal_binds=True)
        with context.begin_transaction():
            context.execute(CreateSchema(SCHEMA, if_not_exists=True))
            context.run_migrations()
        return

    engine = create_engine(url, poolclass=pool.NullPool)
    try:
        with engine.begin() as connection:
            if not inspect(connection).has_schema(SCHEMA):
                connection.execute(CreateSchema(SCHEMA))
            context.configure(connection=connection, version_table_schema=SCHEMA)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


run_migrations()
