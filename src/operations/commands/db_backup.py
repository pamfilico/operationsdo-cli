"""Local PostgreSQL backups — ``operationsdo do databases backup``, ``operationsdo do databases backups``, ``operationsdo do databases restore-check``.

Why these exist
---------------
A managed database's own daily snapshot lives inside the same DigitalOcean
account as the database. That covers a dropped table; it does not cover a lost
account, a deleted cluster, or a provider you want to leave. The backup that
saves you is the one sitting on hardware you control, in a format you have
actually restored at least once.

So this command pulls a dump **down to the machine you run it on**::

    operationsdo do databases backup pgcluster1 --db appdb            # dump to ./backups/...
    operationsdo do databases backup pgcluster1 --db appdb --verify   # ...and prove it restores

Credentials are resolved from the DigitalOcean API (the same token every other
``operationsdo do databases`` command uses), so there is nothing to paste and no password on the
command line. ``--uri`` takes an arbitrary connection string instead, for a
database that is not DigitalOcean-managed.

The verification step is the part people skip. ``--verify`` restores the dump
into a **throwaway Postgres container** and compares what came back against an
inventory taken from the source at dump time — every table, view, sequence and
index. It never touches the source, and the container is destroyed afterwards.
An unverified backup is a hope, not a backup.

Layout of a run::

    backups/<cluster>/<database>/<YYYY-MM-DDTHH-MM-SSZ>/
        <database>.dump        # pg_dump custom format, restore with pg_restore
        <database>.sql         # plain SQL (only with --format plain|both)
        manifest.json          # sizes, checksums, timings, source inventory
        verify.json            # written by --verify / restore-check

Nothing here writes to the source database. The only statements it issues
against it are the read-only catalogue queries that build the inventory.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import click

from operations.do_client import client_from_ctx

#: Default root for backup runs, relative to the current working directory.
DEFAULT_BACKUP_ROOT = "backups"

#: Directories to search for the Postgres client binaries when they are not on
#: PATH. macOS installs libpq keg-only, so `brew install libpq` leaves pg_dump
#: working but invisible — the single most common reason this command fails.
PG_BIN_SEARCH_GLOBS = (
    "/opt/homebrew/opt/libpq/bin",
    "/usr/local/opt/libpq/bin",
    "/opt/homebrew/bin",
    "/Applications/Postgres.app/Contents/Versions/*/bin",
    "/Library/PostgreSQL/*/bin",
    "/usr/lib/postgresql/*/bin",
)

#: How to install the Postgres client tools, per OS family. `operationsdo doctor` shows the line for
#: this machine; `require_pg_tool` shows them all.
PG_INSTALL_HINTS = {
    "macOS": 'brew install libpq && export PATH="$(brew --prefix libpq)/bin:$PATH"',
    "Manjaro/Arch": "sudo pacman -S --needed postgresql-libs",
    "Debian/Ubuntu": "sudo apt-get install postgresql-client",
    "Fedora": "sudo dnf install postgresql",
}

#: Schemas that belong to the server, not to the application.
SYSTEM_SCHEMAS = ("pg_catalog", "information_schema", "pg_toast")

#: Restore diagnostics that say nothing about the integrity of the dump.
#:
#: A newer pg_dump writes a preamble for its own server version, so restoring
#: into the *source's* major version — which is what verification should do —
#: reliably produces a complaint about a GUC that did not exist yet
#: (``transaction_timeout`` arrived in PostgreSQL 17). It applies to the restore
#: session only; no data or DDL is affected. Likewise, a managed provider's
#: dumps carry roles and extensions a bare container has never heard of.
BENIGN_RESTORE_ERRORS = (
    r'unrecognized configuration parameter "transaction_timeout"',
    r'role ".*" does not exist',
    r"must be owner of extension",
    r"extension .* already exists",
)

#: Ports DigitalOcean uses for a *connection pool* rather than the database
#: itself. pg_dump cannot run through PgBouncer in transaction mode — it needs
#: session state the pool will not give it — so dumping a pool URI fails in a
#: way that reads like a network problem.
POOL_PORTS = (25061,)


def _say(message: str) -> None:
    """Progress and status, on stderr.

    Only the data a caller might parse — the manifest under ``--json``, the
    listing table — belongs on stdout. Mixing progress into it turns `--json`
    into something no parser accepts.
    """
    click.echo(message, err=True)


# ── tooling discovery ───────────────────────────────────────────────────────


def _search_dirs() -> list[str]:
    """Expand PG_BIN_SEARCH_GLOBS into real directories, newest version last."""
    from glob import glob

    found: list[str] = []
    for pattern in PG_BIN_SEARCH_GLOBS:
        found.extend(sorted(glob(pattern)))
    return found


def find_pg_tool(name: str) -> str | None:
    """Locate a Postgres client binary on PATH or in a known install location."""
    on_path = shutil.which(name)
    if on_path:
        return on_path
    for directory in _search_dirs():
        candidate = Path(directory) / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def require_pg_tool(name: str) -> str:
    """Return the path to a client binary, or explain how to install it."""
    path = find_pg_tool(name)
    if path:
        return path
    raise click.ClickException(
        f"{name} not found.\n"
        "Install the PostgreSQL client tools:\n"
        + "".join(f"  {label + ':':<13} {hint}\n" for label, hint in PG_INSTALL_HINTS.items()).rstrip("\n")
    )


def tool_major_version(path: str) -> tuple[int | None, str]:
    """Return ``(major, full_version_string)`` for a client binary."""
    try:
        out = subprocess.run(
            [path, "--version"], capture_output=True, text=True, timeout=15
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None, "unknown"
    match = re.search(r"(\d+)(?:\.(\d+))?", out)
    return (int(match.group(1)) if match else None), out


# ── connection resolution ───────────────────────────────────────────────────


class Source:
    """Everything needed to dump one database, with the password kept apart.

    The password never enters the connection URI or the argv of a subprocess —
    it travels in ``PGPASSWORD`` so it cannot be read out of ``ps``.
    """

    def __init__(self, host, port, user, password, database, sslmode="require",
                 cluster="local", server_version=None):
        self.host = host
        self.port = int(port)
        self.user = user
        self.password = password or ""
        self.database = database
        self.sslmode = sslmode
        self.cluster = cluster
        self.server_version = server_version

    @property
    def uri(self) -> str:
        """A password-free URI, safe to print and to pass on a command line."""
        return (
            f"postgresql://{self.user}@{self.host}:{self.port}/"
            f"{self.database}?sslmode={self.sslmode}"
        )

    def env(self) -> dict:
        env = os.environ.copy()
        if self.password:
            env["PGPASSWORD"] = self.password
        env.setdefault("PGCONNECT_TIMEOUT", "20")
        return env

    @property
    def server_major(self) -> int | None:
        if not self.server_version:
            return None
        match = re.match(r"(\d+)", str(self.server_version))
        return int(match.group(1)) if match else None


def source_from_uri(uri: str) -> Source:
    """Build a :class:`Source` from a libpq connection URI."""
    parsed = urlparse(uri)
    if parsed.scheme not in ("postgres", "postgresql"):
        raise click.ClickException(
            f"Not a PostgreSQL connection URI: {uri.split('@')[-1]!r} "
            "(expected postgresql://user:pass@host:port/dbname)"
        )
    database = (parsed.path or "/").lstrip("/")
    if not database:
        raise click.ClickException("The connection URI has no database name.")
    query = parse_qs(parsed.query or "")
    return Source(
        host=parsed.hostname or "localhost",
        port=parsed.port or 5432,
        user=unquote(parsed.username or "postgres"),
        password=unquote(parsed.password or ""),
        database=database,
        sslmode=(query.get("sslmode") or ["prefer"])[0],
        cluster=parsed.hostname or "local",
    )


def source_from_cluster(client, ref: str, database: str | None, user: str | None) -> Source:
    """Resolve a DigitalOcean managed cluster into a dumpable :class:`Source`.

    Both halves come from the API: ``/databases/<id>`` for the endpoint and the
    engine version, ``/databases/<id>/users`` for the passwords. The second call
    needs a token with ``database:view_credentials``; without it DigitalOcean
    returns the users but no passwords, which is why that case gets its own
    message rather than a generic authentication failure later.
    """
    clusters = client.paginate("/databases", "databases")
    cluster = next((c for c in clusters if c.get("id") == ref or c.get("name") == ref), None)
    if not cluster:
        raise click.ClickException(f"No managed database matching {ref!r} (try `operationsdo do databases list`).")

    engine = (cluster.get("engine") or "").lower()
    if engine not in ("pg", "postgres", "postgresql"):
        raise click.ClickException(
            f"{cluster.get('name')} is a {engine!r} cluster; `operationsdo do databases backup` handles PostgreSQL only."
        )

    conn = cluster.get("connection") or {}
    db_names = cluster.get("db_names") or []
    target_db = database or conn.get("database") or "defaultdb"
    if db_names and target_db not in db_names:
        raise click.ClickException(
            f"No database named {target_db!r} on {cluster.get('name')}.\n"
            f"Available: {', '.join(sorted(db_names))}"
        )

    users = client.get(f"/databases/{cluster['id']}/users").get("users") or []
    by_name = {u.get("name"): u for u in users}
    target_user = user or conn.get("user") or "doadmin"
    if target_user not in by_name and users:
        raise click.ClickException(
            f"No database user named {target_user!r} on {cluster.get('name')}.\n"
            f"Available: {', '.join(sorted(n for n in by_name if n))}"
        )
    password = (by_name.get(target_user) or {}).get("password") or conn.get("password") or ""
    if not password:
        raise click.ClickException(
            f"DigitalOcean returned no password for user {target_user!r}.\n"
            "The API token needs the `database:view_credentials` scope, or pass "
            "--uri with a full connection string."
        )

    return Source(
        host=conn.get("host"),
        port=conn.get("port") or 25060,
        user=target_user,
        password=password,
        database=target_db,
        sslmode="require" if conn.get("ssl", True) else "disable",
        cluster=cluster.get("name") or cluster["id"],
        server_version=cluster.get("semantic_version") or cluster.get("version"),
    )


def warn_if_pooled(source: Source) -> None:
    """pg_dump through PgBouncer fails confusingly — say so before it does."""
    if source.port in POOL_PORTS or source.database.endswith("-pool"):
        click.echo(
            click.style("!  ", fg="yellow")
            + f"{source.host}:{source.port}/{source.database} looks like a connection POOL. "
            "pg_dump needs a direct connection (port 25060 on DigitalOcean); "
            "a pool in transaction mode will fail or dump nothing.",
            err=True,
        )


# ── source inventory (read-only) ────────────────────────────────────────────

#: One row per object, so a single round trip describes the whole database.
INVENTORY_SQL = """
SELECT 'table', n.nspname || '.' || c.relname, c.reltuples::bigint
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE c.relkind IN ('r','p') AND n.nspname NOT IN ('pg_catalog','information_schema','pg_toast')
UNION ALL
SELECT 'view', n.nspname || '.' || c.relname, 0
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE c.relkind IN ('v','m') AND n.nspname NOT IN ('pg_catalog','information_schema','pg_toast')
UNION ALL
SELECT 'sequence', n.nspname || '.' || c.relname, 0
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE c.relkind = 'S' AND n.nspname NOT IN ('pg_catalog','information_schema','pg_toast')
UNION ALL
SELECT 'index', n.nspname || '.' || c.relname, 0
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE c.relkind = 'i' AND n.nspname NOT IN ('pg_catalog','information_schema','pg_toast')
ORDER BY 1, 2
"""


def _psql_rows(psql: str, source: Source, sql: str, timeout: int = 120) -> list[list[str]]:
    """Run one read-only query and return its rows, unaligned and pipe-separated."""
    proc = subprocess.run(
        [psql, "--dbname", source.uri, "-v", "ON_ERROR_STOP=1", "-tAF", "|", "-c", sql],
        env=source.env(),
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise click.ClickException(
            f"Query against {source.host}/{source.database} failed:\n{proc.stderr.strip()}"
        )
    return [line.split("|") for line in proc.stdout.splitlines() if line.strip()]


def collect_inventory(psql: str, source: Source) -> dict:
    """Catalogue the source database: what should be in the dump, and how big.

    Row counts are ``reltuples`` **estimates** on purpose — an exact count of a
    live production table is an expensive sequential scan, and for the question
    this answers ("did the data come across?") an estimate that lands within a
    percent is worth more than the lock time.
    """
    rows = _psql_rows(psql, source, INVENTORY_SQL)
    inventory: dict = {"tables": {}, "views": [], "sequences": [], "indexes": []}
    for row in rows:
        kind, name = row[0], row[1]
        if kind == "table":
            inventory["tables"][name] = int(float(row[2] or 0))
        elif kind == "view":
            inventory["views"].append(name)
        elif kind == "sequence":
            inventory["sequences"].append(name)
        elif kind == "index":
            inventory["indexes"].append(name)

    size = _psql_rows(psql, source, "SELECT pg_database_size(current_database())")
    version = _psql_rows(psql, source, "SHOW server_version")
    inventory["database_bytes"] = int(size[0][0]) if size else None
    inventory["server_version"] = version[0][0] if version else source.server_version
    return inventory


# ── dumping ─────────────────────────────────────────────────────────────────


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _human(num: int | None) -> str:
    if num is None:
        return "?"
    value = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


#: `v2$gAAAA…` — the envelope every keyring-encrypted value carries. Read straight
#: out of the dump, so it needs no key, no application and no database.
_KEY_ENVELOPE = re.compile(rb"\b(v[0-9A-Za-z_.-]{1,16})\$[A-Za-z0-9_=-]{40,}")


def scan_key_versions(path: Path) -> dict[str, int]:
    """Which encryption key versions appear in a plain dump, and how often.

    This is what tells a future operator WHICH KEY decrypts this backup. Without
    it, a restore from a six-month-old dump is a guess against a keyring that has
    rotated many times since — and guessing wrong looks exactly like corruption.

    Read from the dump rather than asked of the live database on purpose: the dump
    is the artefact that will still exist, and the answer must stay true for it
    even after the database has moved on.
    """
    counts: dict[str, int] = {}
    with path.open("rb") as handle:
        for line in handle:
            for match in _KEY_ENVELOPE.finditer(line):
                version = match.group(1).decode("ascii")
                counts[version] = counts.get(version, 0) + 1
    return counts


def encryption_record(files: list[dict], run_dir: Path) -> dict:
    """The manifest's `encryption` block: which keys this backup needs.

    Only a plain dump can be scanned — a custom-format dump is compressed. When
    there is no plain dump this says so explicitly rather than reporting an empty
    result, because "no encrypted values" and "could not look" must not be
    confused when the question is whether a key is safe to destroy.
    """
    plain = next((f for f in files if f["format"] == "plain"), None)
    if plain is None:
        return {
            "scanned": False,
            "reason": "no plain dump in this run (a custom dump is compressed); "
                      "re-run with --format both to record key versions",
            "key_versions": {},
        }
    counts = scan_key_versions(run_dir / plain["name"])
    return {
        "scanned": True,
        "scanned_file": plain["name"],
        "key_versions": counts,
        "note": ("RESTORING THIS BACKUP REQUIRES THESE KEY VERSIONS. Do not destroy "
                 "a key that appears here, whatever the live database says."
                 if counts else "no keyring-encrypted values in this dump"),
    }


def _run_dump(pg_dump: str, source: Source, target: Path, fmt: str, schemas: tuple[str, ...],
              compress: int) -> tuple[int, str, float]:
    """Run one pg_dump, printing progress from the output file's growth.

    pg_dump has no progress reporting of its own, and a multi-gigabyte dump with
    a silent terminal is indistinguishable from a hung one — so the size of the
    file it is writing stands in for a progress bar.
    """
    args = [pg_dump, "--no-owner", "--no-acl", "--file", str(target)]
    if fmt == "custom":
        args += ["--format", "custom", "--compress", str(compress)]
    else:
        args += ["--format", "plain"]
    for schema in schemas:
        args += ["--schema", schema]
    args += ["--dbname", source.uri]

    started = time.monotonic()
    proc = subprocess.Popen(args, env=source.env(), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)
    interactive = sys.stderr.isatty()
    while proc.poll() is None:
        time.sleep(2)
        if interactive:
            grown = target.stat().st_size if target.exists() else 0
            click.echo(
                f"\r   {fmt}: {_human(grown)} written, {time.monotonic() - started:.0f}s elapsed…",
                nl=False,
                err=True,
            )
    if interactive:
        click.echo("\r" + " " * 70 + "\r", nl=False, err=True)
    stderr = (proc.stderr.read() or "").strip()
    return proc.returncode, stderr, time.monotonic() - started


def _run_dir(root: Path, source: Source, stamp: str) -> Path:
    return root / _safe(source.cluster) / _safe(source.database) / stamp


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", name or "unknown")


def _prune(runs_dir: Path, keep: int) -> list[Path]:
    """Delete all but the newest ``keep`` completed runs. Returns what went."""
    runs = sorted(
        (p for p in runs_dir.iterdir() if p.is_dir() and (p / "manifest.json").exists()),
        key=lambda p: p.name,
        reverse=True,
    )
    removed = []
    for stale in runs[keep:]:
        shutil.rmtree(stale)
        removed.append(stale)
    return removed


# ── restore verification ────────────────────────────────────────────────────


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _docker() -> str:
    docker = shutil.which("docker")
    if not docker:
        raise click.ClickException(
            "docker not found — verification restores the dump into a throwaway "
            "Postgres container. Install Docker, or skip --verify."
        )
    try:
        subprocess.run([docker, "info"], capture_output=True, timeout=30, check=True)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise click.ClickException("The Docker daemon is not responding — start Docker and retry.")
    return docker


def verify_dump(run_dir: Path, *, count_rows: bool, pg_major: int | None,
                keep_container: bool) -> dict:
    """Restore a dump into a disposable container and compare it to the manifest.

    The container is created here and destroyed here; nothing outside the run
    directory is written, and the source database is never contacted. What the
    restored copy is judged against is the inventory captured at dump time, so
    the comparison is against the database as it was when the dump was taken
    rather than as it is now.
    """
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.exists():
        raise click.ClickException(f"No manifest.json in {run_dir} — not a backup run directory.")
    manifest = json.loads(manifest_path.read_text())

    dump_file = next(
        (run_dir / f["name"] for f in manifest["files"] if f["name"].endswith(".dump")), None
    )
    plain_file = next(
        (run_dir / f["name"] for f in manifest["files"] if f["name"].endswith(".sql")), None
    )
    restore_from = dump_file or plain_file
    if not restore_from or not restore_from.exists():
        raise click.ClickException(f"No dump file to restore in {run_dir}.")

    expected = manifest.get("source_inventory") or {}
    major = pg_major or _major_of(manifest.get("source", {}).get("server_version")) or 16
    image = f"postgres:{major}-alpine"

    docker = _docker()
    psql = require_pg_tool("psql")
    pg_restore = require_pg_tool("pg_restore") if dump_file else None

    port = _free_port()
    name = f"ops-restore-check-{int(time.time())}"
    password = "verify"
    dbname = "verifydb"

    _say(f"→ starting {image} on 127.0.0.1:{port} (container {name})")
    subprocess.run(
        [docker, "run", "-d", "--rm", "--name", name,
         "-e", f"POSTGRES_PASSWORD={password}", "-e", f"POSTGRES_DB={dbname}",
         "-p", f"127.0.0.1:{port}:5432", image,
         # A verification database is thrown away in minutes; durability costs
         # only restore time here.
         "-c", "fsync=off", "-c", "full_page_writes=off", "-c", "synchronous_commit=off"],
        capture_output=True, text=True, check=True,
    )

    target = Source(host="127.0.0.1", port=port, user="postgres", password=password,
                    database=dbname, sslmode="disable", cluster="verify")
    result: dict = {
        "verified_at": datetime.now(timezone.utc).isoformat(),
        "image": image,
        "restored_from": restore_from.name,
    }
    try:
        _wait_ready(docker, name, deadline=120)

        _say(f"→ restoring {restore_from.name} ({_human(restore_from.stat().st_size)})…")
        started = time.monotonic()
        if dump_file:
            proc = subprocess.run(
                [pg_restore, "--no-owner", "--no-acl", "--dbname", target.uri, str(dump_file)],
                env=target.env(), capture_output=True, text=True,
            )
        else:
            proc = subprocess.run(
                [psql, "--dbname", target.uri, "-f", str(plain_file)],
                env=target.env(), capture_output=True, text=True,
            )
        result["restore_seconds"] = round(time.monotonic() - started, 1)
        # pg_restore reports non-fatal problems (a missing role, an extension it
        # cannot create) on stderr and still exits non-zero, so the errors are
        # collected and shown rather than treated as a flat failure.
        errors = [ln for ln in (proc.stderr or "").splitlines() if "error:" in ln.lower()]
        real = [ln for ln in errors if not _is_benign(ln)]
        result["restore_exit_code"] = proc.returncode
        result["restore_errors"] = real[:20]
        result["restore_error_count"] = len(real)
        result["restore_benign_count"] = len(errors) - len(real)

        actual = collect_inventory(psql, target)
        result["restored_inventory"] = {
            "table_count": len(actual["tables"]),
            "view_count": len(actual["views"]),
            "sequence_count": len(actual["sequences"]),
            "index_count": len(actual["indexes"]),
        }

        expected_tables = set((expected.get("tables") or {}).keys())
        actual_tables = set(actual["tables"].keys())
        result["tables_expected"] = len(expected_tables)
        result["tables_restored"] = len(actual_tables)
        result["tables_missing"] = sorted(expected_tables - actual_tables)
        result["tables_unexpected"] = sorted(actual_tables - expected_tables)
        result["views_expected"] = len(expected.get("views") or [])
        result["views_restored"] = len(actual["views"])
        result["sequences_expected"] = len(expected.get("sequences") or [])
        result["sequences_restored"] = len(actual["sequences"])
        result["indexes_expected"] = len(expected.get("indexes") or [])
        result["indexes_restored"] = len(actual["indexes"])

        if count_rows and actual_tables:
            _say(f"→ counting rows in {len(actual_tables)} restored tables…")
            result["row_counts"] = _exact_counts(psql, target, sorted(actual_tables))
            result["rows_restored_total"] = sum(result["row_counts"].values())
            result["rows_expected_estimate"] = sum((expected.get("tables") or {}).values())
            result["empty_tables"] = sorted(
                t for t, n in result["row_counts"].items()
                if n == 0 and (expected.get("tables") or {}).get(t, 0) > 0
            )

        result["ok"] = (
            not result["tables_missing"]
            and result["tables_restored"] > 0
            and not result.get("empty_tables")
            and not result["restore_errors"]
        )
    finally:
        if keep_container:
            _say(f"   container {name} left running on port {port} (docker rm -f {name})")
        else:
            subprocess.run([docker, "rm", "-f", name], capture_output=True)

    (run_dir / "verify.json").write_text(json.dumps(result, indent=2) + "\n")
    return result


def _is_benign(line: str) -> bool:
    """True when a pg_restore diagnostic is noise rather than data loss."""
    return any(re.search(pattern, line) for pattern in BENIGN_RESTORE_ERRORS)


def _major_of(version: str | None) -> int | None:
    if not version:
        return None
    match = re.match(r"(\d+)", str(version))
    return int(match.group(1)) if match else None


def _wait_ready(docker: str, name: str, deadline: int) -> None:
    """Block until the container's Postgres accepts connections."""
    started = time.monotonic()
    while time.monotonic() - started < deadline:
        probe = subprocess.run(
            [docker, "exec", name, "pg_isready", "-U", "postgres"],
            capture_output=True, text=True,
        )
        if probe.returncode == 0:
            return
        time.sleep(1)
    raise click.ClickException(f"Container {name} never became ready within {deadline}s.")


