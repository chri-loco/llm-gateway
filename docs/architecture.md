# Architecture

## Layers

The code in `app/` is split into four layers plus a thin composition root. Dependencies point inwards:
`domain` knows nothing about the others.

```mermaid
flowchart TD
    root["composition root<br/>app/main.py · app/dev.py · app/config.py"] --> api
    api["api/<br/>HTTP routers, auth deps"] --> services
    api --> domain
    services["services/<br/>use cases"] --> domain
    infra["infra/<br/>providers, Redis, Postgres, OTel"] --> domain
    root --> infra
    domain["domain/<br/>models, pure logic, ports (Protocol)"]
```

| Layer | Responsibility | Rule |
|---|---|---|
| `app/api/` | Translate HTTP to use-case calls and back; authentication | No business logic |
| `app/services/` | Orchestrate a use case: cache lookup, routing, fallback, budget checks | Depends on `Protocol` ports, not concrete classes |
| `app/domain/` | Pydantic models and pure functions: cache key, backoff, breaker state, cost | No I/O, no clock, no env reads |
| `app/infra/` | Implement the ports: provider HTTP clients, Redis, Postgres, OpenTelemetry | Only place that talks to the outside world |

Why: pure `domain` logic is tested with plain unit tests, and swapping a provider or a store only
touches `infra/` plus the wiring.

## Composition root

