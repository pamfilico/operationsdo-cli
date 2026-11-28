"""``operationsdo gitlab pages`` — the project's GitLab Pages site; ``pages storybook`` — Storybooks on it.

Like the rest of ``operationsdo gitlab``, no GitLab token is involved: every call goes through
the SDK (``operationsdo.gitlab.pages``) to operations.do's GitLab proxy
(``/gitlab/clients/<client>/api/v4/projects/_/…``) with the rc's own operations.do key, and
operations.do forwards it with the connector's token. The proxy lets through exactly the Pages
endpoints below and ``pages_access_level``.

    operationsdo gitlab pages status                     # address, who may open it, deployments, domains
    operationsdo gitlab pages access members|everyone|off
    operationsdo gitlab pages domain list|add DOMAIN [--dns]|verify DOMAIN|rm DOMAIN
    operationsdo gitlab pages unpublish --yes

    operationsdo gitlab pages storybook list             # what is published, per Storybook
    operationsdo gitlab pages storybook sync             # copy [storybook.apps] into CI (for auto-publish on push)
    operationsdo gitlab pages storybook publish [APP…]   # build them in CI and put them online
    operationsdo gitlab pages storybook open [APP]       # print (or --browser open) the address

The Storybooks are described in the rc, so adding one is an rc edit:

    [storybook]
    branch  = development      # the branch the publish pipeline runs on (never the deploy branch)
    access  = members          # members | everyone | off — applied before every publish
    publish = shopapp          # what `publish` builds when no app is named (`all` = every app)

    [storybook.apps]
    shopapp  = frontends/shopapp
    rentapp = frontends/rentapp

``publish`` starts a pipeline with ``STORYBOOK_PAGES=1``, ``STORYBOOK_APPS`` and
``STORYBOOK_DIRS``; ``sync`` (also run by ``publish``) stores ``STORYBOOK_DIRS`` as a project CI
variable, so a push to the default branch that touches a Storybook rebuilds it without ops; the repo's ``pages`` job builds those Storybooks into ``public/<app>/``,
keeps the ones it did not rebuild, and writes ``public/storybooks.json`` — which ``list`` reads
back from the job's artifacts. Every other job in the repo must skip a pipeline carrying
``STORYBOOK_PAGES=1``.
"""

from __future__ import annotations

import json
import sys
import time

import click
from operationsdo_sdk import OperationsError, OperationsNotFound

from operations.config import find_config, load_section

#: What `access` accepts → GitLab's pages_access_level. For a private project `private` means
#: "project members only"; `public` means anyone with the address (the site, never the repo).
ACCESS_LEVELS = {"members": "private", "everyone": "public", "off": "disabled"}
LEVEL_NAMES = {v: k for k, v in ACCESS_LEVELS.items()}
LEVEL_NAMES["enabled"] = "members"   # GitLab's "everyone with access" on a private project

MANIFEST = "public/storybooks.json"
PAGES_JOB = "pages"


# ── plumbing ──────────────────────────────────────────────────────────────────

def _common(fn):
    """--token / --api-url / --client / --json, resolved like every `operationsdo gitlab` command."""
    from operations.commands.gitlab import common  # late: gitlab.py imports this module
    return common()(fn)


def _pages(api):
    """The SDK's ``gitlab.pages`` for this command's client, raising SDK errors (not Click ones)."""
    api.sdk  # points the SDK's namespaces at api.client_id
    return api._sdk.gitlab.pages


def _gitlab_error(exc: OperationsError) -> click.ClickException:
    if exc.status_code is None:
        return click.ClickException(f"Could not reach operations.do: {exc.message}")
    hint = ""
    if exc.status_code == 403 and "does not forward" in str(exc.message):
        hint = " — this operations.do is older than the Pages allowlist; update it."
    return click.ClickException(f"GitLab via operations.do ({exc.status_code}): {exc.message}{hint}")


