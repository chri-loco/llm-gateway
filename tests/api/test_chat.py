from datetime import UTC, datetime
from decimal import Decimal

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api import chat
from app.api.chat import cache_headers
from app.api.deps import get_chat_service, get_usage_sinks
from app.api.errors import register_error_handlers
from app.domain.cache import CacheHit
from app.domain.chat import ProviderReply, TokenUsage
from app.domain.pricing import ModelPrice
from app.services.chat import ChatService

BODY = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
PRICES = {"m": ModelPrice(input_per_million=Decimal("1"), output_per_million=Decimal("1"))}


class FakeProvider:
    def __init__(self, reply):
        self.reply = reply
        self.calls = 0

    @property
    def name(self):
        return "fake"

    async def complete(self, request):
        self.calls += 1
        return self.reply


class Sink:
    def __init__(self):
        self.records = []

    async def record(self, record):
        self.records.append(record)


@pytest.fixture
def make_client():
    def _make(reply, cache=None, access=None):
        provider = FakeProvider(reply)
        sink = Sink()
        app = FastAPI()
        register_error_handlers(app)
        app.include_router(chat.router)
        app.state.access_service = access
        service = ChatService(
            provider,
            clock=lambda: datetime(2026, 12, 10, tzinfo=UTC),
            prices=PRICES,
            cache=cache,
        )
        app.dependency_overrides[get_chat_service] = lambda: service
        app.dependency_overrides[get_usage_sinks] = lambda: [sink]
        client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
        return client, provider, sink

    return _make


async def test_success_returns_provider_body_and_records_usage(make_client):
    reply = ProviderReply(
        provider="fake",
        status_code=200,
        body={"id": "c1", "choices": [{"message": {"content": "hello"}}]},
        usage=TokenUsage(prompt_tokens=3, completion_tokens=2),
    )
    client, provider, sink = make_client(reply)

    async with client:
        resp = await client.post(
            "/v1/chat/completions",
            json=BODY,
            headers={
                "X-LLMGW-Tenant": "team-a",
                "X-LLMGW-Feature": "search",
                "X-LLMGW-Prompt-Version": "v3",
            },
        )

    assert resp.status_code == 200
    assert resp.json()["choices"][0]["message"]["content"] == "hello"
    request_id = resp.headers["x-request-id"]
    assert len(request_id) == 32
    [record] = sink.records
    assert record.request_id == request_id
    assert (record.tenant, record.feature, record.prompt_version) == ("team-a", "search", "v3")
    assert (record.prompt_tokens, record.completion_tokens) == (3, 2)


async def test_unknown_model_price_is_recorded_as_none(make_client):
    reply = ProviderReply(
        provider="fake", status_code=200, body={}, usage=TokenUsage(prompt_tokens=1)
    )
    client, _, sink = make_client(reply)

    async with client:
        resp = await client.post("/v1/chat/completions", json=BODY | {"model": "unpriced"})

    assert resp.status_code == 200
    assert sink.records[0].cost_usd is None


async def test_attribution_headers_have_defaults(make_client):
    client, _, sink = make_client(ProviderReply(provider="fake", status_code=200, body={}))

    async with client:
        await client.post("/v1/chat/completions", json=BODY)

    assert (sink.records[0].tenant, sink.records[0].feature) == ("anonymous", "unknown")


async def test_provider_error_status_and_body_are_passed_through_and_recorded(make_client):
    reply = ProviderReply(provider="fake", status_code=429, body={"error": {"message": "slow"}})
    client, _, sink = make_client(reply)

    async with client:
        resp = await client.post("/v1/chat/completions", json=BODY)

    assert resp.status_code == 429
    assert resp.json() == {"error": {"message": "slow"}}
    assert sink.records[0].status_code == 429


async def test_stream_true_is_rejected_without_calling_provider(make_client):
    client, provider, sink = make_client(ProviderReply(provider="fake", status_code=200, body={}))

    async with client:
        resp = await client.post("/v1/chat/completions", json=BODY | {"stream": True})

    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "stream_unsupported"
    assert provider.calls == 0
    assert sink.records == []


async def test_invalid_body_returns_openai_style_400(make_client):
    client, provider, _ = make_client(ProviderReply(provider="fake", status_code=200, body={}))

    async with client:
        resp = await client.post("/v1/chat/completions", json={"model": "m", "messages": []})

    assert resp.status_code == 400
    error = resp.json()["error"]
    assert error["type"] == "invalid_request_error"
    assert "messages" in error["message"]
    assert provider.calls == 0


class FakeCache:
    def __init__(self, hit=None):
        self.hit = hit
        self.stored = 0

    async def get_exact(self, key):
        return self.hit

    async def find_similar(self, scope, vector, min_similarity):
        return None

    async def store(self, key, scope, body, semantic):
        self.stored += 1


