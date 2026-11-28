# `operationsdo run --built-frontend` — the production frontend image on a local stack

**Status:** implemented 2026-11-28 (`src/operations/commands/run_built.py`, wired in `run.py`; tests
`tests/test_run_built.py`). For development only. Opt-in: without the flag `run` behaves exactly as
today.

## Why

`run` starts frontends the way the dev compose says: `next dev`, bind-mounted source, anonymous
`node_modules` / `.next` volumes. That is right for editing UI, and wrong for *using* the app locally:
on one app (2026-11-28) a page took 30–90 s, every route recompiled, and `next dev` was OOM-killed
by the Docker VM at 5–6 GB. CI already solved this for e2e by running the **production image**
(an app's `docker-compose.test-e2e-ci.yml`: `build: frontends/core/Dockerfile` with NEXT_PUBLIC_*
build args, `image:`, `command: [pnpm, start]`, `ports/volumes: !reset []`). This flag gives the same
locally, and cleans up after itself.

## UX

```bash
operationsdo run --staging-local -d --built-frontend               # every detected frontend
operationsdo run --dev --built-frontend=web         # only these services (comma list)
operationsdo run --staging-local --built-frontend --skip-rebuild   # reuse the image if its args match
operationsdo run --staging-local --down                            # also removes built-frontend leftovers
operationsdo run --clean-built [--all-projects]                    # cleanup only
operationsdo run --staging-local --built-frontend --print-env      # also prints the generated override
```

- **No flag → no change.** No override file is written or passed; argv is byte-for-byte today's.
- A real click option on `run` (`run.py` option block), not a `--<name>` word — `parse_flags` /
  `split_names` must never read it as a section or rc stem.

## Which services, which Dockerfile

1. rc key in the run section (local-only, added to `LOCAL_ONLY_KEYS` in `config.py`):
   ```ini
   BUILT_FRONTENDS=web=frontends/core/Dockerfile:frontends
   ```
   Space-separated `service=dockerfile:context`, paths relative to the repo root.
2. Unset → auto-detect from `docker compose config --format json` (`Compose.config()`): a service whose
   `build.dockerfile` is `<dir>/Dockerfile.dev` **and** a sibling `<dir>/Dockerfile` exists is a
   candidate, same build context — including composes that run two frontends.
3. Flag set, nothing found → error naming `BUILT_FRONTENDS`. `--built-frontend=x` with an unknown
   service → error listing the candidates.

## How: a generated compose override, passed last

Written to `<repo>/.operationsdo/run/<project>.built-frontend.yml` (repo-local and gitignored, like the
rc — the fleet `.gitignore` template gains `.operationsdo/`), appended as the **last** `-f` in
`Compose.argv`:

```yaml
services:
  web:
    build:
      context: frontends
      dockerfile: core/Dockerfile
      args:                       # every ARG the Dockerfile declares, valued as below
        NEXT_PUBLIC_BACKEND_DOMAIN: http://api.myapp.local:8090
        NEXTAUTH_URL: http://myapp.local:8090
      labels: {do.operations.run.built: "<project>"}
    image: operationsdo-run/<project>-<service>:built
    command: !reset null          # the image's CMD (pnpm start, node server.js, ...)
    volumes: !reset []            # no bind mounts, no anonymous node_modules/.next volumes
    environment: {NODE_ENV: production}
    labels:
      do.operations.run.built: "<project>"
      do.operations.run.args-sha: "<sha256 of the build args>"
```

- **Build args** = the `ARG` names parsed from that Dockerfile (all stages; `ARG X=default` keeps its
  default when no value is found), valued from the service's *resolved* environment in the compose
  config JSON, then the run env. NEXT_PUBLIC_* are baked in at build time, so the build runs **after**
  `pick_caddy_port` — the URLs must carry the final `LOCAL_PORT_SUFFIX`. ARGs left without a value are
  listed as a warning.
- **Order:** existing teardown → port pick → hosts → devmail → `docker compose … build <services>`
  (BuildKit layer cache) → `up` (with the rest of the stack as today).
- `--skip-rebuild`: reuse the image when its `args-sha` label matches the current args; otherwise
  rebuild and say why ("NEXTAUTH_URL changed").
