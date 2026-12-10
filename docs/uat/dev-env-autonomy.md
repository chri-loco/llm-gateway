# UAT — `make env` and Autonomy rule

## 1. What changed

`make env` generates a local `.env` with random secrets from `.env.example`, and every `make` target that
needs it depends on it, so a fresh clone runs with one command. `CLAUDE.md` now tells Claude to do every step itself.

## 2. Prerequisites

- `uv`, `make`. Docker is not needed for these scenarios.
- Back up your current `.env` if you want to keep its passwords: `Rename-Item .env .env.bak`.

## 3. Scenarios

| # | Type | Action (exact) | Expected result (verifiable) | ✅/❌ |
|---|---|---|---|---|
| 1 | Happy path | With no `.env`: `make env` | Prints `.env created with random local secrets`; `.env` exists | |
| 2 | Happy path | Open `.env` | `POSTGRES_PASSWORD` and `REDIS_PASSWORD` have ≥ 24-char random values; other lines equal `.env.example` | |
| 3 | Edge case | Run `make env` again | Prints `.env exists, left untouched`; file content unchanged | |
| 4 | Edge case | Delete `.env`, run `make test` | `.env` is recreated, then lint, mypy, compose config and 11 tests pass | |
| 5 | Error case | Check the console output of steps 1–4 | No password value is ever printed | |
| 6 | Regression | `git status --short` | `.env` not listed | |
| 7 | Regression | Restore backup: `Remove-Item .env; Rename-Item .env.bak .env` | Your previous `.env` is back | |

## 4. Not covered / known limits

- Secrets already set in an existing `.env` are never rotated; delete `.env` to regenerate.
- The Autonomy rule is behavioural: it is checked by reading `CLAUDE.md`, not by a test.
