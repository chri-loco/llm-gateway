import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from app.config import Settings
from app.domain.usage import UsageRecord
from app.infra.db import create_engine, metadata, usage_records
from app.infra.usage_repository import SqlUsageRepository


def _record(request_id="r1"):
    return UsageRecord(
        request_id=request_id,
        created_at=datetime(2026, 12, 10, 12, 0, tzinfo=UTC),
        tenant="team-a",
        feature="search",
        prompt_version="v3",
        provider="groq",
        model="openai/gpt-oss-20b",
        status_code=200,
        prompt_tokens=100,
        completion_tokens=20,
        cost_usd=Decimal("0.0000242"),
        latency_ms=123.4,
    )


@pytest.fixture
async def sqlite_engine(tmp_path):
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path / 'ledger.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)
    yield engine
    await engine.dispose()


async def test_record_inserts_one_row_with_all_fields(sqlite_engine):
    await SqlUsageRepository(sqlite_engine).record(_record())

    async with sqlite_engine.connect() as conn:
        rows = (await conn.execute(select(usage_records))).mappings().all()
    assert len(rows) == 1
    row = rows[0]
    assert row["tenant"] == "team-a"
    assert row["prompt_tokens"] == 100
    assert row["cost_usd"] == Decimal("0.0000242")
    assert row["cache_status"] == "bypass"


async def test_duplicate_request_id_is_rejected(sqlite_engine):
    repo = SqlUsageRepository(sqlite_engine)
    await repo.record(_record("dup"))

    with pytest.raises(IntegrityError):
        await repo.record(_record("dup"))


@pytest.mark.integration
async def test_record_on_real_postgres():
    engine = create_engine(Settings().database_url)
    request_id = f"it-{uuid.uuid4().hex}"
    try:
        async with engine.begin() as conn:
            await conn.run_sync(metadata.create_all)
        await SqlUsageRepository(engine).record(_record(request_id))
        same_id = usage_records.c.request_id == request_id
        async with engine.begin() as conn:
            result = await conn.execute(select(usage_records.c.cost_usd).where(same_id))
            cost = result.scalar_one()
            await conn.execute(delete(usage_records).where(same_id))
        assert cost == Decimal("0.0000242")
    finally:
        await engine.dispose()