def gl(api, ref: str, method: str, path: str, *, body: dict | None = None,
       params: dict | None = None, missing_ok: bool = False):
    """One GitLab API call under the bound project, through the SDK (operations.do's proxy).

    GitLab's own JSON comes back as is. ``missing_ok`` turns a 404 into ``None`` (nothing
    published yet, no such domain). ``ref`` is kept for the callers' signature; the client is
    ``api.client_id``.
    """
    return _sdk_call(lambda p: p.api(method, path, body=body, params=params), api, missing_ok)


def _sdk_call(fn, api, missing_ok: bool = False):
    try:
        return fn(_pages(api))
    except OperationsNotFound:
        if missing_ok:
            return None
        raise click.ClickException("GitLab via operations.do (404): not found")
    except OperationsError as exc:
        if exc.status_code is not None and exc.status_code < 400:
            return None  # a 2xx GitLab answered with a non-JSON body (an artifact that is not JSON)
        raise _gitlab_error(exc) from None


def _dump(data) -> None:
    click.echo(json.dumps(data, indent=2, default=str))


def _dry_run() -> bool:
    return bool((click.get_current_context().obj or {}).get("dry_run"))


def storybook_config(ctx: click.Context) -> tuple[dict, dict[str, str]]:
    """The rc's ``[storybook]`` settings and ``[storybook.apps]`` (app → directory)."""
    obj = ctx.obj or {}
    path = find_config(obj.get("config_path"), obj.get("target") or "production")
    settings = load_section(path, "storybook") or {}
    apps = load_section(path, "storybook.apps") or {}
    if not apps:
        raise click.ClickException(
            f"{path} has no [storybook.apps] section. Add one, e.g.\n\n"
            "  [storybook]\n  branch = development\n  access = members\n\n"
            "  [storybook.apps]\n  shopapp = frontends/shopapp\n")
    for app, folder in apps.items():
        if not folder or folder.startswith("/") or ".." in folder.split("/") or " " in folder:
            raise click.ClickException(f"[storybook.apps] {app} = {folder!r}: a repo-relative folder, no spaces")
    return settings, apps


def manifest(api, ref: str, branch: str) -> dict | None:
    """What the last successful `pages` job on ``branch`` published, or None before the first.

    Read from that JOB, not via `jobs/artifacts/<ref>` — GitLab resolves the latter through the
    latest successful PIPELINE, so a pipeline still running (or failed in an unrelated job) hid
    a publish that is already live.
    """
    jobs = gl(api, ref, "GET", "jobs", params={"scope[]": "success", "per_page": 100},
              missing_ok=True) or []
    job = next((j for j in jobs if isinstance(j, dict) and j.get("name") == PAGES_JOB
                and j.get("ref") == branch), None)
    if job:
        data = gl(api, ref, "GET", f"jobs/{job['id']}/artifacts/{MANIFEST}", missing_ok=True)
    else:
        data = gl(api, ref, "GET", f"jobs/artifacts/{branch}/raw/{MANIFEST}",
                  params={"job": PAGES_JOB}, missing_ok=True)
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            return None
    return data if isinstance(data, dict) else None


ACTIVE = ("created", "waiting_for_resource", "preparing", "pending", "running")


def wait_pipeline(api, ref: str, pipeline_id: int, timeout: int, interval: int = 15) -> dict:
    """Poll until the pipeline finishes. A Storybook build takes minutes, and operations.do's own
    call to GitLab times out now and then (502 ReadTimeout) — retried, not fatal."""
    deadline = time.monotonic() + timeout
    last, misses = None, 0
    while True:
        try:
            p = api.sdk.gitlab.pipelines.get(pipeline_id)
            misses = 0
        except click.ClickException as exc:
            misses += 1
            if misses > 5 or time.monotonic() >= deadline:
                raise
            click.echo(f"  {time.strftime('%H:%M:%S')} (retrying: {exc.message[:80]})", err=True)
            time.sleep(interval)
            continue
        if p["status"] != last:
            click.echo(f"  {time.strftime('%H:%M:%S')} {p['status']}", err=True)
            last = p["status"]
        if p["status"] not in ACTIVE:
            return p
        if time.monotonic() >= deadline:
            raise click.ClickException(f"pipeline {pipeline_id} still {p['status']} after {timeout}s — "
                                       "`operationsdo gitlab pipelines show` to check later.")
        time.sleep(interval)