- **Memory:** if the Dockerfile declares `ARG NODE_OPTIONS`, pass
  `BUILT_FRONTEND_NODE_OPTIONS` (default `--max-old-space-size=4096`); else print a hint and link
  `docs/frontend-build-oom.md`.
- Unchanged: backend, caddy, hosts dialog, devmail, INHERIT, `AUTO_MIGRATE=0`.

## Cleanup contract

Scoped by the label `do.operations.run.built=<project>`. **Never** named volumes (local Postgres/MinIO
data), never another project, never `docker volume prune` or `down -v`.

| When | What |
|---|---|
| before a build | remove superseded/dangling images with the label |
| `--down`, `--clean-built` | `compose rm -sfv <built services>` (their anonymous volumes go too), `docker image rm` the labelled images, delete the override file |
| after that | `docker builder prune -f --keep-storage ${RUN_BUILD_CACHE_MAX:-6GB}` — cache stays bounded, rebuilds stay fast |
| foreground run (no `-d`) exits / Ctrl-C | stop + remove the built containers, delete the override |
| `--clean-built --all-projects` | every image/container carrying a `do.operations.run.built` label |

Switching back (`run` without the flag) needs nothing: no override is passed and the existing
`down --remove-orphans` recreates the dev frontend; leftovers go on the next `--down` / `--clean-built`.
Every cleanup prints what it removed and the space reclaimed.

## SDK

None. `run` is CLI-only; `operationsdo-sdk-python` is the operations.do API client and has no compose
code. A local Docker concern must not add an SDK dependency.

## Tests (done when)

Pure-function tests in the style of `tests/test_run.py` (tmp_path rc, no docker):
- override YAML from a fixture compose-config JSON: args, `!reset`, labels, image name;
- auto-detect (Dockerfile.dev + sibling Dockerfile) vs `BUILT_FRONTENDS`; flag-with-no-candidates error;
- ARG parsing: single-stage, multi-stage builder→runner, `ARG X=default`;
- argv: override is the LAST `-f`; **without the flag argv is unchanged** (regression guard);
- the cleanup command list is label-scoped and contains no `volume prune` / `down -v`;
- `--skip-rebuild` args-sha reuse vs rebuild.

Manual proof on an app: `operationsdo run --staging-local -d --built-frontend` → a page answers in
< 1 s warm (vs 30–90 s under `next dev`); `--down` leaves
`docker images --filter label=do.operations.run.built` empty and the Postgres volume intact.

## Measured (one app, production data on .local, 2026-11-28)

| | `next dev` (today) | `--built-frontend` |
|---|---|---|
| warm page | 30–90 s (and OOM restarts at 5–6 GB) | 0.02–0.2 s |
| first hit | 30–90 s per route | 0.1–2 s |
| frontend RAM | 4.5–6 GB | ~150 MB |
| `run -d` | ~1 min | ~2 min incl. `next build` (cache partly warm) |

`--down` removed the image and the override, left 0 labelled containers and the 4 named volumes
unchanged. Note: `builder prune --keep-storage` caps Docker's **global** build cache (it trimmed other
projects' cache 35.7 → 20.5 GB) — set `RUN_BUILD_CACHE_MAX` higher to keep more.

As built vs this spec: `--built-frontend=a,b` is accepted only in the `=` form (a bare
`--built-frontend` followed by another flag stays bare); auto-detect also requires the Dockerfile's
directory to hold a `package.json` that depends on `next` (backends/workers have the same
`Dockerfile.dev` + `Dockerfile` pair). The override directory `.operationsdo/` ignores itself
(it writes its own `.gitignore` with `*`), so no repo `.gitignore` has to change.

Seen while proving it, not caused by it: on macOS a `.local` name costs ~5 s per lookup (Bonjour
first, `/etc/hosts` after) — `127.0.0.1` answers in 0.05 s. `run`'s existing `down --remove-orphans`
removes another compose's containers when both share a project name (an app's dev + test composes).

## Open decisions

1. Flag name `--built-frontend` (proposed) vs `--prod-frontend`.
2. Cache cap default 6 GB.
3. Same for backends (`--built-backend`)? Proposed: out of scope.
