# Changelog

## 0.70.0 (2026-12-13)

### Added
- `secrets`: **named instances** of a rotation method, `[rotation:<method>:<label>]` — e.g.
  `[rotation:base64url32:NEXTAUTH_SECRET_WEB]` and `[rotation:base64url32:NEXTAUTH_SECRET_API]`, or
  `[rotation:smtp2go:web]` and `[rotation:smtp2go:api]` — so one rc declares one section per secret and
  `secrets rotate <KEY>` rotates only that section's keys. Before, the rc held ONE section per method, so a
  suite's secrets with different values had to be rotated by repointing it. The section is still matched by
  key; the label is only its name (`secrets list` and the ledger show it). `[rotation:<method>]` without a label
  works as before. An empty label (`[rotation:base64url32:]`) is refused.

## 0.69.0 (2026-12-13)

### Changed
- Every `do databases …` command goes through operations.do (SDK `do.databases`, needs `operationsdo-sdk-python`
  0.16.0) with the rc's `OPERATIONS_API_KEY` — no DigitalOcean token, no fallback. Without the key the command stops:
  "needs operations.do: add OPERATIONS_API_KEY to the rc". Scopes: `databases:read`, `databases:write`,
  `databases:secrets`. Same names and arguments; CLUSTER is a name or id everywhere (`firewall`, `allow-droplet`,
  `deny-droplet` took only an id before).
- Every change to the cluster asks you to type its name; `--yes` sends it. `resize`, `allow-droplet`,
  `deny-droplet` as before, now also `pool-create` (new `--yes`). `pool-delete` asks for the POOL's name and is refused
  while a client's rc points at the pool, unless `--force` (new).
- `metrics`, `history` and `connections` read operations.do's health route: `history` serves cpu, memory, disk and
  load_15 (up to 7 days; `load_1`, `load_5`, `throughput` are refused); `connections` shows now vs the limit, without
  the per-database split; `metrics` shows load over 15 minutes and no disk I/O.
- `pools` adds the limit, what is left, and which clients use each pool. `pool-create` writes the URI with its
  password to `./<pool>.uri` (0600) instead of printing it.
- `users` shows which clients connect as each user, never a password.
- `user-create` runs operations.do's protocol: plan (shape 0/A/B and the statements) → type the cluster's name →
  create, run, four probes; a failed probe exits 1. The password goes to `./<user>.password` (0600), never the
  terminal. `--owner-role`, `--reassign` and `--show-password` are accepted and ignored. MySQL/Valkey: plain create.
- `uri --show-password` asks operations.do for one user's password (recorded there); doadmin needs
  `--confirm doadmin`. Without it the URI keeps `{PASSWORD}`.
- `grant-owner --execute` reads doadmin's password through operations.do and needs `--confirm doadmin`.
- `dbs` and `db-create` read the databases from operations.do's connection info.

### Added
- `do databases health <cluster>` (exit 1 while a problem fires), `events <cluster>`, `settings <cluster>`,
  `set <cluster> --maintenance "sun 03:00" --autoscale on|off --setting K=V --tag T --version V`.
- `do databases alerts <cluster>` and `alerts add|on|off|rm|watch|recommended|check`.
- `do databases user-rotate <cluster> <user>`: lists who connects as the user, asks for its name (doadmin:
  `--confirm doadmin`), writes the new password to `./<user>.password` (0600).

### Unchanged
- `backup`, `backups`, `restore-check`, `pool-audit`, `load` (local / SSH). `backup <cluster>` still reads the
  cluster's credentials from DigitalOcean directly (`--uri` does not).

## 0.68.0 — 2026-12-09

Needs operationsdo-sdk-python 0.15.0 and an operations.do that serves the new routes (deployed 2026-12-09).

### Added
- `gitlab pipelines timeline ID` — each job's start-end, how long it waited for a runner, the runner, stage, name, status.
- `gitlab runner jobs-of RUNNER_ID --since 2h [--until] [--status]` — every job one runner ran in the window, all projects.
- `gitlab runner activity [--since] [--until] [--pipeline ID]` — per runner its jobs and the gaps where it ran
  nothing, flagged "idle while N jobs waited", with a per-runner total.
- `gitlab runner rename MACHINE_ID NEW_NAME [--droplet]` — rename a runner machine (and, asked, its droplet).

## 0.67.0 (2026-12-09)

