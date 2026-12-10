# Model cascade: cheapest adequate model per request

Most requests do not need the largest model. With `model: "auto"`, the gateway answers simple
requests with a small model and keeps the large one for requests that need it. Clients see one
model name; the gateway picks the tier and reports what it did.

## Flow (`app/services/cascade.py`)

```text
model != "auto"                        → router, unchanged (no cascade)
rules (route):
  tools / functions                    → large   reason=tools
  text > LLMGW_CASCADE_MAX_SMALL_CHARS → large   reason=long_input
  code / proof / multi-step patterns   → large   reason=code | proof | multi_step
  otherwise                            → small   (+ "reply ESCALATE if not confident")
gate (on the small answer):
  error, empty, ESCALATE, finish_reason=length, refusal → large answers the original request
  otherwise                                            → small answer returned
```

`CascadeProvider` is a `ChatProvider` placed between `ChatService` and the `ProviderRouter`:

- The **cache sits in front of it**: a cached `auto` answer costs nothing, whichever tier wrote it.
  The cache scope includes the requested model (`auto`), so `auto` answers never mix with answers
  for an explicit model.
- **Each tier goes through the router** (`ProviderRouter.complete_on(target, request)`), so retries,
  circuit breakers and fallbacks still apply. A small tier that keeps failing (`error`) escalates
  to the large tier instead of failing the request.
- The large tier always gets the **original** request. The small tier's extra system message is
  never shown to it.

## Rules and gate (`app/domain/cascade.py`)

All pure functions, unit-tested without any model:

| Piece | Logic |
|---|---|
| `route` | The cheap checks run first. Tool calls go to large: a tool-call reply has no text for the gate to check. Long inputs go to large. `HARD_PATTERNS` are regexes for code (fenced blocks, `def f(`, `class X:`), proofs (`prove`, `derive`, `theorem`...) and multi-step work (`step by step`, `trade-offs`, `design a`, `root cause`, `optimize`...). |
| `small_tier_request` | Copies the request with the small model and prepends `SMALL_TIER_INSTRUCTION`, which asks the model to reply exactly `ESCALATE` when it is not confident. |
| `gate` | Rejects non-2xx replies, empty content, answers starting with `ESCALATE`, truncated answers (`finish_reason: length`, which also happens when a reasoning model spends its token budget thinking), and refusals (`I'm sorry`, `I can't`, `I don't know`...). |

The reply carries a `CascadeTrace` (`app/domain/chat.py`): `tier`, `reason`, `escalated` and, after
an escalation, the rejected answer's model and tokens.

## Accounting

| Where | What |
|---|---|
| Ledger (`usage_records`, migration `0005`) | `model = auto`; `served_model` = the tier that answered; `cascade_tier`, `cascade_reason`, `escalated`; `escalation_tokens` and `escalation_cost_usd` for the rejected small answer. That answer was paid for, so it counts in tenant budgets (`app/infra/spend.py`, `SqlUsageRepository.tenant_spend`). |
| Response headers | `X-LLMGW-Cascade: small \| large \| escalated`, `X-LLMGW-Cascade-Reason`, plus the usual `X-LLMGW-Served-By` |
| Spans | `llmgw.cascade.tier`, `llmgw.cascade.reason`, `llmgw.cascade.escalated` |
| Metrics | `cascade_tier` attribute on every usage metric (`none` outside the cascade); `llmgw_cascade_escalation_cost_USD_total` (by `reason`) |
| Dashboard | Row **Model cascade**: requests by tier; cascade cost vs rejected small answers |

## Configuration

| Variable | Default | Effect |
|---|---|---|
| `LLMGW_CASCADE_ENABLED` | `true` | Serve the alias through the cascade |
| `LLMGW_CASCADE_ALIAS` | `auto` | Model name that triggers it |
| `LLMGW_CASCADE_SMALL_TARGET` | `groq:openai/gpt-oss-20b` | Cheap tier, `provider:model` |
| `LLMGW_CASCADE_LARGE_TARGET` | `groq:openai/gpt-oss-120b` | Strong tier |
| `LLMGW_CASCADE_MAX_SMALL_CHARS` | `4000` | Longer request texts skip the small tier |

