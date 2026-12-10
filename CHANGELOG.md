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

### Changed

- Compose images pinned to exact versions: `redis/redis-stack:7.4.0-v8`, `postgres:17.12-alpine`,
  `grafana/otel-lgtm:0.42.0`, `ollama/ollama:0.40.21`.
- Observability healthcheck: `start_period` 240 s, since the first boot downloads Grafana plugins (~3-4 min).
- CI actions moved to Node 24 runtimes: `actions/checkout@v7`, `astral-sh/setup-uv@v10.4.2`.