def _exact_counts(psql: str, target: Source, tables: list[str]) -> dict[str, int]:
    """Exact ``count(*)`` per table on the restored copy.

    Exact here and estimated on the source is deliberate: the restored database
    is local, disposable and idle, so a full scan costs nothing anyone will
    notice — and an exact number is what makes "the data is really there" a
    statement rather than an impression.
    """
    union = " UNION ALL ".join(
        f"SELECT {_quote_literal(t)} AS t, count(*) FROM {_quote_ident(t)}" for t in tables
    )
    rows = _psql_rows(psql, target, union, timeout=1800)
    return {row[0]: int(row[1]) for row in rows}


def _quote_ident(qualified: str) -> str:
    return ".".join('"' + part.replace('"', '""') + '"' for part in qualified.split(".", 1))


def _quote_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


# ── commands ────────────────────────────────────────────────────────────────


@click.command("backup")
@click.argument("target", required=False)
@click.option("--uri", "uri", default=None,
              help="Full connection URI instead of a DigitalOcean cluster (any PostgreSQL server).")
@click.option("--db", "database", default=None, help="Database to dump (default: the cluster's).")
@click.option("--user", "db_user", default=None, help="Database user (default: the cluster's admin).")
@click.option("--out", "out_root", default=DEFAULT_BACKUP_ROOT, show_default=True,
              help="Directory to write backup runs into.")