| Module | Logic |
|---|---|
| `app/main.py` | `create_app(settings)` is the only place that knows concrete classes. At creation: telemetry (if enabled), error handlers, routes, `GET /health` (liveness: `{"status": "ok", "version": ...}`, touches no dependency). In the lifespan: the database engine when the ledger or auth needs it, one shared Redis client when the cache, rate limits or budgets need it (`_create_redis`), one shared `httpx.AsyncClient` (provider timeout), the governance service (`_create_access`: key store, Redis rate limiter, spend counters rebuilt from the ledger, refusal metrics; only with auth on), the cache (`_create_cache`: vector index, embedding model warm-up, LLM verifier on the same provider; a failure there is logged and leaves the gateway running with the exact cache or none), the providers (primary and optional secondary, each wrapped by the chaos injector when `LLMGW_CHAOS_ENABLED`), the `ProviderRouter` (retries, breakers, fallbacks; resilience metrics when telemetry is on), the model cascade (`CascadeProvider`, when enabled) on top of the router, `ChatService` with a UTC clock on top of the cascade, and the usage sinks in a fixed order: Postgres ledger, then spend counters (so a counter rebuilt from the ledger is complete), then OTel metrics, each optional. `ChatService` gets PII masking when enabled; on shutdown it closes Redis, disposes the engine and flushes telemetry. There is no module-level `app`: uvicorn calls the factory, so importing the module has no side effects (tests never pick up the developer's `.env`). |
| `app/config.py` | `Settings` (pydantic-settings) reads `LLMGW_*` env vars and the local `.env`; Postgres credentials reuse the compose `POSTGRES_*` variables and build `database_url` (URL-encoded). The API key is a `SecretStr`, never shown in `repr` or logs. `get_settings()` caches it, so config is read once per process. See [configuration.md](configuration.md). |
| `app/dev.py` | `main()` is the `uv run dev` entry point (`[project.scripts]`). It reads `Settings` and starts uvicorn on the factory `app.main:create_app` (`factory=True`) with host, port and reload from config. Uvicorn is never launched by hand. |

## Module map by feature

| Feature | Modules | Page |
|---|---|---|
| Chat completions | `app/api/chat.py`, `app/api/errors.py`, `app/api/deps.py`, `app/domain/chat.py`, `app/domain/ports.py`, `app/services/chat.py`, `app/infra/providers/openai_compatible.py` | [features/chat-completions.md](features/chat-completions.md) |
| Usage ledger and cost | `app/domain/pricing.py`, `app/domain/usage.py`, `app/services/usage.py`, `app/infra/db.py`, `app/infra/usage_repository.py` | [features/usage-ledger.md](features/usage-ledger.md) |
| Observability | `app/infra/telemetry.py` | [features/observability.md](features/observability.md) |
| Governance | `app/domain/access.py`, `app/domain/ratelimit.py`, `app/domain/pii.py`, `app/services/access.py`, `app/infra/key_repository.py`, `app/infra/redis_ratelimit.py`, `app/infra/spend.py`, `app/api/admin.py`, `app/api/deps.py` | [features/governance.md](features/governance.md) |
| Model cascade | `app/domain/cascade.py`, `app/services/cascade.py`, `scripts/eval_cascade.py` | [features/cascade.md](features/cascade.md) |
| Native PII engine (Rust) | `app/infra/native.py`, `native/` (PyO3 crate), `scripts/bench_pii.py` | [features/native-pii.md](features/native-pii.md) |
| Resilience | `app/domain/resilience.py`, `app/domain/chaos.py`, `app/services/router.py`, `app/infra/chaos.py`, `app/api/admin.py` | [features/resilience.md](features/resilience.md) |
| Response cache | `app/domain/cache.py`, `app/infra/redis_cache.py`, `app/infra/embeddings.py`, `app/infra/llm_verifier.py`, `scripts/eval_semantic_cache.py` | [features/cache.md](features/cache.md) |

## Request flow (target design)

Built milestone by milestone: M1 validation, provider call and usage; M2 cache; M3 resilience;
M4 keys, rate limits, budgets and PII masking; M5 model cascade.

```mermaid
sequenceDiagram
    participant C as Client (OpenAI SDK)
    participant A as api
    participant S as services
    participant R as Redis
    participant P as Provider
    C->>A: POST /v1/chat/completions
    A->>S: virtual key
    S->>R: rate limit (token bucket) + tenant spend vs budget
    S-->>A: tenant, or 401 / 429
    A->>S: request + tenant (PII masked when enabled)
    S->>R: exact cache, then semantic candidate + LLM verification
    alt cache hit
        R-->>S: cached response
    else miss
        S->>S: cascade (model auto): rules → small tier → gate → large tier
        S->>P: call with retry, fallback, circuit breaker
        P-->>S: response
        S->>R: store in cache
    end
    S-->>A: response + usage (tokens, cost)
    A-->>C: OpenAI-format response
```

## Support scripts

| Module | Logic |
|---|---|
| `scripts/init_env.py` | `make env`. Creates `.env` from `.env.example`: `render_env()` copies every line and fills only the **empty** required secrets (`POSTGRES_PASSWORD`, `REDIS_PASSWORD`, `LLMGW_ADMIN_TOKEN`) with `secrets.token_urlsafe(24)`. On an existing `.env`, `init_env()` appends only the variables added to `.env.example` since (`missing_lines()`), never changing existing values, so new milestones propagate their settings. `main()` reports created / added N / untouched and never prints values. |
| `scripts/set_secret.py` | `make key`. Reads a secret from the clipboard (or `--stdin`) and upserts `KEY=value` into `.env` (`upsert_env_line()`: replaces an existing assignment or appends one; rejects invalid names and empty or multi-line values). With `--expect-prefix` (`make key` uses `gsk_`, overridable with `KEY_PREFIX=...`) it refuses anything else on the clipboard and writes nothing. Prints only the value's length, so the key never appears in the terminal, shell history or an assistant chat. |

## Local infrastructure

Defined in `docker-compose.yml`; ports bound to `127.0.0.1`, data in named volumes. Image tags are
pinned to exact versions; bump them deliberately in their own commit.

| Service | Image | Role | Health check |
|---|---|---|---|
| `redis` | `redis/redis-stack:7.4.0-v8` | Exact + semantic cache, rate-limit and budget counters | `redis-cli ping` with password |
| `postgres` | `postgres:17.12-alpine` | Usage ledger, virtual keys, tenants, budgets | `pg_isready` |
| `observability` | `grafana/otel-lgtm:0.42.0` | OTel Collector, Prometheus, Tempo, Grafana in one container | Grafana `/api/health` + Prometheus `/-/ready` |
| `ollama` (profile `cascade`) | `ollama/ollama:0.40.21` | Small local model, first cascade tier | `ollama list` |

Startup times measured on the dev machine: first boot ~3.5 min (Grafana downloads its plugins into
the volume), later boots ~35 s.
