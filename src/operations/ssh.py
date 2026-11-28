"""Paramiko SSH wrapper with context-manager support."""

import base64
import io
import os
import re
import sys
import time
from pathlib import Path

import click
import paramiko

from operations.deploy_timing import enabled as timing_enabled, event as timing_event

#: `scheme://user:secret@host` — the shape a clone or registry URL takes with a token in it.
_URL_CREDENTIAL = re.compile(r"(?P<scheme>[a-z][a-z0-9+.-]*://)(?P<user>[^/@\s:]+):[^@\s/]+@")


def redact(command: str) -> str:
    """The command with any credential in a URL replaced by `***`.

    A `git clone https://oauth2:<token>@gitlab.com/...` used to be written verbatim into
    `.ops-deploy-timing.ndjson` — a file that lives in the repo — which committed a live
    GitLab token. Anything logged goes through this.
    """
    return _URL_CREDENTIAL.sub(lambda m: f"{m['scheme']}{m['user']}:***@", command)


def load_private_key(config: dict):
    """Build a paramiko private key from the config, or None if not configured.

    Transferable: prefers an inline base64 PEM (``DROPLET_SSH_KEY_B64``) so the key travels inside
    the .operationsdorc / SUITE_OPERATIONSDORC CI variable and works in GitLab CI with no file on
    disk. Falls back to a local file path (``DROPLET_SSH_KEY_PATH`` / ``DROPLET_SSH_KEY``) for
    local dev. Returns None when neither is set (caller falls back to password auth).
    """
    data = None
    b64 = (config.get("DROPLET_SSH_KEY_B64") or "").strip()
    path = (config.get("DROPLET_SSH_KEY_PATH") or config.get("DROPLET_SSH_KEY") or "").strip()
    if b64:
        try:
            data = base64.b64decode(b64).decode("utf-8")
        except Exception as exc:  # noqa: BLE001
            raise click.ClickException(f"DROPLET_SSH_KEY_B64 is not valid base64: {exc}")
    elif path and Path(path).expanduser().exists():
        data = Path(path).expanduser().read_text()
    if not data:
        return None
    for key_cls in (paramiko.Ed25519Key, paramiko.RSAKey, paramiko.ECDSAKey):
        try:
            return key_cls.from_private_key(io.StringIO(data))
        except Exception:  # noqa: BLE001 - wrong key type raises SSHException/ValueError; try next
            continue
    raise click.ClickException("Could not parse the configured SSH private key (unsupported format).")


def known_hosts_path() -> Path:
    """Where operationsdo remembers droplet host keys (``OPERATIONSDO_KNOWN_HOSTS`` overrides)."""
    explicit = os.environ.get("OPERATIONSDO_KNOWN_HOSTS", "").strip()
    return Path(explicit).expanduser() if explicit else Path.home() / ".config/operationsdo/known_hosts"


def trust_on_first_use(client: paramiko.SSHClient) -> Path:
    """Accept a host's key the first time, refuse a CHANGED key after that (ssh's ``accept-new``).

    The keys live in operationsdo's own file, not ``~/.ssh/known_hosts``: a recycled droplet IP with a
    stale entry there must not break a deploy. A CI job starts with an empty file every run.
    A changed key raises ``paramiko.BadHostKeyException`` from ``connect()``.
    """
    path = known_hosts_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(mode=0o600, exist_ok=True)
        client.load_host_keys(str(path))          # also makes AutoAddPolicy save new keys here
    except OSError:
        pass                                      # unwritable HOME: the key is still checked in-process
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    return path


def changed_host_key_message(host: str, exc: paramiko.BadHostKeyException) -> str:
    return (f"The SSH host key of {host} CHANGED since operationsdo last connected — refusing "
            f"(possible man-in-the-middle). If the droplet was rebuilt, remove its line from "
            f"{known_hosts_path()} and retry. ({exc})")