OK = ProviderReply(
    provider="fake", status_code=200, body={"choices": [{"message": {"content": "fresh"}}]}
)


async def test_cache_hit_is_served_without_provider_and_labelled(make_client):
    cached = {"choices": [{"message": {"content": "cached"}}], "usage": {"prompt_tokens": 4}}
    client, provider, sink = make_client(
        OK, FakeCache(CacheHit(kind="exact", body=cached, similarity=1.0))
    )

    async with client:
        resp = await client.post("/v1/chat/completions", json=BODY)

    assert resp.json() == cached
    assert resp.headers["x-llmgw-cache"] == "hit-exact"
    assert provider.calls == 0
    assert (sink.records[0].cache_status, sink.records[0].tokens_saved) == ("hit", 4)


async def test_bypass_header_skips_the_cache(make_client):
    cache = FakeCache(CacheHit(kind="exact", body={}, similarity=1.0))
    client, provider, _ = make_client(OK, cache)

    async with client:
        resp = await client.post(
            "/v1/chat/completions", json=BODY, headers={"X-LLMGW-Cache": "bypass"}
        )

    assert resp.json()["choices"][0]["message"]["content"] == "fresh"
    assert resp.headers["x-llmgw-cache"] == "bypass"
    assert (provider.calls, cache.stored) == (1, 0)


async def test_unknown_cache_header_value_is_rejected(make_client):
    client, provider, _ = make_client(OK, FakeCache())

    async with client:
        resp = await client.post(
            "/v1/chat/completions", json=BODY, headers={"X-LLMGW-Cache": "sometimes"}
        )

    assert resp.status_code == 400
    assert provider.calls == 0


async def test_miss_is_labelled_and_stored(make_client):
    cache = FakeCache()
    client, _, _ = make_client(OK, cache)

    async with client:
        resp = await client.post("/v1/chat/completions", json=BODY)

    assert resp.headers["x-llmgw-cache"] == "miss"
    assert cache.stored == 1


def _record(**overrides):
    from app.domain.usage import UsageRecord

    data = {
        "request_id": "r",
        "created_at": datetime(2026, 12, 10, tzinfo=UTC),
        "tenant": "t",
        "feature": "f",
        "prompt_version": None,
        "provider": "cache",
        "model": "m",
        "status_code": 200,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "cost_usd": Decimal(0),
        "latency_ms": 1.0,
    }
    return UsageRecord(**(data | overrides))


def test_cache_headers_for_semantic_hits_include_similarity():
    record = _record(cache_status="hit", cache_kind="semantic", cache_similarity=0.96123)

    assert cache_headers(record) == {
        "X-LLMGW-Cache": "hit-semantic",
        "X-LLMGW-Cache-Similarity": "0.9612",
    }
    assert cache_headers(_record()) == {"X-LLMGW-Cache": "bypass"}


async def test_verifier_tokens_reach_the_record(make_client):
    from app.domain.cache import Verification
    from app.services.chat import SemanticCacheConfig

    class Embedder:
        dimensions = 2

        async def embed(self, text):
            return [1.0, 0.0]

    class Verifier:
        async def verify(self, cached_text, text):
            usage = TokenUsage(prompt_tokens=7, completion_tokens=1)
            return Verification(same_answer=True, model="m", usage=usage)

    cached = {"choices": [{"message": {"content": "cached"}}]}
    candidate = CacheHit(kind="semantic", body=cached, similarity=0.93, cached_text="user: hey")

    class SemanticCache(FakeCache):
        async def find_similar(self, scope, vector, min_similarity):
            return candidate

    client, provider, sink = make_client(OK, SemanticCache())
    service = ChatService(
        provider,
        clock=lambda: datetime(2026, 12, 10, tzinfo=UTC),
        prices=PRICES,
        cache=SemanticCache(),
        semantic=SemanticCacheConfig(Embedder(), Verifier(), 0.9, 1000),
    )
    client._transport.app.dependency_overrides[get_chat_service] = lambda: service

    async with client:
        resp = await client.post("/v1/chat/completions", json=BODY)

    assert resp.headers["x-llmgw-cache"] == "hit-semantic"
    assert resp.headers["x-llmgw-cache-similarity"] == "0.9300"
    assert sink.records[0].verifier_tokens == 8


def test_routing_headers():
    from app.api.chat import routing_headers

    assert routing_headers(_record()) == {}
    direct = _record(provider="groq", served_model="m", attempts=2)
    assert routing_headers(direct) == {"X-LLMGW-Served-By": "groq:m", "X-LLMGW-Attempts": "2"}
    fell_back = _record(provider="groq", served_model="small", attempts=4, fallback=True)
    assert routing_headers(fell_back)["X-LLMGW-Fallback"] == "true"


