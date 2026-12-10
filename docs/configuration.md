# Configuration

All configuration comes from environment variables. Locally they live in `.env`, generated and kept
in sync by `make env` (`scripts/init_env.py`) from the documented template `.env.example`.
Secrets are set with `make key` (`scripts/set_secret.py`). `.env` is never committed.

## Gateway (`app/config.py`)

Read by `Settings`, once per process (`get_settings()` is cached).
Precedence: real environment variable > `.env` > default.

| Variable | Default | Effect |
|---|---|---|
| `LLMGW_HOST` | `127.0.0.1` | Interface uvicorn binds to |
| `LLMGW_PORT` | `8000` | HTTP port |
| `LLMGW_RELOAD` | `true` | Restart on code changes (dev only) |
| `LLMGW_PROVIDER_NAME` | `groq` | Provider label in records, metrics and error codes (`provider_<name>`) |
| `LLMGW_PROVIDER_BASE_URL` | `https://api.groq.com/openai/v1` | OpenAI-compatible API root; `/chat/completions` is appended |
| `LLMGW_PROVIDER_API_KEY` | none | Bearer token for the provider; secret, set with `make key` |
| `LLMGW_PROVIDER_TIMEOUT_S` | `30` | Timeout of one provider call (> 0); exceeded → 504 |
| `LLMGW_USAGE_LEDGER_ENABLED` | `true` | Write one row per request to Postgres |
| `LLMGW_USAGE_FLUSH_INTERVAL_S` | `0.5` | Seconds between batched writes of usage records (ledger, spend counters, metrics), in `(0, 60]`; also the most a crash can lose and how far budget counters lag |
| `LLMGW_POSTGRES_HOST` | `127.0.0.1` | Ledger host |
| `LLMGW_POSTGRES_PORT` | `5432` | Ledger port |
| `LLMGW_CACHE_ENABLED` | `true` | Serve repeated requests from Redis (exact cache); see [features/cache.md](features/cache.md) |
| `LLMGW_CACHE_TTL_S` | `86400` | Lifetime of every cached answer, seconds (> 0) |
| `LLMGW_REDIS_HOST` | `127.0.0.1` | Redis Stack host |
| `LLMGW_REDIS_PORT` | `6379` | Redis Stack port |
| `LLMGW_SEMANTIC_CACHE_ENABLED` | `true` | Also serve verified answers to similar requests (needs the cache) |
| `LLMGW_SEMANTIC_MIN_SIMILARITY` | `0.86` | Cosine similarity a cached request needs to become a candidate (0 < x ≤ 1); chosen by `scripts/eval_semantic_cache.py` |
| `LLMGW_SEMANTIC_VERIFIER_MODEL` | `openai/gpt-oss-20b` | Model that confirms a candidate before it is served |
| `LLMGW_SEMANTIC_MAX_CHARS` | `2000` | Longer request texts skip the semantic cache (the embedding model truncates at 512 tokens) |
| `LLMGW_EMBEDDING_MODEL` | `BAAI/bge-small-en-v1.5` | fastembed model, run locally on CPU |
| `LLMGW_EMBEDDING_DIMENSIONS` | `384` | Vector length of that model; fixed in the Redis index schema |
| `LLMGW_EMBEDDING_CACHE_DIR` | `.cache/fastembed` | Where model weights are downloaded (gitignored) |
| `LLMGW_SECONDARY_PROVIDER_NAME` | empty | Optional second OpenAI-compatible provider (no `:`); see [features/resilience.md](features/resilience.md) |
| `LLMGW_SECONDARY_PROVIDER_BASE_URL` | empty | Its API root; required with a name |
| `LLMGW_SECONDARY_PROVIDER_API_KEY` | none | Its bearer token; secret |
| `LLMGW_FALLBACK_MODELS` | `{"openai/gpt-oss-120b": ["groq:openai/gpt-oss-20b"]}` | JSON: requested model → ordered `provider:model` fallbacks; unknown providers fail at startup |
| `LLMGW_RETRY_MAX_ATTEMPTS` | `3` | Calls per target, first included (1-10) |
| `LLMGW_RETRY_BASE_DELAY_S` | `0.5` | Backoff cap of the first retry; doubles each retry, full jitter |
| `LLMGW_RETRY_MAX_DELAY_S` | `8` | Longest single wait; a longer `Retry-After` triggers an immediate fallback |
| `LLMGW_RETRY_BUDGET_S` | `20` | No retry starts after this long since the request began |
| `LLMGW_BREAKER_FAILURE_THRESHOLD` | `5` | Consecutive retryable failures that open a target's circuit |
| `LLMGW_BREAKER_COOLDOWN_S` | `30` | Seconds open before half-open probing |
| `LLMGW_BREAKER_PROBES` | `2` | Concurrent trial requests while half-open |
| `LLMGW_ADMIN_TOKEN` | empty (`make env` generates one) | Secret for `/admin` (`X-LLMGW-Admin-Token`); empty → admin API answers 404 |
| `LLMGW_AUTH_ENABLED` | `true` | Require a virtual key (`Authorization: Bearer llmgw_...`) on `/v1`; the tenant comes from the key. See [features/governance.md](features/governance.md) |
| `LLMGW_KEY_CACHE_TTL_S` | `30` | Seconds a key lookup is cached in process (also how long other instances take to see a revocation) |
| `LLMGW_RATE_LIMIT_ENABLED` | `true` | Per-key token-bucket rate limit in Redis (needs auth) |
| `LLMGW_DEFAULT_RPM_LIMIT` | `60` | Requests per minute of keys created without their own limit (≥ 1) |
| `LLMGW_BUDGET_ENABLED` | `true` | Refuse requests of tenants over their monthly budget (needs auth; counters in Redis, rebuilt from the ledger) |
| `LLMGW_PII_MASKING_ENABLED` | `false` (`.env.example`: `true`) | Mask emails, IBANs, cards, phones and IPv4 addresses before the cache and the provider see the request |
| `LLMGW_NATIVE_PII_ENABLED` | `true` | Run PII masking in the Rust engine when the optional `llmgw-native` package is installed (`uv sync --group native`); `false` forces the Python reference engine. Same output either way |
| `LLMGW_CASCADE_ENABLED` | `true` | Answer the alias model through the model cascade; see [features/cascade.md](features/cascade.md) |
| `LLMGW_CASCADE_ALIAS` | `auto` | Model name that triggers the cascade |
| `LLMGW_CASCADE_SMALL_TARGET` | `groq:openai/gpt-oss-20b` | Cheap tier (`provider:model`, provider must be configured) |
| `LLMGW_CASCADE_LARGE_TARGET` | `groq:openai/gpt-oss-120b` | Strong tier |
| `LLMGW_CASCADE_MAX_SMALL_CHARS` | `4000` | Longer request texts go straight to the large tier |
| `LLMGW_CHAOS_ENABLED` | `false` (`.env.example`: `true`) | Wrap providers with the chaos injector; never in production |
| `LLMGW_OTEL_ENABLED` | `false` (`.env.example`: `true`) | Export traces and metrics over OTLP/HTTP |
| `LLMGW_OTEL_ENDPOINT` | `http://127.0.0.1:4318` | OTLP/HTTP collector root |
| `LLMGW_OTEL_SERVICE_NAME` | `llm-gateway` | `service.name` of traces and metrics |

