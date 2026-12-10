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
| 1 | Happy path | `uv sync` | Exits 0, creates `.venv/` | |
| 2 | Happy path | `make test` (or `uv run ruff check . && uv run mypy && uv run pytest --cov`) | All green, 6 tests passed, coverage 100% | |
| 3 | Happy path | `uv run dev`, then `curl -s http://localhost:8000/health` | `{"status":"ok","version":"0.1.0"}` | |
| 4 | Happy path | Open http://localhost:8000/docs | Swagger UI lists `GET /health` | |
| 5 | Edge case | Set `LLMGW_PORT=8100` in `.env`, run `uv run dev`, `curl -s http://localhost:8100/health` | Same JSON on port 8100 | |
| 6 | Error case | Rename `.env` temporarily, run `docker compose config -q` | Fails with `POSTGRES_PASSWORD is required, see .env.example` | |
| 7 | Happy path | `make infra` (= `docker compose up -d --wait`) | Returns 0; `docker compose ps` shows redis, postgres, observability as `healthy` | |
| 8 | Happy path | Open http://localhost:3000 and http://localhost:8001 | Grafana and Redis Insight load | |
| 9 | Edge case | `make cascade`, then `curl -s http://localhost:11434/api/tags` | Ollama container `healthy`, JSON `{"models":[]}` | |
| 10 | Error case | Add `def f(): pass` without docstring to `app/main.py`, run `uv run ruff check .` | Fails with `D103 Missing docstring in public function`; revert the change | |
| 11 | Regression | `git status` after all steps | `.env` is not listed (ignored) | |
| 12 | Happy path | `make stop` | All containers stopped | |

## 4. Not covered / known limits

- Scenarios 7–9 not executed by Claude: Docker engine could not start on the dev machine (WSL2 missing).
- Image tags `latest` for Redis Stack, OTel-LGTM and Ollama: to be pinned after the first successful pull.
- CI runs only after the branch is pushed to GitHub.
- No business endpoints yet: `/v1/chat/completions` arrives in M1.
