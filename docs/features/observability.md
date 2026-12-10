# Observability (OpenTelemetry)

With `LLMGW_OTEL_ENABLED=true` the gateway exports traces and metrics over OTLP/HTTP to
`LLMGW_OTEL_ENDPOINT` (the local `observability` container: Grafana OTel-LGTM).

## What is exported

| Signal | Source | Content |
|---|---|---|
| Server spans | FastAPI instrumentation | One span per request (`/health` excluded; no child spans per ASGI `send`/`receive` message, which cost ~1 ms per request and told nothing), with `llmgw.request_id`, `llmgw.tenant`, `llmgw.feature`, `llmgw.provider`, `llmgw.model`, `llmgw.tokens.prompt`, `llmgw.tokens.completion`, `llmgw.cost_usd`, `llmgw.cache.status`, `llmgw.cache.kind`, `llmgw.cache.similarity`, `llmgw.cache.tokens_saved`, `llmgw.cache.verifier_tokens`, `llmgw.attempts`, `llmgw.fallback`, `llmgw.served_model`, `llmgw.key_id`, `llmgw.pii.entities`, `llmgw.cascade.tier`, `llmgw.cascade.reason`, `llmgw.cascade.escalated` (never the prompt, the cached text, the key or the masked values) |
| Client spans | httpx instrumentation of the provider client | One child span per provider call: method, URL, status, duration |
| HTTP metrics | FastAPI instrumentation | Request duration and active requests per route |
| Business metrics | `OtelUsageMetrics` | `llmgw.requests`, `llmgw.tokens` (`type`=prompt/completion), `llmgw.cost` (USD), `llmgw.provider.latency` (ms histogram; on cache hits the lookup time), `llmgw.cache.tokens_saved`, `llmgw.cache.cost_saved` (USD), `llmgw.cache.verifier_cost` (USD), `llmgw.pii.entities` (`tenant`, `feature` only), `llmgw.cascade.escalation_cost` (USD, plus `reason`); attributes `tenant`, `feature`, `provider` (`cache` on hits), `model`, `status_code`, `cache_status`, `cache_kind` (`exact`/`semantic`/`none`), `fallback`, `cascade_tier` (`small`/`large`/`none`) |
| Governance metrics | `OtelAccessMetrics` | `llmgw.access.denied` (requests refused before any provider call; `code` = invalid_api_key / auth_unavailable / rate_limit_exceeded / insufficient_quota, `tenant` or `unknown`) |
| Resilience metrics | `OtelResilienceMetrics` | `llmgw.provider.attempts` (every provider call, retries included; `provider`, `model`, `status_code`, `outcome` = ok/retryable/client_error), `llmgw.fallbacks` (`source`, `destination`), `llmgw.breaker.state` (gauge: 0 closed, 1 half-open, 2 open, per `target`) |

Prompts, completions and API keys are never put in spans or metric attributes.

## Modules

| Module | Logic |
|---|---|
| `app/infra/telemetry.py` | `create_telemetry` builds a `TracerProvider` (batch span export to `/v1/traces`) and a `MeterProvider` (export every 10 s to `/v1/metrics`) with `service.name`/`service.version`. Providers are passed explicitly to the instrumentations rather than installed globally, so tests and several app instances never mix telemetry. `Telemetry.shutdown()` flushes on exit. `OtelUsageMetrics` is the metrics `UsageSink`; `OtelAccessMetrics` implements `AccessEvents` for the access service; `OtelResilienceMetrics` implements `ResilienceEvents` for the router and reads the breaker states at each export. |
| `app/main.py` | Instruments the app at creation and the provider HTTP client in the lifespan, when enabled. |

## Dashboard

`observability/grafana/dashboards/llm-gateway.json` is provisioned into Grafana by
`observability/grafana/llm-gateway-dashboards.yaml`, both mounted read-only by
`docker-compose.yml`: Grafana → Dashboards → **llm-gateway** (http://localhost:3000/d/llmgw-overview).
To change it, edit the JSON in the repo; Grafana reloads it within 30 s. `tests/test_dashboard.py` fails if a
panel queries a metric the gateway does not export, or if an exported metric has no panel.

| Row | Panels |
|---|---|
| Overview | requests/s, error rate, cache hit rate, cost and cache savings (net of verifier cost) over the range, fallbacks |
| Traffic and latency | requests/s by status; p50/p95 latency by cache status |
| Resilience | provider calls by outcome (retries visible), fallbacks by source → destination, circuit breaker state timeline |
| Cost and cache | cost per tenant (USD/h), requests by cache status and kind, tokens billed vs served from cache |
| Model cascade | `auto` requests by tier, cascade cost vs rejected small answers |
| Governance | requests refused by code (invalid key, rate limit, budget), PII values masked per tenant |

## Where to look

- Grafana http://localhost:3000 → Explore → **Tempo**: search `service.name = llm-gateway` for traces.
- Grafana → Explore → **Prometheus**: e.g. `sum by (tenant) (llmgw_cost_USD_total)` or
  `histogram_quantile(0.95, sum by (le) (rate(llmgw_provider_latency_milliseconds_bucket[5m])))`.
  Metric names are translated by the collector (dots → underscores, unit and `_total` suffixes).

Dashboards and alerting arrive with M3.
