from datetime import UTC

from httpx import ASGITransport, AsyncClient
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app import main
from app.config import Settings
from app.infra.telemetry import OtelUsageMetrics, create_telemetry
from app.infra.usage_repository import SqlUsageRepository
from app.services.chat import ChatService


def _settings(**overrides):
    base = {"usage_ledger_enabled": False, "otel_enabled": False}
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
