# llm-gateway

[![tests](https://github.com/chri-loco/llm-gateway/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/chri-loco/llm-gateway/actions/workflows/tests.yml)
![Python](https://img.shields.io/badge/python-3.12-blue)
[![uv](https://img.shields.io/badge/deps-uv-6340ac)](https://docs.astral.sh/uv/)
[![ruff](https://img.shields.io/badge/lint-ruff-d7ff64)](https://docs.astral.sh/ruff/)

> **An OpenAI-compatible proxy that cuts LLM cost by _TBD_% and keeps serving through provider outages, with _TBD_ ms of added latency.**
>
> 🚧 Work in progress: numbers below are filled in from benchmarks as each milestone lands.

Every team that ships LLM features rebuilds the same plumbing: caching, retries, provider fallback,
cost tracking, and API keys scattered across apps. `llm-gateway` puts that plumbing in one place.
Apps change only their `base_url`.

## Results

| Metric | Target | Measured |
|---|---|---|
| Tokens served from cache | — | _TBD_ |
| Semantic cache false-hit rate (LLM judge) | < 2% | _TBD_ |
| Requests resolved without the large model (cascade) | — | _TBD_ |
| Cost saved vs. direct calls to the large model | — | _TBD_ |
| Proxy latency overhead (p50 / p95) | < 10 ms | _TBD_ |
| Max throughput (req/s, Locust) | — | _TBD_ |
| Availability during simulated provider outage | > 99% | _TBD_ |

Demo video (90 s): _coming soon_. It shows the chaos endpoint taking a provider down and the fallback happening live in Grafana.

## Architecture

```mermaid
flowchart LR
    App[Client app<br/>OpenAI SDK] -->|base_url| GW

    subgraph GW[llm-gateway]
        direction TB
        Auth[Auth + tenant<br/>virtual keys] --> RL[Rate limit / budget]
        RL --> Cache{Cache<br/>exact + semantic}
        Cache -->|miss| Router[Cascade router]
        Router --> Res[Retry + fallback<br/>circuit breaker]
    end

    Cache <--> Redis[(Redis Stack)]
    RL <--> Redis
    Router --> Ollama[Ollama<br/>small local model]
    Res --> OpenAI[OpenAI]
    Res --> Azure[Azure OpenAI]
    Res --> Anthropic[Anthropic]
    Res --> Mistral[Mistral]

    GW --> PG[(Postgres<br/>usage ledger)]
    GW -.OTLP.-> OTel[OTel Collector]
    OTel --> Prom[Prometheus]
    OTel --> Tempo[Tempo]
    Prom --> Grafana
    Tempo --> Grafana
```

Request path: authenticate the virtual key and resolve the tenant, check rate limit and budget, look up
the exact cache then the semantic cache, let the cascade router decide between the small and the large
model, call the provider with retry, fallback and circuit breaker, then record usage and cost.

## Features

- **OpenAI-compatible API**: `POST /v1/chat/completions` (works with the official OpenAI SDKs;
  streaming and `GET /v1/models` planned).
- **Usage ledger and cost attribution**: one Postgres row per request with tokens, list-price cost,
  latency, tenant and feature (from `X-LLMGW-*` headers).
- **Exact + semantic cache** on Redis Stack. The key includes model, temperature, tools, prompt version
  and tenant, so one team is never served another team's answer.
- **Resilience**: retries only on retryable errors (429, 5xx, timeouts) with exponential backoff and jitter;
  automatic fallback across providers (e.g. Azure 429 → Anthropic).
- **Circuit breaker** per provider (closed → open → half-open), probing with a few test requests.
- **Rate limit and budget** per virtual key / tenant; cost attributed per tenant and feature via request metadata.
- **Model cascade**: rules and a small model (Ollama) handle simple requests; the large model only sees ambiguous ones.
- **Chaos endpoint** to simulate a provider outage during demos.
- **Observability**: OpenTelemetry traces and metrics, Grafana dashboard for cost, p95 latency, cache hit rate.
- **Centralised provider keys**, optional PII masking.

## Quickstart

Requirements: Docker, [uv](https://docs.astral.sh/uv/), `make` (optional; on Windows `winget install ezwinports.make`).

```bash
# 1. Create a free Groq API key (console.groq.com/keys) and copy it to the clipboard
make key                    # stores it in .env from the clipboard; the value is never printed
make dev                    # .env + infra (healthy) + migrations + gateway on :8000
```

Without `make`: `uv run python scripts/init_env.py && docker compose up -d --wait && uv run alembic upgrade head && uv run dev`.
`make env` creates `.env` once and later only appends new variables; existing values are never changed.

Use it from any OpenAI client:

```python
from openai import OpenAI

# No gateway auth yet (M4): any api_key string works; the provider key stays in the gateway.
client = OpenAI(base_url="http://localhost:8000/v1", api_key="unused")
reply = client.chat.completions.create(
    model="openai/gpt-oss-120b",
    messages=[{"role": "user", "content": "Hello"}],
    extra_headers={
        "X-LLMGW-Tenant": "team-search",
        "X-LLMGW-Feature": "onboarding-chat",
        "X-LLMGW-Prompt-Version": "v3",
    },
)
```

Every call adds a row to the Postgres usage ledger (tokens, cost, latency, tenant, feature) and a
trace in Grafana. See [docs/features/](docs/README.md#features).

### Local services

| Service | URL |
|---|---|
| Gateway | http://localhost:8000 (`/health`, `/docs`) |
| Grafana | http://localhost:3000 |
| Prometheus | http://localhost:9090 |
| OTLP (gRPC / HTTP) | `localhost:4317` / `localhost:4318` |
| Redis Insight | http://localhost:8001 |
| Postgres | `localhost:5432` |
| Ollama (`make cascade`) | http://localhost:11434 |

All ports are bound to `127.0.0.1`. Ollama is behind the compose profile `cascade` so the default
stack stays light until M5.

## Configuration

All configuration is via environment variables; `.env.example` documents each one.
Secrets have no defaults: `docker compose` fails fast if they are missing.

## Development

```bash
uv sync                  # install deps
uv run dev               # run the gateway with reload
uv run ruff check .      # lint + Google-style docstrings
uv run mypy              # strict type check
uv run pytest --cov      # tests + coverage
make test                # all of the above + compose validation (same as CI)
```

How each part works is documented in [docs/](docs/README.md).

Project layout:

```
app/
  main.py        # app factory, GET /health
  dev.py         # `uv run dev` launcher
  config.py      # settings from env (LLMGW_*)
  api/           # HTTP routers and handlers
  domain/        # Pydantic models and pure logic (no I/O)
  services/      # use cases and orchestration
  infra/         # providers, Redis, Postgres, OTel
tests/           # 1:1 mirror of app/
```

## Design decisions

| Decision | Why | Trade-off |
|---|---|---|
| OpenAI-compatible API instead of a custom one | Zero-code adoption: apps only change `base_url` | Provider-specific features must be mapped onto the OpenAI schema |
| Tenant inside the cache key | Prevents cross-tenant data leaks | Lower hit rate when teams ask the same questions |
| Redis Stack for both exact and semantic cache | One store, one network hop, vector search built in | Less tuning than a dedicated vector DB |
| Postgres usage ledger next to Prometheus | Exact per-request cost attribution and auditing; Prometheus only keeps aggregates | One more write per request (done off the hot path) |
| Retry only on retryable errors | Retrying a 400 wastes tokens and latency | Must classify errors per provider |
| `grafana/otel-lgtm` all-in-one container for local observability | One service instead of four (collector, Prometheus, Tempo, Grafana), pre-wired | Dev only: production would run the components separately |
| Python first, Rust hot path only if profiling demands it | Ship fast, optimise what is measured | Python overhead must be measured against the < 10 ms target |

## What didn't work

_To be filled in as experiments are discarded: what was tried, the number that ruled it out, and what replaced it._

## Roadmap

- [x] M0: Scaffolding: uv project, layered layout, lint/types/tests, compose infra, CI
- [x] M1: `/v1/chat/completions` pass-through to one provider, usage ledger, OTel
- [ ] M2: Exact + semantic cache, false-hit evaluation with an LLM judge
- [ ] M3: Retry, fallback, circuit breaker, chaos endpoint, Grafana dashboard
- [ ] M4: Virtual keys, rate limit, budgets, PII masking
- [ ] M5: Model cascade (rules → small model → large model), cost-saving evaluation.
  The small tier is any OpenAI-compatible endpoint: e.g. Groq `gpt-oss-20b` → `gpt-oss-120b`
  (separate free quotas), or a tiny Ollama model on CPU for offline dev
- [ ] M6: Locust benchmarks, demo video
- [ ] Extra: Rust hot path with performance comparison