@click.option("--format", "fmt", type=click.Choice(["custom", "plain", "both"]),
              default="custom", show_default=True,
              help="custom = pg_restore archive; plain = .sql for psql; both = one of each.")
@click.option("--schema", "schemas", multiple=True,
              help="Restrict to a schema (repeatable). Default: every non-system schema.")
@click.option("--compress", type=click.IntRange(0, 9), default=6, show_default=True,
              help="gzip level for the custom-format archive.")
@click.option("--verify", is_flag=True,
              help="Restore the dump into a throwaway container and check it against the source.")
@click.option("--count-rows/--no-count-rows", default=True, show_default=True,
              help="With --verify, count every restored row (slower, much stronger evidence).")
@click.option("--keep", type=int, default=None,
              help="After a successful run, delete all but the newest N runs for this database.")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt for --keep pruning.")
@click.option("--json", "as_json", is_flag=True, help="Print the manifest as JSON.")
@click.pass_context
def backup_command(ctx, target, uri, database, db_user, out_root, fmt, schemas, compress,
                   verify, count_rows, keep, yes, as_json):
    """Dump a PostgreSQL database to this machine.

    TARGET is a DigitalOcean managed-database name or id (see `operationsdo do databases list`);
    pass --uri instead for any other PostgreSQL server.

    \b
      operationsdo do databases backup pgcluster1 --db appdb
      operationsdo do databases backup pgcluster1 --db appdb --verify
      operationsdo do databases backup --uri postgresql://user:pass@localhost:5432/mydb

    The source is only ever read from.
    """
    if not target and not uri:
        raise click.UsageError("Give a cluster name/id, or --uri with a connection string.")
    if target and uri:
        raise click.UsageError("Pass either a cluster or --uri, not both.")

    pg_dump = require_pg_tool("pg_dump")
    psql = require_pg_tool("psql")

    source = source_from_uri(uri) if uri else source_from_cluster(
        client_from_ctx(ctx), target, database, db_user
    )
    warn_if_pooled(source)

    dump_major, dump_version = tool_major_version(pg_dump)
    _say(f"→ source   {source.uri}")
    _say(f"   using   {dump_version}")

    _say("→ inventorying the source (read-only)…")
    inventory = collect_inventory(psql, source)
    server_major = _major_of(inventory.get("server_version"))
    if dump_major and server_major and dump_major < server_major:
        raise click.ClickException(
            f"pg_dump is version {dump_major} but the server is {server_major}. "
            "pg_dump refuses to dump a newer server — upgrade your client tools."
        )
    _say(
        f"   server {inventory.get('server_version')} · {_human(inventory.get('database_bytes'))} · "
        f"{len(inventory['tables'])} tables, {len(inventory['views'])} views, "
        f"{len(inventory['sequences'])} sequences, {len(inventory['indexes'])} indexes"
    )

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%SZ")
    run_dir = _run_dir(Path(out_root).expanduser().resolve(), source, stamp)
    run_dir.mkdir(parents=True, exist_ok=True)

    started_at = datetime.now(timezone.utc)
    files: list[dict] = []
    wanted = ["custom", "plain"] if fmt == "both" else [fmt]
    _say(f"→ dumping to {run_dir}")
    for one in wanted:
        suffix = ".dump" if one == "custom" else ".sql"
        path = run_dir / f"{_safe(source.database)}{suffix}"
        code, stderr, seconds = _run_dump(pg_dump, source, path, one, schemas, compress)
        if code != 0:
            raise click.ClickException(
                f"pg_dump ({one}) failed with exit code {code}:\n{stderr or '(no output)'}"
            )
        size = path.stat().st_size
        files.append({
            "name": path.name,
            "format": one,
            "bytes": size,
            "sha256": _sha256(path),
            "duration_seconds": round(seconds, 1),
        })
        _say(f"   {path.name}  {_human(size)} in {seconds:.0f}s")

    manifest = {
        "tool": "operationsdo do databases backup",
        "started_at": started_at.isoformat(),
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "source": {
            "cluster": source.cluster,
            "host": source.host,
            "port": source.port,
            "database": source.database,
            "user": source.user,
            "server_version": inventory.get("server_version"),
            "database_bytes": inventory.get("database_bytes"),
        },
        "pg_dump_version": dump_version,
        "schemas": list(schemas) or ["<all>"],
        "files": files,
        "source_inventory": inventory,
        "encryption": encryption_record(files, run_dir),
    }
    (run_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")

    total = sum(f["bytes"] for f in files)
    ratio = (inventory.get("database_bytes") or 0) / total if total else 0
    _say(click.style("✓ ", fg="green") + f"backup complete — {_human(total)} "
               f"({ratio:.1f}x smaller than the live database)")
    _say(f"   {run_dir}")

    if verify:
        click.echo()
        result = verify_dump(run_dir, count_rows=count_rows, pg_major=server_major,
                             keep_container=False)
        _print_verify(result)
        if not result.get("ok"):
            raise SystemExit(1)

    if keep is not None:
        runs_dir = run_dir.parent
        candidates = [p for p in runs_dir.iterdir() if p.is_dir()]
        if len(candidates) > keep:
            doomed = len(candidates) - keep
            if yes or click.confirm(
                f"Delete the {doomed} oldest of {len(candidates)} local runs in {runs_dir}?"
            ):
                for removed in _prune(runs_dir, keep):
                    _say(f"   pruned {removed.name}")

    if as_json:
        click.echo(json.dumps(manifest, indent=2))


@click.command("backups")
@click.option("--out", "out_root", default=DEFAULT_BACKUP_ROOT, show_default=True,
              help="Directory that holds the backup runs.")
@click.option("--json", "as_json", is_flag=True, help="Emit the manifests as JSON.")
def backups_command(out_root, as_json):
    """List the backup runs on this machine."""
    root = Path(out_root).expanduser()
    if not root.exists():
        click.echo(f"No backups under {root} yet — run `operationsdo do databases backup`.")
        return

    runs = []
    for manifest_path in sorted(root.glob("*/*/*/manifest.json")):
        try:
            manifest = json.loads(manifest_path.read_text())
        except (OSError, ValueError):
            continue
        verify_path = manifest_path.parent / "verify.json"
        verified = None
        if verify_path.exists():
            try:
                verified = json.loads(verify_path.read_text()).get("ok")
            except (OSError, ValueError):
                verified = None
        runs.append({"dir": str(manifest_path.parent), "manifest": manifest, "verified": verified})

    if as_json:
        click.echo(json.dumps(runs, indent=2))
        return
    if not runs:
        click.echo(f"No backup runs under {root}.")
        return

    click.echo(f"{'WHEN (UTC)':22s}  {'CLUSTER':16s}  {'DATABASE':22s}  {'SIZE':>9s}  "
               f"{'TABLES':>6s}  {'VERIFIED':>8s}  NEEDS KEYS")
    for run in sorted(runs, key=lambda r: r["manifest"]["started_at"], reverse=True):
        manifest = run["manifest"]
        src = manifest["source"]
        size = sum(f["bytes"] for f in manifest["files"])
        tables = len((manifest.get("source_inventory") or {}).get("tables") or {})
        mark = {True: "yes", False: "FAILED", None: "-"}[run["verified"]]
        # Which key versions this backup needs. A backup older than the keyring is
        # unrestorable, and the only warning you get is this column.
        enc = manifest.get("encryption") or {}
        if not enc:
            keys = "?"                      # written before backups recorded this
        elif not enc.get("scanned"):
            keys = "not scanned"
        else:
            keys = ", ".join(sorted(enc["key_versions"])) or "none"
        click.echo(
            f"{manifest['started_at'][:19].replace('T', ' '):22s}  {src['cluster'][:16]:16s}  "
            f"{src['database'][:22]:22s}  {_human(size):>9s}  {tables:>6d}  {mark:>8s}  {keys}"
        )


@click.command("restore-check")
@click.argument("run_dir", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--count-rows/--no-count-rows", default=True, show_default=True,
              help="Count every restored row, not just the tables.")
@click.option("--pg-version", type=int, default=None,
              help="Postgres major version for the throwaway container (default: the source's).")
@click.option("--keep-container", is_flag=True,
              help="Leave the container running afterwards so you can poke at the restored copy.")
@click.option("--json", "as_json", is_flag=True, help="Emit the verification result as JSON.")
def restore_check_command(run_dir, count_rows, pg_version, keep_container, as_json):
    """Restore a backup run into a throwaway container and check it.

    RUN_DIR is a directory written by `operationsdo do databases backup` (the one holding
    manifest.json). Nothing outside it is written, and the source database is
    never contacted — the restored copy is compared against the inventory taken
    when the dump was made.
    """
    result = verify_dump(run_dir, count_rows=count_rows, pg_major=pg_version,
                         keep_container=keep_container)
    if as_json:
        click.echo(json.dumps(result, indent=2))
    else:
        _print_verify(result)
    if not result.get("ok"):
        raise SystemExit(1)


def _print_verify(result: dict) -> None:
    """Render a verification result as the short report a human wants."""
    ok = result.get("ok")
    head = click.style("✓ restore verified", fg="green") if ok else click.style(
        "✗ restore verification FAILED", fg="red"
    )
    click.echo(head + f" — {result['restored_from']} into {result['image']} "
               f"in {result.get('restore_seconds', '?')}s")
    click.echo(
        f"   tables    {result['tables_restored']}/{result['tables_expected']}   "
        f"views {result['views_restored']}/{result['views_expected']}   "
        f"sequences {result['sequences_restored']}/{result['sequences_expected']}   "
        f"indexes {result['indexes_restored']}/{result['indexes_expected']}"
    )
    if "rows_restored_total" in result:
        click.echo(
            f"   rows      {result['rows_restored_total']:,} restored "
            f"(source estimated {result['rows_expected_estimate']:,})"
        )
    if result.get("tables_missing"):
        click.echo(click.style(f"   MISSING   {', '.join(result['tables_missing'][:10])}", fg="red"))
    if result.get("empty_tables"):
        click.echo(click.style(
            f"   EMPTY     {', '.join(result['empty_tables'][:10])} "
            "(had rows in the source)", fg="red"))
    if result.get("restore_benign_count"):
        click.echo(f"   {result['restore_benign_count']} benign pg_restore diagnostic(s) ignored "
                   "(client-version GUCs, roles a bare container lacks)")
    if result.get("restore_error_count"):
        click.echo(click.style(
            f"   {result['restore_error_count']} pg_restore error(s) "
            f"(exit {result['restore_exit_code']}):", fg="red"))
        for line in result["restore_errors"][:5]:
            click.echo(f"     {line}")
