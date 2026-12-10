# UAT — M2 Exact + verified semantic cache

## 1. What changed

Repeated requests are answered from Redis in milliseconds, with nothing billed. Paraphrased
requests are answered from the cache too, but only after a small LLM confirms that the cached answer
also fits the new question. Every response says how the cache was used (`X-LLMGW-Cache`), and the
ledger records tokens and cost saved, plus what the verifier cost.

## 2. Prerequisites

- Docker running; `uv`; `make`; Groq key set with `make key` (see M1).
- Start: `make dev` (env, infra healthy, migrations to `0002`, gateway on http://localhost:8000).
  The first start downloads the embedding model (67 MB) into `.cache/fastembed`.
- Requests: model `openai/gpt-oss-120b`, `temperature: 0`, header `X-LLMGW-Feature: uat-m2`.
  Use a fresh tenant name per run (e.g. `uat-a-<random>`), so earlier runs do not pre-fill the cache.
  Example (bash and PowerShell):
  `curl.exe -si http://localhost:8000/v1/chat/completions -H "Content-Type: application/json" -H "X-LLMGW-Tenant: uat-a-1" -d "{\"model\":\"openai/gpt-oss-120b\",\"temperature\":0,\"messages\":[{\"role\":\"user\",\"content\":\"Convert 10 kilometers to miles.\"}]}"`

## 3. Scenarios

Executed on 2026-12-10 on the dev machine (Windows, Groq free tier), in this order.

| # | Type | Action (exact) | Expected result (verifiable) | ✅/❌ |
|---|---|---|---|---|
| 1 | Happy path | `make migrate`, then `uv run alembic check` | `0002 (head)`; "No new upgrade operations detected" | ✅ |
| 2 | Happy path | Start the gateway, check its log | `Application startup complete`, no `semantic cache unavailable` warning; Redis `FT.INFO llmgw-semantic` succeeds | ✅ |
| 3 | Happy path | Tenant A: "Convert 10 kilometers to miles." | 200, `X-LLMGW-Cache: miss`, real answer (~6.21 miles) | ✅ 1.6 s |
| 4 | Happy path | Same request again | 200, `X-LLMGW-Cache: hit-exact`, identical body | ✅ 52 ms client-side, 2 ms in the ledger |
| 5 | Happy path | Tenant A: "How many miles is 10 kilometers?" | 200, `hit-semantic`, `X-LLMGW-Cache-Similarity` ≥ 0.86, cached answer | ✅ 0.9357, 495 ms |
| 6 | Edge case (false hit) | Tenant A: "Convert 10 miles to kilometers." | `miss`: the verifier rejects the candidate; answer ≈ 16.09 km, **not** 6.21 miles | ✅ |
| 7 | Security (tenant isolation) | Tenant B: the request of #3 | `miss`; ledger shows `verifier_tokens = 0` (tenant A's entries are not even candidates) | ✅ |
| 8 | Edge case | Request of #3 with header `X-LLMGW-Cache: bypass` | `bypass`, provider called, ledger `provider = groq` | ✅ |
| 9 | Edge case | Request of #3 with `temperature: 0.7` | `miss` (different scope) | ✅ |
| 10 | Error case | Header `X-LLMGW-Cache: sometimes` | 400, OpenAI-style error mentioning `x-llmgw-cache`; provider not called | ✅ |
| 11 | Happy path | `docker compose exec postgres psql -U llmgw -d llmgw -c "SELECT provider, cache_status, cache_kind, cache_similarity, prompt_tokens, cost_usd, tokens_saved, cost_saved_usd, verifier_tokens, verifier_cost_usd FROM usage_records WHERE feature='uat-m2' ORDER BY id"` | 7 rows. Hits: `provider = cache`, 0 tokens, `cost_usd = 0`, `tokens_saved` = cached usage, `cost_saved_usd` = its list price. Semantic hit and rejected near-miss: `verifier_tokens > 0` | ✅ saved 157 tokens / $0.0000818 per hit; verifier 202 tokens / $0.0000456 |
| 12 | Happy path | Prometheus: `sum by (cache_status) (llmgw_requests_total{feature="uat-m2"})`, `sum(llmgw_cache_tokens_saved_total)`, `sum(llmgw_cache_verifier_cost_USD_total)` | hit 2, miss 4, bypass 1; tokens saved 314; verifier cost > 0 | ✅ |
| 13 | Security | Grafana → Explore → Tempo, `{ span.llmgw.cache.status = "hit" }`; inspect the trace JSON | Attributes `llmgw.cache.status/kind/similarity/tokens_saved/verifier_tokens`; no prompt or answer text, no key | ✅ |
| 14 | Regression | `make test` and `uv run pytest -m integration` | All green (unit 197, integration 6, coverage 100%) | ✅ |
| 15 | Evaluation | `uv run python scripts/eval_semantic_cache.py --llm` | `evals/results/semantic_cache.json`; `verified_by_judge` chosen threshold has 0 false hits | ✅ 0.86: 94% hits, 0% false hits; verifier p50 373 ms |

## 4. Not covered / known limits

- Redis down at runtime is covered by unit tests (requests degrade to the provider), not by this
  manual run. If Redis is down at **startup**, the vector index is not created: restart the gateway
  once Redis is back.
- Streaming is still rejected (M1 behaviour), so streamed requests are never cached.
- The evaluation set is 60 short English single-turn questions; the real hit rate depends on traffic.
- Groq free-tier limits (30 RPM, 8K TPM per model) apply to the verifier model too.
