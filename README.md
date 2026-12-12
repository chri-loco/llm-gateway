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
make test                # all of the above + compose validation (unit tests)
make test-integration    # tests against real Redis Stack + Postgres (CI runs both)
make mock / make bench   # mock provider / latency + throughput benchmarks (docs/features/benchmarks.md)
make demo                # record the Grafana demo video (docs/media/)
make native              # optional Rust PII engine (needs a Rust toolchain)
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
| Semantic KNN filtered by scope inside the vector query | A tenant's request is never even compared with another tenant's entries | One HNSW index shared by all tenants |
| Local embeddings (fastembed `bge-small-en-v1.5`, CPU) | ~8 ms, no API cost, no prompt leaves the machine to be embedded | English-centric, 512-token input: longer requests skip the semantic layer |
| Every semantic candidate verified by a small LLM (`gpt-oss-20b`) | Measured: similarity alone has false hits at every threshold (km→miles vs miles→km at 0.995); verified: 0% | ~370 ms and ~200 tokens per candidate; still far cheaper than a large-model answer |
| Candidate threshold 0.86 | Highest threshold that keeps the best verified hit rate on the eval set | More verifier calls than a high threshold would need |
| Cache failures degrade to a provider call | A miss is always safe; a cache outage must not become a gateway outage | Silent loss of savings, visible only in logs and hit-rate metrics |
| Postgres usage ledger next to Prometheus | Exact per-request cost attribution and auditing; Prometheus only keeps aggregates | One more write per request (done off the hot path) |
| Retry only on retryable errors | Retrying a 400 wastes tokens and latency | Must classify errors per provider |
| Full-jitter backoff, `Retry-After` honoured up to 8 s, 20 s retry budget | Spreads retries; a long `Retry-After` (daily quota spent) means fall back now, not hold the client | A provider that would recover in 10 s is abandoned for the fallback |
| Circuit breaker per `provider:model`, in memory | Quotas and outages are often per model (Groq free tier); no shared state to operate | Each gateway instance learns about an outage on its own |
| Default fallback on the same provider (`gpt-oss-120b` → `gpt-oss-20b`) | Works with one free account; a second provider is one config block away | Does not survive a whole-provider outage until a secondary provider is configured |
| Fallback answers are never cached | They come from a weaker model; caching would serve them for the whole TTL after recovery | Repeated requests during an outage keep paying for the fallback |
| Virtual keys hashed with plain SHA-256 | Keys carry 256 random bits, so brute force is impossible; lookup stays one index hit | A key-derivation function would only matter for low-entropy secrets |
| Tenant taken from the key, header ignored when auth is on | A client cannot bill, or read the cache of, another tenant | Multi-tenant apps need one key per tenant |
| Key lookups cached in process for 30 s; stale entries served if Postgres is down | No DB round-trip per request; known clients survive a short DB outage | A revocation reaches other instances only after the TTL |
| Token bucket in Redis via Lua, server clock | Atomic across instances, no clock skew, no double burst at window edges | One Redis round-trip per request |
| Rate limiter and budget store fail open | A Redis hiccup must not refuse every client | Limits are not enforced while Redis is down |
| Budget checked before the request, counter in Redis rebuilt from the ledger | One `GET` per request; the ledger stays the source of truth | The request that crosses the budget is served (overshoot ≤ one request per concurrent caller) |
| Refused requests counted in metrics, not in the ledger | Bad-key floods cannot fill the database | Refusals are aggregated, not auditable per request |
| Regex + checksum PII detectors, masking before the cache | High precision, no model to run; masked requests share cache entries safely | Names and addresses (need NER) are not masked |
| Cascade behind a `model: "auto"` alias, explicit models untouched | Opt-in per request; clients that pin a model keep exact control | Clients must change the model name to benefit |
| Cascade below the cache, above the router | Cached `auto` answers cost nothing; every tier keeps retries, breakers and fallbacks | A cached small-tier answer is served for the TTL even if the large model would answer better |
| Regex rules first, then the small model with a gate | Rules are free and caught all 12 targeted hard prompts; the gate catches errors, truncation and refusals | Hard prompts without trigger words go to the small model (11/12 still right in the eval) |
| Rejected small answers recorded and billed (`escalation_cost_usd`) | Budgets and savings stay honest: the discarded call was paid for | One more cost column to explain |
| Chaos injected inside the gateway, behind an admin token | Failures look exactly like real ones to retries, breakers, metrics and ledger | Simulates provider behaviour, not network partitions |
| `grafana/otel-lgtm` all-in-one container for local observability | One service instead of four (collector, Prometheus, Tempo, Grafana), pre-wired | Dev only: production would run the components separately |
| Usage records queued and written in batches every 0.5 s | The per-request ledger insert and spend increment shared the event loop with the next requests (~3.4 ms each); now one multi-row `INSERT` per batch | A crash loses ≤ 0.5 s of records; budget counters lag by as much; a full queue (DB down) drops records and logs the count |
| Benchmarks against a local mock provider | Measures the gateway, not Groq's latency or free-tier rate limits; deterministic (the mock's verifier always says no) | Real-provider latency is not in the numbers; load generator and gateway share the same 2 cores |
| Python first, Rust hot path only if profiling demands it | Ship fast, optimise what is measured | Measured 6.1 ms p50 overhead in Python after profiling; what is left is framework and HTTP-client code |
| Rust only for PII masking, as an optional extension with a Python reference | The only remaining cost that grows with the prompt (25 ms per 100 KB on the event loop); everything else is framework code or already C | Two engines to keep identical: patterns come from Python, CI builds the extension and checks byte-for-byte parity on generated text |

