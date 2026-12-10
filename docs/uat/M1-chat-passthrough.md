# UAT — M1 Chat completions pass-through, usage ledger, OpenTelemetry

## 1. What changed

`POST /v1/chat/completions` forwards OpenAI-format requests to Groq and returns the provider's answer
or error. Every request that reaches the provider is recorded in Postgres with tenant, feature, tokens,
list-price cost and latency, and exported as traces and metrics to Grafana.

## 2. Prerequisites

- Docker running; `uv`; `make`.
- Groq API key (free, console.groq.com/keys) copied to the clipboard, then `make key`.
- Start: `make dev` (env + infra healthy + migrations + gateway on http://localhost:8000).
- Test client: `uv run --no-project --with openai python` (OpenAI SDK, not a project dependency).

## 3. Scenarios

Executed on 2026-12-10 on the dev machine (Windows, Groq free tier).

| # | Type | Action (exact) | Expected result (verifiable) | ✅/❌ |
|---|---|---|---|---|
| 1 | Happy path | `make key` with the Groq key on the clipboard | `LLMGW_PROVIDER_API_KEY set in .env (56 characters, value not shown)` | ✅ |
| 2 | Edge case | `make key` with other text on the clipboard | `value does not start with 'gsk_'; nothing written`; `.env` unchanged | ✅ |
| 3 | Happy path | `make migrate` | `alembic current` → `0001 (head)`; `alembic check` → no new operations | ✅ |
| 4 | Happy path | OpenAI SDK: `OpenAI(base_url="http://localhost:8000/v1", api_key="unused").chat.completions.create(model="openai/gpt-oss-120b", messages=[...], extra_headers={"X-LLMGW-Tenant": "team-search", "X-LLMGW-Feature": "uat-m1", "X-LLMGW-Prompt-Version": "v1"})` | HTTP 200, real answer, `X-Request-ID` header (32 hex chars) | ✅ "gateway works", 77 in / 56 out tokens |
| 5 | Happy path | `docker compose exec postgres psql -U llmgw -d llmgw -x -c "SELECT * FROM usage_records ORDER BY id DESC LIMIT 1"` | Row with the same `request_id`, tenant/feature/prompt version from the headers, tokens as in the response, `cost_usd` = tokens × list price, `cache_status = bypass` | ✅ `0.0000651700` = (77 × 0.33 + 56 × 0.71) / 1M |
| 6 | Happy path | Prometheus http://localhost:9090: `sum by (tenant, model) (llmgw_requests_total)` (after ~10 s) | `team-search`, `openai/gpt-oss-120b` = 1; also `llmgw_tokens_total`, `llmgw_cost_USD_total`, `llmgw_provider_latency_milliseconds_*` | ✅ |
| 7 | Happy path | Grafana → Explore → Tempo, `service.name = llm-gateway` | Trace `POST /v1/chat/completions` with `llmgw.*` attributes, a child provider `POST` span and `BackgroundTask record_usage` | ✅ |
| 8 | Error / security | Inspect the trace JSON and gateway log | No prompt text, no `gsk_` key anywhere | ✅ |
| 9 | Error case | SDK call with `messages=[]` | SDK raises `BadRequestError` 400, type `invalid_request_error`; no ledger row | ✅ |
| 10 | Error case | `stream: true` | 400 `stream_unsupported`, provider not called | ✅ |
| 11 | Error / permissions | Gateway started with `LLMGW_PROVIDER_API_KEY=gsk_invalid...` | 401 `invalid_api_key` from Groq passed through; row with `status_code 401`, 0 tokens | ✅ |
| 12 | Error case | Gateway started with `LLMGW_PROVIDER_BASE_URL=http://127.0.0.1:9/v1` | 502 `upstream_error` "provider 'groq' unreachable"; row with `status_code 502` | ✅ |
| 13 | Regression | `curl http://localhost:8000/health` | `{"status":"ok","version":"0.1.0"}`; no trace created for `/health` | ✅ |
| 14 | Regression | `make test` | Lint, mypy, compose config, 99 unit tests green, coverage 100% | ✅ |

## 4. Not covered / known limits

- Streaming (`stream=true`), `/v1/models` and gateway authentication are not implemented yet.
- Provider timeout (504) is covered by unit tests only (`httpx.ReadTimeout`), not reproduced live.
- Ledger outage: covered by unit tests (`record_usage` logs and skips a failing sink), not reproduced live.
- Groq free tier: 30 requests/min, 1K requests/day, 8K tokens/min per model.
