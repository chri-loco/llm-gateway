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
