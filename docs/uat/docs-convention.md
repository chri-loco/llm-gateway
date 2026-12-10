# UAT — Documentation and docstring conventions

## 1. What changed

`docs/` now explains the logic of every module, and two automatic checks keep it that way: every module
must be referenced in `docs/`, and every function/class (private and nested too) must have a Google
docstring right after its definition with `Returns`/`Raises` matching the code.

## 2. Prerequisites

- `uv sync` done. No Docker needed.

## 3. Scenarios

| # | Type | Action (exact) | Expected result (verifiable) | ✅/❌ |
|---|---|---|---|---|
| 1 | Happy path | `make test` | All green, 13 tests passed | |
| 2 | Happy path | Open `docs/README.md` on GitHub | Links to architecture, configuration, development, uat; Mermaid diagrams render in `architecture.md` | |
| 3 | Error case | Create `app/probe.py` with `"""Probe."""` and `def _x():\n    return 1`, run `uv run pytest tests/test_conventions.py` | 2 failures: `app\probe.py:… _x` missing docstring, and `app/probe.py` not referenced in docs | |
| 4 | Error case | In `app/probe.py` give `_x` the docstring `"""Do x."""`, run `uv run ruff check app/probe.py` | `docstring-missing-returns` (DOC201) | |
| 5 | Happy path | Add a `Returns:` section to the docstring and mention `app/probe.py` in `docs/architecture.md`, rerun 3 and 4 | Both green | |
| 6 | Regression | Delete `app/probe.py`, revert `docs/architecture.md`, run `make test` | Green again | |

## 4. Not covered / known limits

- The docs check verifies that a module is **mentioned**, not that the description is accurate: that is reviewed in `/finish`.
- Ruff `DOC` rules are preview: their behaviour may change on a ruff upgrade.
