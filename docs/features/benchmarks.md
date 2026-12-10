# Benchmarks and demo (M6)

How much latency the gateway adds on top of the provider, how many requests per second it serves,
what it took to get the overhead under the 10 ms target, and how the demo video is made.

Every benchmark points the gateway at a local mock provider, so the numbers measure the gateway and
not a provider's latency (hundreds of milliseconds, highly variable) or its free-tier rate limits.

## Tools

| Module | Logic |
|---|---|
| `scripts/mock_provider.py` | Minimal OpenAI-compatible server (`POST /v1/chat/completions`) that returns a fixed answer with a usage block after an optional `--delay-ms`. The answer is `NO`, so when the gateway asks the semantic-cache verifier whether a candidate matches, the answer is always "no": every miss stays a miss and runs are deterministic. Serves about 2,000 req/s on the benchmark machine, far above what the gateway needs, so it is never the bottleneck. |
| `scripts/bench_overhead.py` | Latency overhead, one request at a time over a keep-alive connection. Creates a virtual key (tenant `benchmark`, very high `rpm_limit`) through the admin API, runs four scenarios, revokes the key and writes `evals/results/overhead.json`. Scenarios: `direct` (the mock alone: the baseline), `bypass` (gateway with `X-LLMGW-Cache: bypass`: auth, rate limit, budget, PII masking, router, usage record, telemetry), `miss` (a new prompt every time: plus exact lookup, local embedding, KNN, verifier call and cache write), `hit` (same prompt: answered from the exact cache, no provider call). Overhead = gateway percentile − direct percentile; for `hit` it is the full latency, since no provider is called. A non-200 answer aborts the run (`RuntimeError`): a benchmark of errors is meaningless. |
| `scripts/bench_throughput.py` | Throughput under concurrency. Creates a key the same way, then for each scenario (`hit`, `bypass`, `miss`) and each `--users` level runs Locust headless as a **subprocess** for `--duration` seconds with no think time, reads the `Aggregated` row of Locust's CSV report (requests, failures, req/s, p50/p95/p99) and writes `evals/results/throughput.json`. The key goes to Locust only through the environment, never on the command line or in the output. The key is revoked even when a run fails. |
| `bench/locustfile.py` | The Locust user: posts chat completions back to back for the scenario in `LLMGW_BENCH_SCENARIO` with the key in `LLMGW_BENCH_KEY`, tagging requests with feature `locust-<scenario>`. It lives outside `scripts/` because importing Locust monkey-patches the standard library (gevent), which must never happen inside the test suite. That is also why `bench_throughput.py` runs it as a subprocess. |

## How to run

```bash
uv run python scripts/mock_provider.py                       # terminal 1: mock on :9100
# terminal 2: gateway against the mock, all features on, chaos off
LLMGW_RELOAD=false LLMGW_CHAOS_ENABLED=false LLMGW_PROVIDER_BASE_URL=http://127.0.0.1:9100/v1 uv run dev
uv run python scripts/bench_overhead.py --n 1000 --warmup 50     # terminal 3
uv run python scripts/bench_throughput.py --users 10 50 --duration 30
```

`make infra` must be up (Redis, Postgres, OTel). In PowerShell set the variables with
`$env:LLMGW_PROVIDER_BASE_URL = "http://127.0.0.1:9100/v1"` etc. before `uv run dev`.

## Measured (2026-12-10)

Machine: laptop i7-7500U (2 cores / 4 threads), 16 GB, Windows 10. Redis and Postgres run in
Docker Desktop (one VM hop per round trip), and the gateway, the mock and the load generator share
the same 2 cores. One gateway process, every feature on: auth, rate limit, budget, PII masking,
exact + semantic cache, usage ledger, OpenTelemetry export.

### Latency overhead (`bench_overhead.py`, n = 1000, sequential)

| Path | Gateway p50 / p95 | Overhead p50 / p95 / p99 |
|---|---|---|
| `direct` (mock alone) | 1.4 / 2.4 ms | — |
| `bypass` (full path, no cache) | 7.5 / 11.5 ms | **6.1 / 9.2 / 15.9 ms** |
| `hit` (exact cache) | 5.9 / 8.7 ms | 5.9 / 8.7 / 11.9 ms (no provider call) |
| `miss` (embedding + KNN + verifier + write) | 29.9 / 37.1 ms | 28.5 / 34.7 / 69.3 ms |

The < 10 ms target holds at p50 and p95 for the request path. A cache miss costs ~28 ms more: the
local embedding and the verifier call to the (mocked) small model. Against a real provider, which
takes 300–3,000 ms, that is the price of being able to serve the next paraphrase from the cache.

### Throughput (`bench_throughput.py`, 30 s per run, 0 failures in every run)

| Path | 10 users | 50 users |
|---|---|---|
| `hit` | **224 req/s**, p50 40 ms | 218 req/s, p50 200 ms |
| `bypass` | **145 req/s**, p50 63 ms | 127 req/s, p50 310 ms |
| `miss` | **53 req/s**, p50 180 ms | 46 req/s, p50 970 ms |

One process is CPU-bound well before the network: past saturation, more users only add queueing
latency. Scaling is horizontal (more workers or instances behind a load balancer); all shared state
(cache, rate limits, budgets, ledger) is already in Redis and Postgres. The ledger was checked
after the run: one row per request served (in-flight requests at the stop included), none lost to
batching.

