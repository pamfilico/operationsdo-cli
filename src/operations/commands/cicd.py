"""`operationsdo cicd` — the rc's ``[cicd]`` section: which CI/CD steps a project runs, and what is left.

A project says what it wants instead of every tool guessing from empty keys::

    [cicd]
    test = on            ; checks: on unless switched off
    security = on
    build = off          ; shipping steps: off unless switched on
    deploy = off
    scan_prod = off
    runner = group:cirunner1   ; group:<name> | cloud | droplet

Each step reaches CI as a plain GitLab variable ``CICD_<STEP>`` that the job rules read
(``- if: $CICD_DEPLOY != "on"`` / ``when: never``). ``runner`` is applied as the project's
shared-runner switch (``operationsdo gitlab runner use local|cloud``).

* ``operationsdo cicd status`` — every step: wanted on/off, applied to GitLab or not, and the concrete
  steps LEFT (with the command for each). ``--json`` is for agents: a step that is ``off`` is a
  decision, not a gap — never set it up.
* ``operationsdo cicd apply`` — push the switches to GitLab and set the runner routing.

OPTIONAL by design: an rc without ``[cicd]`` is a legacy project. Every other command ignores the
section, ``status`` only suggests adding it (exit 0), and ``apply`` refuses without touching GitLab.

Spec: operations.do repo, docs/operations/cicd-in-rc.md.
"""

from __future__ import annotations

import json
from pathlib import Path

import click

from operations.commands import runner as runner_mod
from operations.config import find_config, load_section
from operations.ops_api import api_for, client_ref, seg

SECTION = "cicd"
#: Steps that only CHECK (on when unset) vs steps that SHIP (off when unset).
CHECK_STEPS = ("test", "security")
SHIP_STEPS = ("build", "deploy", "scan_prod")
ON, OFF = "on", "off"

TEMPLATE = """[cicd]
test = on
security = on
build = off
deploy = off
scan_prod = off
runner = group:cirunner1"""


def var_name(step: str) -> str:
    return f"CICD_{step.strip().upper()}"


def default_for(step: str) -> str:
    return OFF if step in SHIP_STEPS else ON


def _norm(value: str | None) -> str | None:
    if value is None:
        return None
    v = value.split(";", 1)[0].split("#", 1)[0].strip().lower()
    if v in ("on", "true", "yes", "1"):
        return ON
    if v in ("off", "false", "no", "0", "none"):
        return OFF
    return v


def read_section(path: Path) -> dict[str, str] | None:
    """The [cicd] section, keys lower-cased, values normalised; None when absent."""
    raw = load_section(path, SECTION)
    if raw is None:
        return None
    return {k.lower(): (v if k.lower() == "runner" else _norm(v)) for k, v in raw.items()}


def wanted_steps(section: dict[str, str]) -> dict[str, str]:
    steps = {s: section.get(s) or default_for(s) for s in CHECK_STEPS + SHIP_STEPS}
    for k, v in section.items():  # any extra step the project defines
        if k != "runner" and k not in steps:
            steps[k] = v or OFF
    return steps


def parse_runner(value: str | None) -> tuple[str, str | None]:
    """'group:cirunner1' → ('group', 'cirunner1'); 'cloud' → ('cloud', None)."""
    v = (value or "").split(";", 1)[0].strip()
    if not v:
        return "unset", None
    kind, _, name = v.partition(":")
    return kind.strip().lower(), (name.strip() or None)


# ── facts from GitLab (through operations.do) ─────────────────────────────────

def gitlab_facts(config: dict) -> dict:
    """Variables + runner routing of the client's project. Never raises: {'error': …} instead."""
    out: dict = {"error": None, "variables": {}, "shared_runners_enabled": None, "runners": [],
                 "project": None}
    try:
        api = api_for(config, quiet=True)
        api.client_id = client_ref(config)
        ref = f"/gitlab/clients/{seg(api.client_id)}"
        data = api.sdk.gitlab.variables.list(reveal=True, full=True) or {}
        out["project"] = (data.get("binding") or {}).get("project_path")
        out["variables"] = {v["key"]: v for v in data.get("variables") or []}
        state = api.sdk.gitlab.runners.state()
        out["shared_runners_enabled"] = state.get("shared_runners_enabled")
        out["runners"] = state.get("runners") or []
    except Exception as exc:  # noqa: BLE001 — report, don't crash a status command
        out["error"] = str(exc)
    return out


# ── the plan ──────────────────────────────────────────────────────────────────

