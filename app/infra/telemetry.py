"""OpenTelemetry setup (traces + metrics over OTLP/HTTP) and the metrics usage sink.

Providers are created per app and passed explicitly to the instrumentations instead of being
installed globally, so tests and multiple app instances never leak telemetry into each other.
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from importlib.metadata import version

import httpx
from fastapi import FastAPI
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.metrics import CallbackOptions, Meter, Observation
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import MetricReader, PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter

from app.domain.resilience import BreakerState, Target, is_retryable
from app.domain.usage import UsageRecord


@dataclass
class Telemetry:
    """Tracer and meter providers of one app instance.

    Attributes:
        tracer_provider: Source of spans, exported over OTLP.
        meter_provider: Source of metrics, exported periodically over OTLP.
    """

    tracer_provider: TracerProvider
    meter_provider: MeterProvider

    def instrument_app(self, app: FastAPI) -> None:
        """Create a server span and HTTP metrics for every request of ``app``.

        The per-message ``receive``/``send`` child spans are left out: they carry no information
        a gateway operator uses and cost about a millisecond per request (M6 benchmark).

        Args:
            app: The FastAPI application, before it starts serving.
        """
        FastAPIInstrumentor.instrument_app(
            app,
            tracer_provider=self.tracer_provider,
            meter_provider=self.meter_provider,
            excluded_urls="health",
            exclude_spans=["receive", "send"],
        )

    def instrument_client(self, client: httpx.AsyncClient) -> None:
        """Create a client span for every provider call made with ``client``.

        Args:
            client: The HTTP client used for provider calls.
        """
        HTTPXClientInstrumentor.instrument_client(client, tracer_provider=self.tracer_provider)

    def meter(self) -> Meter:
        """Meter for the gateway's own business metrics.

        Returns:
            A meter named after the package.
        """
        return self.meter_provider.get_meter("llm-gateway")

    def shutdown(self) -> None:
        """Flush pending spans and metrics and stop the exporters."""
        self.tracer_provider.shutdown()
        self.meter_provider.shutdown()


def create_telemetry(
    service_name: str,
    endpoint: str,
    span_exporter: SpanExporter | None = None,
    metric_reader: MetricReader | None = None,
) -> Telemetry:
    """Build tracer and meter providers that export to an OTLP/HTTP collector.

    Args:
        service_name: ``service.name`` resource attribute.
        endpoint: Collector root, e.g. ``http://127.0.0.1:4318``.
        span_exporter: Override for tests; defaults to OTLP ``/v1/traces``.
        metric_reader: Override for tests; defaults to a 10 s OTLP ``/v1/metrics`` reader.

    Returns:
        The telemetry handle; call ``shutdown()`` on exit.
    """
    resource = Resource.create(
        {"service.name": service_name, "service.version": version("llm-gateway")}
    )
    root = endpoint.rstrip("/")
    tracer_provider = TracerProvider(resource=resource)
    tracer_provider.add_span_processor(
        BatchSpanProcessor(span_exporter or OTLPSpanExporter(endpoint=f"{root}/v1/traces"))
    )
    reader = metric_reader or PeriodicExportingMetricReader(
        OTLPMetricExporter(endpoint=f"{root}/v1/metrics"), export_interval_millis=10_000
    )
    meter_provider = MeterProvider(resource=resource, metric_readers=[reader])
    return Telemetry(tracer_provider=tracer_provider, meter_provider=meter_provider)


class OtelUsageMetrics:
    """``UsageSink`` that turns each usage record into OpenTelemetry metrics.

    Metrics (Prometheus names after the collector): ``llmgw_requests_total``,
    ``llmgw_tokens_total`` (``type`` = prompt/completion), ``llmgw_cost_usd_total``,
    ``llmgw_provider_latency_milliseconds`` (histogram; on cache hits, the lookup time),
    ``llmgw_cache_tokens_saved_total`` and ``llmgw_cache_cost_saved_USD_total`` (cache hits),
    ``llmgw_cache_verifier_cost_USD_total`` (semantic-candidate checks),
    ``llmgw_pii_entities_total`` (values masked before the provider call),
    ``llmgw_cascade_escalation_cost_USD_total`` (rejected small-tier answers).
    Attributes never include prompts or keys.
    """

    def __init__(self, meter: Meter) -> None:
        """Create the instruments.

        Args:
            meter: Meter from ``Telemetry.meter()``.
        """
        self._requests = meter.create_counter(
            "llmgw.requests", unit="{request}", description="Gateway requests"
        )
        self._tokens = meter.create_counter(
            "llmgw.tokens", unit="{token}", description="Tokens billed by providers"
        )
        self._cost = meter.create_counter(
            "llmgw.cost", unit="USD", description="Cost at list price"
        )
        self._tokens_saved = meter.create_counter(
            "llmgw.cache.tokens_saved", unit="{token}", description="Tokens served from the cache"
        )
        self._cost_saved = meter.create_counter(
            "llmgw.cache.cost_saved", unit="USD", description="List-price cost avoided by the cache"
        )
        self._verifier_cost = meter.create_counter(
            "llmgw.cache.verifier_cost", unit="USD", description="Cost of semantic-hit checks"
        )
        self._latency = meter.create_histogram(
            "llmgw.provider.latency", unit="ms", description="Time waiting for the provider"
        )
        self._escalation_cost = meter.create_counter(
            "llmgw.cascade.escalation_cost",
            unit="USD",
            description="Cost of small-tier answers rejected by the cascade gate",
        )
        self._pii = meter.create_counter(
            "llmgw.pii.entities", unit="{entity}", description="PII values masked in requests"
        )

    async def record(self, record: UsageRecord) -> None:
        """Add one request to the counters, the latency histogram and the cache savings.

        Args:
            record: The usage record to export.
        """
        attrs: dict[str, str | int] = {
            "tenant": record.tenant,
            "feature": record.feature,
            "provider": record.provider,
            "model": record.model,
            "status_code": record.status_code,
            "cache_status": record.cache_status,
            "cache_kind": record.cache_kind or "none",
            "fallback": str(record.fallback).lower(),
            "cascade_tier": record.cascade_tier or "none",
        }
        self._requests.add(1, attrs)
        self._tokens.add(record.prompt_tokens, attrs | {"type": "prompt"})
        self._tokens.add(record.completion_tokens, attrs | {"type": "completion"})
        if record.cost_usd is not None:
            self._cost.add(float(record.cost_usd), attrs)
        self._latency.record(record.latency_ms, attrs)
        if record.tokens_saved:
            self._tokens_saved.add(record.tokens_saved, attrs)
        if record.cost_saved_usd is not None:
            self._cost_saved.add(float(record.cost_saved_usd), attrs)
        if record.verifier_cost_usd is not None:
            self._verifier_cost.add(float(record.verifier_cost_usd), attrs)
        if record.escalation_cost_usd is not None:
            self._escalation_cost.add(
                float(record.escalation_cost_usd), attrs | {"reason": record.cascade_reason or ""}
            )
        if record.pii_entities:
            self._pii.add(record.pii_entities, {"tenant": record.tenant, "feature": record.feature})


class OtelAccessMetrics:
    """``AccessEvents`` sink: ``llmgw_access_denied_total`` by ``code`` and ``tenant``.

    Refused requests never reach a provider and are not in the usage ledger (an attacker spraying
    bad keys must not be able to fill the database), so this counter is where they show up.
    """

    def __init__(self, meter: Meter) -> None:
        """Create the counter.

        Args:
            meter: Meter from ``Telemetry.meter()``.
        """
        self._denied = meter.create_counter(
            "llmgw.access.denied", unit="{request}", description="Requests refused by governance"
        )

    def denied(self, code: str, tenant: str | None) -> None:
        """Count one refusal.

        Args:
            code: OpenAI error code.
            tenant: Tenant, or None for an unrecognised key (reported as ``unknown``).
        """
        self._denied.add(1, {"code": code, "tenant": tenant or "unknown"})


BREAKER_LEVEL = {BreakerState.CLOSED: 0, BreakerState.HALF_OPEN: 1, BreakerState.OPEN: 2}


class OtelResilienceMetrics:
    """``ResilienceEvents`` sink, plus a gauge of every circuit breaker.

    Metrics (Prometheus names): ``llmgw_provider_attempts_total`` (``outcome`` = ok, retryable,
    client_error), ``llmgw_fallbacks_total`` (``source`` → ``destination``) and
    ``llmgw_breaker_state`` (0 closed, 1 half-open, 2 open, per ``target``).
    """

    def __init__(
        self,
        meter: Meter,
        breaker_states: Callable[[], Mapping[str, BreakerState]] | None = None,
    ) -> None:
        """Create the instruments.

        Args:
            meter: Meter from ``Telemetry.meter()``.
            breaker_states: Returns ``provider:model`` → state, read at every export.
        """
        self._attempts = meter.create_counter(
            "llmgw.provider.attempts", unit="{call}", description="Provider calls, retries included"
        )
        self._fallbacks = meter.create_counter(
            "llmgw.fallbacks", unit="{fallback}", description="Moves to a fallback target"
        )
        self._breaker_states = breaker_states
        if breaker_states is not None:
            meter.create_observable_gauge(
                "llmgw.breaker.state",
                callbacks=[self._observe_breakers],
                description="Circuit breaker state: 0 closed, 1 half-open, 2 open",
            )

    def attempt(self, target: Target, status_code: int) -> None:
        """Count one provider call.

        Args:
            target: Provider and model called.
            status_code: Reply status.
        """
        if 200 <= status_code < 300:
            outcome = "ok"
        elif is_retryable(status_code):
            outcome = "retryable"
        else:
            outcome = "client_error"
        attrs: dict[str, str | int] = {
            "provider": target.provider,
            "model": target.model,
            "status_code": status_code,
            "outcome": outcome,
        }
        self._attempts.add(1, attrs)

    def fallback(self, source: Target, destination: Target) -> None:
        """Count a move to a fallback target.

        Args:
            source: Target given up.
            destination: Next target.
        """
        self._fallbacks.add(1, {"source": source.key, "destination": destination.key})

    def _observe_breakers(self, options: CallbackOptions) -> Iterable[Observation]:
        """Report every breaker's state at export time.

        Args:
            options: Callback options from the SDK (unused).

        Returns:
            One observation per breaker.
        """
        states = self._breaker_states() if self._breaker_states is not None else {}
        return [
            # The value encodes the state; a state label would leave stale series behind.
            Observation(BREAKER_LEVEL[state], {"target": key})
            for key, state in states.items()
        ]
