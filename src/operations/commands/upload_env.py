"""Flatten config and upload as env file(s) to the remote server.

Writes TWO files under DEPLOY_PATH (both chmod 600):

  <ENV_FILE>            every key of the target section — for backends/workers (`env_file:` as before)
  <ENV_FILE>.frontend   ONLY the keys a web-facing Next.js container legitimately needs (allowlist),
                        for `env_file:` on frontend services.

WHY THE SECOND FILE (2026-08-16 ads.example incident, then the fleet check)
---------------------------------------------------------------------------
Every one of our Next.js frontends was started with `env_file: .env.do` — the WHOLE prod env — so a
frontend RCE (React2Shell hit ads.example) hands the attacker the DB URI, redis, Spaces keys, API
tokens and even `DROPLET_SSH_KEY_B64`, the root SSH deploy key. `operationsdo fleet` found the same in 5/6
apps. Curating an explicit `environment:` list per app by hand is exactly the kind of tedious,
easy-to-miss-one-var change that never happens; a filtered file that `operationsdo stack upload-env` produces on
every deploy is a one-line compose change per repo (`env_file: .env.do.frontend`) and stays
correct as keys are added.

ALLOWLIST (regex on the key, first match wins):
  default `FRONTEND_ENV_ALLOW`  — union of everything our frontends actually read
    (grep'd from ops/panel/finance/invoiceapp/workspace/adsapp frontends on 2026-08-16):
      NEXT_PUBLIC_*, NEXTAUTH_*, EMAIL_FROM, EMAIL_SERVER_*, BACKEND_URL, BACKEND_DOMAIN,
      FRONTEND_URL, NODE_ENV, TOKEN_NAME, PORT, HOSTNAME,
      GOOGLE_CLIENT_ID/SECRET, DIGITALOCEAN_OAUTH_CLIENT_ID/SECRET (NextAuth OAuth providers),
      MAGIC_LINK_*, AF_KEY, SHARE_BATCH_DIR, AGENT_*, DEBUG_NDJSON_LOG_PATH
  `FRONTEND_ENV_ALLOW_EXTRA` in the rc — extra regex OR'ed in for app-specific keys.
  `FRONTEND_ENV_ALLOW` in the rc — replace the default entirely.
  Explicit DENY (never, even if allowed by regex): DROPLET_*, GITLAB_TOKEN, OPERATIONS_API_KEY,
      SQLALCHEMY_DATABASE_URI*, DATABASE_URL*, REDIS_URL*, *_SECRET_KEY*, SECRET_KEY*, ADMIN_*,
      INTERNAL_API_SECRET, ANTHROPIC_API_KEY, OPENAI_API_KEY*, SERPER_API_KEY*, SMTP_PASSWORD, STORAGE_*.

`operationsdo droplet scan env` is the tripwire that tells you a frontend still gets the wrong keys.
"""

import re

import click

from operations.config import flatten_to_env

REQUIRED_KEYS = ["DROPLET_IP", "DROPLET_USER", "DROPLET_PASSWORD", "DEPLOY_PATH"]

DEFAULT_FRONTEND_ALLOW = (
    r"^(NEXT_PUBLIC_.*|NEXTAUTH_.*|EMAIL_FROM|EMAIL_SERVER_.*|BACKEND_URL|BACKEND_DOMAIN|FRONTEND_URL|"
    r"NODE_ENV|TOKEN_NAME|PORT|HOSTNAME|GOOGLE_CLIENT_ID|GOOGLE_CLIENT_SECRET|"
    r"DIGITALOCEAN_OAUTH_CLIENT_ID|DIGITALOCEAN_OAUTH_CLIENT_SECRET|MAGIC_LINK_.*|AF_KEY|"
    r"SHARE_BATCH_DIR|AGENT_.*|DEBUG_NDJSON_LOG_PATH)$"
)
FRONTEND_DENY = re.compile(
    r"^(DROPLET_.*|GITLAB_TOKEN|OPERATIONS_API_KEY|SQLALCHEMY_DATABASE_URI.*|DATABASE_URL.*|REDIS_URL.*|"
    r".*_SECRET_KEY.*|SECRET_KEY.*|ADMIN_.*|INTERNAL_API_SECRET|ANTHROPIC_API_KEY|OPENAI_API_KEY.*|"
    r"SERPER_API_KEY.*|SMTP_PASSWORD|STORAGE_.*)$"
)


def frontend_env(env_content: str, config: dict) -> tuple[str, list[str], list[str]]:
    """Filter a flattened KEY=VALUE env down to the frontend allowlist.
    Returns (filtered_content, kept_keys, dropped_keys)."""
    allow_src = config.get("FRONTEND_ENV_ALLOW") or DEFAULT_FRONTEND_ALLOW
    extra = config.get("FRONTEND_ENV_ALLOW_EXTRA")
    allow = re.compile(allow_src if not extra else f"(?:{allow_src})|(?:{extra})")
    kept, dropped, lines = [], [], []
    for ln in env_content.splitlines():
        if not ln.strip() or ln.lstrip().startswith("#") or "=" not in ln:
            continue
        key = ln.split("=", 1)[0].strip()
        if allow.match(key) and not FRONTEND_DENY.match(key):
            kept.append(key)
            lines.append(ln)
        else:
            dropped.append(key)
    return "\n".join(lines) + ("\n" if lines else ""), kept, dropped


def run(ssh, config, **kwargs):
    """Flatten the target config into KEY=VALUE and upload via SFTP (full + frontend-filtered)."""
    deploy_path = config["DEPLOY_PATH"]
    env_filename = config.get("ENV_FILE", ".env")
    remote_path = f"{deploy_path}/{env_filename}"

    env_content = flatten_to_env(config)

    click.echo(f"Uploading env ({len(env_content.splitlines())} vars) -> {remote_path}")
    ssh.upload_bytes(env_content.encode("utf-8"), remote_path)

    # Lock down perms: this file holds every prod secret. SFTP creates it world-readable (644)
    # by default; force 600 so only root (which the docker daemon runs as, and which reads it for
    # env_file:) can read it. Keeps the `operationsdo harden [[secrets]]` baseline from being undone by deploys.
    ssh.run(f"chmod 600 {remote_path}", stream=False)

    fe_content, kept, dropped = frontend_env(env_content, config)
    fe_path = f"{remote_path}.frontend"
    click.echo(f"Uploading frontend env ({len(kept)} vars kept, {len(dropped)} dropped) -> {fe_path}")
    ssh.upload_bytes(fe_content.encode("utf-8"), fe_path)
    ssh.run(f"chmod 600 {fe_path}", stream=False)

    # Verify
    ssh.run(f"ls -lh {remote_path} {fe_path}", stream=True)
