from datetime import UTC

from httpx import ASGITransport, AsyncClient
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app import main
from app.config import Settings
from app.infra.llm_verifier import LlmHitVerifier
from app.infra.redis_cache import RedisResponseCache
from app.infra.telemetry import OtelUsageMetrics, create_telemetry
from app.infra.usage_repository import SqlUsageRepository
from app.services.chat import ChatService


def _settings(**overrides):
    base = {"usage_ledger_enabled": False, "otel_enabled": False, "cache_enabled": False}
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

    kinds = {type(s) for s in state.usage_sinks}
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
