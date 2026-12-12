# UAT — Extra: semantic cache on a public benchmark

## 1. What changed
The semantic cache is measured on 63,796 real chatbot prompts from a public, labeled benchmark
(vCache SemBenchmarkLmArena) instead of 60 hand-written pairs. One command downloads the data,
replays it through the gateway's cache policy and writes hit rate, error rate and precision.

## 2. Prerequisites
- Environment: `uv sync`; network access for the first download (~9 MB of the two needed columns).
- Start: no gateway or infra needed; the embedding model downloads into `.cache/fastembed` once.
- Verifier phase only: `.env` with `LLMGW_PROVIDER_API_KEY` (Groq free tier is enough for 200 calls).

## 3. Scenarios
| # | Type | Action (exact) | Expected result (verifiable) | ✅/❌ |
|---|---|---|---|---|
| 1 | Happy path | `make eval-sembenchmark` (or `uv run python scripts/eval_sembenchmark.py --dataset lmarena`) | Progress `embedded N/63728`, then a 20-row threshold table; `max possible hit rate: 94.4%`; `evals/results/sembenchmark_lmarena.json` | ✅ 0.86: 93.2% hits, 9.32% errors |
| 2 | Happy path | `uv run python scripts/eval_sembenchmark.py --dataset lmarena --verify 200` | `verified:` line with acceptance rates and CIs; report `verified.hit_rate`, `error_rate` | ✅ 72.8% hits, 4.89% errors, 1 failed call |
| 3 | Edge case | Run scenario 1 again | No download and no embedding (cached in `.cache/datasets/`); finishes in about a minute | ✅ 39 s |
| 4 | Edge case | `uv run python scripts/eval_sembenchmark.py --limit 2000 --out <scratch>/r.json` | `requests: 2000` in the report; embeddings recomputed for the shorter list | ✅ unit-tested (`test_cached_embeddings_reuse_and_refresh`) |
| 5 | Error | `uv run python scripts/eval_sembenchmark.py --dataset nope` | argparse error listing `lmarena`, `search` | ✅ |
| 6 | Regression | `make test` | Green, 100% coverage, conventions test passes | ✅ |

## 4. Not covered / known limits
- `--dataset search` (150,000 ORCAS queries) is supported but was not run.
- Label noise in the benchmark (339 prompts filed under several classes) makes the error rates upper bounds.
- The verified rates are estimates from a 199-call stratified sample; a rejected candidate would
  also be stored, which the estimate ignores.