def site_url(api, ref: str, published: dict | None) -> str | None:
    if published and published.get("pages_url"):
        return published["pages_url"].rstrip("/") + "/"
    pages = _sdk_call(lambda p: p.site(), api, missing_ok=True) or {}
    url = pages.get("url") if isinstance(pages, dict) else None
    return url.rstrip("/") + "/" if url else None


# ── operationsdo gitlab pages ──────────────────────────────────────────────────────────

@click.group("pages")
def pages_group():
    """The project's GitLab Pages site — and the Storybooks published on it."""


@pages_group.command("status")
@_common
def pages_status(ref, api, as_json):
    """Address, who may open it, deployments, custom domains."""
    project = _sdk_call(lambda p: p.project(), api) or {}
    pages = _sdk_call(lambda p: p.site(), api, missing_ok=True)
    domains = _sdk_call(lambda p: p.domains(), api, missing_ok=True) or []
    if as_json:
        return _dump({"pages_access_level": project.get("pages_access_level"), "pages": pages, "domains": domains})
    level = project.get("pages_access_level")
    click.echo(f"project   {project.get('path_with_namespace', '?')}  ({project.get('visibility', '?')} repo)")
    click.echo(f"access    {LEVEL_NAMES.get(level, level)}  (pages_access_level={level})")
    if not pages:
        click.echo("site      not published yet — `operationsdo gitlab pages storybook publish`")
    else:
        click.echo(f"site      {pages.get('url')}")
        if pages.get("is_unique_domain_enabled") is not None:
            click.echo(f"          unique domain {'on' if pages['is_unique_domain_enabled'] else 'off'}"
                       f" · https only {'on' if pages.get('force_https') else 'off'}")
        for d in (pages.get("deployments") or [])[:5]:
            click.echo(f"deployed  {d.get('created_at', '')[:16].replace('T', ' ')}  {d.get('url', '')}")
    for d in domains:
        click.echo(f"domain    {domain_line(d)}")


@pages_group.command("access")
@click.argument("who", type=click.Choice(sorted(ACCESS_LEVELS)))
@_common
def pages_access(who, ref, api, as_json):
    """Who may open the site: members (of the project), everyone, or off."""
    level = ACCESS_LEVELS[who]
    if _dry_run():
        return click.echo(f"would set pages_access_level={level}")
    project = _sdk_call(lambda p: p.set_access(level), api) or {}
    if as_json:
        return _dump(project)
    click.echo(click.style("✓ ", fg="green") + f"Pages site: {who} (pages_access_level={project.get('pages_access_level', level)})")


@pages_group.group("domain")
def pages_domain():
    """Custom domains for the site (e.g. storybook.shop.example)."""


@pages_domain.command("list")
@_common
def domain_list(ref, api, as_json):
    """Each domain: verified or not, until when, and its certificate."""
    domains = _sdk_call(lambda p: p.domains(), api, missing_ok=True) or []
    if as_json:
        return _dump(domains)
    if not domains:
        click.echo("no custom domains")
    for d in domains:
        click.echo(domain_line(d))


