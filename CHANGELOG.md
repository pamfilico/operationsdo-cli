# Changelog


## 0.51.0 — 2026-12-01

### Added
- `operationsdo client <client> …` — one client's structure and monthly cost, from operations.do:
  `client <client>` (sub-apps with their cost), `costs [--refresh]` (every resource: App Platform apps and each
  component, droplets, each database's share of its cluster — invoice-matched or list price, labelled),
  `subapps [<sub-app> [apps [<app> components]]]`, `subapps <sub-app> assign app|database|droplet <name>`
  (records ownership in operations.do only), `unassigned` (what no client owns; account-wide key) and `refresh`
  (re-read the DigitalOcean account; read-only there). The existing `client list | tree | push | …` are unchanged:
  the first word is a client only when it is not a command. A sub-app's App Platform app is registered in its rc
  as `[app] app_platform = <name>` (or `none`). Needs an operations.do with `GET /clients/<id>/costs`.

## 0.50.0 — 2026-11-30

### Added
- `operationsdo run`: `INHERIT = <rc stem>:<section>` takes the inherited values from another rc in the same
  folder (`INHERIT = suite:production`). Apps that share one droplet keep their own run sections in their own rc
  — `operationsdo run --<app> --prod-local` — while production values stay in the suite rc only. The source must
  be the real rc; an app rc that only exists as the tracked `.example` may carry such a section, since it holds no
  values itself. `AUTO_MIGRATE` is still forced to 0 when the inherited section is `production`.

## 0.49.4 — 2026-11-30

### Fixed
- 0.49.3 again, publishable: its changelog entry named private projects, so the public snapshot refused it.

## 0.49.3 — 2026-11-30

### Fixed
- `operationsdo health rc` accepts `[prod-local]`, the name the deploy-layout spec gives the
  production-data-on-.local section (`[staging-local]` still counts). It warned "no [staging-local]" on
  every rc already on the spec.

## 0.49.2 — 2026-11-29

### Changed
- `operationsdo smtp2go list` prints a sub-account's own key under its master key, and `show` names it
  inside that sub-account — operations.do discovers the link from SMTP2GO (the master lists the key's id
  on the sub-account), never from labels.

## 0.49.1 — 2026-11-29

### Fixed
- `crypto install-master`: when Docker had already created the key path as an (empty) directory — the compose mount
  existed before any key — the write failed silently and the command said "wrote". It now replaces an empty
  directory, refuses a non-empty one, checks the write, and tells you to recreate (not restart) the containers.
  Seen on a production droplet, 2026-11-29: every encrypted write 500ed.

## 0.49.0 — 2026-11-29

### Added
- `operationsdo do spaces cdn ensure BUCKET --domain HOST` — serve a bucket through DigitalOcean's
  CDN on your own hostname, built by operations.do (`POST /do/spaces/cdn`): a Let's Encrypt
  certificate (zone must be DNS-hosted by DigitalOcean), the CDN endpoint for the bucket's origin,
  and the CNAME — each created or reused, nothing else touched. `--region`, `--ttl`
  (60/600/3600/86400/604800), `--wait` (re-runs while the certificate is pending, default 300 s),
  `--dry-run`, `--json`, `--api-url`.
- `operationsdo do spaces cdn list` — the account's CDN endpoints with certificate state
  (`GET /do/spaces/cdn`).

### Changed
- Pins `operationsdo-sdk-python` v0.8.0 (`do.spaces.ensure_cdn` / `cdn_endpoints`).

## 0.48.1 — 2026-11-29

### Fixed
- The 0.48.0 tag was not published to GitHub: `smtp2go` help text and tests used internal app names. Now
  neutral examples; no behaviour change.

## 0.48.0 — 2026-11-29

### Added
- `operationsdo smtp2go` — SMTP2GO API keys held by operations.do and what each one reaches, discovered
  from SMTP2GO (never from the label): `list`, `add LABEL` (key from a hidden prompt or `--key-stdin`,
  never argv; checked, encrypted, read at once), `show KEY` (account → sub-accounts → sender domains with
  DKIM / return-path / tracking, SMTP users, API keys), `domains`, `sync [KEY]`, `rotate KEY` (a new key on
  the same row, history kept), `rename`, `activate` / `deactivate`, `remove --yes`. `--json` everywhere.
  Credential: `--token`, `$OPERATIONS_SMTP2GO_API_KEY`, the rc's `OPERATIONS_SMTP2GO_API_KEY`, then
  `OPERATIONS_API_KEY` (needs `smtp2go:read` / `smtp2go:write`). Read-only toward SMTP2GO for now.

## 0.47.0 — 2026-11-29

### Added
- `operationsdo do spaces copy SRC[/PREFIX] DST[/PREFIX]` — copy every object under a prefix to
  another bucket/prefix, server side: operations.do (`POST /do/spaces/copy`) runs S3 CopyObject in
  the region, so no bytes pass through the laptop and no DigitalOcean credential is needed here.
  `--acl private|public-read`, `--skip-existing` (default) / `--overwrite`, `--dry-run`, `--json`,
  `--api-url`, and `--key` / `--keys-from FILE` to copy only the listed objects (relative keys, full
  keys or public URLs). `OPERATIONS_API_URL` / `OPERATIONS_API_KEY` from the environment beat the
  rc. Table or JSON on stdout, progress on stderr, exit 1 if any object failed. Uses the SDK's
  `do.spaces.copy` (0.7.0) and falls back to the same POST on an older SDK (the pin stays on v0.6.2
  until 0.7.0 is published). (0.46.0 is held by the unmerged install/doctor/update branch.)

## 0.46.0 — 2026-11-29

### Added
- `install.sh`: a one-line installer for macOS and Linux (Manjaro/Arch, Debian/Ubuntu, Fedora):
  `curl -fsSL https://raw.githubusercontent.com/pamfilico/operationsdo-cli/main/install.sh | bash`.
  It installs missing prerequisites (Python 3.10+, git, pipx) with the OS's package manager through sudo
  (`--no-prerequisites`: only say what is missing), runs `pipx ensurepath`, installs with pipx, and runs
  `operationsdo doctor`. `--version vX.Y.Z` pins a release, `--local`
  installs from a checkout. `mac_install.sh` now calls `install.sh --local`.
- `operationsdo doctor`: checks this machine (Python, PATH, git, ssh, Docker + daemon + compose + buildx,
  psql/pg_dump, Claude Code, a DigitalOcean token, the rc's operations.do, the latest release) and prints
  the install line for this OS for each gap. Exit 1 only when Python or git is missing; `--strict` also on
  warnings; `--offline` skips the network checks.
- `operationsdo update`: upgrades a pipx install to the latest release (`--check`, `--version`). Releases are
  listed with `git ls-remote` on the public repo (no token). Interactive commands print a one-line notice
  at most once a day when a newer release exists; never in CI, or with `OPERATIONSDO_NO_UPDATE_CHECK=1`.

### Changed
- The missing-`pg_dump` message lists Manjaro/Arch (`postgresql-libs`) and Fedora too.
- README: "Installation" covers macOS and Linux; platform badge `macOS | Linux`.

## 0.45.1 — 2026-11-28

### Fixed
- `gitlab vars set --file --stdin` keeps the value byte for byte. It used to strip the final newline,
  which makes an SSH private key unloadable on the runner (`error in libcrypto`).

### Changed
- Releases publish to GitHub from CI on every `v*` tag (`GITHUB_DEPLOY_KEY` is no longer a protected
  variable, so unprotected tags get it). Re-running a tag pipeline is harmless: the registry upload
  treats an already-uploaded version as success.

## 0.45.0 — 2026-11-28

### Added
- `operationsdo run --built-frontend[=svc,…]`: run the frontend's **production image**
  (`next build` + `next start`) on a local stack instead of `next dev` — opt-in, development only;
  without the flag `run` is unchanged. A generated compose override (passed last) values every
  Dockerfile `ARG` from the service's resolved env after the port pick, drops bind mounts and runs the
  image's CMD. `--skip-rebuild` reuses the image when its build args are unchanged.
- `--down` and `operationsdo run --clean-built [--all-projects]` remove what `--built-frontend`
  built (label-scoped containers + their anonymous volumes, images, the override) and cap the BuildKit
  cache (`RUN_BUILD_CACHE_MAX`, default 6GB). Named volumes are never touched.
- rc keys (local-only): `BUILT_FRONTENDS`, `BUILT_FRONTEND_NODE_OPTIONS`, `RUN_BUILD_CACHE_MAX`.
  Spec: `docs/specs/run-built-frontend.md`.

## 0.44.3 — 2026-11-28

### Changed
- README: macOS install with pipx, a quick start, every command namespace, examples on SSH keys
  and namespaced commands; project-specific material removed.
- Help texts name only `operationsdo`. `--timing` honours `OPERATIONSDO_TIMING_LOG`.

## 0.44.2 — 2026-11-28

First public release.

### Changed
- Examples, help texts and tests use documentation IP addresses (198.51.100.0/24, 203.0.113.0/24)
  and synthetic secrets and ids only.

## 0.44.0 — 2026-11-28

### Changed
- **SSH host keys are pinned** (trust on first use) in `~/.config/operationsdo/known_hosts`
  (`OPERATIONSDO_KNOWN_HOSTS` overrides). A droplet whose key changed is refused with an explanation;
  before, any key was accepted.
- **The managed-database metrics scrape verifies TLS** against the cluster's CA
  (`OPERATIONSDO_DB_METRICS_INSECURE=1` to skip); before, verification was off.
- `operationsdo run` finds the shared devmail by its network (any external network named
  `*_dev_mail`, or `DEVMAIL_NETWORK`) and its compose beside the repo or one folder up
  (`DEVMAIL_COMPOSE` still overrides).
- Examples and help texts use placeholder names.

### Added
- MIT licence, SECURITY.md, CONTRIBUTING.md, this changelog.

## 0.43.0 — 2026-11-28

### Added
- `operationsdo dns` through operations.do's per-client DNS route, with `dns grant` for the rc's own key.
- `operationsdo client key grant | revoke-scope | list` — change an existing key's scopes (owner only).
- `operationsdo gitlab pages domain verify`, and `domain add --dns` end to end.
