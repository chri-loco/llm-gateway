from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.domain.access import (
    ApiKey,
    AuthUnavailable,
    BudgetExceeded,
    InvalidKey,
    RateLimited,
    Tenant,
    hash_key,
)
from app.domain.ratelimit import RateDecision
from app.services.access import AccessService

NOW = datetime(2026, 12, 10, tzinfo=UTC)


class FakeKeys:
    def __init__(self):
        self.keys = {}  # hash -> ApiKey
        self.tenants = {}
        self.lookups = 0
        self.fail = False

    async def find_key(self, key_hash):
        self.lookups += 1
        if self.fail:
            raise ConnectionError("db down")
        key = self.keys.get(key_hash)
        return None if key is None else (key, self.tenants[key.tenant])

    async def create_key(self, tenant, name, prefix, key_hash, rpm_limit, created_at):
        self.tenants.setdefault(tenant, Tenant(name=tenant))
        key = ApiKey(
            id=len(self.keys) + 1,
            tenant=tenant,
            name=name,
            prefix=prefix,
            rpm_limit=rpm_limit,
            created_at=created_at,
        )
        self.keys[key_hash] = key
        return key

    async def list_keys(self, tenant):
        keys = [k for k in self.keys.values() if tenant is None or k.tenant == tenant]
        return sorted(keys, key=lambda k: -k.id)

    async def revoke_key(self, key_id, revoked_at):
        for h, k in self.keys.items():
            if k.id == key_id:
                self.keys[h] = k.model_copy(update={"revoked_at": k.revoked_at or revoked_at})
                return self.keys[h]
        return None

    async def get_tenant(self, name):
        return self.tenants.get(name)

    async def set_budget(self, tenant, monthly_budget_usd):
        self.tenants[tenant] = Tenant(name=tenant, monthly_budget_usd=monthly_budget_usd)
        return self.tenants[tenant]


class FakeLimiter:
    def __init__(self, allowed=True, error=None):
        self.allowed = allowed
        self.error = error
        self.calls = []

    async def take(self, key, rpm):
        self.calls.append((key, rpm))
        if self.error:
            raise self.error
        if self.allowed:
            return RateDecision(allowed=True, limit=rpm, remaining=rpm - 1)
        return RateDecision(allowed=False, limit=rpm, remaining=0, retry_after_s=1.5)


class FakeSpend:
    def __init__(self, spent="0", error=None):
        self.value = Decimal(spent)
        self.error = error
        self.calls = []

    async def spent(self, tenant, period):
        self.calls.append((tenant, period))
        if self.error:
            raise self.error
        return self.value


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def _service(keys=None, limiter=None, spend=None, mono=None, **kw):
    tokens = iter(f"tok{i}" for i in range(100))
    return AccessService(
        keys or FakeKeys(),
        clock=lambda: NOW,
        limiter=limiter,
        spend=spend,
        monotonic=mono or Clock(),
        random_token=lambda: next(tokens),
        **kw,
    )


async def test_create_key_returns_plaintext_once_and_stores_only_hash():
    keys = FakeKeys()
    service = _service(keys)

    issued = await service.create_key("team-a", "search", rpm_limit=10)

    assert issued.key == "llmgw_tok0"
    assert issued.api_key.prefix == "llmgw_tok0"
    assert list(keys.keys) == [hash_key("llmgw_tok0")]
    assert issued.api_key.created_at == NOW
    assert await service.list_keys("team-a") == [issued.api_key]
    assert await service.list_keys("other") == []


async def test_authorize_returns_principal_and_rate_headers():
    keys, limiter = FakeKeys(), FakeLimiter()
    service = _service(keys, limiter=limiter, default_rpm=60)
    issued = await service.create_key("team-a", "search")

    grant = await service.authorize(issued.key)

    assert grant.principal.tenant == "team-a"
    assert grant.principal.key_id == issued.api_key.id
    assert grant.principal.rpm_limit == 60
    assert grant.headers["x-ratelimit-remaining-requests"] == "59"
    assert limiter.calls == [("1", 60)]


@pytest.mark.parametrize("raw", [None, "", "llmgw_nope"])
async def test_missing_or_unknown_key_is_401(raw):
    with pytest.raises(InvalidKey) as err:
        await _service().authorize(raw)

    assert err.value.status_code == 401


async def test_revoked_key_is_refused_immediately_on_this_instance():
    service = _service()
    issued = await service.create_key("t", "k")
    await service.authorize(issued.key)

    revoked = await service.revoke_key(issued.api_key.id)

    assert revoked.revoked_at == NOW
    with pytest.raises(InvalidKey):
        await service.authorize(issued.key)
    assert await service.revoke_key(999) is None