def domain_line(d: dict) -> str:
    """``storybook.x  verified until 2026-12-28 · certificate ok (auto)`` — one domain, one line."""
    if d.get("verified"):
        state = "verified" + (f" until {str(d['enabled_until'])[:10]}" if d.get("enabled_until") else "")
    else:
        state = "NOT verified — `operationsdo gitlab pages domain verify " + str(d.get("domain")) + "`"
    cert = d.get("certificate") or {}
    if not cert:
        cert_text = "no certificate yet" + (" (Let's Encrypt pending)" if d.get("auto_ssl_enabled") else "")
    elif cert.get("expired"):
        cert_text = "certificate EXPIRED"
    else:
        cert_text = "certificate ok" + (f" ({cert['subject']})" if cert.get("subject") else "")
    https = "auto" if d.get("auto_ssl_enabled") else "manual"
    return f"{d.get('domain')}  {state} · {cert_text} · https {https}"


def verification_txt(code: str) -> str:
    """The TXT VALUE GitLab looks for — the API returns the bare code."""
    code = (code or "").strip()
    prefix = "gitlab-pages-verification-code="
    return code if code.startswith(prefix) else prefix + code


def pages_records(api, domain: str, d: dict) -> list[tuple[str, str, str]]:
    """The two records a Pages custom domain needs: (type, name, value)."""
    project = _sdk_call(lambda p: p.project(), api) or {}
    namespace = (project.get("namespace") or {}).get("full_path", "").split("/")[0] or "<namespace>"
    records = [("CNAME", domain, f"{namespace}.gitlab.io.")]
    if d.get("verification_code"):
        records.append(("TXT", f"_gitlab-pages-verification-code.{domain}",
                        verification_txt(d["verification_code"])))
    return records


@pages_domain.command("add")
@click.argument("domain")
@click.option("--dns", "with_dns", is_flag=True,
              help="Also create the CNAME + TXT through operations.do (the rc's key needs a DNS "
                   "grant for the name), verify, and wait for HTTPS.")
@click.option("--zone", default=None, help="The DNS zone, when the key holds more than one.")
@click.option("--timeout", default=900, show_default=True,
              help="With --dns: seconds to wait for verification and the certificate.")
@_common
def domain_add(domain, with_dns, zone, timeout, ref, api, as_json):
    """Add a domain with an automatic Let's Encrypt certificate.

    Without ``--dns`` it prints the two DNS records to create, then you run
    ``operationsdo gitlab pages domain verify DOMAIN``. With ``--dns`` it does the whole thing:
    add → create the records through operations.do's per-client DNS → verify → wait for HTTPS.

    Until a domain is verified, a members-only site's sign-in fails on it (401 after sign-in);
    the ``gitlab.io`` address works meanwhile.
    """
    if _dry_run():
        return click.echo(f"would add {domain} (auto_ssl_enabled)" + (" and create its DNS" if with_dns else ""))
    existing = _sdk_call(lambda p: p.domain(domain), api, missing_ok=True)
    d = existing or _sdk_call(lambda p: p.add_domain(domain), api) or {}
    records = pages_records(api, domain, d)
    if not with_dns:
        if as_json:
            return _dump(d)
        click.echo(click.style("✓ ", fg="green") + f"{'already there' if existing else 'added'}: {domain}. "
                   "Create these DNS records:")
        for kind, name, value in records:
            click.echo(f"  {name}  {kind}  {value}")
        click.echo(f"then: operationsdo gitlab pages domain verify {domain}")
        return
    click.echo(click.style("✓ ", fg="green") + f"{'already there' if existing else 'added'}: {domain}")
    _create_records(records, zone)
    d = _wait_verified(api, domain, timeout)
    _wait_https(api, domain, timeout)
    if as_json:
        _dump(_sdk_call(lambda p: p.domain(domain), api))


def _create_records(records, zone) -> None:
    """Each record through the rc's own key and its DNS grant (no DigitalOcean token)."""
    from operations.commands.dns import _DnsClient

    dns_client = _DnsClient(click.get_current_context().obj.get("config") or {})
    if dns_client.mode != "client":
        raise click.ClickException("--dns needs OPERATIONS_CLIENT_ID in the rc: the record is created "
                                   "through that client's DNS grant.")
    for kind, name, value in records:
        rec = dns_client.dns.upsert(kind, name, value, ttl=300, domain=zone)
        click.echo(f"  dns  {kind:5s} {rec.get('fqdn', name)} → {rec.get('data', value)}")