Targets name a configured provider (validated at startup). A local small tier on Ollama:

```bash
make cascade                                      # starts the ollama container
docker compose exec ollama ollama pull qwen2.5:0.5b
LLMGW_SECONDARY_PROVIDER_NAME=ollama
LLMGW_SECONDARY_PROVIDER_BASE_URL=http://127.0.0.1:11434/v1
LLMGW_CASCADE_SMALL_TARGET=ollama:qwen2.5:0.5b    # model ids may contain ':'
```

A model without a known price (e.g. a local Ollama model) is recorded with `cost_usd = null`, not 0.

Measured on the dev laptop (CPU only): `qwen2.5:0.5b` served `auto` requests in 1.7 s cold and
131 ms warm, but answered "Sydney" for the capital of Australia. A confident wrong answer passes
the gate, so a tiny local model is for offline demos, not for real traffic.

## Evaluation (`scripts/eval_cascade.py`)

`evals/cascade_prompts.jsonl` holds 60 prompts:

- 36 easy: facts, conversions, translations, short rewrites;
- 12 hard that the rules do not catch: classic traps, date and counting puzzles, probability;
- 12 hard that the rules should route to large: code, proofs, design, trade-offs.

For each prompt the script runs the real cascade (`model: auto`) and, as the baseline, the large
model directly, with the same parameters (`temperature 0`, `max_tokens 1024`, `reasoning_effort
low`). When the small tier answered, the large model judges whether that answer is as correct and
useful as the baseline answer. Large-tier answers come from the baseline model and count as
equivalent. Calls go through a `ProviderRouter` without fallbacks and with a patient retry policy,
so free-tier rate limits are waited out instead of changing the model under test.

`uv run python scripts/eval_cascade.py [--limit N] [--pause S]` writes `evals/results/cascade.json`.

### Measured (2026-12-10, Groq free tier: `gpt-oss-20b` → `gpt-oss-120b`)

| | All 60 | Easy (36) | Hard (24) |
|---|---|---|---|
| Resolved without the large model | **80%** (48) | 100% | 50% |
| Routed to large by the rules | 12 | 0 | 12 |
| Escalated by the gate | 0 | 0 | 0 |
| Small answers judged as good as the large model's | **96%** (46/48) | 97% | 92% |
| Cost vs always-large | **−18%** | −50% | −11% |
| Latency p50 / p95 (cascade) | 571 / 3474 ms | 527 / 657 ms | 1180 / 3941 ms |
| Latency p50 / p95 (large only) | 497 / 2439 ms | 407 / 779 ms | 1092 / 2485 ms |

Reading the numbers:

- **Per request, the small tier halves the cost** (−54% on the 48 requests it answered). The total
  saving is lower because the 12 code, proof and design prompts produce long answers: they are a
  fifth of the requests but two thirds of the baseline spend, and they rightly stay on the large
  model. The saving on real traffic depends on that mix.
- **Quality**: the judge rejected 2 small answers. "Gracias mucho" (for "thank you very much") is
  wrong. "50 marbles" is correct (12 bags, 2 empty, 10 × 5), so that one is a judge error.
- **The rules caught all 12 hard prompts they target**. The 12 hidden-hard prompts (traps, puzzles)
  went to the small tier and 11 were answered correctly.
- **Self-escalation never fired**: `gpt-oss-20b` answered every prompt instead of replying
  `ESCALATE`. The gate still protects against errors, truncation and refusals; quality here comes
  from the rules and from a capable small model, not from the model's self-assessment.
- **Latency is not lower**: on Groq both models are fast and the small reasoning model thinks a
  similar amount. The cascade is a cost lever, not a latency one.