async def test_fallback_is_visible_to_the_client(make_client):
    reply = ProviderReply(
        provider="fake", status_code=200, body={}, served_model="small", attempts=3, fallback=True
    )
    client, _, sink = make_client(reply)

    async with client:
        resp = await client.post("/v1/chat/completions", json=BODY)

    assert resp.headers["x-llmgw-served-by"] == "fake:small"
    assert resp.headers["x-llmgw-attempts"] == "3"
    assert resp.headers["x-llmgw-fallback"] == "true"
    assert sink.records[0].fallback is True


# --- governance: virtual keys, rate limits, budgets ---------------------------------------

OK_REPLY = ProviderReply(provider="fake", status_code=200, body={"choices": []})


def _access(limiter=None, spend=None):
    from app.services.access import AccessService
    from tests.services.test_access import FakeKeys

    return AccessService(
        FakeKeys(), clock=lambda: datetime(2026, 12, 10, tzinfo=UTC), limiter=limiter, spend=spend
    )


@pytest.mark.parametrize("auth", [None, "Basic x", "Bearer llmgw_unknown"])
async def test_missing_or_bad_key_is_openai_401_without_provider_call(make_client, auth):
    client, provider, sink = make_client(OK_REPLY, access=_access())
    headers = {} if auth is None else {"Authorization": auth}

    async with client:
        resp = await client.post("/v1/chat/completions", json=BODY, headers=headers)

    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "invalid_api_key"
    assert provider.calls == 0
    assert sink.records == []


async def test_valid_key_bills_its_tenant_not_the_header(make_client):
    from tests.services.test_access import FakeLimiter

    access = _access(limiter=FakeLimiter())
    issued = await access.create_key("team-a", "search")
    client, provider, sink = make_client(OK_REPLY, access=access)

    async with client:
        resp = await client.post(
            "/v1/chat/completions",
            json=BODY,
            headers={"Authorization": f"Bearer {issued.key}", "X-LLMGW-Tenant": "team-b"},
        )

    assert resp.status_code == 200
    assert resp.headers["x-ratelimit-limit-requests"] == "60"
    assert resp.headers["x-ratelimit-remaining-requests"] == "59"
    [record] = sink.records
    assert (record.tenant, record.key_id) == ("team-a", issued.api_key.id)


async def test_rate_limited_key_gets_429_with_retry_after(make_client):
    from tests.services.test_access import FakeLimiter

    access = _access(limiter=FakeLimiter(allowed=False))
    issued = await access.create_key("t", "k")
    client, provider, _ = make_client(OK_REPLY, access=access)

    async with client:
        resp = await client.post(
            "/v1/chat/completions", json=BODY, headers={"Authorization": f"Bearer {issued.key}"}
        )

    assert resp.status_code == 429
    assert resp.json()["error"]["code"] == "rate_limit_exceeded"
    assert resp.headers["retry-after"] == "2"
    assert provider.calls == 0


async def test_tenant_over_budget_gets_insufficient_quota(make_client):
    from tests.services.test_access import FakeSpend

    access = _access(spend=FakeSpend("5"))
    issued = await access.create_key("t", "k")
    await access.set_budget("t", Decimal("5"))
    client, provider, _ = make_client(OK_REPLY, access=access)

    async with client:
        resp = await client.post(
            "/v1/chat/completions", json=BODY, headers={"Authorization": f"Bearer {issued.key}"}
        )

    assert resp.status_code == 429
    assert resp.json()["error"]["type"] == "insufficient_quota"
    assert provider.calls == 0


def test_cascade_headers():
    from app.api.chat import cascade_headers

    assert cascade_headers(_record()) == {}
    assert cascade_headers(_record(cascade_tier="small", cascade_reason="simple")) == {
        "X-LLMGW-Cascade": "small",
        "X-LLMGW-Cascade-Reason": "simple",
    }
    escalated = _record(cascade_tier="large", cascade_reason="truncated", escalated=True)
    assert cascade_headers(escalated)["X-LLMGW-Cascade"] == "escalated"


async def test_cascade_reply_sets_headers(make_client):
    from app.domain.chat import CascadeTrace

    reply = ProviderReply(
        provider="fake",
        status_code=200,
        body={},
        served_model="m",
        cascade=CascadeTrace(tier="small", reason="simple"),
    )
    client, _, sink = make_client(reply)

    async with client:
        resp = await client.post("/v1/chat/completions", json=BODY | {"model": "auto"})

    assert resp.headers["x-llmgw-cascade"] == "small"
    assert sink.records[0].cascade_tier == "small"
