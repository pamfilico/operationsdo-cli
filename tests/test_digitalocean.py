"""`operationsdo app <client> <subapp> …` — identity → rc resolution, targets, and the local masking.

Resolution is the part worth pinning: a wrong match would tail (or later, act on) another app.
"""

from pathlib import Path

import click
import pytest
from click.testing import CliRunner

from operations.commands import digitalocean as do
from operations.commands import logs

RC = """\
[DEFAULT]
RC_VERSION = 0.2
OPERATIONS_CLIENT_ID=00000000-0000-4000-8000-000000000001
COMPOSE_FILE=devops/deploy/core/docker-compose.ocean-image.yml
ENV_FILE=.env.ocean

[app]
slug = trackerapp
client = trackerapp
parent = trackersuite
parent_id = 00000000-0000-4000-8000-000000000002

[production]
DROPLET_IP=1.2.3.4
DROPLET_USER=root
DROPLET_PASSWORD=x
DEPLOY_PATH=/opt/trackersuite
HEALTHCHECK_URLS=https://trackersuite.com/api/health,https://api.trackersuite.com/api/v1/health

[development]
DEPLOYMENT = none
COMPOSE_FILE=docker-compose.dev-common.yml docker-compose.dev-core.yml
ENV_FILE=
HEALTHCHECK_URLS=http://trackersuite.local/api/health

[[fail2ban]]
enabled = true
"""


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    d = tmp_path / "devops/operationsdo"
    d.mkdir(parents=True)
    (d / "core.operationsdorc").write_text(RC)
    other = RC.replace("trackerapp", "otherapp").replace("trackersuite", "othersuite") \
              .replace("00000000-0000-4000-8000-000000000001", "11111111-1111-1111-1111-111111111111") \
              .replace("00000000-0000-4000-8000-000000000002", "22222222-2222-2222-2222-222222222222")
    (d / "other.operationsdorc").write_text(other)
    return tmp_path


@pytest.mark.parametrize("client, subapp", [
    ("trackersuite", "trackerapp"),
    ("00000000-0000-4000-8000-000000000002", "00000000-0000-4000-8000-000000000001"),
    ("trackersuite", "00000000-0000-4000-8000-000000000001"),
])
def test_resolves_by_slug_or_id(repo, client, subapp):
    path = do.resolve_rc(client, subapp, root=repo, rc=None, include_examples=False)
    assert path.name == "core.operationsdorc"


def test_never_crosses_apps(repo):
    with pytest.raises(click.UsageError) as exc:
        do.resolve_rc("trackersuite", "otherapp", root=repo, rc=None, include_examples=False)
    assert "Known:" in str(exc.value)


def test_dev_falls_back_to_the_tracked_example(tmp_path):
    d = tmp_path / "devops/operationsdo"
    d.mkdir(parents=True)
    (d / "core.operationsdorc.example").write_text(RC)
    with pytest.raises(click.UsageError):
        do.resolve_rc("trackersuite", "trackerapp", root=tmp_path, rc=None, include_examples=False)
    assert do.resolve_rc("trackersuite", "trackerapp", root=tmp_path, rc=None,
                         include_examples=True).name == "core.operationsdorc.example"


def test_real_rc_shadows_its_example(repo):
    (repo / "devops/operationsdo/core.operationsdorc.example").write_text(RC)
    assert do.resolve_rc("trackersuite", "trackerapp", root=repo, rc=None,
                         include_examples=True).name == "core.operationsdorc"


def test_dev_target_uses_repo_root_and_dev_compose(repo, monkeypatch):
    monkeypatch.chdir(repo)
    ctx = click.Context(do.digitalocean_group, obj={"do_client": "trackersuite", "do_subapp": "trackerapp"})
    t = do.build_target(ctx, "dev")
    assert t.is_local and t.config["DEPLOY_PATH"] == str(repo)
    base = logs._compose_base(t.config, None)
    assert "--env-file" not in base
    assert "-f docker-compose.dev-common.yml -f docker-compose.dev-core.yml" in base


def test_local_target_reads_the_local_section_on_this_machine(tmp_path, monkeypatch):
    """`app <client> <subapp> logs --local` reads [local] (the stack whose data is on this machine), like --dev."""
    d = tmp_path / "devops/operationsdo"
    d.mkdir(parents=True)
    (d / "core.operationsdorc").write_text(RC.replace("[development]", "[local]"))
    monkeypatch.chdir(tmp_path)
    ctx = click.Context(do.digitalocean_group, obj={"do_client": "trackersuite", "do_subapp": "trackerapp"})
    t = do.build_target(ctx, "local")
    assert t.is_local and t.config["DEPLOY_PATH"] == str(tmp_path)
    assert "-f docker-compose.dev-common.yml -f docker-compose.dev-core.yml" in logs._compose_base(t.config, None)


def test_health_port_rewrite_is_dev_only(repo, monkeypatch):
    monkeypatch.chdir(repo)
    ctx = click.Context(do.digitalocean_group, obj={"do_client": "trackersuite", "do_subapp": "trackerapp"})
    assert do._health_urls(do.build_target(ctx, "dev"), "8087") == ["http://trackersuite.local:8087/api/health"]
    assert do._health_urls(do.build_target(ctx, "prod"), "8087")[0] == "https://trackersuite.com/api/health"


def test_options_reach_the_subcommand(repo, monkeypatch):
    """Regression: options stacked under @app_command must be real CLI options."""
    monkeypatch.chdir(repo)
    result = CliRunner().invoke(do.digitalocean_group, ["trackersuite", "trackerapp", "logs", "--help"])
    assert result.exit_code == 0
    for flag in ("--since", "--grep", "--follow", "--prod", "--dev", "--container"):
        assert flag in result.output


def test_local_shell_masks(tmp_path, capsys):
    sh = do.LocalShell(tmp_path)
    sh.run("echo 'url https://x/cb?token=0123456789abcdef0123456789abcdef01234567&e=1'")
    out = capsys.readouterr().out
    assert "01234567" not in out and "token=***" in out


@pytest.mark.parametrize("line, secret", [
    ("?token=0123456789abcdef0123456789abcdef01234567&email=a", "0123456789abcdef0123456789abcdef01234567"),
    ("  token: 'fedcba9876543210fedcba9876543210fedcba98'", "fedcba9876543210fedcba9876543210fedcba98"),
    ("postgresql://trackersuite:s3cr3tPass@host:25060/db", "s3cr3tPass"),
    ("EMAIL_SERVER_PASSWORD=hunter2hunter2", "hunter2hunter2"),
    ("Authorization: Bearer abc.def.ghi", "abc.def.ghi"),
    ("key AVNS_" + "Fake" * 5 + " here", "Fake" * 5),
])
def test_python_masks_match_the_sed_samples(line, secret):
    out = logs.redact(line)
    assert secret not in out and "***" in out


def test_python_masks_leave_ordinary_lines_alone():
    line = "✅ Email sent successfully to: owner@example.com"
    assert logs.redact(line) == line