The Redis password is not duplicated either: the gateway reads the compose variable
`REDIS_PASSWORD`. Changing `LLMGW_EMBEDDING_MODEL` or `LLMGW_EMBEDDING_DIMENSIONS` needs a fresh
index: `FT.DROPINDEX llmgw-semantic DD` in Redis, then restart the gateway.

Postgres is used when the ledger or auth is on (`Settings.needs_database`); one Redis client is
shared by the cache, the rate limiter and the spend counters when any of them is on
(`Settings.needs_redis`).

The ledger user, password and database are **not** duplicated: the gateway reads the compose
variables `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` and URL-encodes them into
`postgresql+asyncpg://...` (`Settings.database_url`).

## Infrastructure (`docker-compose.yml`)

| Variable | Required | Effect |
|---|---|---|
| `POSTGRES_PASSWORD` | yes | Postgres password; compose refuses to start without it |
| `REDIS_PASSWORD` | yes | Redis `requirepass`; compose refuses to start without it |
| `POSTGRES_USER` | no (`llmgw`) | Postgres user |
| `POSTGRES_DB` | no (`llmgw`) | Postgres database |

`docker-compose.yml` also mounts `observability/grafana/` (dashboard JSON and its provisioning file)
into the `observability` container, read-only.

Required secrets use `${VAR:?message}`, so a missing value fails fast with a pointer to `.env.example`.

## Adding a variable

1. Add the field to `Settings` (or to `docker-compose.yml`), with a default unless it is a secret.
2. Document it in `.env.example` and in this page; `make env` appends it to existing `.env` files.
3. Test the default and the override in `tests/test_config.py`.