### Changed
- `operationsdo run --<section>` runs a section by its own name; a short flag comes from the rc: `RUN_ALIAS = dev` in
  `[development]` makes `--dev` run it. The built-in `--dev`/`--prod`/`--stagging` spellings are now only a fallback
  for rcs that don't declare an alias (with a one-line hint), so every existing rc keeps working.
- The "Logs:" hint after `-d` names the section (`--development`, `--local`), not a built-in short flag.

### Added
- `[local]` is a first-class local section: `rc health` accepts it in place of `[development]`, and
  `operationsdo app <client> <subapp> logs|evidence … --local` and `do spaces … --local` read it.

## 0.66.0 (2026-12-08)

### Added
- `client <client> health cleanup <machine> --every 24` lets operations.do remove a machine's old image versions on a
  schedule (6, 12, 24 or 168 hours), `--now` does it once, `--off` stops it. Without a machine it lists them all.
  Only for the machines you pick, by their owner; it skips one in the middle of a deploy. Needs no SSH key.

## 0.65.0 (2026-12-08)

### Fixed
- `stack deploy --rollout`: a full disk no longer blocks its own clean-up. Old images are removed BEFORE the new ones
  are downloaded, and again after a healthy release.
- Old images are kept by number, not by age: whatever a container uses plus, per image, the newest other version.
  Before, every release of the last 72 hours stayed, however many there were. `IMAGE_PRUNE_UNTIL` is no longer read.
- A release the disk cannot hold stops at once and says so, instead of retrying the download for minutes. It needs
  2 GB free after the clean-up (`ROLLOUT_MIN_FREE_GB`).
- A rollout no longer runs `docker volume prune`.

### Added
- `droplet reclaim` does the same clean-up by hand, with everything running; `--list` only shows what would go.

## 0.64.0 (2026-12-08)

### Added
- `gitlab runner inspect <machine>` shows what fills a runner machine's disk, whether a job or a clean is running, and
  which of its registrations are paused. Changes nothing.
- `gitlab runner clean <machine>` frees its disk: paused, its job ends, unused images and cache go, resumed.
- `gitlab runner pause` / `resume` also take a machine id: the whole machine, in every group it serves. Only new
  jobs stop; the running one goes on and the droplet stays up.

## 0.63.1 (2026-12-07)

### Fixed
- `secrets rotate` / `resume` on a shared host: only this app's containers (compose files under `DEPLOY_PATH`) are
  recreated. Before, a neighbour with a key of the same name (`EMAIL_SERVER_PASSWORD`) was recreated too, with the
  wrong app's env file. A neighbour that still holds the old value is now reported, never touched.
- `secrets rotate` of an SMTP2GO password works from an app's rc: the SMTP2GO calls use `OPERATIONS_SMTP2GO_API_KEY`
  or the temporary key of `operationsdo admin token … -- operationsdo -c <rc> secrets rotate …`; the rest keeps the app's key.
- `secrets` accepts an rc that names its client by slug (`OPERATIONS_CLIENT_ID=myapp`); it answered 400.

## 0.63.0 (2026-12-07)

### Added
- `client delete <slug>` deletes an empty client after you type its slug (or `--confirm <slug>`). operations.do refuses
  one that still holds anything and says what. Needs a key with `clients:write`.

## 0.62.0 (2026-12-07)

### Added
- **Is it up:** `client <client> health` asks operations.do to check a client's machines and every app on them
  (addresses, containers, memory, certificate). Exit 0 up, 1 a problem; `--strict` fails on to-dos too, `--saved`
  shows the last result, `--json` the raw one. Needs an API key, no SSH key.
