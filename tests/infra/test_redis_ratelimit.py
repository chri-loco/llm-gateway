import uuid

import pytest
from redis.asyncio import Redis

from app.config import Settings
from app.infra import redis_ratelimit
from app.infra.redis_ratelimit import RedisRateLimiter, parse_reply


def test_parse_reply():
    ok = parse_reply([1, 4, b"0"], 5)
    refused = parse_reply([0, 0, "0.75"], 60)

    assert (ok.allowed, ok.limit, ok.remaining, ok.retry_after_s) == (True, 5, 4, 0.0)
    assert (refused.allowed, refused.retry_after_s) == (False, 0.75)
    assert parse_reply([0, -1, "-0"], 1).remaining == 0


class FakeRedis:
    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    def register_script(self, source):
        assert "TIME" in source

        async def script(keys, args):
            self.calls.append((keys, args))
            return self.reply

        return script


async def test_take_uses_prefixed_key():
    redis = FakeRedis([1, 2, "0"])

    decision = await RedisRateLimiter(redis).take("7", 3)

    assert decision.allowed and decision.remaining == 2
    assert redis.calls == [(["llmgw:rl:7"], [3])]


@pytest.fixture
async def redis(monkeypatch):
    settings = Settings()
    client = Redis(
        host=settings.redis_host,
        port=settings.redis_port,
        password=settings.redis_password.get_secret_value() or None,
    )
    prefix = f"test:{uuid.uuid4().hex[:8]}:rl:"
    monkeypatch.setattr(redis_ratelimit, "RATE_PREFIX", prefix)
    yield client, prefix
    async for key in client.scan_iter(match=f"{prefix}*"):
        await client.delete(key)
    await client.aclose()


@pytest.mark.integration
async def test_bucket_on_real_redis(redis):
    client, prefix = redis
    limiter = RedisRateLimiter(client)

    decisions = [await limiter.take("k", 3) for _ in range(4)]

    assert [d.allowed for d in decisions] == [True, True, True, False]
    assert [d.remaining for d in decisions[:3]] == [2, 1, 0]
    assert 0 < decisions[3].retry_after_s <= 20
    assert decisions[3].headers()["Retry-After"] in {str(s) for s in range(1, 21)}
    assert 0 < await client.ttl(prefix + "k") <= 120
    assert (await limiter.take("other", 3)).allowed  # buckets are per key
