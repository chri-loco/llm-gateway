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
| `LLMGW_POSTGRES_HOST` | `127.0.0.1` | Ledger host |
| `LLMGW_POSTGRES_PORT` | `5432` | Ledger port |
| `LLMGW_OTEL_ENABLED` | `false` (`.env.example`: `true`) | Export traces and metrics over OTLP/HTTP |
| `LLMGW_OTEL_ENDPOINT` | `http://127.0.0.1:4318` | OTLP/HTTP collector root |
| `LLMGW_OTEL_SERVICE_NAME` | `llm-gateway` | `service.name` of traces and metrics |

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

Required secrets use `${VAR:?message}`, so a missing value fails fast with a pointer to `.env.example`.

## Adding a variable

1. Add the field to `Settings` (or to `docker-compose.yml`), with a default unless it is a secret.
2. Document it in `.env.example` and in this page; `make env` appends it to existing `.env` files.
3. Test the default and the override in `tests/test_config.py`.
