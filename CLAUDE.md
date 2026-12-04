# CLAUDE.md — operationsdo-cli

The `operationsdo` CLI. Private source of truth: GitLab `operationsdo/operationsdo-cli` (origin).
Public copy: https://github.com/pamfilico/operationsdo-cli — a **generated snapshot per release**, never
pushed to by hand. Read `CONTRIBUTING.md` (tests, rules, **Releasing**) before changing anything.

**Open work:** read .todos/ at the start of a session (or run /todos) and mention open items to the user.

## Before you commit
- `git branch --show-current` first. Other sessions leave their feature branches checked out here
  (e.g. `feat/...`) with uncommitted files (`uv.lock`). Never commit onto a branch that is not yours.
  For your own change: `git worktree add -b <your-branch> ../operationsdo-cli-<x> origin/master`, work
  and test there, then fast-forward `master`. Leave other people's uncommitted files alone.
- Tests: `.venv/bin/python -m pytest -q` (733+ tests, no network). In a worktree the venv points at
  the main checkout's `src/`, so run `PYTHONPATH=src ../operationsdo-cli/.venv/bin/python -m pytest -q`.
- Every new command/option gets tests that pin what it sends and prints (see `tests/test_run*.py`).

## Releasing (summary — details in CONTRIBUTING.md)
Bump `pyproject.toml` + CHANGELOG → `scripts/publish-github.sh --dry-run` (must say `scan clean`) →
push `master` → push tag `vX.Y.Z`. That is the whole release: the tag pipeline publishes to the GitLab
package registry AND to GitHub (`publish:github`, via the `GITHUB_DEPLOY_KEY` file variable). Never
run `scripts/publish-github.sh` by hand for a release; if `publish:github` fails, fix the pipeline.
Done when the tag pipeline is green and
`pipx install --force "git+https://github.com/pamfilico/operationsdo-cli.git@vX.Y.Z"` installs it.

## Public-snapshot rules
- Examples, tests and docs use generic names (`myapp`, `web`, `example.com`, documentation IPs).
  `scripts/publish-github.sh` refuses internal project names (`PRIVATE_NAMES`), secrets and public IPs.
- Excluded from the snapshot: `.todos/`, `docs/AUDIT`, `docs/OPEN_SOURCE`, `docs/todos`, the publish
  script and `.gitlab-ci.yml` — internal notes go there, not in README/docs/specs.

## Layout
- `src/operations/commands/` — one module per command group; `run.py` (+ `run_built.py` for
  `--built-frontend`) is local stacks; everything that talks to operations.do goes through the
  operationsdo SDK (`operationsdo-sdk-python`), never a second HTTP client.
- `docs/specs/` — feature specs (e.g. `run-built-frontend.md`), linked from the README section.
- `.operationsdorc` (gitignored) — this repo's own rc (client `operationsdo-cli`) for
  `operationsdo -c .operationsdorc gitlab …` (pipelines, vars).
