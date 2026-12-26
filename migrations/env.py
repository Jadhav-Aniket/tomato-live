import asyncio

from alembic import context
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.config import get_settings


def run(connection):
    context.configure(connection=connection, transactional_ddl=True)
    with context.begin_transaction():
        # Two containers may boot at once; only one may migrate.
        connection.execute(text("SELECT pg_advisory_xact_lock(727274)"))
        context.run_migrations()


async def main():
    url = get_settings().database_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    engine = create_async_engine(url)
    async with engine.connect() as connection:
        await connection.run_sync(run)
        await connection.commit()
    await engine.dispose()


asyncio.run(main())
