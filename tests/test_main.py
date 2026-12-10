from datetime import UTC

from httpx import ASGITransport, AsyncClient
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app import main
from app.config import Settings
from app.domain.pii import PiiVault
from app.infra.llm_verifier import LlmHitVerifier
from app.infra.redis_cache import RedisResponseCache
from app.infra.telemetry import OtelUsageMetrics, create_telemetry
from app.infra.usage_repository import SqlUsageRepository
from app.services.chat import ChatService


def _settings(**overrides):
    base = {
        "usage_ledger_enabled": False,
        "otel_enabled": False,
        "cache_enabled": False,
        "auth_enabled": False,
    }
    return Settings(_env_file=None, **(base | overrides))


async def _get(app, path):
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get(path), app.state


async def test_health_returns_ok_and_version():
    response, _ = await _get(main.create_app(_settings()), "/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": main.APP_VERSION}


async def test_unknown_route_returns_404():
    response, _ = await _get(main.create_app(_settings()), "/does-not-exist")

    assert response.status_code == 404


async def test_chat_route_is_registered():
    response, _ = await _get(main.create_app(_settings()), "/openapi.json")

    assert "/v1/chat/completions" in response.json()["paths"]


async def test_lifespan_wires_service_and_no_sinks_when_all_disabled():
    _, state = await _get(main.create_app(_settings()), "/health")

    assert isinstance(state.chat_service, ChatService)
    assert state.usage_sinks == []


async def test_lifespan_adds_ledger_and_metrics_sinks_when_enabled(monkeypatch):
    def fake_telemetry(name, endpoint):
        return create_telemetry(name, endpoint, InMemorySpanExporter(), InMemoryMetricReader())

    monkeypatch.setattr(main, "create_telemetry", fake_telemetry)
    settings = _settings(usage_ledger_enabled=True, otel_enabled=True, provider_api_key="k")

    _, state = await _get(main.create_app(settings), "/health")

    [buffer] = state.usage_sinks
    kinds = {type(s) for s in buffer.sinks}
    assert kinds == {SqlUsageRepository, OtelUsageMetrics}


def test_clock_is_utc():
    assert main._utc_now().tzinfo is UTC


class FakeRedis:
    instances = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.closed = False
        self.commands = []
        FakeRedis.instances.append(self)

    async def execute_command(self, *args):
        self.commands.append(args)
        return b"OK"

    async def aclose(self):
        self.closed = True

    def register_script(self, source):
        async def script(keys, args):
            return None

        return script


class FakeEmbedder:
    def __init__(self, model, dims, cache_dir, fail=False):
        self.args = (model, dims, cache_dir)
        self.fail = fail

    @property
    def dimensions(self):
        return self.args[1]

    async def warm_up(self):
        if self.fail:
            raise OSError("no network to download the model")

    async def embed(self, text):
        return [0.0] * self.args[1]


async def test_cache_disabled_wires_no_cache():
    _, state = await _get(main.create_app(_settings()), "/health")

    assert (state.response_cache, state.semantic_cache) == (None, None)


async def test_cache_enabled_creates_index_warms_model_and_closes_redis(monkeypatch):
    FakeRedis.instances.clear()
    monkeypatch.setattr(main, "Redis", FakeRedis)
    monkeypatch.setattr(main, "FastEmbedEmbedder", FakeEmbedder)
    settings = _settings(cache_enabled=True, REDIS_PASSWORD="pw", semantic_min_similarity=0.9)

    _, state = await _get(main.create_app(settings), "/health")

    [redis] = FakeRedis.instances
    assert redis.kwargs["password"] == "pw"
    assert redis.commands[0][0] == "FT.CREATE"
    assert redis.closed is True
    assert isinstance(state.response_cache, RedisResponseCache)
    assert state.semantic_cache.min_similarity == 0.9
    assert state.semantic_cache.embedder.args[1] == 384
    assert isinstance(state.semantic_cache.verifier, LlmHitVerifier)


async def test_exact_only_when_semantic_disabled(monkeypatch):
    # An empty password must reach Redis as None, whatever the environment says.
    monkeypatch.delenv("REDIS_PASSWORD", raising=False)
    FakeRedis.instances.clear()
    monkeypatch.setattr(main, "Redis", FakeRedis)
    settings = _settings(cache_enabled=True, semantic_cache_enabled=False)

    _, state = await _get(main.create_app(settings), "/health")

    assert isinstance(state.response_cache, RedisResponseCache)
    assert state.semantic_cache is None
    assert FakeRedis.instances[0].commands == []
    assert FakeRedis.instances[0].kwargs["password"] is None


async def test_semantic_setup_failure_keeps_the_exact_cache(monkeypatch, caplog):
    monkeypatch.setattr(main, "Redis", FakeRedis)
    monkeypatch.setattr(main, "FastEmbedEmbedder", lambda *args: FakeEmbedder(*args, fail=True))

    _, state = await _get(main.create_app(_settings(cache_enabled=True)), "/health")

    assert isinstance(state.response_cache, RedisResponseCache)
    assert state.semantic_cache is None
    assert "exact cache only" in caplog.text


async def test_router_wraps_providers_with_chaos_and_exposes_admin(monkeypatch):
    from app.domain.chaos import ChaosControl
    from app.infra.chaos import ChaosProvider
    from app.services.router import ProviderRouter

    settings = _settings(
        chaos_enabled=True,
        admin_token="adm",
        secondary_provider_name="other",
        secondary_provider_base_url="http://other/v1",
        secondary_provider_api_key="k2",
    )
    app = main.create_app(settings)

    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/admin/providers", headers={"X-LLMGW-Admin-Token": "adm"})
        state = app.state
        providers = state.router._providers

    assert isinstance(state.router, ProviderRouter)
    assert state.chat_service._provider is state.cascade
    assert state.cascade._router is state.router
    assert isinstance(state.chaos, ChaosControl)
    assert set(providers) == {"groq", "other"}
    assert all(isinstance(p, ChaosProvider) for p in providers.values())
    assert resp.status_code == 200
    assert set(resp.json()["chaos"]) == {"groq", "other"}