## What it took to reach the target

| Step | Bypass overhead p50 / p95 | Throughput (bypass, 10 users) |
|---|---|---|
| First measurement | 13.1 / 21.1 ms | — |
| Usage records batched off the event loop (`BufferedUsageSink`) | 10.5 / 16.5 ms | — |
| ASGI `send`/`receive` spans dropped | 9.9 / 11.5 ms | 85 req/s |
| `sniffio` installed (see below) | **6.1 / 9.2 ms** | **145 req/s** (+70%) |

- **Batched usage writes** (`app/services/usage.py`, see [usage-ledger.md](usage-ledger.md)):
  each request used to write its ledger row and increment its spend counter right after the
  response, on the same event loop as the next requests (~3.4 ms per request in the profile).
  Records are now queued in memory and flushed every `LLMGW_USAGE_FLUSH_INTERVAL_S` (0.5 s) with
  one multi-row `INSERT` and one Redis increment per tenant.
- **No per-message spans** (`app/infra/telemetry.py`): the FastAPI instrumentation opened a child
  span for every ASGI `send` and `receive`. They are excluded; the server span and the provider
  client span stay.
- **`sniffio`**: a py-spy profile under load showed **56% of the gateway's CPU** inside httpcore's
  `current_async_library()`, almost all of it in `importlib` path scanning. httpcore runs
  `import sniffio` on every connection-pool operation. Recent `anyio` no longer depends on
  `sniffio`, so it was not installed, and Python does not cache failed imports: every call
  rescanned `sys.path` on disk, several times per provider request. Declaring `sniffio` as a
  direct dependency removed it. The benchmark client, which also uses httpx, got 3 ms faster too.
  A test (`tests/infra/providers/test_openai_compatible.py`) keeps the dependency from silently
  disappearing again.

After these changes the profile is flat: no function above ~5% self time. The rest is the
framework (FastAPI/Starlette middleware and dependency resolution), the httpx client and OTel
export. A Rust hot path (roadmap extra) would target exactly that.

## Demo video

![Outage: breaker opens, fallbacks, error rate stays at 0%](../media/demo-outage.gif)

[`docs/media/demo.mp4`](../media/demo.mp4) (~95 s, 1600×900) is the Grafana dashboard recorded
while scripted traffic runs through the gateway; the GIF above is the outage part.

| Module | Logic |
|---|---|
| `scripts/demo_traffic.py` | Drives three phases of 60 s with three tenants (two clients each, 200 ms between requests). The mix per request: 55% repeated FAQ questions (exact-cache hits), 20% new questions (misses), 17% `model: "auto"` (cascade), 8% prompts containing an e-mail address (PII masking). The `batch-jobs` key has `rpm_limit` 20, so part of its traffic is refused (governance panel). Phases: `normal`; `outage`, where chaos takes `gpt-oss-120b` down (`PUT /admin/chaos/groq {"mode": "down", "models": [...]}`): retries fail, the breaker opens, requests fall back to `gpt-oss-20b`; `recovery`, where chaos is reset and the breaker closes after its cool-down. Keys are created for the run and revoked, and chaos is reset, even when the run fails. A disabled chaos endpoint (409) fails the run instead of recording a demo without an outage. |
| `scripts/record_demo.py` | Opens the dashboard in headless Chromium (Playwright) at 1920×1080 in kiosk mode, 5-minute window, 5 s refresh, and records the page while `demo_traffic.run_demo` runs. It waits for a panel title before starting (Grafana is a single-page app: `networkidle` comes before the panels render). Captions are a `<div>` injected into the page, so they are in the recording without any video editing; the view scrolls to the overview for the phases and to cost, governance and cascade at the end. ffmpeg (bundled with `imageio-ffmpeg`, nothing installed system-wide) speeds the WebM up to about `--target-s` seconds and encodes H.264 MP4, then cuts an 18 s GIF of the outage with an optimised palette for the README. |

Run it against the mock with realistic latency and chaos enabled:

```bash
uv run python scripts/mock_provider.py --delay-ms 300
LLMGW_RELOAD=false LLMGW_PROVIDER_BASE_URL=http://127.0.0.1:9100/v1 uv run dev   # chaos on in .env
uv run playwright install chromium-headless-shell                               # once
make demo
```

Recording the demo exposed two dashboard problems, both fixed in
`observability/grafana/dashboards/llm-gateway.json`. The **Error rate** stat showed "No data"
instead of 0% when there were no errors (the numerator had no series; now `or vector(0)`). Every
panel also lagged by minutes: the lgtm Prometheus datasource declares a 60 s scrape interval, so
`$__rate_interval` was 4 minutes, while the gateway pushes metrics every 10 s. Every query now
declares a 10 s min step, so rates use a 40 s window and follow an outage within about 40 s.

## Limits

- Single machine, shared CPU: the load generator steals cycles from the gateway, so throughput is
  a lower bound. uvloop is not available on Windows; the Linux container image would use it.
- The mock answers instantly. With a real provider, throughput is bounded by the provider and its
  rate limits, and the gateway's concurrency (async I/O) matters more than its CPU per request.
- `miss` includes the verifier call only because the mock is also the verifier's provider.
  Against Groq it adds ~370 ms (see [cache.md](cache.md)).
