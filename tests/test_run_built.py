"""`run --built-frontend` (docs/specs/run-built-frontend.md) — pure functions, no docker."""
from pathlib import Path

import pytest
from click.testing import CliRunner

from operations.commands import run_built as rb
from operations.commands.run import Compose, RunPlan, run_cmd


def _repo(tmp_path: Path, prod_df: str = "FROM node\nARG NEXT_PUBLIC_BACKEND_DOMAIN\nARG NEXTAUTH_URL\nARG NEXT_PUBLIC_BUILD_ID\n"):
    core = tmp_path / "frontends" / "core"
    core.mkdir(parents=True)
    (core / "Dockerfile.dev").write_text("FROM node\n")
    (core / "Dockerfile").write_text(prod_df)
    (core / "package.json").write_text('{"dependencies": {"next": "16.4.6"}}')
    return tmp_path


def _cfg(root: Path) -> dict:
    return {
        "name": "myapp",
        "services": {
            "web": {
                "build": {"context": str(root / "frontends"), "dockerfile": "core/Dockerfile.dev"},
                "environment": {"NEXT_PUBLIC_BACKEND_DOMAIN": "http://api.myapp.local:8090",
                                "NEXTAUTH_URL": "http://myapp.local:8090", "NODE_OPTIONS": "x"},
            },
            "backend": {"build": {"context": str(root / "backends"), "dockerfile": "Dockerfile.dev"}},
            "redis": {"image": "redis"},
        },
    }


def test_detect_needs_dev_and_sibling_prod_dockerfile(tmp_path):
    root = _repo(tmp_path)
    assert rb.detect(_cfg(root)) == [("web", "core/Dockerfile", str(root / "frontends"))]
    (root / "frontends/core/Dockerfile").unlink()
    assert rb.detect(_cfg(root)) == []


def test_select_errors_are_clear(tmp_path):
    root = _repo(tmp_path)
    cfg = _cfg(root)
    with pytest.raises(LookupError, match="candidates: web"):
        rb.select(cfg, spec="", wanted="nope", root=root)
    (root / "frontends/core/Dockerfile").unlink()
    with pytest.raises(LookupError, match="BUILT_FRONTENDS"):
        rb.select(cfg, spec="", wanted="*", root=root)


def test_select_from_rc_spec_is_repo_relative(tmp_path):
    root = _repo(tmp_path)
    chosen = rb.select(_cfg(root), spec="web=frontends/core/Dockerfile:frontends", wanted="*", root=root)
    assert chosen == [("web", "core/Dockerfile", str((root / "frontends").resolve()))]
    with pytest.raises(LookupError, match="not in this compose"):
        rb.select(_cfg(root), spec="ghost=frontends/core/Dockerfile:frontends", wanted="*", root=root)
    with pytest.raises(ValueError):
        rb.parse_spec("no-equals-sign")


def test_dockerfile_args_all_stages_and_defaults():
    text = ("FROM node AS builder\nARG NEXT_PUBLIC_API=https://api.example.com\nARG NEXTAUTH_URL\n"
            "FROM node AS runner\nARG NEXT_PUBLIC_API\narg lower_ok\n")
    assert rb.dockerfile_args(text) == {"NEXT_PUBLIC_API": "https://api.example.com", "NEXTAUTH_URL": None,
                                        "lower_ok": None}


def test_plan_values_args_from_resolved_env_and_lists_missing(tmp_path):
    root = _repo(tmp_path, "FROM node\nARG NEXT_PUBLIC_BACKEND_DOMAIN\nARG NEXTAUTH_URL\nARG NEXT_PUBLIC_BUILD_ID\nARG NODE_OPTIONS\nARG HAS_DEFAULT=1\n")
    cfg = _cfg(root)
    [bf] = rb.plan_frontends(cfg, rb.detect(cfg), {"NEXTAUTH_URL": "ignored-service-env-wins"})
    assert bf.args == {"NEXT_PUBLIC_BACKEND_DOMAIN": "http://api.myapp.local:8090",
                       "NEXTAUTH_URL": "http://myapp.local:8090", "NODE_OPTIONS": rb.DEFAULT_NODE_OPTIONS}
    assert bf.missing == ["NEXT_PUBLIC_BUILD_ID"]  # HAS_DEFAULT keeps its Dockerfile default


