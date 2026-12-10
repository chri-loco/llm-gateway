# UAT — M5 model cascade (rules → small model → large model)

## 1. What changed
Clients can send `"model": "auto"`. Simple requests are answered by a small model, while code,
proofs, design questions and long inputs go to the large model. A small answer that is empty,
truncated, refused or escalated is replaced by a large-model answer. Headers, ledger, metrics and the
dashboard show which tier answered.

## 2. Prerequisites
- Environment: `.env` synced with `make env` (adds `LLMGW_CASCADE_*`), Groq key set, `make infra`,
  `uv run alembic upgrade head` (migration `0005`).
- Start: `uv run dev`.
- Test data: a virtual key (`POST /admin/keys`, see M4 UAT) in `$KEY`; requests below use
  `-H "Authorization: Bearer $KEY" -H "X-LLMGW-Cache: bypass"`, body
  `{"model": "auto", "temperature": 0, "max_tokens": 512, "reasoning_effort": "low", "messages": [{"role": "user", "content": "<prompt>"}]}`.
- Ollama scenario: `make cascade`, `docker compose exec ollama ollama pull qwen2.5:0.5b`, then start the
  gateway with `LLMGW_SECONDARY_PROVIDER_NAME=ollama`,
  `LLMGW_SECONDARY_PROVIDER_BASE_URL=http://127.0.0.1:11434/v1`,
  `LLMGW_CASCADE_SMALL_TARGET=ollama:qwen2.5:0.5b`.

## 3. Scenarios
| # | Type | Action (exact) | Expected result (verifiable) | ✅/❌ |
|---|---|---|---|---|
| 1 | Happy path | prompt `What is the capital of Australia? One word.` | 200, `X-LLMGW-Cascade: small`, `X-LLMGW-Cascade-Reason: simple`, `X-LLMGW-Served-By: groq:openai/gpt-oss-20b`; ledger `model=auto`, `served_model=openai/gpt-oss-20b`, `cascade_tier=small` | ✅ "Canberra", $0.0000269 |
| 2 | Happy path | prompt `Prove that the square root of 2 is irrational.` | `X-LLMGW-Cascade: large`, reason `proof`, served by `gpt-oss-120b` | ✅ |
| 3 | Happy path | prompt `Explain step by step how DNS resolution works.` | `large`, reason `multi_step` | ✅ |
| 4 | Edge case | prompt `What is the capital of Peru?` with `"max_tokens": 1` | Small answer rejected by the gate: `X-LLMGW-Cascade: escalated`, `X-LLMGW-Attempts: 2`; ledger `escalated=true`, `escalation_tokens>0`, `escalation_cost_usd` set | ✅ reason `empty`, 112 tokens, $0.0000192 |
| 5 | Regression | scenario 1 with `"model": "openai/gpt-oss-20b"` | 200, no `X-LLMGW-Cascade` header: explicit models bypass the cascade | ✅ |
| 6 | Regression | prompt `Name the largest ocean. One word.` twice, **without** `X-LLMGW-Cache: bypass` | 2nd call `X-LLMGW-Cache: hit-exact`, no cascade header (cache in front of the cascade) | ✅ |
| 7 | Budgets | `GET /admin/tenants/<tenant>` vs `select sum(coalesce(cost_usd,0)+coalesce(verifier_cost_usd,0)+coalesce(escalation_cost_usd,0)) from usage_records where tenant='<tenant>'` | Equal: rejected small answers count in the budget | ✅ $0.00089778 both |
| 8 | Error / config | start with `LLMGW_CASCADE_SMALL_TARGET=nope:x` | Startup fails with `target 'nope:x' names unknown provider` | ✅ (unit test `test_invalid_routing_config_is_rejected`) |
| 9 | Evaluation | `uv run python scripts/eval_cascade.py` | `evals/results/cascade.json`; 80% resolved by small, 96% parity, −18% cost (see [cascade.md](../features/cascade.md)) | ✅ |
| 10 | Local small tier | Ollama prerequisites, then scenario 1 | `X-LLMGW-Served-By: ollama:qwen2.5:0.5b`, `X-LLMGW-Cascade: small`; ledger `cost_usd` null (unpriced local model) | ✅ mechanics: served by `ollama:qwen2.5:0.5b`, tier `small`, cost null; 1.7 s cold, 131 ms warm on CPU. ❌ quality: answered "Sydney" (the gate cannot catch a confident wrong answer) |
| 11 | Observability | Grafana dashboard **llm-gateway**, row **Model cascade** | "Cascade requests by tier" shows small and large; escalation cost visible after scenario 4 | ✅ |

## 4. Not covered / known limits
- Self-escalation (`ESCALATE`) never fired in the eval; the gate was exercised live through an empty
  (truncated) answer only.
- Hard prompts without trigger words go to the small model; quality then depends on it (11/12 right
  with `gpt-oss-20b`).
- The judge is the large model itself; one of its two rejections was wrong (manually checked).
- A 0.5B local model is only fit for offline demos: it answered a capital-city question wrongly and
  confidently. Use a capable small model (e.g. `gpt-oss-20b`) for real traffic.
- A local Ollama small tier has no price, so its cost is recorded as unknown, not zero.
