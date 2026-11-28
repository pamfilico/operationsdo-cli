# Changelog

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