def test_override_resets_dev_bits_and_labels(tmp_path):
    root = _repo(tmp_path)
    cfg = _cfg(root)
    fronts = rb.plan_frontends(cfg, rb.detect(cfg), {})
    text = rb.render_override("myapp", fronts)
    for needle in ("web:", 'dockerfile: "core/Dockerfile"', "command: !reset null",
                   "volumes: !reset []", f'{rb.LABEL}: "myapp"', f"{rb.SHA_LABEL}:",
                   'image: "operationsdo-run/myapp-web:built"', 'NODE_ENV: "production"',
                   'NEXT_PUBLIC_BACKEND_DOMAIN: "http://api.myapp.local:8090"'):
        assert needle in text, needle
    assert "backend:" not in text and "redis" not in text


def test_args_sha_changes_with_args(tmp_path):
    a = rb.BuiltFrontend("s", "/c", "Dockerfile", {"X": "1"})
    b = rb.BuiltFrontend("s", "/c", "Dockerfile", {"X": "2"})
    assert a.args_sha != b.args_sha and a.args_sha == rb.BuiltFrontend("s", "/c", "Dockerfile", {"X": "1"}).args_sha


def test_override_dir_ignores_itself(tmp_path):
    path = rb.write_override(tmp_path, "p", "services: {}\n")
    assert path == tmp_path / ".operationsdo/run/p.built-frontend.yml"
    assert (tmp_path / ".operationsdo/.gitignore").read_text().strip().endswith("*")


def test_cleanup_is_label_scoped_and_never_drops_volumes():
    cmds = rb.cleanup_commands("myapp", container_ids=["c1"], image_ids=["i1"])
    flat = [" ".join(c) for c in cmds]
    assert "docker rm -f -v c1" in flat and "docker image rm -f i1" in flat
    assert any(f"label={rb.LABEL}=myapp" in c for c in flat)
    assert any("builder prune -f --keep-storage 6GB" in c for c in flat)
    assert not any("volume" in c or "down" in c or "system prune" in c for c in flat)
    assert any(c.endswith(f"label={rb.LABEL}") for c in
               (" ".join(x) for x in rb.cleanup_commands(None, container_ids=[], image_ids=[])))


def test_without_the_flag_argv_is_unchanged(tmp_path):
    plan = RunPlan(rc=tmp_path / "x.operationsdorc", section="development", is_example=False, root=tmp_path,
                   compose_files=["docker-compose.dev.yml"], env={}, hosts=[])
    assert Compose(plan).argv("up", "-d") == ["docker", "compose", "-f", "docker-compose.dev.yml", "up", "-d"]


def _parsed(args):
    ctx = run_cmd.make_context("run", list(args))
    return ctx.params


def test_flag_bare_then_other_flags_stays_bare():
    p = _parsed(["--staging-local", "--built-frontend", "-d", "--print-env"])
    assert p["built_flag"] is True and p["built_only"] is None and p["detach"] and p["print_env"]
    assert p["args"] == ("--staging-local",)


def test_flag_with_value_limits_services():
    p = _parsed(["--dev", "--built-frontend=web,other"])
    assert p["built_flag"] and p["built_only"] == "web,other"
    assert _parsed(["--dev"])["built_flag"] is False


def test_detect_skips_backends_with_the_same_dockerfile_pair(tmp_path):
    root = _repo(tmp_path)
    back = root / "backends"
    back.mkdir()
    (back / "Dockerfile.dev").write_text("FROM python\n")
    (back / "Dockerfile").write_text("FROM python\n")
    assert [d[0] for d in rb.detect(_cfg(root))] == ["web"]
