"""Usage ledger in SQL: one row per gateway request."""

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal

from sqlalchemy import func, insert, select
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

    async def record_many(self, records: Sequence[UsageRecord]) -> None:
        """Insert several records with one multi-row statement, in one transaction.

        Args:
            records: The records to store.
        """
        if not records:
            return
        async with self._engine.begin() as conn:
            await conn.execute(insert(usage_records), [r.model_dump() for r in records])

    async def tenant_spend(self, tenant: str, start: datetime, end: datetime) -> Decimal:
        """Total list-price spend of a tenant in ``[start, end)``: answers, verifier, escalations.

        This is the source of truth the budget counter is rebuilt from.

        Args:
            tenant: Tenant name.
            start: Inclusive start.
            end: Exclusive end.

        Returns:
            The sum; zero when there is no row.
        """
        cost = (
            func.coalesce(usage_records.c.cost_usd, 0)
            + func.coalesce(usage_records.c.verifier_cost_usd, 0)
            + func.coalesce(usage_records.c.escalation_cost_usd, 0)
        )
        query = select(func.coalesce(func.sum(cost), 0)).where(
            usage_records.c.tenant == tenant,
            usage_records.c.created_at >= start,
            usage_records.c.created_at < end,
        )
        async with self._engine.connect() as conn:
            total = (await conn.execute(query)).scalar_one()
        return Decimal(str(total))
