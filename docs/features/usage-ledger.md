# Usage ledger and cost attribution

Every request that reaches the provider produces one `UsageRecord`: who (tenant, feature, prompt
version), what (provider, model, status), how much (tokens, cost at list price) and how long
(provider latency). Records are queued in memory after the response is sent and flushed to every
configured sink in batches, every `LLMGW_USAGE_FLUSH_INTERVAL_S` (default 0.5 s).

## Cost

| Module | Logic |
|---|---|
| `app/domain/pricing.py` | `cost_usd = (prompt_tokens × input_price + completion_tokens × output_price) / 1M`, in `Decimal` (no float rounding). Prices are **list prices** even on free tiers, so the ledger shows what the traffic would cost in production and later milestones can measure savings (cache, cascade). A model without a known price gets `cost_usd = None`, never 0, so unknown costs are visible. Default table: Groq `openai/gpt-oss-20b` $0.17 / $0.36 and `openai/gpt-oss-120b` $0.33 / $0.71 per 1M tokens (checked 2026-12-10 on console.groq.com/docs/models). |
| `app/domain/usage.py` | `RequestContext` (request id + attribution, validated lengths) and `UsageRecord` (frozen; non-negative tokens and latency; `cache_status` `hit`/`miss`/`bypass`; on hits `cache_kind`, `cache_similarity`, `tokens_saved` and `cost_saved_usd` (list price of the cached answer); `verifier_tokens` and `verifier_cost_usd` for semantic-candidate checks, so the cache's own cost is never hidden). On a hit `provider` is `cache` and billed tokens and `cost_usd` are 0. Cascade: `cascade_tier`, `cascade_reason`, `escalated`, `escalation_tokens`, `escalation_cost_usd` (the rejected small-tier answer, paid for and counted in budgets); see [cascade.md](cascade.md). Governance: `key_id` (virtual key used) and `pii_entities` (distinct PII values masked); see [governance.md](governance.md). Routing: `served_model` (the model that answered; differs from `model` after a fallback, and the cost uses its price), `attempts` (provider calls, retries and fallbacks included; 0 on hits), `fallback`. |

## Sinks

| Module | Logic |
|---|---|
| `app/services/usage.py` | `BufferedUsageSink` is the only sink the API sees: `record` appends to an in-memory queue (no I/O) and a background task, started and stopped by the app lifespan, flushes the queue every `interval_s` in batches of up to 500. Sinks that implement `BatchUsageSink.record_many` (the ledger, the spend counters) get one call per batch; the others get one `record_usage` call per record. `record_usage` sends a record to each sink in turn; a failing sink is logged (`WARNING`, with traceback) and skipped, the others still run. On shutdown the loop stops and what is left is flushed. **Why:** writing the row and the spend counter per request cost ~3.4 ms of the gateway's overhead, because that I/O shared the event loop with the next requests ([benchmarks.md](benchmarks.md)). **Trade-offs:** a crash loses at most one interval of records, and budget counters lag by as much (budgets were already enforced before the request, so the overshoot bound barely moves). The queue is bounded (50,000 records): while a database is down, further records are dropped and counted, and the count is logged at the next flush, instead of memory growing without limit. |
| `app/infra/usage_repository.py` | `SqlUsageRepository.record_many` inserts a batch with one multi-row `INSERT` in one transaction (all or nothing: a duplicate `request_id` rejects the batch, which is logged and skipped); `record` inserts one row. `request_id` is unique, so a duplicate insert is rejected instead of double-counting. `tenant_spend(tenant, start, end)` sums `cost_usd + verifier_cost_usd + escalation_cost_usd` over a time range: the source of truth that budget counters are rebuilt from. |
| `app/infra/db.py` | SQLAlchemy Core tables `usage_records` (indexes on `tenant`, `created_at` and `(tenant, created_at)` for per-tenant and per-period cost queries; `cost_usd` `NUMERIC(18,10)`), `tenants` and `api_keys` (see [governance.md](governance.md)) and `create_engine` (async, lazy, `pool_pre_ping`). |
| `app/infra/telemetry.py` | `OtelUsageMetrics` exports the same record as metrics; see [observability.md](observability.md). |

## Schema migrations

Alembic, in `migrations/` (`alembic.ini` at the root). `migrations/env.py` reads the database URL
from `Settings` (`.env`), never from `alembic.ini`. `make migrate` applies them; `make dev` runs it
automatically. New migrations: `uv run alembic revision --autogenerate -m "..."` (ruff fixes and
formats the generated file). `uv run alembic check` fails if the code schema and the database differ.

## Querying

```sql
-- cost and tokens per tenant and feature, last 24 h
SELECT tenant, feature, count(*) AS requests,
       sum(prompt_tokens + completion_tokens) AS tokens, sum(cost_usd) AS cost_usd
FROM usage_records
WHERE created_at > now() - interval '24 hours'
GROUP BY tenant, feature ORDER BY cost_usd DESC NULLS LAST;
```