async def test_without_chaos_providers_are_unwrapped_and_admin_is_hidden():
    from app.infra.providers.openai_compatible import OpenAICompatibleProvider

    app = main.create_app(_settings())

    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/admin/providers")
        providers = app.state.router._providers

    assert app.state.chaos is None
    assert isinstance(providers["groq"], OpenAICompatibleProvider)
    assert resp.status_code == 404


async def test_resilience_metrics_are_wired_with_telemetry(monkeypatch):
    from app.infra.telemetry import OtelResilienceMetrics

    def fake_telemetry(name, endpoint):
        return create_telemetry(name, endpoint, InMemorySpanExporter(), InMemoryMetricReader())

    monkeypatch.setattr(main, "create_telemetry", fake_telemetry)

    _, state = await _get(main.create_app(_settings(otel_enabled=True)), "/health")

    events = state.router._events
    assert isinstance(events, OtelResilienceMetrics)
    assert events._breaker_states() == {}


async def test_governance_wiring_with_ledger_redis_and_telemetry(monkeypatch):
    from app.infra.redis_ratelimit import RedisRateLimiter
    from app.infra.spend import RedisSpendStore
    from app.infra.telemetry import OtelAccessMetrics
    from app.services.access import AccessService

    def fake_telemetry(name, endpoint):
        return create_telemetry(name, endpoint, InMemorySpanExporter(), InMemoryMetricReader())

    FakeRedis.instances.clear()
    monkeypatch.setattr(main, "Redis", FakeRedis)
    monkeypatch.setattr(main, "create_telemetry", fake_telemetry)

    def native_factory():
        return PiiVault()

    monkeypatch.setattr(main, "native_vault_factory", lambda: native_factory)
    settings = _settings(
        auth_enabled=True,
        usage_ledger_enabled=True,
        otel_enabled=True,
        default_rpm_limit=7,
        key_cache_ttl_s=5,
        pii_masking_enabled=True,
    )

    _, state = await _get(main.create_app(settings), "/health")

    access = state.access_service
    assert isinstance(access, AccessService)
    assert isinstance(access._limiter, RedisRateLimiter)
    assert isinstance(access._spend, RedisSpendStore)
    assert isinstance(access._events, OtelAccessMetrics)
    assert (access._default_rpm, access._cache_ttl_s) == (7, 5)
    # Ledger first, so a spend counter rebuilt from it already has the request.
    [buffer] = state.usage_sinks
    assert buffer._interval_s == 0.5
    assert [type(s) for s in buffer.sinks] == [
        SqlUsageRepository,
        RedisSpendStore,
        OtelUsageMetrics,
    ]
    assert access._spend._ledger_total.__self__ is buffer.sinks[0]
    assert state.chat_service._pii_masking is True
    assert state.chat_service._pii_vault is native_factory
    assert len(FakeRedis.instances) == 1 and FakeRedis.instances[0].closed


async def test_auth_without_redis_features_or_ledger(monkeypatch):
    FakeRedis.instances.clear()
    monkeypatch.setattr(main, "Redis", FakeRedis)
    settings = _settings(auth_enabled=True, rate_limit_enabled=False, budget_enabled=False)

    _, state = await _get(main.create_app(settings), "/health")

    assert state.access_service._limiter is None
    assert state.access_service._spend is None
    assert state.usage_sinks == []
    assert FakeRedis.instances == []


async def test_budget_without_ledger_starts_counters_at_zero(monkeypatch):
    monkeypatch.setattr(main, "Redis", FakeRedis)
    settings = _settings(auth_enabled=True, rate_limit_enabled=False)

    _, state = await _get(main.create_app(settings), "/health")

    assert state.access_service._spend._ledger_total is None
    assert state.usage_sinks[0].sinks == [state.access_service._spend]


def test_no_access_service_without_engine():
    assert main._create_access(_settings(auth_enabled=True), None, None, None, None) == (
        None,
        None,
    )


async def test_cascade_disabled_serves_from_router():
    _, state = await _get(main.create_app(_settings(cascade_enabled=False)), "/health")

    assert state.cascade is None
    assert state.chat_service._provider is state.router


async def test_cascade_tiers_from_config():
    settings = _settings(
        secondary_provider_name="ollama",
        secondary_provider_base_url="http://127.0.0.1:11434/v1",
        cascade_small_target="ollama:qwen2.5:0.5b",
        cascade_max_small_chars=99,
    )

    _, state = await _get(main.create_app(settings), "/health")

    cascade = state.cascade
    assert (cascade._small.provider, cascade._small.model) == ("ollama", "qwen2.5:0.5b")
    assert cascade._large.model == "openai/gpt-oss-120b"
    assert (cascade._alias, cascade._max_small_chars) == ("auto", 99)


def test_pii_engine_choice(monkeypatch):
    def native_factory():
        return PiiVault()

    monkeypatch.setattr(main, "native_vault_factory", lambda: native_factory)
    on = _settings(pii_masking_enabled=True)
    assert main._pii_vault_factory(on) is native_factory
    assert main._pii_vault_factory(on.model_copy(update={"native_pii_enabled": False})) is PiiVault
    assert main._pii_vault_factory(on.model_copy(update={"pii_masking_enabled": False})) is PiiVault

    monkeypatch.setattr(main, "native_vault_factory", lambda: None)  # extension not installed
    assert main._pii_vault_factory(on) is PiiVault
