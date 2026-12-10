from datetime import UTC, datetime
from decimal import Decimal

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.domain.usage import UsageRecord
from app.infra.telemetry import OtelUsageMetrics, create_telemetry


def _telemetry():
    spans, reader = InMemorySpanExporter(), InMemoryMetricReader()
    telemetry = create_telemetry("test-svc", "http://collector:4318/", spans, reader)
    return telemetry, spans, reader


def _metrics(reader):
    data = reader.get_metrics_data()
    points = {}
    for rm in data.resource_metrics:
        for sm in rm.scope_metrics:
            for metric in sm.metrics:
                points[metric.name] = list(metric.data.data_points)
    return points


def _record(cost, **extra):
    return UsageRecord(
        request_id="r1",
        created_at=datetime(2026, 12, 10, tzinfo=UTC),
        tenant="team-a",
        feature="search",
        prompt_version=None,
        provider="groq",
        model="m",
        status_code=200,
        prompt_tokens=10,
        completion_tokens=4,
        cost_usd=cost,
        latency_ms=42.0,
        **extra,
    )


def test_resource_carries_service_name_and_version():
    telemetry, _, _ = _telemetry()

    attrs = telemetry.tracer_provider.resource.attributes
    assert attrs["service.name"] == "test-svc"
    assert attrs["service.version"]
    telemetry.shutdown()


async def test_usage_metrics_counts_tokens_cost_and_latency():
    telemetry, _, reader = _telemetry()
    sink = OtelUsageMetrics(telemetry.meter())

    await sink.record(_record(Decimal("0.5")))
    await sink.record(_record(None))  # unknown price: no cost point added

    points = _metrics(reader)
    assert sum(p.value for p in points["llmgw.requests"]) == 2
    by_type = {p.attributes["type"]: p.value for p in points["llmgw.tokens"]}
    assert by_type == {"prompt": 20, "completion": 8}
    assert sum(p.value for p in points["llmgw.cost"]) == 0.5
    assert points["llmgw.provider.latency"][0].count == 2
    attrs = points["llmgw.requests"][0].attributes
    assert attrs["tenant"] == "team-a"
    assert attrs["cache_status"] == "bypass"
    assert attrs["cache_kind"] == "none"
    assert "llmgw.cache.tokens_saved" not in points
    telemetry.shutdown()


async def test_usage_metrics_count_cache_savings():
    telemetry, _, reader = _telemetry()
    sink = OtelUsageMetrics(telemetry.meter())
    hit = {"cache_status": "hit", "cache_kind": "semantic", "tokens_saved": 14}

    await sink.record(
        _record(
            Decimal(0),
            **hit,
            cost_saved_usd=Decimal("0.25"),
            verifier_tokens=9,
            verifier_cost_usd=Decimal("0.01"),
        )
    )
    await sink.record(_record(Decimal(0), **hit))  # unknown price: tokens only

    points = _metrics(reader)
    assert sum(p.value for p in points["llmgw.cache.tokens_saved"]) == 28
    assert sum(p.value for p in points["llmgw.cache.cost_saved"]) == 0.25
    assert sum(p.value for p in points["llmgw.cache.verifier_cost"]) == 0.01
    assert points["llmgw.cache.tokens_saved"][0].attributes["cache_kind"] == "semantic"
    telemetry.shutdown()


def test_instrumented_app_and_client_produce_spans():
    telemetry, spans, _ = _telemetry()
    app = FastAPI()

    @app.get("/ping")
    async def ping():
        return {"ok": True}

    @app.get("/health")
    async def health():
        return {"ok": True}

    telemetry.instrument_app(app)
    with TestClient(app) as client:
        client.get("/ping")
        client.get("/health")
    telemetry.tracer_provider.force_flush()

    names = [s.name for s in spans.get_finished_spans()]
    assert any("/ping" in n for n in names)
    assert not any("/health" in n for n in names)  # health checks are excluded
    assert not any(n.endswith((" http send", " http receive")) for n in names)  # no ASGI noise
    assert sum("/ping" in n for n in names) == 1  # one server span per request
    telemetry.shutdown()


