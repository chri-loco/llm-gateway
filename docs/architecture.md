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
| `app/main.py` | `create_app()` builds the FastAPI app and registers routes. Exposes `GET /health`, which returns `{"status": "ok", "version": <package version>}` without touching any dependency (liveness, not readiness). The module-level `app` is what the server imports. |
| `app/config.py` | `Settings` (pydantic-settings) reads `LLMGW_*` env vars and the local `.env`. `get_settings()` builds it once and caches it (`lru_cache`), so config is read once per process. See [configuration.md](configuration.md). |
| `app/dev.py` | `main()` is the `uv run dev` entry point (`[project.scripts]`). It reads `Settings` and starts uvicorn on `app.main:app` with host, port and reload from config. Uvicorn is never launched by hand. |

## Request flow (target design)

Built milestone by milestone; today only `GET /health` exists.

```mermaid
sequenceDiagram
    participant C as Client (OpenAI SDK)
    participant A as api
    participant S as services
    participant R as Redis
    participant P as Provider
    C->>A: POST /v1/chat/completions
    A->>S: authenticated request + tenant
    S->>R: rate limit / budget check
    S->>R: exact cache, then semantic cache
    alt cache hit
        R-->>S: cached response
    else miss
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
| `scripts/init_env.py` | Creates `.env` from `.env.example` (`make env`). `render_env()` copies every line and fills only the **empty** required secrets (`POSTGRES_PASSWORD`, `REDIS_PASSWORD`) with `secrets.token_urlsafe(24)`. `init_env()` never overwrites an existing `.env`; `main()` prints whether it created the file and never prints secret values. |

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
