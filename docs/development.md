# Development

## Workflow per milestone

```
git switch main → git switch -c feature/m<n>-<slug>
  → per step: code → mirrored tests → ruff + pytest green
  → /finish: docs + CHANGELOG + /uat → one commit → merge --no-ff into main → delete branch
  → git push origin main → CI green → next milestone
```

No pull requests; feature branches stay local. The rules live in `CLAUDE.md`.

## Quality gates

| Gate | Command | Enforces |
|---|---|---|
| Lint | `uv run ruff check .` | pycodestyle, pyflakes, imports, pyupgrade, bugbear, simplify, Google docstrings (`D`), docstring sections match the code (`DOC201/202/402/403/501/502`, preview-only rules enabled explicitly) |
| Format | `uv run ruff format --check .` | Consistent formatting |
| Types | `uv run mypy` | `strict` on `app/` and `scripts/` |
| Tests | `uv run pytest --cov` | Unit tests, branch coverage on `app/` and `scripts/` |
| Conventions | `tests/test_conventions.py` | Every function and class (private and nested too) has a docstring right after its definition; every module is referenced in `docs/` |
| Compose | `docker compose config -q` | Compose file valid, required secrets present |
| Rust (`native/`) | `cargo fmt --check`, `cargo clippy --release -- -D warnings` (`make native`) | Formatting and lints of the optional PII engine; its behaviour is tested from Python (parity with the reference engine) |

`make test` runs all of them (unit tests only). `make test-integration` starts the infra, applies
migrations and runs the tests marked `integration` against the real Redis Stack and Postgres (and
the real embedding model). CI (`.github/workflows/tests.yml`) runs both on every push, with Redis
Stack and Postgres as service containers, after `alembic upgrade head` and `alembic check`.

## Make targets

| Target | Does |
|---|---|
| `make env` | Create `.env`, or append variables added to `.env.example` since |
| `make key` | Store the provider API key from the clipboard into `.env` (value never printed) |
| `make infra` / `make stop` | Start local infra (waits for healthchecks) / stop it |
| `make migrate` | Apply Alembic migrations (`migrations/`) |
| `make dev` | infra + migrations + gateway on http://localhost:8000 |
| `make test` / `make test-integration` | Quality gates + unit tests / tests against real infra |
| `make lint` / `make format` | Check / fix lint and formatting |
| `make mock` / `make bench` | Mock provider on :9100 / overhead + throughput benchmarks against a gateway pointed at it ([benchmarks.md](features/benchmarks.md)) |
| `make native` / `make bench-pii` | Build the optional Rust PII engine (`uv sync --group native`, needs a Rust toolchain) / compare it with the Python engine ([native-pii.md](features/native-pii.md)) |
| `make eval-sembenchmark` | Replay the public vCache SemBenchmarkLmArena dataset (63,796 prompts) through the semantic cache policy; downloads two columns once ([cache.md](features/cache.md#evaluation-at-scale-scriptseval_sembenchmarkpy)) |
| `make demo` | Record the Grafana demo video into `docs/media/` (Playwright headless Chromium; keep its browsers off C: with `PLAYWRIGHT_BROWSERS_PATH`, e.g. `D:\Cache\ms-playwright`) |

## Docstrings

Google style, as the first statement after `def`/`class`, never as `#` comments above it:

```python
def init_env(root: Path) -> bool:
    """Create ``root/.env`` from ``root/.env.example`` if it does not exist.

    Args:
        root: Repository root containing ``.env.example``.

    Returns:
        True if ``.env`` was created, False if it already existed.
    """
```

## Tests layout

`tests/` mirrors the source tree 1:1: `app/<layer>/<name>.py` → `tests/<layer>/test_<name>.py`,
`app/<name>.py` → `tests/test_<name>.py`, `scripts/<name>.py` → `tests/scripts/test_<name>.py`.
Tests that need real Redis/Postgres are marked `@pytest.mark.integration`; `make test` skips them,
CI runs them against service containers.

## Claude Code automation (`.claude/`)

| Item | Trigger | What it does |
|---|---|---|
| `hooks/ruff_check.py` | After every Write/Edit of a `.py` file | Runs `ruff check` on that file; errors are sent back to Claude to fix immediately |
| `hooks/pytest_on_stop.py` | When Claude ends a turn, if `.py`/`.toml`/`.lock` files changed | Runs the non-integration test suite; a red suite blocks the turn from ending |
| `skills/uat` (`/uat`) | End of a task or milestone | Writes a human-executable checklist to `docs/uat/` |
| `skills/finish` (`/finish`) | Closing a task or milestone | Mirror check, gates, docs, UAT, commit, merge, push, CI |
| `settings.json` | Always | Allowed commands (uv, make, docker compose, git, `git push origin main`), `.env` unreadable by Claude |
