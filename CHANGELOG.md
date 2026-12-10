# Changelog

All notable changes to this project are documented here.
Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). Versioning: [SemVer](https://semver.org/).

## [Unreleased]

### Added

- M0 scaffolding: `uv` project (Python 3.12), FastAPI app with `GET /health`, `uv run dev` launcher,
  env-based settings, layered `app/` layout with mirrored `tests/`.
- Tooling: ruff (lint + Google-style docstrings + format), mypy strict, pytest with coverage.
- Local infra in `docker-compose.yml`: Redis Stack, Postgres, Grafana OTel-LGTM, Ollama (profile `cascade`),
  all with healthchecks and fail-fast secrets.
- `Makefile`, GitHub Actions CI, Claude Code skills (`/uat`, `/finish`) and hooks (ruff on edit, pytest on stop).
- `make env` (`scripts/init_env.py`): creates `.env` from `.env.example` with random local secrets, never
  overwrites it; `make infra`, `make dev`, `make test` depend on it.
- `CLAUDE.md` Autonomy rule: Claude performs every setup and verification step itself.
- Workflow: after every merge, `main` is pushed to GitHub and CI is checked (`/finish`, `CLAUDE.md`).
- `docs/`: architecture, configuration and development pages describing every module's logic.
- `tests/test_conventions.py`: every function/class (private and nested too) has a docstring right
  after its definition, and every module is referenced in `docs/`.
- Ruff `DOC` rules (preview, enabled explicitly): `Returns`/`Raises`/`Yields` sections must match the code.
- README badges (CI, Python, uv, ruff).
- M1 `POST /v1/chat/completions`: OpenAI-compatible pass-through to one provider (default Groq free
  tier, recommended `openai/gpt-oss-120b`); unknown OpenAI fields forwarded; provider errors passed
  through; timeout → 504, unreachable → 502, invalid body → OpenAI-style 400; `stream=true` → 400.
- M1 attribution headers `X-LLMGW-Tenant`, `X-LLMGW-Feature`, `X-LLMGW-Prompt-Version`; `X-Request-ID`
  on every response.
- M1 usage ledger: one `usage_records` row per request in Postgres (tokens, list-price cost, latency,
  status, tenant, feature), written after the response; Alembic migrations (`make migrate`).
- M1 OpenTelemetry: server and provider-call spans with `llmgw.*` attributes, business metrics
  (`llmgw_requests_total`, `llmgw_tokens_total`, `llmgw_cost_USD_total`, provider latency histogram).
- `make key` (`scripts/set_secret.py`): stores the provider key from the clipboard, checks the `gsk_`
  prefix, never prints it.
- `make test-integration`: tests against the real Postgres.
- `CLAUDE.md` continuous mode: Claude works through the whole roadmap milestone after milestone without stopping to ask.
- M2 response cache on Redis Stack: exact layer plus a semantic layer (local fastembed
  `bge-small-en-v1.5` embeddings, KNN filtered by tenant/model/parameter scope). Every semantic
  candidate is confirmed by an LLM verifier (`gpt-oss-20b`) before it is served; Redis, embedding
  and verifier failures degrade to a provider call.
- M2 `X-LLMGW-Cache` response header (`hit-exact`, `hit-semantic`, `miss`, `bypass`) and
  `X-LLMGW-Cache-Similarity`; request header `X-LLMGW-Cache: bypass`.
- M2 ledger columns `cache_kind`, `cache_similarity`, `tokens_saved`, `cost_saved_usd`,
  `verifier_tokens`, `verifier_cost_usd` (migration `0002`); metrics `llmgw_cache_tokens_saved_total`,
  `llmgw_cache_cost_saved_USD_total`, `llmgw_cache_verifier_cost_USD_total`; `llmgw.cache.*` span attributes.
- M2 `scripts/eval_semantic_cache.py` with 60 labeled pairs (`evals/`): threshold sweep for
  similarity-only vs verified, truth from labels and from an LLM judge (`gpt-oss-120b`).

### Changed

- `make env` now also appends variables added to `.env.example` to an existing `.env`.
- Uvicorn starts the `app.main:create_app` factory: importing `app.main` has no side effects.
- `make test` runs unit tests only (`-m "not integration"`).
- Compose images pinned to exact versions: `redis/redis-stack:7.4.0-v8`, `postgres:17.12-alpine`,
  `grafana/otel-lgtm:0.42.0`, `ollama/ollama:0.40.21`.
- Observability healthcheck: `start_period` 240 s, since the first boot downloads Grafana plugins (~3-4 min).
- CI actions moved to Node 24 runtimes: `actions/checkout@v7`, `astral-sh/setup-uv@v10.4.2`.
- CI runs the integration tests too, against Redis Stack and Postgres service containers, after
  `alembic upgrade head` and `alembic check`; the embedding model is cached between runs.

### Fixed

- `tests/test_main.py` no longer depends on `REDIS_PASSWORD` being unset (failed in CI, where it is set).
