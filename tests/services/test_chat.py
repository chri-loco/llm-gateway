from datetime import UTC, datetime
from decimal import Decimal

from app.domain.chat import ChatCompletionRequest, ProviderReply, TokenUsage
from app.domain.pii import PiiVault
from app.domain.pricing import ModelPrice
from app.domain.usage import RequestContext
from app.services.chat import ChatService

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
CTX = RequestContext(request_id="req-1", tenant="team-a", feature="search", prompt_version="v3")
PRICES = {
    "m": ModelPrice(input_per_million=Decimal("1"), output_per_million=Decimal("2")),
    "small": ModelPrice(input_per_million=Decimal("0.1"), output_per_million=Decimal("0.2")),
}


class FakeProvider:
    def __init__(self, reply: ProviderReply):
        self.reply = reply
        self.requests = []

    @property
    def name(self) -> str:
        return self.reply.provider

    async def complete(self, request):
        self.requests.append(request)
        return self.reply


def _timer(values):
    it = iter(values)
    return lambda: next(it)


def _request(model="m"):
    return ChatCompletionRequest(model=model, messages=[{"role": "user", "content": "hi"}])


async def test_success_returns_body_and_full_record():
    body = {"id": "x", "choices": []}
    reply = ProviderReply(
        provider="groq",
        status_code=200,
        body=body,
        usage=TokenUsage(prompt_tokens=1_000_000, completion_tokens=1_000_000),
    )
    provider = FakeProvider(reply)
    service = ChatService(provider, clock=lambda: NOW, timer=_timer([10.0, 10.25]), prices=PRICES)

    outcome = await service.complete(_request(), CTX)

    assert outcome.status_code == 200
    assert outcome.body == body
    r = outcome.record
    assert (r.request_id, r.tenant, r.feature, r.prompt_version) == (
        "req-1",
        "team-a",
        "search",
        "v3",
    )
    assert (r.provider, r.model, r.status_code) == ("groq", "m", 200)
    assert (r.prompt_tokens, r.completion_tokens) == (1_000_000, 1_000_000)
    assert r.cost_usd == Decimal("3")
    assert r.latency_ms == 250.0
    assert r.created_at == NOW
    assert r.cache_status == "bypass"
    assert len(provider.requests) == 1


async def test_provider_error_is_returned_and_still_recorded():
    reply = ProviderReply(provider="groq", status_code=429, body={"error": {"message": "slow"}})
    service = ChatService(
        FakeProvider(reply), clock=lambda: NOW, timer=_timer([1.0, 1.0]), prices=PRICES
    )

    outcome = await service.complete(_request(), CTX)

    assert outcome.status_code == 429
    assert outcome.body["error"]["message"] == "slow"
    assert outcome.record.status_code == 429
    assert outcome.record.cost_usd == Decimal(0)


async def test_unknown_model_records_no_cost():
    reply = ProviderReply(
        provider="groq", status_code=200, body={}, usage=TokenUsage(prompt_tokens=5)
    )
    service = ChatService(
        FakeProvider(reply), clock=lambda: NOW, timer=_timer([0.0, 0.1]), prices=PRICES
    )

    outcome = await service.complete(_request("unknown"), CTX)

    assert outcome.record.cost_usd is None


async def test_latency_never_negative_with_odd_timer():
    reply = ProviderReply(provider="groq", status_code=200, body={})
    service = ChatService(
        FakeProvider(reply), clock=lambda: NOW, timer=_timer([5.0, 4.0]), prices=PRICES
    )

    outcome = await service.complete(_request(), CTX)

    assert outcome.record.latency_ms == 0.0


# --- cache ---------------------------------------------------------------------------------

import pytest  # noqa: E402

from app.domain.cache import (  # noqa: E402
    CacheHit,
    SemanticEntry,
    Verification,
    cache_scope,
    exact_key,
)
from app.services.chat import CACHE_PROVIDER, SemanticCacheConfig  # noqa: E402