class SSHConnection:
    """Context manager wrapping a paramiko SSH client."""

    def __init__(self, host: str, user: str, password: str, dry_run: bool = False,
                 verbose: bool = False, pkey=None):
        self.host = host
        self.user = user
        self.password = password
        self.pkey = pkey
        self.dry_run = dry_run
        self.verbose = verbose
        self._client: paramiko.SSHClient | None = None

    def __enter__(self) -> "SSHConnection":
        if self.dry_run:
            click.echo(f"[dry-run] Would connect to {self.user}@{self.host}")
            return self
        self._client = paramiko.SSHClient()
        trust_on_first_use(self._client)
        try:
            t0 = time.perf_counter()
            # Key-preferred with password fallback: if a key is configured paramiko tries it first,
            # then the password (kept during the transition). Either succeeding is fine.
            connect_kwargs = dict(hostname=self.host, username=self.user, timeout=30)
            if self.pkey is not None:
                connect_kwargs.update(pkey=self.pkey, look_for_keys=False, allow_agent=False)
            if self.password:
                connect_kwargs["password"] = self.password
            self._client.connect(**connect_kwargs)
            if timing_enabled():
                timing_event(
                    "ssh_connect",
                    "connected",
                    host=self.host,
                    elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                )
        except paramiko.AuthenticationException:
            raise click.ClickException(
                f"Authentication failed for {self.user}@{self.host}. Check credentials."
            )
        except paramiko.BadHostKeyException as exc:
            raise click.ClickException(changed_host_key_message(self.host, exc))
        except paramiko.SSHException as exc:
            raise click.ClickException(f"SSH connection failed: {exc}")
        click.echo(f"Connected to {self.user}@{self.host}")
        return self

    def __exit__(self, *exc_info):
        if self._client:
            self._client.close()
            if self.verbose:
                click.echo("SSH connection closed")

    @property
    def client(self) -> paramiko.SSHClient:
        if self._client is None:
            raise click.ClickException("SSH client not connected")
        return self._client

    def run(self, command: str, stream: bool = True) -> tuple[int, str, str]:
        """Execute a command over SSH.

        Returns (exit_code, stdout, stderr).
        """
        if self.dry_run:
            click.echo(f"[dry-run] {redact(command)}")
            return 0, "", ""

        if self.verbose:
            click.echo(f"$ {redact(command)}")

        t0 = time.perf_counter()
        stdin, stdout, stderr = self.client.exec_command(command, get_pty=True)

        output_lines: list[str] = []
        try:
            while True:
                line = stdout.readline()
                if not line:
                    break
                output_lines.append(line)
                if stream:
                    click.echo(line, nl=False)
                    sys.stdout.flush()
        except KeyboardInterrupt:
            click.echo("\nInterrupted by user")

        exit_code = stdout.channel.recv_exit_status()
        output = "".join(output_lines)
        error = stderr.read().decode("utf-8")

        if timing_enabled():
            timing_event(
                "ssh_command",
                "command_complete",
                command=redact(command)[:200],
                exit_code=exit_code,
                elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
            )

        if error and self.verbose:
            click.echo(f"STDERR: {error}", err=True)

        return exit_code, output, error

    def upload(self, local_path: str, remote_path: str, *, show_progress: bool = False) -> None:
        """Upload a file via SFTP."""
        if self.dry_run:
            click.echo(f"[dry-run] Would upload {local_path} -> {remote_path}")
            return

        total_bytes = os.path.getsize(local_path)
        sftp = self.client.open_sftp()
        try:
            if show_progress and total_bytes > 0:
                total_mb = total_bytes / (1024 * 1024)
                last_draw = [0.0]
                last_pct = [-1]

                def _callback(done: int, _total: int) -> None:
                    now = time.monotonic()
                    pct = min(100, done * 100 // total_bytes)
                    if done < total_bytes:
                        if pct < last_pct[0] + 5 and (now - last_draw[0]) < 3.0:
                            return
                    last_draw[0] = now
                    last_pct[0] = pct
                    mb = done / (1024 * 1024)
                    click.echo(f"  Upload {pct:3d}% ({mb:.1f}/{total_mb:.1f} MB)")

                click.echo(f"  Uploading {total_mb:.1f} MB...")
                sftp.put(local_path, remote_path, callback=_callback)
                click.echo("  Upload complete.")
            else:
                sftp.put(local_path, remote_path)
                click.echo(f"Uploaded {local_path} -> {remote_path}")
        finally:
            sftp.close()

    def upload_bytes(self, data: bytes, remote_path: str) -> None:
        """Upload bytes content via SFTP."""
        if self.dry_run:
            click.echo(f"[dry-run] Would upload content -> {remote_path}")
            return

        sftp = self.client.open_sftp()
        try:
            with sftp.file(remote_path, "w") as f:
                f.write(data.decode("utf-8"))
            click.echo(f"Uploaded content -> {remote_path}")
        finally:
            sftp.close()
