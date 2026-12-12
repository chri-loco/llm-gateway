# llm-gateway documentation

How the gateway works, part by part. The root [README](../README.md) is the project pitch and quickstart;
these pages explain the logic.

| Page | What it covers |
|---|---|
| [architecture.md](architecture.md) | Layers, dependency rules, request flow, module map |
| [configuration.md](configuration.md) | Every environment variable and where it is read |
| [development.md](development.md) | Workflow, tooling, quality gates, Claude Code hooks and skills |
| [design-decisions.md](design-decisions.md) | Design decisions with their trade-offs; what was tried and replaced |
| [uat/](uat/) | Manual acceptance checklists, one per milestone or change |

## Features

| Page | Milestone |
|---|---|
| [features/chat-completions.md](features/chat-completions.md) | M1: OpenAI-compatible pass-through, error mapping |
| [features/usage-ledger.md](features/usage-ledger.md) | M1: usage records, cost attribution, Postgres ledger, migrations |
| [features/observability.md](features/observability.md) | M1: OpenTelemetry traces and metrics |
| [features/cache.md](features/cache.md) | M2: exact + verified semantic cache, threshold evaluation |
| [features/resilience.md](features/resilience.md) | M3: retry with backoff + jitter, circuit breaker, fallback, chaos, admin API, dashboard |
| [features/governance.md](features/governance.md) | M4: virtual keys, per-key rate limits, tenant budgets, PII masking |
| [features/cascade.md](features/cascade.md) | M5: model cascade (rules → small model → large model), cost/quality evaluation |
| [features/benchmarks.md](features/benchmarks.md) | M6: latency overhead and throughput benchmarks (mock provider, Locust), profiling fixes, demo video |
| [features/native-pii.md](features/native-pii.md) | Extra: Rust hot path, native PII engine with Python parity and long-prompt comparison |

## Rule

Every module in `app/` and `scripts/` is described in at least one page here, by its path
(e.g. `app/main.py`). `tests/test_conventions.py` fails if a module is missing.
When code changes behaviour, the page describing it changes in the same commit.