## What didn't work

| Tried | Measured | Replaced by |
|---|---|---|
| Semantic cache with a similarity threshold only (bge-small) | No threshold with zero false hits: 0.95 → 10% false hits at 42% hit rate; 0.99 → still 1 false hit, 3% hit rate | Similarity as candidate filter + LLM verifier: 0% false hits, 94% hit rate |
| Small model self-escalation ("reply ESCALATE if not confident") | `gpt-oss-20b` escalated 0 of 48 times, including on the 2 answers it got wrong | Kept as a cheap safety net; quality comes from the routing rules and a capable small tier |
| Assuming the overhead was in our code | py-spy under load: 56% of CPU in httpcore re-trying `import sniffio` (no longer pulled in by `anyio`; failed imports are not cached, so every call rescanned `sys.path` on disk) | `sniffio` as a direct dependency: overhead p50 10 → 6 ms, full-path throughput +70% |
| Porting the PII regexes to Rust as they were (`fancy-regex`) | Email/IBAN 150×/13× faster, but the lookaround patterns (card, phone, IP) ran slower than Python's `re`: 29 vs 25 ms per 100 KB overall | Linear `regex` pre-scan for the runs a detector could match, backtracking only inside them: 21× faster, identical output |
| Quora-duplicate cross-encoder as a local verifier | Paraphrases scored ≈ 0, "10 km → miles" vs "10 miles → km" scored 0.98 | `gpt-oss-20b` verifier |

## Roadmap

- [x] M0: Scaffolding: uv project, layered layout, lint/types/tests, compose infra, CI
- [x] M1: `/v1/chat/completions` pass-through to one provider, usage ledger, OTel
- [x] M2: Exact + semantic cache, false-hit evaluation with an LLM judge
- [x] M3: Retry, fallback, circuit breaker, chaos endpoint, Grafana dashboard
- [x] M4: Virtual keys, rate limit, budgets, PII masking
- [x] M5: Model cascade (rules → small model → large model), cost-saving evaluation.
  The small tier is any OpenAI-compatible endpoint: Groq `gpt-oss-20b` → `gpt-oss-120b`
  by default, or a tiny Ollama model on CPU for offline dev
- [x] M6: Locust benchmarks, latency overhead under 10 ms, demo video
- [x] Extra: Rust hot path with performance comparison (native PII engine, optional)
- [x] Extra: semantic cache evaluated on a public benchmark (vCache SemBenchmarkLmArena)
- [ ] Future: NER model (names, addresses) as an optional second PII layer