def build_plan(config: dict, section: dict[str, str] | None, facts: dict, rc_arg: str) -> dict:
    """Pure: what is wanted, what is applied, and the steps LEFT (each with a command)."""
    ops = f"operationsdo -c {rc_arg}"
    left: list[dict] = []
    if section is None:
        return {
            "section": False, "steps": {}, "runner": None,
            "left": [{"what": "Add a [cicd] section to the rc (which CI/CD steps this project runs)",
                      "command": f"edit {rc_arg} — add:\n{TEMPLATE}",
                      "why": "without it every tool guesses from empty keys"}],
        }

    variables = facts.get("variables") or {}
    gitlab_ok = facts.get("error") is None
    steps = {}
    for step, want in wanted_steps(section).items():
        name = var_name(step)
        have = _norm((variables.get(name) or {}).get("value")) if gitlab_ok else None
        applied = (have == want) if gitlab_ok else None
        steps[step] = {"wanted": want, "variable": name, "gitlab": have, "applied": applied}
        if gitlab_ok and not applied:
            left.append({"what": f"Set {name}={want} in GitLab (now: {have or 'unset'})",
                         "command": f"{ops} cicd apply", "why": "CI rules read this variable"})

    # prerequisites of the steps that are ON — never of the ones that are off
    def need(cond: bool, what: str, command: str, why: str):
        if cond:
            left.append({"what": what, "command": command, "why": why})

    if steps.get("deploy", {}).get("wanted") == ON:
        need(steps.get("build", {}).get("wanted") != ON, "Switch build on — deploy pulls the built images",
             f"set build = on in [{SECTION}], then {ops} cicd apply", "deploy needs images")
        need(not config.get("DROPLET_IP"), "Create the droplet and put its IP in DROPLET_IP",
             f"{ops} droplet create … (then edit DROPLET_IP)", "deploy SSHes to it")
        need(not (config.get("DROPLET_SSH_KEY_B64") or config.get("DROPLET_SSH_KEY_PATH")),
             "Install an SSH key for the droplet", f"{ops} setup-key", "CI deploys with key auth")
        rc_vars = [k for k in variables if k.endswith("OPERATIONSDORC")]
        need(gitlab_ok and not rc_vars, "Upload the rc as the File CI variable <APP>_OPERATIONSDORC",
             f"{ops} upsert-var", "the deploy job reads the rc from it")
        need(not config.get("ROOT_DOMAIN"), "Set ROOT_DOMAIN and point DNS at the droplet",
             f"{ops} dns …", "Caddy needs the hostname for certificates")
    if steps.get("scan_prod", {}).get("wanted") == ON:
        need(steps.get("deploy", {}).get("wanted") != ON, "scan_prod is on but deploy is off",
             f"set scan_prod = off (or deploy = on) in [{SECTION}]", "there is nothing deployed to scan")

    kind, name = parse_runner(section.get("runner"))
    runner = {"declared": section.get("runner"), "kind": kind, "name": name,
              "shared_runners_enabled": facts.get("shared_runners_enabled"), "applied": None}
    if gitlab_ok and kind in ("group", "droplet"):
        runner["applied"] = facts.get("shared_runners_enabled") is False
        if name:
            match = [r for r in facts.get("runners") or [] if (r.get("description") or "") == name]
            runner["online"] = bool(match and match[0].get("online"))
            need(not match, f"Runner '{name}' is not attached to this project",
                 f"{ops} gitlab runner status", "jobs would wait for a runner forever")
        need(runner["applied"] is False, "Turn GitLab shared runners off so jobs go to " + (name or "the droplet"),
             f"{ops} cicd apply", f"runner = {section.get('runner')}")
    elif gitlab_ok and kind == "cloud":
        runner["applied"] = facts.get("shared_runners_enabled") is True
        need(runner["applied"] is False, "Turn GitLab shared runners on",
             f"{ops} cicd apply", "runner = cloud")
    elif kind == "unset":
        need(True, f"Declare who runs the jobs: runner = group:<name> | cloud | droplet in [{SECTION}]",
             f"edit {rc_arg}", "otherwise GitLab's default (shared runners) decides")

    if not gitlab_ok:
        left.insert(0, {"what": "GitLab not reachable through operations.do — cannot check what is applied",
                        "command": f"{ops} gitlab health", "why": facts.get("error")})
    return {"section": True, "project": facts.get("project"), "steps": steps, "runner": runner,
            "left": left}


# ── commands ──────────────────────────────────────────────────────────────────

