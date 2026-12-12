# llm-gateway

[![tests](https://github.com/chri-loco/llm-gateway/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/chri-loco/llm-gateway/actions/workflows/tests.yml)
![Python](https://img.shields.io/badge/python-3.12-blue)
[![uv](https://img.shields.io/badge/deps-uv-6340ac)](https://docs.astral.sh/uv/)
[![ruff](https://img.shields.io/badge/lint-ruff-d7ff64)](https://docs.astral.sh/ruff/)

> **An OpenAI-compatible LLM proxy that answers 73% of real chatbot prompts from its cache, keeps
> serving when a provider fails half its calls, and adds 6 ms of latency.**

Every team that ships LLM features rebuilds the same plumbing: caching, retries, provider fallback,
cost tracking, and API keys scattered across apps. `llm-gateway` puts that plumbing in one place.
Apps change only their `base_url`.

| Problem in production | What the gateway does | Measured |
|---|---|---|
| **Cost**: the same questions are paid for again and again | Exact + semantic cache (embeddings, then an LLM verifier); cascade small → large model | 72.8% of 63,796 public benchmark prompts served from cache at 4.9% error; 80% of requests never reach the large model |
| **Reliability**: a provider outage takes the product down | Retries with backoff, fallback to another model, circuit breaker | 100% availability with the primary model failing 50% of calls |
| **Control**: who spends what, and can one client burn the budget | Virtual keys per tenant, rate limits, monthly budgets, a ledger row per request | 6.1 ms p50 overhead with every feature on |
| **Privacy**: users paste emails, IBANs, card numbers | PII masked before the provider and restored in the answer; optional Rust engine | 17–21× faster in Rust, byte-identical output |

## Results

| Metric | Target | Measured |
|---|---|---|
| Semantic cache on a public benchmark (vCache SemBenchmarkLmArena, 63,796 real prompts) | — | **72.8%** of requests served from cache at **4.9%** error rate (93% precision) with the verifier; similarity alone at the same error serves 62.6% ([details](docs/features/cache.md#results-on-sembenchmarklmarena-2026-12-12-bge-small-en-v15-verifier-gpt-oss-20b)) |
| Semantic cache false-hit rate (LLM judge) | < 2% | **0%** (0/29 near-misses) at 94% hit rate on paraphrases, 60 labeled pairs ([details](docs/features/cache.md#evaluation-scriptseval_semantic_cachepy)) |
| Requests resolved without the large model (cascade) | — | **80%** (48/60 mixed prompts); small answers judged as good as the large model's in 96% ([details](docs/features/cascade.md#measured-2026-12-10-groq-free-tier-gpt-oss-20b--gpt-oss-120b)) |
| Cost saved vs. direct calls to the large model | — | **−18%** on the eval mix; **−54%** on the requests the small tier answered (cost is dominated by the hard prompts that stay on the large model) |
| Proxy latency overhead (p50 / p95) | < 10 ms | **6.1 / 9.2 ms** on the full uncached path, every feature on (auth, rate limit, budget, PII, ledger, OTel); cache hit answered in 5.9 ms end to end ([details](docs/features/benchmarks.md#measured-2026-12-10)) |
| Overhead with a 100 KB prompt (PII masking on) | < 10 ms | **8.4 ms** with the Rust PII engine vs 35.8 ms in pure Python; masking itself 17–21× faster, output byte-identical ([details](docs/features/native-pii.md)) |
| Max throughput (req/s, Locust) | — | **224** cache hits, **145** full path, **53** semantic-cache misses: one process on a 2-core laptop, 0 errors ([details](docs/features/benchmarks.md#throughput-bench_throughputpy-30-s-per-run-0-failures-in-every-run)) |
| Availability during simulated provider outage | > 99% | **100%** (30/30) with the primary model failing 50% of calls; p95 746 ms ([details](docs/features/resilience.md#measured-2026-12-10-groq-free-tier-chaos-on-gpt-oss-120b)) |

**Demo** ([full video, 95 s](docs/media/demo.mp4)): chaos takes `gpt-oss-120b` down, the circuit breaker
opens, traffic falls back to `gpt-oss-20b` and the error rate stays at 0%; then the breaker closes again.
Three tenants, cache hits, cascade and PII masking run throughout. Recorded headless from the live
Grafana dashboard by [`scripts/record_demo.py`](docs/features/benchmarks.md#demo-video).

![Outage demo: breaker opens, fallbacks, error rate 0%](docs/media/demo-outage.gif)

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
- **Exact + verified semantic cache** on Redis Stack. The scope includes model, every generation
  parameter, prompt version and tenant, so one team is never served another team's answer. Semantic
  candidates (local CPU embeddings) are confirmed by a small LLM before being served:
  embedding similarity alone served the wrong answer at every threshold tested. `X-LLMGW-Cache`
  tells the client `hit-exact`, `hit-semantic`, `miss` or `bypass`.
- **Resilience**: retries only on retryable errors (429, 5xx, timeouts) with exponential backoff, full
  jitter and `Retry-After`; automatic fallback across models and providers (default: Groq
  `gpt-oss-120b` → `gpt-oss-20b`; any OpenAI-compatible provider can be added as secondary).
  `X-LLMGW-Served-By`, `X-LLMGW-Attempts` and `X-LLMGW-Fallback` tell the client what happened.
- **Circuit breaker** per provider and model (closed → open → half-open), probing with a few test requests.
- **Virtual keys, rate limits, budgets**: clients get `llmgw_...` keys (stored hashed, revocable) tied
  to a tenant; the tenant comes from the key, never from a header. Per-key token-bucket rate limit in
  Redis (atomic Lua, shared across instances) with OpenAI-style `429` + `Retry-After`; monthly budget
  per tenant (`429 insufficient_quota`), with counters rebuilt from the Postgres ledger.
- **PII masking**: emails, IBANs (mod-97), cards (Luhn), phone numbers and IPs are replaced by
  placeholders before the cache and the provider see the request, and restored in the answer.
- **Model cascade** (`model: "auto"`): rules send code, proofs, design and long inputs to the large
  model; everything else goes to a small model (Groq `gpt-oss-20b`, or a local Ollama model). A gate rejects empty,
  truncated, refused or escalated small answers and re-asks the large model.
  `X-LLMGW-Cascade` tells the client `small`, `large` or `escalated`.
- **Chaos endpoint** (`/admin/chaos`, token-protected) to take a provider or model down, rate-limit it,
  slow it or make it flaky, live during demos.
- **Observability**: OpenTelemetry traces and metrics; a provisioned Grafana dashboard for traffic, p95
  latency, cache hit rate and savings, cost per tenant, retries, fallbacks and breaker states.
- **Centralised provider keys**: apps never hold a provider key.

## Quickstart

Requirements: Docker, [uv](https://docs.astral.sh/uv/), `make` (optional; on Windows `winget install ezwinports.make`).

```bash
# 1. Create a free Groq API key (console.groq.com/keys) and copy it to the clipboard
make key                    # stores it in .env from the clipboard; the value is never printed
make dev                    # .env + infra (healthy) + migrations + gateway on :8000
# 2. Create a virtual key for your app (LLMGW_ADMIN_TOKEN is in .env); the response shows it once
curl -s -X POST localhost:8000/admin/keys -H "X-LLMGW-Admin-Token: $LLMGW_ADMIN_TOKEN" \
     -H "Content-Type: application/json" -d '{"tenant": "team-search", "name": "backend"}'
```

Without `make`: `uv run python scripts/init_env.py && docker compose up -d --wait && uv run alembic upgrade head && uv run dev`.
`make env` creates `.env` once and later only appends new variables; existing values are never changed.

Use it from any OpenAI client:

```python
from openai import OpenAI

# The virtual key decides the tenant; the provider key stays in the gateway.
client = OpenAI(base_url="http://localhost:8000/v1", api_key="llmgw_...")
reply = client.chat.completions.create(
    model="openai/gpt-oss-120b",
    messages=[{"role": "user", "content": "Hello"}],
    extra_headers={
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
stack stays light; it is only needed for a local small tier ([docs](docs/features/cascade.md#configuration)).

## More

How every part works, configuration and development: [docs/](docs/README.md).
Design decisions and their trade-offs, and what was tried and replaced: [docs/design-decisions.md](docs/design-decisions.md).