def _wait_verified(api, domain: str, timeout: int, interval: int = 15) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        try:
            d = _sdk_call(lambda p: p.verify_domain(domain), api) or {}
        except click.ClickException as exc:
            # GitLab answers 4xx while the TXT record has not propagated yet
            d = {"verified": False, "_error": exc.message}
        if d.get("verified"):
            click.echo(click.style("✓ ", fg="green") + f"verified {domain}")
            return d
        if time.monotonic() >= deadline:
            raise click.ClickException(
                f"{domain} is still not verified after {timeout}s ({d.get('_error', 'TXT not seen yet')}). "
                f"Re-run `operationsdo gitlab pages domain verify {domain}` once DNS has propagated.")
        click.echo(f"  {time.strftime('%H:%M:%S')} not verified yet — waiting for DNS", err=True)
        time.sleep(interval)


def _wait_https(api, domain: str, timeout: int, interval: int = 30) -> None:
    """Until https://DOMAIN answers with a certificate the system trusts (Let's Encrypt can take
    up to an hour; GitLab reports no issuance status, so this asks the site itself)."""
    import requests

    deadline = time.monotonic() + timeout
    while True:
        try:
            requests.head(f"https://{domain}/", timeout=15, allow_redirects=False)
            click.echo(click.style("✓ ", fg="green") + f"https://{domain} serves a valid certificate")
            return
        except requests.exceptions.SSLError:
            reason = "certificate not issued yet"
        except requests.RequestException as exc:
            reason = type(exc).__name__
        if time.monotonic() >= deadline:
            click.echo(click.style("! ", fg="yellow") + f"https://{domain}: {reason} after {timeout}s. "
                       "Let's Encrypt can take up to an hour — `operationsdo gitlab pages domain list` "
                       "shows when the certificate lands.")
            return
        click.echo(f"  {time.strftime('%H:%M:%S')} https: {reason}", err=True)
        time.sleep(interval)


@pages_domain.command("verify")
@click.argument("domain")
@_common
def domain_verify(domain, ref, api, as_json):
    """Ask GitLab to check the domain's verification TXT record NOW (instead of its slow schedule)."""
    if _dry_run():
        return click.echo(f"would verify {domain}")
    d = _sdk_call(lambda p: p.verify_domain(domain), api) or {}
    if as_json:
        return _dump(d)
    if d.get("verified"):
        click.echo(click.style("✓ ", fg="green") + domain_line(d))
        return
    click.echo(click.style("✗ ", fg="red") + domain_line(d))
    for kind, name, value in pages_records(api, domain, d):
        click.echo(f"  needs  {name}  {kind}  {value}")
    raise SystemExit(1)


@pages_domain.command("rm")
@click.argument("domain")
@click.option("--yes", is_flag=True, help="Do not ask.")
@_common
def domain_rm(domain, yes, ref, api, as_json):
    if not yes:
        click.confirm(f"Remove {domain} from the Pages site?", abort=True)
    _sdk_call(lambda p: p.remove_domain(domain), api)
    click.echo(click.style("✓ ", fg="green") + f"removed {domain}")


@pages_group.command("unpublish")
@click.option("--yes", is_flag=True, help="Do not ask.")
@_common
def pages_unpublish(yes, ref, api, as_json):
    """Take the whole site down (every Storybook on it). Publishing again brings it back."""
    if not yes:
        click.confirm("Take the Pages site down?", abort=True)
    if _dry_run():
        return click.echo("would DELETE the Pages site")
    _sdk_call(lambda p: p.unpublish(), api)
    click.echo(click.style("✓ ", fg="green") + "Pages site removed")


# ── operationsdo gitlab pages storybook ────────────────────────────────────────────────

