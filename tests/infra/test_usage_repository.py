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


def _record(request_id="r1", tenant="team-a", day=10, **extra):
    extra = {"cost_usd": Decimal("0.0000242")} | extra
    return UsageRecord(
        request_id=request_id,
        created_at=datetime(2026, 12, day, 12, 0, tzinfo=UTC),
        tenant=tenant,
        feature="search",
        prompt_version="v3",
        provider="groq",
        model="openai/gpt-oss-20b",
        status_code=200,
        prompt_tokens=100,
        completion_tokens=20,
        latency_ms=123.4,
        **extra,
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


async def test_record_many_inserts_all_rows_in_one_call(sqlite_engine):
    repo = SqlUsageRepository(sqlite_engine)

    await repo.record_many([])  # nothing to do, no statement
    await repo.record_many([_record("a"), _record("b", tenant="team-b")])

    async with sqlite_engine.connect() as conn:
        rows = (
            await conn.execute(select(usage_records.c.request_id, usage_records.c.tenant))
        ).all()
    assert sorted(rows) == [("a", "team-a"), ("b", "team-b")]


async def test_record_many_is_all_or_nothing(sqlite_engine):
    repo = SqlUsageRepository(sqlite_engine)
    await repo.record(_record("dup"))

    with pytest.raises(IntegrityError):
        await repo.record_many([_record("new"), _record("dup")])

    async with sqlite_engine.connect() as conn:
        ids = (await conn.execute(select(usage_records.c.request_id))).scalars().all()
    assert ids == ["dup"]


async def test_tenant_spend_sums_answers_and_verifier_in_range(sqlite_engine):
    repo = SqlUsageRepository(sqlite_engine)
    await repo.record(_record("a", verifier_cost_usd=Decimal("0.001")))
    await repo.record(_record("b", cost_usd=None))
    await repo.record(_record("c", tenant="other"))
    await repo.record(_record("d", day=1))
    await repo.record(_record("e", cost_usd=None, escalation_cost_usd=Decimal("0.002")))
    start = datetime(2026, 12, 5, tzinfo=UTC)
    end = datetime(2027, 1, 1, tzinfo=UTC)

    total = await repo.tenant_spend("team-a", start, end)

    assert total == Decimal("0.0030242")
    assert await repo.tenant_spend("nobody", start, end) == 0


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
        start = datetime(2026, 12, 1, tzinfo=UTC)
        end = datetime(2027, 1, 1, tzinfo=UTC)
        spent = await SqlUsageRepository(engine).tenant_spend("team-a", start, end)
        async with engine.begin() as conn:
            await conn.execute(delete(usage_records).where(same_id))
        assert cost == Decimal("0.0000242")
        assert spent >= cost
    finally:
        await engine.dispose()