async def test_instrumented_client_produces_client_span():
    telemetry, spans, _ = _telemetry()
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    telemetry.instrument_client(client)

    await client.get("https://provider.example/v1/models")
    await client.aclose()
    telemetry.tracer_provider.force_flush()

    assert any(
        s.attributes.get("http.request.method") == "GET" or "GET" in s.name
        for s in spans.get_finished_spans()
    )
    telemetry.shutdown()


async def test_resilience_metrics_count_attempts_fallbacks_and_breakers():
    from app.domain.resilience import BreakerState, Target
    from app.infra.telemetry import OtelResilienceMetrics

    telemetry, _, reader = _telemetry()
    states = {"groq:big": BreakerState.OPEN, "groq:small": BreakerState.CLOSED}
    metrics = OtelResilienceMetrics(telemetry.meter(), lambda: states)
    big, small = Target(provider="groq", model="big"), Target(provider="groq", model="small")

    metrics.attempt(big, 503)
    metrics.attempt(big, 400)
    metrics.attempt(small, 200)
    metrics.fallback(big, small)

    points = _metrics(reader)
    outcomes = {p.attributes["outcome"]: p.value for p in points["llmgw.provider.attempts"]}
    assert outcomes == {"retryable": 1, "client_error": 1, "ok": 1}
    [fb] = points["llmgw.fallbacks"]
    assert (fb.attributes["source"], fb.attributes["destination"], fb.value) == (
        "groq:big",
        "groq:small",
        1,
    )
    gauge = {p.attributes["target"]: p.value for p in points["llmgw.breaker.state"]}
    assert gauge == {"groq:big": 2, "groq:small": 0}
    telemetry.shutdown()


def test_resilience_metrics_without_breaker_source_has_no_gauge():
    from app.infra.telemetry import OtelResilienceMetrics

    telemetry, _, reader = _telemetry()
    metrics = OtelResilienceMetrics(telemetry.meter())

    assert metrics._observe_breakers(None) == []
    assert reader.get_metrics_data() is None  # no instrument recorded, no gauge registered
    telemetry.shutdown()


async def test_pii_entities_are_counted_without_values():
    telemetry, _, reader = _telemetry()
    metrics = OtelUsageMetrics(telemetry.meter())

    await metrics.record(_record(Decimal("0"), pii_entities=3))
    await metrics.record(_record(Decimal("0")))

    [point] = _metrics(reader)["llmgw.pii.entities"]
    assert point.value == 3
    assert dict(point.attributes) == {"tenant": "team-a", "feature": "search"}


def test_access_metrics_count_refusals_by_code_and_tenant():
    from app.infra.telemetry import OtelAccessMetrics

    telemetry, _, reader = _telemetry()
    events = OtelAccessMetrics(telemetry.meter())

    events.denied("invalid_api_key", None)
    events.denied("rate_limit_exceeded", "team-a")
    events.denied("rate_limit_exceeded", "team-a")

    points = {
        (p.attributes["code"], p.attributes["tenant"]): p.value
        for p in _metrics(reader)["llmgw.access.denied"]
    }
    assert points == {("invalid_api_key", "unknown"): 1, ("rate_limit_exceeded", "team-a"): 2}


async def test_cascade_tier_attribute_and_escalation_cost():
    telemetry, _, reader = _telemetry()
    metrics = OtelUsageMetrics(telemetry.meter())

    await metrics.record(
        _record(
            Decimal("0.01"),
            cascade_tier="large",
            cascade_reason="escalate",
            escalated=True,
            escalation_cost_usd=Decimal("0.002"),
        )
    )
    await metrics.record(_record(Decimal("0.01")))

    points = _metrics(reader)
    tiers = {p.attributes["cascade_tier"] for p in points["llmgw.requests"]}
    assert tiers == {"large", "none"}
    [cost] = points["llmgw.cascade.escalation_cost"]
    assert cost.value == 0.002
    assert cost.attributes["reason"] == "escalate"
