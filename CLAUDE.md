# CLAUDE.md

OpenAI-compatible LLM proxy: caching (exact + semantic), retry/fallback, circuit breaker,
rate limit/budget per tenant, model cascade, cost attribution, OpenTelemetry. See `README.md`.

All code, docstrings, docs, CHANGELOG and UAT checklists are in **English**.

## Stack

- Python 3.12, FastAPI, Pydantic v2, `httpx` (async) for provider calls.
- Redis Stack: exact cache, semantic cache (vector index), rate-limit and budget counters.
- Postgres (SQLAlchemy 2 async + Alembic): usage ledger, virtual API keys, tenants, budgets.
- OpenTelemetry → OTel Collector → Prometheus (metrics) / Tempo (traces) → Grafana, all in the
  `grafana/otel-lgtm` container locally.
- Ollama: local small model, first tier of the cascade (compose profile `cascade`).
- Locust for load benchmarks.
- Tooling: ruff (lint, Google docstrings, format), mypy strict on `app/`, pytest + pytest-asyncio + coverage.

## Layers (`app/`)

Top level is the composition root only: `main.py` (app factory, `GET /health`), `dev.py` (`uv run dev`),
`config.py` (`Settings` from env, prefix `LLMGW_`).

| Layer | Contains | May import |
|---|---|---|
| `api/` | FastAPI routers, request/response mapping, auth deps | `services`, `domain` |
| `services/` | use cases: routing, cascade, fallback, cache lookup, budgeting | `domain` |
| `domain/` | Pydantic models, pure logic (cache key, backoff, breaker state, cost calc), `Protocol` ports | stdlib + pydantic only |
| `infra/` | provider clients, Redis, Postgres, OTel setup — implementations of `domain` ports | `domain` |

- `domain/` never does I/O: no HTTP, DB, Redis, clock or env reads (inject them).
- `services/` depend on `Protocol`s, never on concrete `infra/` classes. Wiring lives in `app/main.py` / `app/api/deps.py`.
- Provider-specific formats are translated in `infra/providers/`; everything above speaks the OpenAI schema.

## Invariants (do not break)

- Cache key = hash of model, messages, temperature, tools, `prompt_version`, **tenant**. Never cache across tenants.
- Retry only retryable errors (429, 5xx, timeouts), with backoff + jitter. Never retry 4xx validation errors.
- Never log or trace provider API keys, gateway keys, or unmasked prompts when PII masking is on.
- Every request records tokens, cost, latency, provider, cache status, tenant, feature.

## Autonomy

Do **everything** yourself; never hand a step back to the user. Install missing tools (`winget`, `uv`),
start services, create local config (`make env`), fix the environment, run every check.
Only when an action physically needs the user (UAC prompt, reboot, account login, a decision only they
can make) do you still launch it yourself and tell them the single action required, e.g. "click Yes".
This is a Windows machine: prefer commands that work in PowerShell and Git Bash.

**Continuous mode:** work through the whole roadmap without stopping to ask. After a milestone is
merged, pushed and green in CI, immediately branch the next one and continue, until every roadmap
item is done. Stop only for: a genuine implementation doubt with no sensible default, spending money,
or an action that physically needs the user. Otherwise decide, record the decision and its
trade-off in the `docs/design-decisions.md` table, and keep going.

## Hard rules

- Python only via `uv` (`pyproject.toml` + `uv.lock`). **Never** `pip install`, never `requirements.txt`.
- Run the app with `uv run dev`. **Never** invoke `uvicorn` by hand.
- No secrets in the repo: config via env vars, documented in `.env.example`. Compose uses `${VAR:?msg}` for secrets.
- Google-style docstring on **every** function, method and class in `app/` and `scripts/`, private and
  nested ones included, as the first statement right after `def`/`class` (never `#` comments above it).
  `Args:`/`Returns:`/`Raises:` must match the code. Enforced by ruff `D` + `DOC` and `tests/test_conventions.py`.
- Type hints on every public function. Prefer `async` for anything doing I/O.

## Documentation (`docs/`)

- Every part of the app is documented: each module in `app/` and `scripts/` is described, by its path,
  in a page under `docs/` (`architecture.md`, `configuration.md`, `development.md`, `features/<name>.md`).
  `tests/test_conventions.py` fails on an undocumented module.
- Document the **logic**: what it does, why, inputs/outputs, failure modes, config. Not a copy of the code.
- Create the page when you create the module; update it in the same commit when behaviour changes.
- New feature → new `docs/features/<name>.md`, linked from `docs/README.md`.

## Tests

- Mirror 1:1: `app/<layer>/<name>.py` → `tests/<layer>/test_<name>.py` (top level: `app/x.py` → `tests/test_x.py`; `scripts/x.py` → `tests/scripts/test_x.py`). Every new or changed module gets its test file updated.
- `domain/` tests are pure unit tests. `infra/` tests use fakes or `httpx.MockTransport`; tests needing real Redis/Postgres are marked `@pytest.mark.integration`.
- Never call real LLM providers in tests.

## Commands

```bash
uv sync                      # install deps
uv run dev                   # run the gateway (reload on)
uv run ruff check .          # lint + docstrings
uv run ruff format .         # format
uv run mypy                  # type check (strict)
uv run pytest --cov          # tests + coverage
make test                    # compose config + lint + mypy + tests (what CI runs)
make infra / make stop       # local infra up (waits for healthchecks) / down
```

## Workflow (every milestone)

```
git switch main  →  git switch -c feature/m<n>-<slug>
  → loop per step: write code → write/update mirrored tests → ruff + pytest green
  → /finish: docs + CHANGELOG + /uat → ONE commit → merge --no-ff into main → delete branch
  → git push origin main → check CI with `gh run watch` → next milestone
```

- One roadmap milestone at a time (the original roadmap is complete; history in `CHANGELOG.md`), on its own `feature/` branch. Never code on `main`.
- At **every** step write the tests yourself and run them. Never start the next step with red lint or tests.
- **Exactly one commit** per milestone, Conventional Commits, e.g. `feat(cache): exact + semantic cache with tenant-scoped keys (M2)`. It ticks the roadmap and adds the `CHANGELOG.md` entry.
- Merge into `main` with `git merge --no-ff`, re-run pytest on `main`, delete the branch. **No PRs.**
- After every merge, **push `main`** to `origin` and confirm CI is green; if CI fails, fix on a new branch.
  Feature branches stay local. Never force-push.
- Never commit `.env` or secrets.
- Hooks in `.claude/settings.json` enforce this mechanically: ruff on every edited `.py`, pytest before ending a turn.

## Definition of Done

A task is done only when:
1. `uv run ruff check .`, `uv run mypy` and `uv run pytest` are green (`make test`).
2. The test mirror is respected for every touched file in `app/`.
3. `docs/` describes every new or changed module; `README.md` (behaviour, config, metrics) and
   `CHANGELOG.md` (`Unreleased`) are updated when relevant.
4. A UAT checklist is produced with the `/uat` skill. Use `/finish` to run the whole closing checklist.
5. For a milestone: one commit on its `feature/` branch, merged `--no-ff` into `main` (see Workflow).
