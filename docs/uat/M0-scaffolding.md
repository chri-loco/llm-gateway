# UAT — M0 Scaffolding

## 1. What changed

The repository is now a runnable `uv` project: a FastAPI gateway exposing `GET /health`, a layered
`app/` layout with mirrored tests, lint/type/test tooling, local infra in Docker Compose and CI.
No business feature yet.

## 2. Prerequisites

- Tools: `uv`, Docker Desktop **with WSL2 running**, `make` (optional), `curl`.
- `.env`: `cp .env.example .env`, then set `POSTGRES_PASSWORD` and `REDIS_PASSWORD` to any local value.
- Branch: `main` after the M0 merge.

## 3. Scenarios

| # | Type | Action (exact) | Expected result (verifiable) | ✅/❌ |
|---|---|---|---|---|
| 1 | Happy path | `uv sync` | Exits 0, creates `.venv/` | ✅ |
| 2 | Happy path | `make test` (or `uv run ruff check . && uv run mypy && uv run pytest --cov`) | All green, all tests passed, coverage 100% | ✅ 13 passed |
| 3 | Happy path | `uv run dev`, then `curl -s http://localhost:8000/health` | `{"status":"ok","version":"0.1.0"}` | ✅ |
| 4 | Happy path | Open http://localhost:8000/docs | Swagger UI lists `GET /health` | ✅ (`/health` in OpenAPI) |
| 5 | Edge case | Set `LLMGW_PORT=8100` (env or `.env`), run `uv run dev`, `curl -s http://localhost:8100/health` | Same JSON on port 8100 | ✅ |
| 6 | Error case | Run `docker compose --env-file /dev/null config -q` (no secrets) | Fails with `POSTGRES_PASSWORD is required, see .env.example` | ✅ |
| 7 | Happy path | `make infra` (= `make env` + `docker compose up -d --wait`) | Returns 0; `docker compose ps` shows redis, postgres, observability as `healthy` | ✅ first boot ~3.5 min, then ~36 s |
| 8 | Happy path | Open http://localhost:3000, http://localhost:8001, http://localhost:9090/-/ready | Grafana, Redis Insight, Prometheus respond 200 | ✅ |
| 9 | Edge case | `make cascade`, then `curl -s http://localhost:11434/api/tags` | Ollama container `healthy`, JSON `{"models":[]}` | ⏭ deferred to M5 |
| 10 | Error case | Add `def f(): pass` without docstring to `app/main.py`, run `uv run ruff check --output-format concise app/main.py` | `undocumented-public-function: Missing docstring in public function` (D103); revert | ✅ |
| 11 | Regression | `git status --short --ignored .env` | `!! .env` (ignored, never staged) | ✅ |
| 12 | Happy path | `make stop` | All containers stopped (`docker compose ps -q` empty) | ✅ |

## 4. Not covered / known limits

- Scenario 9 deferred to M5: the dev machine has no GPU (i7-7500U, 2 cores), the Ollama image is several GB
  of CUDA libraries, and the small model is not needed before the cascade milestone.
- Grafana's first boot downloads plugins from grafana.com: needs internet, ~3.5 min.