def dirs_value(apps: dict[str, str]) -> str:
    return " ".join(f"{a}={apps[a]}" for a in apps)


def sync_dirs(api, ref: str, apps: dict[str, str]) -> str:
    """Store the rc's app → folder list as the project CI variable STORYBOOK_DIRS (push pipelines read it)."""
    result = api.sdk.gitlab.variables.set(
        "STORYBOOK_DIRS", dirs_value(apps), raw=True,
        description="Storybooks on GitLab Pages — from storybook.operationsdorc [storybook.apps] "
                    "(operationsdo gitlab pages storybook sync)")
    return (result or {}).get("action", "set")

@pages_group.group("storybook")
def storybook_group():
    """Storybooks on the Pages site, as the rc's [storybook] section describes them."""


@storybook_group.command("list")
@click.option("--branch", "branch_opt", default=None, help="Override [storybook] branch.")
@_common
@click.pass_context
def storybook_list(ctx, branch_opt, ref, api, as_json):
    """Every Storybook in the rc: published or not, from which commit, when."""
    settings, apps = storybook_config(ctx)
    branch = branch_opt or settings.get("branch") or "development"
    published = manifest(api, ref, branch)
    live = (published or {}).get("storybooks") or {}
    base = site_url(api, ref, published)
    if as_json:
        return _dump({"branch": branch, "site": base, "apps": apps, "published": live})
    click.echo(f"site  {base or '(not published yet)'}   branch {branch}")
    for app in sorted(set(apps) | set(live)):
        entry = live.get(app)
        if entry:
            when = (entry.get("built_at") or "")[:16].replace("T", " ")
            where = f"{base}{entry.get('path', app + '/')}" if base else entry.get("path", "")
            state = click.style("✓", fg="green") + f" {when} UTC  {entry.get('commit', '?')}  {where}"
        else:
            state = click.style("–", fg="yellow") + " not published"
        broken = ((published or {}).get("failed") or {}).get(app)
        if broken:
            state += click.style(f"  ✗ last build failed ({broken.get('commit', '?')})", fg="red")
        extra = "" if app in apps else click.style("  (no longer in the rc)", fg="yellow")
        click.echo(f"  {app:<10} {state}{extra}")


@storybook_group.command("sync")
@_common
@click.pass_context
def storybook_sync(ctx, ref, api, as_json):
    """Copy [storybook.apps] into the CI variable STORYBOOK_DIRS, for publish-on-push."""
    _, apps = storybook_config(ctx)
    if _dry_run():
        return click.echo(f"would set STORYBOOK_DIRS={dirs_value(apps)}")
    action = sync_dirs(api, ref, apps)
    click.echo(click.style("✓ ", fg="green") + f"STORYBOOK_DIRS {action}: {dirs_value(apps)}")


@storybook_group.command("publish")
@click.argument("names", nargs=-1)
@click.option("--all", "all_", is_flag=True, help="Every Storybook in [storybook.apps].")
@click.option("--wait/--no-wait", "wait_", default=True, show_default=True,
              help="Wait for the pipeline, then show what is live.")
