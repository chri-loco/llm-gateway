# UAT — M6 benchmarks, latency overhead, demo video

## 1. What changed
The gateway adds about 6 ms (p50) / 9 ms (p95) on top of the provider, down from 13 / 21 ms, and
serves ~145 req/s on the full path instead of 85. Usage records are now written in batches every
`LLMGW_USAGE_FLUSH_INTERVAL_S` (0.5 s), not one by one. Benchmarks, a mock provider and a recorded
demo video ship with the repo. The dashboard reacts within ~40 s and shows a 0% error rate instead of
"No data".

## 2. Prerequisites
- Environment: `.env` synced with `make env` (adds `LLMGW_USAGE_FLUSH_INTERVAL_S`); `make infra`
  healthy; `uv sync` (adds `sniffio`, `locust`, `playwright`, `imageio-ffmpeg`).
- Benchmarks: `make mock` (or `uv run python scripts/mock_provider.py --delay-ms 300` for the demo),
  then the gateway against it: bash `LLMGW_RELOAD=false LLMGW_PROVIDER_BASE_URL=http://127.0.0.1:9100/v1 uv run dev`
  (PowerShell: `$env:LLMGW_RELOAD="false"; $env:LLMGW_PROVIDER_BASE_URL="http://127.0.0.1:9100/v1"; uv run dev`).
  Add `LLMGW_CHAOS_ENABLED=false` for the latency benchmark.
- Demo: once, `uv run playwright install chromium-headless-shell` with `PLAYWRIGHT_BROWSERS_PATH`
  pointing to a data disk.
- Test data: the scripts create and revoke their own virtual keys (admin token read from `.env`).

## 3. Scenarios
| # | Type | Action (exact) | Expected result (verifiable) | ✅/❌ |
|---|---|---|---|---|
| 1 | Happy path | `uv run python scripts/bench_overhead.py --n 1000 --warmup 50` | `evals/results/overhead.json`; `overhead.bypass.p50_ms` < 10 and `p95_ms` < 10 | ✅ 6.13 / 9.18 ms (hit 5.93 / 8.73 ms end to end) |
| 2 | Happy path | `uv run python scripts/bench_throughput.py --users 10 50 --duration 30` | `evals/results/throughput.json`; `failures` 0 in every run | ✅ hit 224 / 218, bypass 145 / 127, miss 53 / 46 req/s; 0 failures |
| 3 | Data integrity | After scenario 2: `select feature, count(*) from usage_records where key_id = <bench key id> group by feature` | Rows ≥ Locust request count per scenario (extra = requests in flight at the stop); none lost to batching | ✅ hit 13,057 = 13,057; bypass 8,052 ≥ 8,035; miss 2,957 ≥ 2,928 |
| 4 | Edge case | Gateway on Groq with `LLMGW_USAGE_FLUSH_INTERVAL_S=5`; one chat completion; count the tenant's ledger rows at once, then after 6 s | 0 rows right after the 200, 1 row after the flush | ✅ "Rome", 0 → 1 row |
| 5 | Budgets | After scenario 4: `GET /admin/tenants/<tenant>` vs `sum(cost_usd)` in the ledger | `spent_usd` equals the ledger sum (spend counters fed by the batch) | ✅ $0.00001866 both |
| 6 | Error case | Known key; `docker stop llm-gateway-postgres-1`; 5 chat completions; `docker start ...` | All 5 return 200; `dev.log` has `usage sink SqlUsageRepository failed for a batch`; their ledger rows are lost, later ones are written | ✅ 5 × 200, warnings logged, rows before/after present |
| 7 | Error / config | `LLMGW_USAGE_FLUSH_INTERVAL_S=0 uv run python -c "from app.config import Settings; Settings()"` | `ValidationError`: `usage_flush_interval_s` must be greater than 0 | ✅ |
| 8 | Security | After scenarios 1–2 and 9: `GET /admin/keys?tenant=benchmark` (and `search`, `support`, `batch-jobs`); scripts' console output | Every key has `revoked_at` set; no `llmgw_` key in any output | ✅ 21 keys, all revoked; keys only passed through env |
| 9 | Demo | Gateway on the mock (`--delay-ms 300`, chaos on); `make demo` | `docs/media/demo.mp4` (~95 s) and `docs/media/demo-outage.gif`; in the video the error rate stays 0% during the outage, the 120b breaker turns red, fallbacks rise, then the breaker closes | ✅ 1.2 MB MP4, 0.9 MB GIF; 139 fallbacks in the outage phase, 0 errors |
| 10 | Observability | Grafana **llm-gateway** dashboard during scenario 9 | **Error rate** shows `0%` (not "No data"); lines have 10 s points and follow the outage within ~40 s | ✅ |
| 11 | Regression | `make test` and `uv run pytest --cov` | Green, 100% coverage | ✅ 510 tests |

## 4. Not covered / known limits
- Numbers come from one 2-core laptop where load generator, mock and gateway share the CPU, with
  Redis and Postgres behind Docker Desktop's VM: throughput is a lower bound; uvloop (Linux only) not used.
- Graceful-shutdown flush (`BufferedUsageSink.aclose` in the lifespan) is covered by unit tests only:
  stopping a background process on Windows kills it without running the lifespan.
- The demo uses the mock provider, so latencies in the video are the mock's 300 ms, not Groq's.
