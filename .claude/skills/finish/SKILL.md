---
name: finish
description: Close a task or milestone - verify test mirror, run ruff/mypy/pytest, update README and CHANGELOG, produce the UAT checklist, then commit on the feature branch and merge into main. Use when a milestone or task is complete, or when the user says finish, close, wrap up or merge.
---

# /finish — closing checklist

Run every step in order. Stop and fix at the first failure; never skip a step silently.
Report a short table at the end: step → ✅/❌ → note.

## 1. Branch sanity

- `git branch --show-current` must be a `feature/...` branch, not `main`.
  If on `main`, stop and tell the user (work must happen on a feature branch).
- `git status --short` to list what will go into the commit. Make sure no `.env` or secret is staged.

## 2. Test mirror

For every changed or new file `app/<path>/<name>.py` (excluding `__init__.py`), check that
`tests/<path>/test_<name>.py` exists and was updated for the change.

```bash
git diff main --name-only -- app/ ; git ls-files --others --exclude-standard -- app/
```

Missing or stale test → write it now.

## 3. Quality gates (all must be green)

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest --cov
docker compose config -q     # only if docker-compose.yml or .env.example changed
```

## 4. Docs

- `docs/`: every new or changed module in `app/` or `scripts/` is described by its path in a page
  (`architecture.md`, `configuration.md`, `development.md` or `features/<name>.md`), explaining the
  logic, not restating the code. New feature → new `docs/features/<name>.md` linked from `docs/README.md`.
- Docstrings: every function/class (private and nested too) has a Google docstring right after `def`/`class`.
- `CHANGELOG.md`: add the change under `## [Unreleased]` (Added / Changed / Fixed / Removed).
- `README.md`: update if behaviour, endpoints, config, env vars, metrics or quickstart changed.
  For a milestone, tick it in the Roadmap. Fill measured numbers in Results only from real runs.
- `.env.example`: every new env var documented.
- `CLAUDE.md`: update only if a rule, layer boundary or command changed.

## 5. UAT

Run the `/uat` skill. It saves `docs/uat/<milestone>.md` and prints the checklist.

## 6. Commit and merge (milestones)

Exactly one commit per milestone on the feature branch, then merge into `main`:

```bash
git add -A
git commit -m "<type>(<scope>): <summary> (M<n>)" -m "<body: what and why>" -m "<Co-Authored-By trailer required by Claude Code>"
git switch main
git merge --no-ff feature/<branch> -m "Merge feature/<branch> (M<n>)"
uv run pytest -q              # re-check on main after the merge
git branch -d feature/<branch>
git push origin main
gh run watch --exit-status     # CI must be green
```

- Conventional Commits types: `feat`, `fix`, `refactor`, `test`, `docs`, `chore`, `ci`, `perf`.
- No PRs. Push only `main`, never feature branches, never `--force`.
- If CI fails: open a new `feature/fix-...` branch, fix, and go through this checklist again.
- If the merge conflicts, stop and report; never resolve by discarding changes.

## 7. Report

Print the step table, the commit hash, and the path of the UAT file. Then, in continuous mode
(`CLAUDE.md` → Autonomy), immediately branch the next roadmap milestone and start it without asking.
