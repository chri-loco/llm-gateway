"""Usage ledger in SQL: one row per gateway request."""

from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from app.domain.usage import UsageRecord
from app.infra.db import usage_records


class SqlUsageRepository:
    """``UsageSink`` that inserts records into the ``usage_records`` table."""

    def __init__(self, engine: AsyncEngine) -> None:
        """Bind the repository to an engine.

        Args:
            engine: Async SQLAlchemy engine (Postgres in production, SQLite in unit tests).
        """
        self._engine = engine

    async def record(self, record: UsageRecord) -> None:
        """Insert one record in its own transaction.

        Args:
            record: The usage record to store.
        """
        async with self._engine.begin() as conn:
            await conn.execute(insert(usage_records).values(**record.model_dump()))
