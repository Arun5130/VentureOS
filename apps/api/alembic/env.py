"""Run migrations using the dedicated migration connection."""
import os

from alembic import context
from sqlalchemy import create_engine, pool


def run_migrations() -> None:
    url = os.environ["DATABASE_URL"]
    if context.is_offline_mode():
        context.configure(url=url, dialect_opts={"paramstyle": "named"})
        with context.begin_transaction():
            context.run_migrations()
        return

    engine = create_engine(url, poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


run_migrations()
