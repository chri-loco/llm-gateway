# Observability (OpenTelemetry)

With `LLMGW_OTEL_ENABLED=true` the gateway exports traces and metrics over OTLP/HTTP to
`LLMGW_OTEL_ENDPOINT` (the local `observability` container: Grafana OTel-LGTM).

## What is exported

| Signal | Source | Content |
|---|---|---|
| Server spans | FastAPI instrumentation | One span per request (`/health` excluded), with `llmgw.request_id`, `llmgw.tenant`, `llmgw.feature`, `llmgw.provider`, `llmgw.model`, `llmgw.tokens.prompt`, `llmgw.tokens.completion`, `llmgw.cost_usd`, `llmgw.cache.status`, `llmgw.cache.kind`, `llmgw.cache.similarity`, `llmgw.cache.tokens_saved`, `llmgw.cache.verifier_tokens` (never the prompt or the cached text) |
| Client spans | httpx instrumentation of the provider client | One child span per provider call: method, URL, status, duration |
| HTTP metrics | FastAPI instrumentation | Request duration and active requests per route |
| Business metrics | `OtelUsageMetrics` | `llmgw.requests`, `llmgw.tokens` (`type`=prompt/completion), `llmgw.cost` (USD), `llmgw.provider.latency` (ms histogram; on cache hits the lookup time), `llmgw.cache.tokens_saved`, `llmgw.cache.cost_saved` (USD), `llmgw.cache.verifier_cost` (USD); attributes `tenant`, `feature`, `provider` (`cache` on hits), `model`, `status_code`, `cache_status`, `cache_kind` (`exact`/`semantic`/`none`) |

Prompts, completions and API keys are never put in spans or metric attributes.

## Modules

| Module | Logic |
|---|---|
| `app/infra/telemetry.py` | `create_telemetry` builds a `TracerProvider` (batch span export to `/v1/traces`) and a `MeterProvider` (export every 10 s to `/v1/metrics`) with `service.name`/`service.version`. Providers are passed explicitly to the instrumentations rather than installed globally, so tests and several app instances never mix telemetry. `Telemetry.shutdown()` flushes on exit. `OtelUsageMetrics` is the metrics `UsageSink`. |
| `app/main.py` | Instruments the app at creation and the provider HTTP client in the lifespan, when enabled. |

## Where to look

- Grafana http://localhost:3000 → Explore → **Tempo**: search `service.name = llm-gateway` for traces.
- Grafana → Explore → **Prometheus**: e.g. `sum by (tenant) (llmgw_cost_USD_total)` or
  `histogram_quantile(0.95, sum by (le) (rate(llmgw_provider_latency_milliseconds_bucket[5m])))`.
  Metric names are translated by the collector (dots → underscores, unit and `_total` suffixes).

Dashboards and alerting arrive with M3.
