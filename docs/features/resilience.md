# Resilience: retry, circuit breaker, fallback, chaos

A provider that rate-limits, errors or hangs should cost the client a little latency, not a failed
request. The gateway retries what can succeed on a second try, stops hammering a target that keeps
failing, and moves to another model or provider. A chaos switch breaks providers on purpose, to
prove it works.

## Flow (`app/services/router.py`)

`complete(request)` starts the chain at the primary provider; `complete_on(target, request)` starts it
at any configured `provider:model` (used by the model cascade for its tiers).

`ProviderRouter` is itself a `ChatProvider`, so `ChatService` does not know it exists. For each
request it walks a **target chain** (`provider:model`):

```text
chain = [primary:<requested model>] + LLMGW_FALLBACK_MODELS[<requested model>]

for target in chain:
    breaker open?  → skip it (no call)
    call → 2xx                       → return it
         → 4xx (not 408/425/429)     → return it now: the request is wrong, retrying cannot help
         → 408/425/429/5xx/timeout   → breaker.record_failure; retry after backoff while
                                       attempts < LLMGW_RETRY_MAX_ATTEMPTS, the wait fits
                                       LLMGW_RETRY_MAX_DELAY_S, the total stays within
                                       LLMGW_RETRY_BUDGET_S and the breaker stays closed;
                                       otherwise move to the next target
all failed  → return the last failure; every breaker open → 503 `circuit_open`
```

The reply carries `served_model`, `attempts` (all provider calls) and `fallback`. The client sees
them as `X-LLMGW-Served-By: groq:openai/gpt-oss-20b`, `X-LLMGW-Attempts` and `X-LLMGW-Fallback: true`.
The ledger stores them (`served_model`, `attempts`, `fallback`), and the cost is computed at the
**served** model's price. A fallback answer is **never cached**: it comes from a different, usually
weaker, model, and caching it would keep serving it for the TTL after the primary recovers.

The breaker registry is bounded (`MAX_BREAKERS` = 1024). Model names come from clients, so
the closed breakers (which hold no useful state) are evicted first.

## Policy (`app/domain/resilience.py`)

| Piece | Logic |
|---|---|
| `is_retryable` | 408, 425, 429 and every 5xx. The provider client turns timeouts into 504 and network errors into 502, so they are retried too. |
| `backoff_delay` | Exponential backoff with **full jitter**: a random wait in `[0, min(max, base × 2^(retry-1)))`. Jitter spreads the retries of many clients instead of synchronising them into waves. A provider's `Retry-After` (parsed by `app/infra/providers/openai_compatible.py`) wins when it fits `LLMGW_RETRY_MAX_DELAY_S`. When it is longer (Groq can ask for minutes once a daily quota is spent), the router falls back at once instead of holding the client. |
| `CircuitBreaker` | One per target, in memory, per gateway process. `LLMGW_BREAKER_FAILURE_THRESHOLD` consecutive retryable failures → **open** (target skipped, no call) for `LLMGW_BREAKER_COOLDOWN_S` → **half-open**, with up to `LLMGW_BREAKER_PROBES` concurrent trial requests → a success closes it, a failure reopens it. 2xx and client errors count as success: the provider is healthy. Time is passed in, so tests drive it without sleeping. |
| `Target`, `fallback_chain` | `provider:model`, split on the first colon (model ids such as `openai/gpt-oss-120b:free` contain colons). The chain starts with the primary provider and drops duplicates. |

Breakers are keyed by provider **and model** because quotas and outages are often per model: on
Groq's free tier every model has its own limits, so `gpt-oss-120b` can be exhausted while
`gpt-oss-20b` still works.

## Providers and fallbacks (`app/main.py`, `app/config.py`)

- **Primary**: `LLMGW_PROVIDER_*`.
- **Secondary** (optional): `LLMGW_SECONDARY_PROVIDER_NAME`, `..._BASE_URL`, `..._API_KEY`, any
  OpenAI-compatible API (e.g. OpenRouter).
- **Fallbacks**: `LLMGW_FALLBACK_MODELS`, JSON mapping a requested model to ordered
  `provider:model` targets. Default: `{"openai/gpt-oss-120b": ["groq:openai/gpt-oss-20b"]}`,
  which needs no extra account. A typo or an unknown provider fails at startup (`Settings`
  validation), not at the first outage.

The semantic-cache verifier calls the primary provider directly, without the router: it must fail
fast, since a failed verification is only a cache miss.

## Chaos (`app/domain/chaos.py`, `app/infra/chaos.py`, `app/api/admin.py`)

With `LLMGW_CHAOS_ENABLED=true`, every provider is wrapped in `ChaosProvider`, which reads the
provider's `ChaosSetting` from `ChaosControl` on each call:

| mode | Injected behaviour |
|---|---|
| `down` | 503, as in an outage |
| `rate_limit` | 429 with `Retry-After: retry_after_s` |
| `timeout` | waits `latency_ms`, then 504 |
| `latency` | waits `latency_ms`, then calls the provider |
| `off` | pass-through |

`failure_rate` (0-1) makes a provider flaky instead of dead, and `models` restricts chaos to some
models. Injected failures look exactly like real ones, so retries, breakers, metrics and the ledger
react as they would in production. Chaos lives in memory in one process and resets on restart.

## Admin API (`app/api/admin.py`, `app/api/deps.py`)

All routes need `X-LLMGW-Admin-Token: $LLMGW_ADMIN_TOKEN`, compared in constant time
(`require_admin`). With no token configured, the whole admin API returns 404; with a wrong token, 401.
`make env` generates a random token.

| Route | Effect |
|---|---|
| `GET /admin/providers` | `breakers` (`provider:model` → `closed` / `open` / `half_open`) and `chaos` (per-provider settings, or null when chaos is disabled) |
| `PUT /admin/chaos/{provider}` | Body: a `ChaosSetting`, e.g. `{"mode": "down", "models": ["openai/gpt-oss-120b"]}`. Returns 404 for an unknown provider, 409 when chaos is disabled, 422 for an invalid body |
| `DELETE /admin/chaos` | Chaos off everywhere |

## Metrics and dashboard

`OtelResilienceMetrics` (`app/infra/telemetry.py`) receives the router's `ResilienceEvents`
(`app/domain/ports.py`): `llmgw_provider_attempts_total` (`outcome` = ok / retryable / client_error),
`llmgw_fallbacks_total` (`source` → `destination`) and the gauge `llmgw_breaker_state`
(0 closed, 1 half-open, 2 open, per `target`). The state is the value, not a label, so a state
change leaves no stale series behind. See [observability.md](observability.md) for the
provisioned Grafana dashboard.

## Measured (2026-12-10, Groq free tier, chaos on `gpt-oss-120b`)

| Scenario | Result |
|---|---|
| 120b rate-limited (`Retry-After` 0.2 s) | 3 attempts on 120b, then 20b answers: 4 calls, 876 ms |
| 5 consecutive failures | Breaker opens; next requests skip 120b: 1 call, 154 ms |
| 120b fails 50% of calls, 30 requests | **30/30 served (100%)**, p50 442 ms, p95 746 ms, 1.4 calls per request; 17 served by 20b (the breaker opened once for 30 s) |
| Every model down | 503 after 3 calls, about 0.8 s (120b skipped, breaker open) |
| Cooldown elapsed | Half-open probe on 120b succeeds, breaker closes |