- `client <client> health incidents` (past problems), `health watch` (automatic checks, an email when something goes
  down, a weekly to-do email) and `health restart <machine>` (the machine's owner only; asks for its name).

## 0.61.1 (2026-12-07)

- `run`: a section's own value now wins over the inherited section's for keys that `[DEFAULT]` also has.
  Before, a run section with `INHERIT = development` that set its own `SQLALCHEMY_DATABASE_URI_*` (already in
  `[DEFAULT]`) got the inherited one, the production database, instead of its local one.

## 0.61.0 (2026-12-06)

### Added
- **On-demand certificates on a shared host:** `host apply <host> --tls-ask URL` (host rc `EDGE_TLS_ASK`). One tenant
  can serve hostnames it learns at runtime (`tls { on_demand }` in its site file); the edge asks URL before each
  such certificate and issues only on a 2xx.

### Fixed
- `host apply` changed the edge's Caddyfile by replacing it, which a running container's bind mount does not
  see: the reload kept the old options. It is now written in place, validated, and restored on failure.

## 0.60.1 (2026-12-06)

### Fixed
- The GitHub copy refused 0.59.0 and 0.60.0 (internal names in examples and tests). Examples renamed; nothing
  else changed. 0.60.0's `DNS_ZONE` and 0.59.0's `do backups` reach GitHub with this release.

## 0.60.0 (2026-12-06)

### Added
- **Subdomain apps inside a parent zone:** rc key `DNS_ZONE`. With `ROOT_DOMAIN=shop.pamfili.co` and
  `DNS_ZONE=pamfili.co`, deploy preflight, `do dns configure` and `do dns verify` check the records `shop`
  and `api.shop` in the zone `pamfili.co` (before: `@`/`api` of ROOT_DOMAIN, so a subdomain app failed
  preflight with "A api missing"). Without `DNS_ZONE` nothing changes.

## 0.59.0 (2026-12-06)

### Added
- **Scheduled backups through operations.do:** `operationsdo do backups list | add-spaces | schedule | run | history`.
  `add-spaces NAME --bucket --region --from-rc <rc> [--suffix _BACKUPS]` adds a Spaces bucket as a destination,
  reading its key pair from the rc (never printed, never an argument), then test-writes it; `schedule CLUSTER --db
  DB --to DEST [--to MIRROR] --every 24h --daily 7 --weekly 4 --monthly 3` creates the job (the cluster by name).
  Both are find-or-create. Needs a key with the `backups` scope (`operationsdo admin token -- …`); no
  DigitalOcean token on this machine. SDK 0.11.0.
- `do spaces client CLIENT [--create BUCKET --rc <rc>]`: a client's buckets and scoped keys through
  operations.do; with `--create` find-or-create the bucket and a key scoped to it, the secret straight into the rc.
- `host resize`: shutdown, resize (CPU/RAM only unless `--disk`), power on, check the containers.

## 0.58.0 (2026-12-05)

### Added
- **Shared hosts.** `operationsdo host create | apply | tenant add | tenant rm | status | break-glass`:
  one droplet owned by a suite client, several repos deploying onto it with their own rc, CI and
  compose project. `host apply` reconciles one standard profile (docker, swap, daemon log rotation +
  live-restore, unattended security updates without auto-reboot, keys-only sshd, fail2ban, ufw
  reconciled, `authorized_keys` = `ops-host` + `ops-breakglass` + one `ops-tenant:<slug>` line each,
  a read-only edge Caddy importing `/etc/caddy/sites/*.caddy`, `/etc/ops/host.json`); diff by
  default, `--yes` applies. The break-glass private key is written only to `--out`.
- **Tenant mode** (rc `HOST=<host>`, or the box's `/etc/ops/host.json`): deploys lock the host, log in
  to the registry with their own `DOCKER_CONFIG`, prune only their own image tags (never volumes),
  install their `EDGE_SITE` with `caddy validate` + restore on failure, skip the all-container sweep;
  harden / setup-key / ssh-password / block-ip / full cleanup / `scan --kill` are refused;
  `rotate-key` swaps only the tenant's own line.
- `do apps` reads AND `release-domain` / `delete` / new `restore-spec` go through operations.do
  (keys with `apps` / `apps:read` / `apps:write`): no DigitalOcean token in the CLI.

### Fixed
- `DROPLET_SSH_KEY_B64` / `_PATH`, `HOST`, `EDGE_SITE` never reach a droplet env file.

Fixes found putting the first shared host into service:
- `host apply`: apt steps wait for the dpkg lock (a fresh droplet's boot-time apt held it).
- `deploy`: a tenant's image pull now uses its own `DOCKER_CONFIG` (the export was trapped in a subshell,
  so every tenant pull was "access forbidden").
- `deploy`: clone, fetch and pull retry for up to a minute while a just-minted deploy token propagates;
  a failed `git fetch` now stops the deploy instead of resetting to the old ref and shipping stale code.
- `do dns`: works with no rc in the directory (takes the `admin token` key instead of crashing).

## 0.57.0 (2026-12-05)

### Added
- `operationsdo gitlab runner attach MACHINE_ID [--group G] [--scope group|project] [--name N]`:
  register an EXISTING operations.do runner machine for another GitLab group or project, so one box
  serves three GitLab groups. Run it with an rc of a client inside the target
  group. operations.do creates the runner in GitLab and registers it on the box with the SSH key it
  holds; the runner token never reaches the CLI. Idempotent. Needs operations.do with
  `POST /gitlab/clients/<client>/runners/attach` and operationsdo-sdk-python 0.9.0.
## 0.56.5 (2026-12-05)

### Fixed
- `secrets rotate` (smtp2go): the SMTP login test runs in a container that carries the password under the
  plain `SMTP_PASSWORD` / `EMAIL_SERVER_PASSWORD` name with its host and user. A suite passes every app's
  suffixed keys into every container, and the first holder alphabetically (a cron) had only
  `EMAIL_SERVER_PASSWORD_<APP>`: KeyError, and the rotation stopped after deploying.

## 0.56.4 (2026-12-05)

### Fixed
- `secrets rotate` / `resume`: recreating the containers that hold a rotated key now interpolates from the
  deploy's env file (`--env-file <DEPLOY_PATH>/<ENV_FILE>`, `IMAGE_TAG=latest`), exactly as the rollout does.
  Without it, every `${X_APP}` mapping in a suite compose came up EMPTY in the recreated services: a
  NEXTAUTH_SECRET rotation on a suite left its frontend and backend with no secret (500 for
  10 minutes until a CI redeploy). Test: the recreate command carries the env file.

## 0.56.3 (2026-12-05)

- **preflight: works on a hardened droplet with a client-scoped key.** The SSH check now uses the deploy's own
  SSH connection (key auth from `DROPLET_SSH_KEY_PATH`/`_B64`) instead of a password-only probe that a
  key-only droplet refuses; the `/sdk/health` and `/sdk/deploy/status` checks skip a 403 when the rc is
  client-scoped (`OPERATIONS_CLIENT_ID`), since those account routes are out of a client key's scope by design.
  Before this, every client-scoped CI deploy needed `--skip-preflight` (an app). Tests:
  `tests/test_preflight_hardened_client.py`.

## 0.56.2 — 2026-12-05

### Fixed
- Preflight's "DNS authoritative" check uses the same DNS client as the `dns` commands: an rc with
  `OPERATIONS_CLIENT_ID` reads records through the per-client route (`/sdk/dns/clients/<client>/…`, the key's
  `client:<slug>:dns:<name>:read` grant) instead of the account route. A client-scoped key got 403
  "Insufficient scope", so app CIs ran `deploy --skip-preflight` (an app).

## 0.56.1 — 2026-12-04

### Fixed
- `admin apps delete` reads operations.do's app list as it is (`{"apps": [{"id", "spec": {"name"}}]}`);
  0.56.0 found no app by name.

## 0.56.0 — 2026-12-04

### Added
- `admin token --reason … [--minutes N] -- <command>`: mints a temporary account-wide (`*`) key ON the
  production host (SSH to the rc's droplet → the backend's `POST /internal/keys/temporary`; needs
  operations.do ≥ 2026-12-04), expiring after ≤ 60 minutes and audited, and runs one command with it in
  `OPERATIONS_API_KEY` / `OPERATIONS_ADMIN_TOKEN`. The key is never printed.
- `admin apps delete NAME… --reason …`: deletes App Platform apps through operations.do (no DigitalOcean
  token on this machine), each spec written to `--backup-dir` first; refuses an app that still serves a
  custom domain.

## 0.55.1 — 2026-12-03

### Fixed
- `run --print-env` masks the password of a URL with an empty user (`redis://:password@host`); before,
  only `user:password@` was masked and a Redis password printed in full.

## 0.55.0 — 2026-12-03

### Added
- `operationsdo run --<group>[:<part>...]` runs only some services of the stack:
  `--web:backend --scraper:backend:worker`. A group is `RUN_GROUP_<NAME>` in the section (`service` or
  `part=service` entries), else the services named `<group>-*`. Nothing else is torn down; `--down`
  removes only the selection; services behind a compose profile can be selected.

### Fixed
- `operationsdo run --dev -- <compose args>` failed with "compose arguments go after `--`": click drops
  the first bare `--`, so the documented pass-through never worked. Arguments after `--` now reach
  `compose up`, and `-d` after it is compose's, not run's `--detach`.

### Docs
- CONTRIBUTING: the branch → master → tag → GitHub snapshot release flow, and the public snapshot's
  name/IP scan.

## 0.54.2 — 2026-12-01

### Fixed
- `secrets rotate` on a suite rc (one rc, per-app `_<APP>` suffixes): `[rotation:smtp2go]` pairs
  `EMAIL_SERVER_PASSWORD_<APP>` with `EMAIL_SERVER_USER_<APP>`, and the containers that hold the secret are found by
  the value's fingerprint (hashed on the droplet), since a suite container sees plain `EMAIL_SERVER_PASSWORD`.
  Verify now also fails while any container still holds the OLD value.

## 0.54.1 — 2026-12-01

### Fixed
- `secrets`: talks to operations.do with the rc's `OPERATIONS_API_KEY` (client-scoped). With an
  `OPERATIONS_GITLAB_API_KEY` also in the rc it picked that one, which is not scoped to the client (403).
- `secrets rotate`: the deploy wrote the droplet's env file from the config read BEFORE the value was staged
  (old value shipped). It now deploys from the rc as it is, then force-recreates every compose service whose
  container carries a rotated key — a rollout with unchanged images recreates nothing, so containers kept the
  old value. `secrets resume` re-runs that deploy (idempotent) before verifying.

## 0.54.0 — 2026-12-01

### Added
- `operationsdo secrets list | rotate <KEY> | resume | history [KEY]` — rotate the secrets an rc declares in
  `[rotation:<generator>]` (standard: `[rotation:base64url32]`, the CLI generates 32 random bytes, base64url) or
  `[rotation:<platform>]` (`[rotation:smtp2go]`: operations.do generates the password, sets it at SMTP2GO and
  writes it into the client's stored rc) sections, each listing `keys = …` (and optional `check = http:<path>=<code>,
  nolog:<pattern>`). A run: preflight (local rc == the stored copy, the keys hold one value, droplet reachable) →
  stage or the platform call + pull → push the stored rc and the GitLab File variable (read back) → deploy like CI
  (`--registry --rollout`, no teardown) → verify (every container holding a key has the new fingerprint, plus the
  checks; smtp2go also logs in over SMTP) → recorded in the operations.do ledger, which is also the per-client
  lock. A stopped run keeps `<rc>.rotation.json` (mode 600, fingerprints only) and `secrets resume` continues with
  the same value. Values are never printed. Needs an operations.do with `/clients/<id>/rotations` and
  `…/smtp-users/<username>/rotate-password`.

### Fixed
- `upsert-var` / `rotate-env`: a bare `.operationsdorc` uploads to `OPERATIONSDORC` (what CI reads), not
  `_OPERATIONSDORC`.
- `rotate-env` deploys like CI (`--rollout`, no teardown). The teardown stopped a self-hosted operations.do that the
  same deploy then asked for a GitLab deploy token.
- `run` no longer offers `[rotation:…]` sections as run targets.

## 0.53.0 — 2026-12-01

### Added
- `operationsdo smtp2go user set <key> <username> [--subaccount <id>] [--block|--unblock|--sandbox]
  [--rate-limit N [--rate-period "1 day"] | --no-rate-limit]` — change one SMTP user; whatever is not given
  stays as it is.
- `operationsdo smtp2go user limit-all [--rate-limit 10] [--rate-period "1 day"] [--dry-run]` — cap every SMTP
  user on every key (accounts and sub-accounts, each once). Saves every user's current status and cap to a JSON
  snapshot first; `operationsdo smtp2go user limit-restore <snapshot>` puts the caps back.
  Needs an operations.do with `PATCH /smtp2go/keys/<id>/smtp-users/<username>`.

## 0.52.1 — 2026-12-01

### Added
- `operationsdo smtp2go user create … --rate-limit N [--rate-period "1 day"]`: SMTP2GO's per-user cap (at most N
  emails per period). The only way to cap a day: a sub-account's own limit is per billing cycle, 2000 at the least.
  Needs an operations.do whose `POST /smtp2go/keys/<id>/smtp-users` accepts `rate_limit` / `rate_period`.

## 0.52.0 — 2026-12-01

### Added
- `operationsdo smtp2go` writes, each one deliberate, through a key operations.do already holds:
  `subaccount create <key> <name> [--limit 2000]`, `domain add <key> <domain> [--subaccount <id>] [--dns]`
  (prints the DKIM / return-path / tracking CNAMEs SMTP2GO asks for; `--dns` creates them through the rc's
  per-client DNS grant), `domain verify <key> <domain> [--wait <seconds>]`, and
  `user create <key> <username> --client <client> --password-keys A,B [--user-keys C,D] [--target production]`.
  The new SMTP user's password is generated by operations.do and written straight into the client's stored rc;
  the CLI never sees it until it pulls that rc into the local file (mode 600), and refuses to start when the
  local rc differs from the stored one. Tracking is off and bounces are dropped for the new user. Needs an
  operations.do with `POST /smtp2go/keys/<id>/subaccounts|domains|domains/verify|smtp-users`.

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