def _rc(ctx) -> tuple[dict, Path, str]:
    config = (ctx.obj or {}).get("config")
    path = ctx.obj.get("_config_path") or find_config(ctx.obj.get("config_path"),
                                                      ctx.obj.get("target", "production"))
    if config is None or not path:
        raise click.UsageError("No .operationsdorc found (pass -c).")
    return config, Path(path), ctx.obj.get("config_path") or str(path)


@click.group("cicd")
def cicd_group():
    """Which CI/CD steps this project runs ([cicd] in the rc) — status, what is left, apply."""


@cicd_group.command("status")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable (for agents).")
@click.option("--check", is_flag=True, help="Exit 1 when anything is left (for CI / scripts).")
@click.pass_context
def cicd_status(ctx, as_json, check):
    """Each step on/off, whether GitLab has it, and the steps LEFT — with the command for each.

    A step that is OFF is a decision: nothing is listed for it, and nobody should set it up.
    """
    config, path, rc_arg = _rc(ctx)
    section = read_section(path)
    facts = gitlab_facts(config) if section is not None else {"error": None}
    plan = build_plan(config, section, facts, rc_arg)
    if as_json:
        click.echo(json.dumps(plan, indent=2, default=str))
        if check and plan["left"]:
            ctx.exit(1)
        return
    if not plan["section"]:
        click.echo(f"No [{SECTION}] section in {path} — optional; this project uses the legacy "
                   f"behaviour (CI rules decide on their own).")
    else:
        click.echo(f"{plan.get('project') or '(project unknown)'} — [{SECTION}] in {path.name}")
        for step, s in plan["steps"].items():
            mark = {True: "✓", False: "✗", None: "?"}[s["applied"]]
            note = "" if s["applied"] else f"   (GitLab {s['variable']}={s['gitlab'] or 'unset'})"
            click.echo(f"  {mark} {step:10s} {s['wanted']:4s}{note}")
        r = plan["runner"]
        mark = {True: "✓", False: "✗", None: "?"}[r["applied"]]
        online = "" if "online" not in r else (" · online" if r["online"] else " · OFFLINE")
        click.echo(f"  {mark} {'runner':10s} {r['declared'] or 'unset'}"
                   f"  (shared runners {'on' if r['shared_runners_enabled'] else 'off'}{online})")
        off = [k for k, s in plan["steps"].items() if s["wanted"] == OFF]
        if off:
            click.echo(f"  off by decision — do not set up: {', '.join(off)}")
    click.echo("")
    if not plan["left"]:
        click.echo("Nothing left: every step is applied and every ON step has what it needs.")
        return
    click.echo(f"Left to do ({len(plan['left'])}):")
    for i, item in enumerate(plan["left"], 1):
        click.echo(f"  {i}. {item['what']}")
        click.echo(f"     → {item['command']}")
    if check:
        ctx.exit(1)


@cicd_group.command("apply")
@click.pass_context
def cicd_apply(ctx):
    """Push [cicd] to GitLab: CICD_<STEP> variables (plain, unprotected) + runner routing."""
    config, path, _ = _rc(ctx)
    section = read_section(path)
    if section is None:
        raise click.UsageError(f"No [{SECTION}] section in {path} — add one first:\n{TEMPLATE}")
    dry = ctx.obj.get("dry_run")
    api = api_for(config, quiet=True)
    api.client_id = client_ref(config)
    ref = f"/gitlab/clients/{seg(api.client_id)}"
    # PUT only updates: a step new to the rc (e.g. `e2e`) has no variable yet and must be created.
    existing = set() if dry else {v.get("key") for v in api.sdk.gitlab.variables.list() or []}
    for step, want in wanted_steps(section).items():
        name = var_name(step)
        body = {"value": want, "masked": False, "protected": False, "raw": True,
                "variable_type": "env_var", "environment_scope": "*",
                "description": f"[{SECTION}] {step} in the rc — set by `operationsdo cicd apply`"}
        if dry:
            click.echo(f"[dry-run] {name}={want}")
            continue
        if name not in existing:
            flags = {k: v for k, v in body.items() if k != "value"}
            api.sdk.gitlab.variables.create(name, want, **flags)
            click.echo(f"{name}={want} (created)")
            continue
        api.sdk.gitlab.variables.update(name, scope=body["environment_scope"], **body)
        click.echo(f"{name}={want}")
    kind, name = parse_runner(section.get("runner"))
    if kind in ("group", "droplet", "cloud"):
        mode = "cloud" if kind == "cloud" else "local"
        runner_mod.use(config, mode, None, dry_run=dry)
    else:
        click.echo(f"runner: '{section.get('runner') or 'unset'}' — routing left as it is")
