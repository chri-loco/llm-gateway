# UAT — M3 Retry, fallback, circuit breaker, chaos endpoint, Grafana dashboard

## 1. What changed

When the provider rate-limits, errors or times out, the gateway retries with backoff, skips targets
whose circuit is open and falls back to another model or provider, so the client still gets an
answer. Response headers say which target answered and after how many calls. A token-protected
admin API shows breaker states and can break providers on purpose. A Grafana dashboard shows it all.

## 2. Prerequisites

- `make env` (adds the M3 variables to `.env` and generates `LLMGW_ADMIN_TOKEN`), Groq key via `make key`.
- `.env`: `LLMGW_CHAOS_ENABLED=true` (default in `.env.example`).
- Start: `make dev` (infra healthy, migrations to `0003`, gateway on http://localhost:8000).
- Admin calls send `-H "X-LLMGW-Admin-Token: <LLMGW_ADMIN_TOKEN from .env>"`.
- Chat calls use model `openai/gpt-oss-120b` and `-H "X-LLMGW-Cache: bypass"` unless stated.

## 3. Scenarios

Executed on 2026-12-10 on the dev machine (Windows, Groq free tier), in this order.

| # | Type | Action (exact) | Expected result (verifiable) | ✅/❌ |
|---|---|---|---|---|
| 1 | Security | `curl.exe -s -o NUL -w "%{http_code}" http://localhost:8000/admin/providers` (no token) | `401` (`404` if `LLMGW_ADMIN_TOKEN` is empty) | ✅ 401 |
| 2 | Happy path | Chat request | 200, `X-LLMGW-Served-By: groq:openai/gpt-oss-120b`, `X-LLMGW-Attempts: 1`, no `X-LLMGW-Fallback` | ✅ 371 ms |
| 3 | Happy path | `PUT /admin/chaos/groq` body `{"mode":"rate_limit","retry_after_s":0.2,"models":["openai/gpt-oss-120b"]}`, then a chat request | 200 from `groq:openai/gpt-oss-20b`, `X-LLMGW-Attempts: 4` (3 on 120b + 1), `X-LLMGW-Fallback: true` | ✅ 876 ms |
| 4 | Happy path | Second chat request | Breaker of 120b opens on the 5th consecutive failure; `GET /admin/providers` → `"groq:openai/gpt-oss-120b": "open"` | ✅ |
| 5 | Edge case | Third chat request | 120b skipped without a call: `X-LLMGW-Attempts: 1`, served by 20b | ✅ 154 ms |
| 6 | Edge case | Same request twice **without** the bypass header | Both `X-LLMGW-Cache: miss`: fallback answers are not cached | ✅ |
| 7 | Error case | `PUT /admin/chaos/groq` body `{"mode":"down"}` (all models), chat request | 503 after 3 calls on 20b (120b skipped) | ✅ 798 ms |
| 8 | Regression | `DELETE /admin/chaos`; chat request with `"model":"no-such-model"` | 404 from Groq, `X-LLMGW-Attempts: 1`: client errors are not retried | ✅ 92 ms |
| 9 | Happy path | Wait 31 s (`LLMGW_BREAKER_COOLDOWN_S=30`), `GET /admin/providers`, chat request, `GET /admin/providers` | `half_open` → 200 from 120b → `closed` | ✅ |
| 10 | Happy path | 30 requests, 1.5 s apart, with `{"mode":"down","failure_rate":0.5,"models":["openai/gpt-oss-120b"]}` | ≥ 99% HTTP 200 | ✅ 30/30, p50 442 ms, p95 746 ms, 1.4 calls/request, 17 via fallback |
| 11 | Happy path | `docker compose exec postgres psql -U llmgw -d llmgw -c "SELECT model, served_model, status_code, attempts, fallback, cost_usd FROM usage_records WHERE feature='uat-m3' ORDER BY id"` | Fallback rows: `served_model = openai/gpt-oss-20b`, `fallback = t`, cost at 20b price | ✅ $0.0000255 vs $0.0000500 for the same tokens on 120b |
| 12 | Happy path | Prometheus: `sum by (outcome) (llmgw_provider_attempts_total)`, `llmgw_fallbacks_total`, `llmgw_breaker_state` | retryable and ok attempts, fallbacks `groq:openai/gpt-oss-120b → groq:openai/gpt-oss-20b`, gauge 2 while open | ✅ |
| 13 | Happy path | Grafana → Dashboards → **llm-gateway** (http://localhost:3000/d/llmgw-overview) | 18 panels; every query returns data after the runs above, including cache panels with no hits (shown as 0) | ✅ |
| 14 | Security | Tempo: `{ span.llmgw.feature = "uat-m3-availability" }` (last 3 h), open a trace with 3 attempts | Attributes `llmgw.attempts`, `llmgw.fallback`, `llmgw.served_model`; no prompt text | ✅ |
| 15 | Regression | `make test`, `uv run pytest -m integration`, `uv run alembic check` | All green (307 tests, coverage 100%), no pending migration | ✅ |

## 4. Not covered / known limits

- Breakers and chaos are per gateway process and reset on restart; several instances learn about an
  outage independently.
- Fallback to a different vendor was not run live: no second provider account is configured. It is
  covered by unit tests (`tests/services/test_router.py::test_fallback_to_another_provider`).
- Real network timeouts are simulated by chaos `timeout` (504), which matches what the provider
  client returns on `httpx.TimeoutException`.
- The admin token is a single shared secret; per-key permissions come with virtual keys (M4).