async def test_lookups_are_cached_until_ttl_including_unknown_keys():
    keys, mono = FakeKeys(), Clock()
    service = _service(keys, mono=mono, cache_ttl_s=30)
    issued = await service.create_key("t", "k")

    await service.authorize(issued.key)
    await service.authorize(issued.key)
    for _ in range(3):
        with pytest.raises(InvalidKey):
            await service.authorize("llmgw_bad")
    assert keys.lookups == 2

    mono.t = 31
    await service.authorize(issued.key)
    assert keys.lookups == 3


async def test_cache_is_capped():
    keys = FakeKeys()
    service = _service(keys, max_cached=2)
    for raw in ["a", "b", "c", "a"]:
        with pytest.raises(InvalidKey):
            await service.authorize(raw)

    assert keys.lookups == 4  # "a" was evicted when the cache was cleared at "c"


async def test_key_store_outage_uses_stale_entry_else_503():
    keys, mono = FakeKeys(), Clock()
    service = _service(keys, mono=mono)
    issued = await service.create_key("t", "k")
    await service.authorize(issued.key)
    keys.fail = True
    mono.t = 1000

    grant = await service.authorize(issued.key)
    assert grant.principal.tenant == "t"

    with pytest.raises(AuthUnavailable):
        await service.authorize("llmgw_never_seen")


async def test_rate_limited_is_429_with_retry_after():
    service = _service(limiter=FakeLimiter(allowed=False))
    issued = await service.create_key("t", "k", rpm_limit=5)

    with pytest.raises(RateLimited) as err:
        await service.authorize(issued.key)

    assert err.value.headers["Retry-After"] == "2"
    assert err.value.headers["x-ratelimit-limit-requests"] == "5"


async def test_limiter_failure_fails_open(caplog):
    service = _service(limiter=FakeLimiter(error=ConnectionError("redis down")))
    issued = await service.create_key("t", "k")

    grant = await service.authorize(issued.key)

    assert grant.headers == {}
    assert "rate limiter failed" in caplog.text


async def test_budget_enforced_per_month():
    keys, spend = FakeKeys(), FakeSpend("9.99")
    service = _service(keys, spend=spend)
    issued = await service.create_key("t", "k")

    await service.authorize(issued.key)  # no budget: spend not even read
    assert spend.calls == []

    await service.set_budget("t", Decimal("10"))
    await service.authorize(issued.key)  # cache evicted: new budget applies at once
    assert spend.calls == [("t", "2026-12")]

    spend.value = Decimal("10")
    with pytest.raises(BudgetExceeded) as err:
        await service.authorize(issued.key)
    assert err.value.status_code == 429


async def test_spend_failure_fails_open(caplog):
    keys = FakeKeys()
    service = _service(keys, spend=FakeSpend(error=ConnectionError("x")))
    issued = await service.create_key("t", "k")
    await service.set_budget("t", Decimal("0"))

    await service.authorize(issued.key)

    assert "spend store failed" in caplog.text


async def test_tenant_status():
    keys = FakeKeys()
    service = _service(keys, spend=FakeSpend("1.5"))
    await service.set_budget("t", Decimal("10"))

    status = await service.tenant_status("t")

    assert status.tenant.monthly_budget_usd == Decimal("10")
    assert (status.period, status.spent_usd) == ("2026-12", Decimal("1.5"))
    assert await service.tenant_status("nope") is None
    assert (await _service(keys).tenant_status("t")).spent_usd is None
    failing = _service(keys, spend=FakeSpend(error=ConnectionError("x")))
    assert (await failing.tenant_status("t")).spent_usd is None


def test_default_random_token_is_long():
    service = AccessService(FakeKeys(), clock=lambda: NOW)

    assert len(service._random_token()) >= 43


class Events:
    def __init__(self):
        self.denied_calls = []

    def denied(self, code, tenant):
        self.denied_calls.append((code, tenant))


async def test_refusals_are_reported_to_events():
    events = Events()
    service = _service(limiter=FakeLimiter(allowed=False), events=events)
    issued = await service.create_key("t", "k")

    with pytest.raises(InvalidKey):
        await service.authorize("llmgw_bad")
    with pytest.raises(RateLimited):
        await service.authorize(issued.key)

    assert events.denied_calls == [("invalid_api_key", None), ("rate_limit_exceeded", "t")]