@click.option("--timeout", default=3600, show_default=True)
@click.option("--branch", "branch_opt", default=None, help="Override [storybook] branch (e.g. a trial branch).")
@_common
@click.pass_context
def storybook_publish(ctx, names, all_, wait_, timeout, branch_opt, ref, api, as_json):
    """Build these Storybooks in CI and put them on the Pages site (the others stay as they are)."""
    settings, apps = storybook_config(ctx)
    default = (settings.get("publish") or "").replace(",", " ").split()
    chosen = list(apps) if all_ or default == ["all"] else (list(names) or default)
    if not chosen:
        raise click.ClickException("Name the Storybooks to publish (or --all, or `publish = …` in [storybook]).")
    unknown = [n for n in chosen if n not in apps]
    if unknown:
        raise click.ClickException(f"not in [storybook.apps]: {', '.join(unknown)} (known: {', '.join(apps)})")
    branch = branch_opt or settings.get("branch") or "development"
    if branch in ("master", "main"):
        raise click.ClickException(f"[storybook] branch = {branch}: that is the deploy branch; "
                                   "publish from development (or a branch of its own).")
    access = (settings.get("access") or "members").strip()
    if access not in ACCESS_LEVELS:
        raise click.ClickException(f"[storybook] access = {access!r}: one of {', '.join(ACCESS_LEVELS)}")
    variables = {
        "STORYBOOK_PAGES": "1",
        "STORYBOOK_APPS": " ".join(chosen),
        "STORYBOOK_DIRS": " ".join(f"{a}={apps[a]}" for a in chosen),
    }

    if _dry_run():
        click.echo(f"would set pages_access_level={ACCESS_LEVELS[access]} ({access})")
        click.echo(f"would start a pipeline on {branch} with:")
        for k, v in variables.items():
            click.echo(f"  {k}={v}")
        return

    # Who may open the site is settled BEFORE anything is published, so a first publish of a
    # members-only site is never briefly public.
    project = gl(api, ref, "GET", "") or {}
    if project.get("pages_access_level") != ACCESS_LEVELS[access]:
        gl(api, ref, "PUT", "", body={"pages_access_level": ACCESS_LEVELS[access]})
        click.echo(f"access: {access} (was {LEVEL_NAMES.get(project.get('pages_access_level'), project.get('pages_access_level'))})")

    sync_dirs(api, ref, apps)   # keep publish-on-push in step with the rc
    p = api.sdk.gitlab.pipelines.trigger(ref=branch, variables=variables)
    click.echo(f"publishing {', '.join(chosen)} — pipeline #{p['id']} on {p['ref']}  {p.get('web_url', '')}")
    if not wait_:
        return _dump(p) if as_json else None
    done = wait_pipeline(api, ref, p["id"], timeout)
    if done["status"] != "success":
        click.echo(click.style(f"✗ pipeline #{p['id']} {done['status']}", fg="red")
                   + f" — `operationsdo gitlab pipelines show {p['id']}`")
        sys.exit(1)
    published = manifest(api, ref, branch) or {}
    base = site_url(api, ref, published)
    if as_json:
        return _dump({"pipeline": done, "published": published})
    if branch != (settings.get("branch") or "development"):
        click.echo(f"(published from {branch}; `storybook list` reads [storybook] branch — pass the same branch there)")
    failed = published.get("failed") or {}
    for app in chosen:
        entry = (published.get("storybooks") or {}).get(app) or {}
        if app in failed:
            kept = " (its last good version stays online)" if entry else ""
            click.echo(click.style("✗ ", fg="red") + f"{app:<10} did not build{kept} — "
                       f"`operationsdo gitlab pipelines show {p['id']}`")
        else:
            click.echo(click.style("✓ ", fg="green") + f"{app:<10} {base or ''}{entry.get('path', app + '/')}")
    if any(app in failed for app in chosen):
        sys.exit(1)


@storybook_group.command("open")
@click.argument("app", required=False)
@click.option("--browser", is_flag=True, help="Open it instead of printing it.")
@click.option("--branch", "branch_opt", default=None, help="Override [storybook] branch.")
@_common
@click.pass_context
def storybook_open(ctx, app, browser, branch_opt, ref, api, as_json):
    """The address of the site, or of one Storybook on it."""
    settings, apps = storybook_config(ctx)
    if app and app not in apps:
        raise click.ClickException(f"{app} is not in [storybook.apps] (known: {', '.join(apps)})")
    published = manifest(api, ref, branch_opt or settings.get("branch") or "development")
    base = site_url(api, ref, published)
    if not base:
        raise click.ClickException("Nothing is published yet — `operationsdo gitlab pages storybook publish`.")
    url = base + (f"{app}/" if app else "")
    if browser:
        click.launch(url)
    click.echo(url)
