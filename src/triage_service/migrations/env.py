"""Alembic's entry point: connects to the database and runs the migration scripts."""

from alembic import context
from sqlalchemy import create_engine, pool

from triage_service.config import get_settings
from triage_service.models import Base

# Autogenerate compares the database with these models to work out a migration.
target_metadata = Base.metadata


def run_migrations() -> None:
    # The URL comes from the same settings the service uses, so migrations can never
    # be pointed at a different database from the one the service reads.
    # NullPool: a migration is one short run, so there is nothing to pool.
    engine = create_engine(get_settings().sqlalchemy_url, poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        # One transaction for the whole upgrade: on Postgres a failed migration
        # rolls back completely instead of leaving a half-changed schema.
        with context.begin_transaction():
            context.run_migrations()


run_migrations()