ANSWER = {
    "id": "c1",
    "choices": [{"message": {"role": "assistant", "content": "hello"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 1_000_000, "completion_tokens": 500_000},
}


class FakeCache:
    def __init__(self, exact=None, similar=None, fail=()):
        self.exact = exact
        self.similar = similar
        self.fail = set(fail)
        self.stored = []
        self.entries = []
        self.similar_calls = []

    async def get_exact(self, key):
        if "get" in self.fail:
            raise ConnectionError("redis down")
        return self.exact

    async def find_similar(self, scope, vector, min_similarity):
        self.similar_calls.append((scope, list(vector), min_similarity))
        if "find" in self.fail:
            raise ConnectionError("redis down")
        return self.similar

    async def store(self, key, scope, body, semantic):
        if "store" in self.fail:
            raise ConnectionError("redis down")
        self.stored.append((key, scope, None if semantic is None else semantic.vector, body))
        self.entries.append(semantic)


class FakeEmbedder:
    def __init__(self, fail=False):
        self.fail = fail
        self.texts = []

    @property
    def dimensions(self):
        return 2

    async def embed(self, text):
        self.texts.append(text)
        if self.fail:
            raise RuntimeError("model missing")
        return [1.0, 0.0]


class FakeVerifier:
    def __init__(self, same=True, fail=False):
        self.same = same
        self.fail = fail
        self.calls = []

    async def verify(self, cached_text, text):
        self.calls.append((cached_text, text))
        if self.fail:
            raise RuntimeError("verifier down")
        usage = TokenUsage(prompt_tokens=150_000, completion_tokens=50_000)
        return Verification(same_answer=self.same, model="small", usage=usage)


def _candidate(similarity=0.97, cached_text="user: hello"):
    return CacheHit(kind="semantic", body=ANSWER, similarity=similarity, cached_text=cached_text)


def _ok_provider():
    return FakeProvider(
        ProviderReply(
            provider="groq", status_code=200, body=ANSWER, usage=TokenUsage.from_response(ANSWER)
        )
    )


def _service(provider, cache, embedder=None, max_chars=1000, verifier=None):
    semantic = None
    if embedder is not None:
        semantic = SemanticCacheConfig(
            embedder=embedder,
            verifier=verifier or FakeVerifier(),
            min_similarity=0.9,
            max_chars=max_chars,
        )
    return ChatService(
        provider,
        clock=lambda: NOW,
        timer=_timer([0.0, 0.002]),
        prices=PRICES,
        cache=cache,
        semantic=semantic,
    )


async def test_miss_calls_provider_and_stores_exact_and_semantic_entries():
    provider, cache, embedder = _ok_provider(), FakeCache(), FakeEmbedder()

    outcome = await _service(provider, cache, embedder).complete(_request(), CTX)

    assert outcome.body == ANSWER
    assert outcome.record.cache_status == "miss"
    assert outcome.record.provider == "groq"
    scope = cache_scope(_request(), "team-a", "v3")
    assert cache.similar_calls == [(scope, [1.0, 0.0], 0.9)]
    assert cache.stored == [(exact_key(scope, _request()), scope, [1.0, 0.0], ANSWER)]
    assert embedder.texts == ["user: hi"]
    assert cache.entries == [SemanticEntry(vector=[1.0, 0.0], text="user: hi")]
    assert outcome.record.verifier_tokens == 0
    assert len(provider.requests) == 1


async def test_exact_hit_skips_provider_and_embedding_and_counts_savings():
    provider, embedder = _ok_provider(), FakeEmbedder()
    cache = FakeCache(exact=CacheHit(kind="exact", body=ANSWER, similarity=1.0))

    outcome = await _service(provider, cache, embedder).complete(_request(), CTX)

    r = outcome.record
    assert outcome.status_code == 200
    assert outcome.body == ANSWER
    assert (r.cache_status, r.cache_kind, r.cache_similarity) == ("hit", "exact", 1.0)
    assert (r.provider, r.prompt_tokens, r.completion_tokens) == (CACHE_PROVIDER, 0, 0)
    assert r.cost_usd == Decimal(0)
    assert r.tokens_saved == 1_500_000
    assert r.cost_saved_usd == Decimal("2")
    assert r.latency_ms == 2.0
    assert provider.requests == []
    assert embedder.texts == []


async def test_verified_semantic_candidate_is_served_and_verifier_is_billed():
    provider, verifier = _ok_provider(), FakeVerifier(same=True)
    cache = FakeCache(similar=_candidate())

    outcome = await _service(provider, cache, FakeEmbedder(), verifier=verifier).complete(
        _request(), CTX
    )

    r = outcome.record
    assert (r.cache_status, r.cache_kind, r.cache_similarity) == ("hit", "semantic", 0.97)
    assert verifier.calls == [("user: hello", "user: hi")]
    assert r.verifier_tokens == 200_000
    assert r.verifier_cost_usd == Decimal("0.025")
    assert r.cost_usd == Decimal(0)
    assert provider.requests == []
    assert cache.stored == []


async def test_rejected_candidate_goes_to_provider_and_still_bills_the_verifier():
    provider = _ok_provider()
    cache = FakeCache(similar=_candidate())

    outcome = await _service(
        provider, cache, FakeEmbedder(), verifier=FakeVerifier(same=False)
    ).complete(_request(), CTX)

    r = outcome.record
    assert (r.cache_status, r.provider) == ("miss", "groq")
    assert r.verifier_tokens == 200_000
    assert len(provider.requests) == 1
    assert len(cache.stored) == 1


@pytest.mark.parametrize(
    "candidate_text, verifier",
    [(None, FakeVerifier()), ("user: hello", FakeVerifier(fail=True))],
)
async def test_unverifiable_candidates_are_never_served(candidate_text, verifier, caplog):
    provider = _ok_provider()
    cache = FakeCache(similar=_candidate(cached_text=candidate_text))

    outcome = await _service(provider, cache, FakeEmbedder(), verifier=verifier).complete(
        _request(), CTX
    )

    assert outcome.record.cache_status == "miss"
    assert outcome.record.verifier_tokens == 0
    assert len(provider.requests) == 1


async def test_without_semantic_config_only_exact_is_used():
    cache = FakeCache()

    outcome = await _service(_ok_provider(), cache).complete(_request(), CTX)

    assert outcome.record.cache_status == "miss"
    assert cache.similar_calls == []
    assert cache.stored[0][2] is None


async def test_long_text_skips_semantic_lookup_but_keeps_exact():
    cache, embedder = FakeCache(), FakeEmbedder()

    outcome = await _service(_ok_provider(), cache, embedder, max_chars=3).complete(_request(), CTX)

    assert outcome.record.cache_status == "miss"
    assert embedder.texts == []
    assert cache.stored[0][2] is None


@pytest.mark.parametrize("use_cache", [False, True])
async def test_bypass_when_opted_out_or_not_cacheable(use_cache):
    cache = FakeCache(exact=CacheHit(kind="exact", body=ANSWER, similarity=1.0))
    request = _request() if not use_cache else _request().model_copy(update={"n": 2})

    outcome = await _service(_ok_provider(), cache).complete(request, CTX, use_cache=use_cache)

    assert outcome.record.cache_status == "bypass"
    assert outcome.record.provider == "groq"
    assert cache.stored == []


async def test_provider_errors_are_not_stored():
    cache = FakeCache()
    provider = FakeProvider(ProviderReply(provider="groq", status_code=500, body={"error": {}}))

    outcome = await _service(provider, cache).complete(_request(), CTX)

    assert outcome.status_code == 500
    assert outcome.record.cache_status == "miss"
    assert cache.stored == []


@pytest.mark.parametrize(
    ("fail", "embed_fails", "stored_vector"),
    [
        ({"get", "find", "store"}, False, None),
        ({"get"}, False, [1.0, 0.0]),
        ({"find"}, False, [1.0, 0.0]),
        (set(), True, None),
    ],
)
async def test_cache_and_embedding_failures_degrade_to_the_provider(
    fail, embed_fails, stored_vector, caplog
):
    provider, cache = _ok_provider(), FakeCache(fail=fail)

    request = ChatCompletionRequest(
        model="m", messages=[{"role": "user", "content": "PRIVATE-PROMPT-7f3a"}]
    )

    outcome = await _service(provider, cache, FakeEmbedder(fail=embed_fails)).complete(request, CTX)

    assert outcome.status_code == 200
    assert outcome.record.cache_status == "miss"
    assert len(provider.requests) == 1
    if "store" not in fail:
        assert cache.stored[0][2] == stored_vector
    assert "warning" in caplog.text.lower()
    assert "PRIVATE-PROMPT-7f3a" not in caplog.text


# --- routing ---------------------------------------------------------------------------------


async def test_fallback_reply_is_priced_at_served_model_and_never_cached():
    reply = ProviderReply(
        provider="groq",
        status_code=200,
        body=ANSWER,
        usage=TokenUsage(prompt_tokens=1_000_000, completion_tokens=1_000_000),
        served_model="small",
        attempts=4,
        fallback=True,
    )
    cache = FakeCache()

    outcome = await _service(FakeProvider(reply), cache).complete(_request(), CTX)

    r = outcome.record
    assert (r.model, r.served_model, r.attempts, r.fallback) == ("m", "small", 4, True)
    assert r.cost_usd == Decimal("0.3")  # small: 0.1 + 0.2 per million
    assert cache.stored == []


async def test_direct_reply_records_requested_model_and_one_attempt():
    outcome = await _service(_ok_provider(), None).complete(_request(), CTX)

    assert (outcome.record.served_model, outcome.record.attempts, outcome.record.fallback) == (
        "m",
        1,
        False,
    )


async def test_cache_hit_records_no_attempt():
    cache = FakeCache(exact=CacheHit(kind="exact", body=ANSWER, similarity=1.0))

    outcome = await _service(_ok_provider(), cache).complete(_request(), CTX)

    assert (outcome.record.attempts, outcome.record.served_model) == (0, None)


# --- PII masking and key attribution ------------------------------------------------------


def _pii_request(email="mario@example.com"):
    return ChatCompletionRequest(
        model="m",
        temperature=0,
        messages=[{"role": "user", "content": f"Write to {email} from 10.0.0.1"}],
    )


def _echo_provider():
    body = {
        "choices": [{"message": {"role": "assistant", "content": "Dear [EMAIL_1], ok"}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }
    return FakeProvider(
        ProviderReply(
            provider="groq", status_code=200, body=body, usage=TokenUsage.from_response(body)
        )
    )


async def test_pii_is_masked_for_cache_and_provider_and_unmasked_for_client():
    provider, cache = _echo_provider(), FakeCache()
    service = ChatService(provider, clock=lambda: NOW, prices=PRICES, cache=cache, pii_masking=True)

    outcome = await service.complete(_pii_request(), CTX)

    sent = provider.requests[0].messages[0].content
    assert sent == "Write to [EMAIL_1] from [IP_1]"
    assert "mario" not in str(cache.stored)
    assert outcome.body["choices"][0]["message"]["content"] == "Dear mario@example.com, ok"
    assert outcome.record.pii_entities == 2


async def test_cached_masked_answer_is_unmasked_with_each_callers_values():
    provider = _echo_provider()
    cache = FakeCache()
    service = ChatService(provider, clock=lambda: NOW, prices=PRICES, cache=cache, pii_masking=True)
    await service.complete(_pii_request("a@x.io"), CTX)
    stored_key = cache.stored[0][0]

    cache.exact = CacheHit(kind="exact", body=cache.stored[0][3], similarity=1.0)
    other = await service.complete(_pii_request("b@y.io"), CTX)

    assert other.record.cache_status == "hit"
    assert other.body["choices"][0]["message"]["content"] == "Dear b@y.io, ok"
    assert len(provider.requests) == 1
    assert stored_key  # same masked request → same key


async def test_pii_vault_factory_is_used_once_per_request():
    made = []

    def factory():
        made.append(PiiVault())
        return made[-1]

    provider = _echo_provider()
    service = ChatService(
        provider, clock=lambda: NOW, prices=PRICES, pii_masking=True, pii_vault=factory
    )

    await service.complete(_pii_request(), CTX)
    await service.complete(_pii_request(), CTX)

    assert len(made) == 2 and made[0] is not made[1]
    assert made[0].entities == 2


async def test_no_pii_leaves_body_and_record_untouched():
    provider = _echo_provider()
    service = ChatService(provider, clock=lambda: NOW, prices=PRICES, pii_masking=True)

    outcome = await service.complete(_request(), CTX)

    assert outcome.record.pii_entities == 0
    assert outcome.body == provider.reply.body


async def test_masking_off_sends_values_as_is():
    provider = _echo_provider()
    service = ChatService(provider, clock=lambda: NOW, prices=PRICES)

    await service.complete(_pii_request(), CTX)

    assert "mario@example.com" in provider.requests[0].messages[0].content


async def test_key_id_is_recorded_on_miss_and_hit():
    ctx = CTX.model_copy(update={"key_id": 42})
    miss = await _service(_ok_provider(), FakeCache()).complete(_request(), ctx)
    hit = await _service(
        _ok_provider(), FakeCache(exact=CacheHit(kind="exact", body=ANSWER, similarity=1.0))
    ).complete(_request(), ctx)

    assert miss.record.key_id == hit.record.key_id == 42


# --- cascade fields -------------------------------------------------------------------------


async def test_escalated_cascade_records_tier_and_discarded_cost():
    from app.domain.chat import CascadeTrace

    trace = CascadeTrace(
        tier="large",
        reason="escalate",
        escalated=True,
        discarded_model="small",
        discarded_usage=TokenUsage(prompt_tokens=1_000_000, completion_tokens=0),
    )
    reply = ProviderReply(
        provider="groq",
        status_code=200,
        body={},
        usage=TokenUsage(prompt_tokens=1_000_000),
        served_model="m",
        cascade=trace,
    )
    service = ChatService(FakeProvider(reply), clock=lambda: NOW, prices=PRICES)

    record = (await service.complete(_request("auto"), CTX)).record

    assert (record.model, record.served_model) == ("auto", "m")
    assert (record.cascade_tier, record.cascade_reason, record.escalated) == (
        "large",
        "escalate",
        True,
    )
    assert record.cost_usd == Decimal("1")  # served model price
    assert record.escalation_tokens == 1_000_000
    assert record.escalation_cost_usd == Decimal("0.1")  # small model price


async def test_small_tier_answer_records_no_escalation():
    from app.domain.chat import CascadeTrace

    reply = ProviderReply(
        provider="groq",
        status_code=200,
        body={},
        served_model="small",
        cascade=CascadeTrace(tier="small", reason="simple"),
    )
    record = (
        await ChatService(FakeProvider(reply), clock=lambda: NOW, prices=PRICES).complete(
            _request("auto"), CTX
        )
    ).record

    assert (record.cascade_tier, record.escalated, record.escalation_cost_usd) == (
        "small",
        False,
        None,
    )
