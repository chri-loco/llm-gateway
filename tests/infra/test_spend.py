import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from redis.asyncio import Redis

from app.config import Settings
from app.domain.usage import UsageRecord
from app.infra import spend
from app.infra.spend import RedisSpendStore, record_cost, spend_key


def _record(cost="0.01", verifier=None, tenant="t", month=12):
    return UsageRecord(
        request_id=uuid.uuid4().hex,
        created_at=datetime(2026, month, 10, tzinfo=UTC),
        tenant=tenant,
        feature="f",
        prompt_version=None,
        provider="groq",
        model="m",
        status_code=200,
        prompt_tokens=1,
        completion_tokens=1,
        cost_usd=None if cost is None else Decimal(cost),
        latency_ms=1,
        verifier_cost_usd=None if verifier is None else Decimal(verifier),
    )


class FakeRedis:
    def __init__(self):
        self.data = {}

    async def get(self, key):
        value = self.data.get(key)
        return None if value is None else value.encode()

    async def set(self, key, value, nx, ex):
        assert nx and ex == spend.SPEND_TTL_S
        if key in self.data:
            return None
        self.data[key] = value
        return True

    def register_script(self, source):
        async def incr_if_exists(keys, args):
            if keys[0] not in self.data:
                return None
            self.data[keys[0]] = str(Decimal(self.data[keys[0]]) + Decimal(args[0]))
            return self.data[keys[0]]

        return incr_if_exists


def test_record_cost_and_key():
    assert record_cost(_record("0.01", "0.002")) == Decimal("0.012")
    assert record_cost(_record(None)) == 0
    assert spend_key("t", "2026-12") == "llmgw:spend:t:2026-12"


async def test_missing_counter_is_rebuilt_from_ledger_once():
    calls = []

    async def ledger(tenant, start, end):
        calls.append((tenant, start, end))
        return Decimal("1.5")

    store = RedisSpendStore(FakeRedis(), ledger)

    assert await store.spent("t", "2026-12") == Decimal("1.5")
    assert await store.spent("t", "2026-12") == Decimal("1.5")
    assert calls == [("t", datetime(2026, 12, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC))]


async def test_record_increments_only_existing_counters():
    redis = FakeRedis()
    store = RedisSpendStore(redis)

    await store.record(_record("0.5"))  # no counter yet: the ledger will have it
    assert redis.data == {}

    assert await store.spent("t", "2026-12") == 0  # no ledger: starts at zero
    await store.record(_record("0.5", "0.25"))
    await store.record(_record(None))  # unknown price: nothing to add
    await store.record(_record("0.5", month=11))  # other period
    assert await store.spent("t", "2026-12") == Decimal("0.75")
    assert "llmgw:spend:t:2026-11" not in redis.data


async def test_record_many_increments_once_per_counter():
    redis = FakeRedis()
    calls = []
    store = RedisSpendStore(redis)
    incr = store._incr

    async def counting_incr(keys, args):
        calls.append(keys[0])
        return await incr(keys=keys, args=args)

    store._incr = counting_incr
    assert await store.spent("t", "2026-12") == 0
    assert await store.spent("u", "2026-12") == 0

    await store.record_many(
        [_record("0.5"), _record("0.25", "0.25"), _record(None), _record("1", tenant="u")]
    )

    assert sorted(calls) == ["llmgw:spend:t:2026-12", "llmgw:spend:u:2026-12"]
    assert await store.spent("t", "2026-12") == Decimal("1")
    assert await store.spent("u", "2026-12") == Decimal("1")


async def test_lost_set_race_rereads():
    redis = FakeRedis()

    async def ledger(tenant, start, end):
        redis.data[spend_key(tenant, "2026-12")] = "2"  # another instance won the race
        return Decimal("1")

    assert await RedisSpendStore(redis, ledger).spent("t", "2026-12") == Decimal("2")


@pytest.mark.integration
async def test_counter_on_real_redis(monkeypatch):
    settings = Settings()
    client = Redis(
        host=settings.redis_host,
        port=settings.redis_port,
        password=settings.redis_password.get_secret_value() or None,
    )
    prefix = f"test:{uuid.uuid4().hex[:8]}:spend:"
    monkeypatch.setattr(spend, "SPEND_PREFIX", prefix)

    async def ledger(tenant, start, end):
        return Decimal("0.1")

    store = RedisSpendStore(client, ledger)
    try:
        await store.record(_record("0.2"))
        assert await store.spent("t", "2026-12") == Decimal("0.1")
        await store.record(_record("0.2", "0.0001"))
        assert await store.spent("t", "2026-12") == Decimal("0.3001")
        assert 0 < await client.ttl(f"{prefix}t:2026-12") <= spend.SPEND_TTL_S
    finally:
        async for key in client.scan_iter(match=f"{prefix}*"):
            await client.delete(key)
        await client.aclose()


def test_record_cost_includes_cascade_escalation():
    record = _record("0.01", "0.002").model_copy(update={"escalation_cost_usd": Decimal("0.003")})

    assert record_cost(record) == Decimal("0.015")
