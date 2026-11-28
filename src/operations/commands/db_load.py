"""Load a SQL dump into a database running in a container on the droplet.

The counterpart `operationsdo do databases backup` never had. That command is `pg_dump`/`pg_restore`
end to end and refuses any non-`postgresql://` scheme, so an app on MySQL/MariaDB —
or any app whose database is a CONTAINER on the droplet rather than a managed cluster
— had no supported way to seed or restore it.

    operationsdo -c <rc> -t production db load backups/2026.../database.sql.gz \\
        --container qctms2_mariadb --database qctms2

Credentials are read from the RUNNING container's own environment rather than the rc:
whatever the application is actually using is by definition what the dump belongs in,
and it means no password is typed, logged, or passed on a command line.

Two behaviours that exist because their absence causes silent corruption:

* **It refuses a non-empty target** unless `--yes`. Importing a dump over a populated
  schema leaves behind any table the dump no longer contains, so the result matches
  neither side — and nothing errors.
* **It strips `DEFINER` clauses** for MySQL/MariaDB by default. Every trigger in a
  managed-cluster dump carries ``DEFINER=`doadmin`@`%` ``; that role does not exist on
  the droplet, the server refuses a DEFINER it cannot resolve, and EVERY TRIGGER
  fails to load — while the tables and row counts all come out correct. For an app
  whose audit trail is its triggers that is the worst possible partial success.
"""

import os
import shlex

import click

REQUIRED_KEYS = ["DROPLET_IP", "DROPLET_USER"]

ENGINES = ("mysql", "postgres")


def _query_cmd(engine: str, container: str, database: str, sql: str) -> str:
    """A one-shot query, run inside the container.

    The SQL has to live INSIDE the `sh -c` string. Appending `-e <sql>` after a
    `sh -c "..."` hands the flags to sh instead of to the client, and the client then
    reads from stdin — so it hangs forever with no output rather than failing.
    Learned the hard way.

    The password comes from the container's OWN environment, so it is never on a
    command line on the host and never in this process.
    """
    c = shlex.quote(container)
    if engine == "mysql":
        inner = (
            'mariadb -u root -p"$MARIADB_ROOT_PASSWORD" -N -B '
            f'-e {shlex.quote(sql)} {shlex.quote(database)}'
        )
    else:
        inner = (
            'psql -U "${POSTGRES_USER:-postgres}" -t -A '
            f'-d {shlex.quote(database)} -c {shlex.quote(sql)}'
        )
    return f"docker exec -i {c} sh -c {shlex.quote(inner)}"


def _load_cmd(engine: str, container: str, database: str) -> str:
    """The client, reading the dump from stdin. No extra flags may follow it."""
    c = shlex.quote(container)
    if engine == "mysql":
        inner = (
            'exec mariadb -u root -p"$MARIADB_ROOT_PASSWORD" '
            f'--default-character-set=utf8mb4 {shlex.quote(database)}'
        )
    else:
        inner = (
            'exec psql -v ON_ERROR_STOP=1 -U "${POSTGRES_USER:-postgres}" '
            f'-d {shlex.quote(database)}'
        )
    return f"docker exec -i {c} sh -c {shlex.quote(inner)}"


def _count_sql(engine: str, database: str) -> str:
    """How many tables (and, for MySQL, triggers) the target holds.

    Triggers are counted because this app's audit trail IS its triggers: a load that
    brings the tables but not the triggers looks completely successful.
    """
    if engine == "mysql":
        return (
            "SELECT CONCAT('tables=',(SELECT COUNT(*) FROM information_schema.tables "
            f"WHERE table_schema='{database}'),' triggers=',"
            "(SELECT COUNT(*) FROM information_schema.triggers "
            f"WHERE trigger_schema='{database}'));"
        )
    return ("SELECT 'tables=' || (SELECT count(*) FROM information_schema.tables "
            "WHERE table_schema='public');")


def run(ssh, config, dump_path, container, database, engine, strip_definer, yes, dry_run=False):
    if engine not in ENGINES:
        raise click.UsageError(f"--engine must be one of {', '.join(ENGINES)}")
    if not os.path.isfile(dump_path):
        raise click.UsageError(f"No such dump: {dump_path}")

    size_mb = os.path.getsize(dump_path) / (1024 * 1024)
    remote = f"/tmp/ops-db-load-{os.path.basename(dump_path)}"
    gz = dump_path.endswith(".gz")

    click.echo(f"dump      {dump_path} ({size_mb:.1f} MB{', gzipped' if gz else ''})")
    click.echo(f"target    {container}:{database} ({engine})")

    # Refuse a populated target rather than silently merging into it.
    code, out, _ = ssh.run(_query_cmd(engine, container, database,
                                      _count_sql(engine, database)), stream=False)
    existing = (out or "").replace("\r", "").strip().splitlines()
    existing = existing[-1] if existing else ""
    click.echo(f"before    {existing or 'unknown'}")
    if existing and "tables=0" not in existing and not yes:
        raise click.ClickException(
            f"{database} is not empty ({existing}). A dump imported over a populated "
            f"schema leaves stale tables behind and matches neither side. Re-run with "
            f"--yes to drop nothing and import anyway, or recreate the database first."
        )

    if dry_run:
        click.echo("[dry-run] would upload and load the dump")
        return

    click.echo("uploading...")
    ssh.upload(dump_path, remote, show_progress=size_mb > 20)

    decompress = "gzip -dc" if gz else "cat"
    # sed, not a SQL-aware rewrite: mysqldump writes the clause inside versioned
    # comments (/*!50017 DEFINER=`x`@`%`*/) and both spellings have to go.
    sed = (" | sed -E 's#/\\*!50017 DEFINER=[^*]*\\*/##g; s#DEFINER=`[^`]*`@`[^`]*`##g'"
           if (strip_definer and engine == "mysql") else "")

    click.echo("loading..." + (" (stripping DEFINER clauses)" if sed else ""))
    code, _, err = ssh.run(
        f"{decompress} {shlex.quote(remote)}{sed} | {_load_cmd(engine, container, database)}",
        stream=True,
    )
    ssh.run(f"rm -f {shlex.quote(remote)}", stream=False)
    if code != 0:
        raise click.ClickException(f"load failed (exit {code}) {err.strip()[:300]}")

    code, out, _ = ssh.run(_query_cmd(engine, container, database,
                                      _count_sql(engine, database)), stream=False)
    after = (out or "").replace("\r", "").strip().splitlines()
    click.echo(f"after     {after[-1] if after else 'unknown'}")
    click.secho("loaded", fg="green")
