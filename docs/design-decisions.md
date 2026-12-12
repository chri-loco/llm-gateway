# Design decisions and what didn't work

## Decisions

Every choice that shaped the gateway, why it was made and what it costs.

| Decision | Why | Trade-off |
|---|---|---|
| OpenAI-compatible API instead of a custom one | Zero-code adoption: apps only change `base_url` | Provider-specific features must be mapped onto the OpenAI schema |
| Tenant inside the cache key | Prevents cross-tenant data leaks | Lower hit rate when teams ask the same questions |
| Redis Stack for both exact and semantic cache | One store, one network hop, vector search built in | Less tuning than a dedicated vector DB |
| Semantic KNN filtered by scope inside the vector query | A tenant's request is never even compared with another tenant's entries | One HNSW index shared by all tenants |
| Local embeddings (fastembed `bge-small-en-v1.5`, CPU) | ~8 ms, no API cost, no prompt leaves the machine to be embedded | English-centric, 512-token input: longer requests skip the semantic layer |
| Every semantic candidate verified by a small LLM (`gpt-oss-20b`) | Measured: similarity alone has false hits at every threshold (km→miles vs miles→km at 0.995); verified: 0% on the hand-made near-misses, error rate halved (9.3% → 4.9%) on SemBenchmarkLmArena | ~370 ms and ~200 tokens per candidate; still far cheaper than a large-model answer |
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
