"""`operationsdo run`: rc section → compose environment, /etc/hosts, flag parsing."""

from pathlib import Path

import click
import pytest

from operations.commands.run import (
    _stem,
    choose_rc,
    check_local_names,
    find_rcs,
    mask,
    missing_hosts,
    parse_flags,
    repo_root,
    resolve,
    rewrite_domain,
    split_names,
)

RC = """\
[DEFAULT]
OPERATIONS_API_KEY=ops_secretsecret
GITLAB_TOKEN=glpat-secret
COMPOSE_FILE=devops/deploy/core/docker-compose.ocean-image.yml

[production]
DROPLET_IP=1.2.3.4
DROPLET_SSH_KEY_B64=LS0tLS1CRUdJTi1QUklWQVRF
APP_DOMAIN=app.example.com
ENVIRONMENT=production
SQLALCHEMY_DATABASE_URI_CORE=postgresql://u:p@db.example.com:25060/app
NEXTAUTH_URL=https://app.example.com
NEXT_PUBLIC_API_URL=https://api.app.example.com/api/v1
CORS_ORIGINS=https://app.example.com,https://www.app.example.com
EMAIL_FROM=noreply@app.example.com
SECRET_KEY=prod-secret
AUTO_MIGRATE=1

[development]
DEPLOYMENT=none
COMPOSE_FILE=docker-compose.dev-common.yml docker-compose.dev-core.yml
APP_DOMAIN=app.local
FRONTEND_URL=http://${APP_DOMAIN}${LOCAL_PORT_SUFFIX}
SECRET_KEY=dev

[staging-local]
INHERIT=production
COMPOSE_FILE=docker-compose.dev-common.yml docker-compose.dev-core.yml
APP_DOMAIN=staging.app.local
SECRET_KEY=override

[images]
backend = backends/core/Dockerfile : backends/core

[[fail2ban]]
enabled = true
"""


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    d = tmp_path / "devops/operationsdo"
    d.mkdir(parents=True)
    (d / "core.operationsdorc").write_text(RC)
    return tmp_path


def rc(repo: Path) -> Path:
    return repo / "devops/operationsdo/core.operationsdorc"


def test_development_section_expands_and_drops_orchestration_keys(repo):
    plan = resolve(rc(repo), "development", is_example=False, port_suffix=":8081")
    assert plan.root == repo.resolve()
    assert plan.compose_files == ["docker-compose.dev-common.yml", "docker-compose.dev-core.yml"]
    assert plan.env["FRONTEND_URL"] == "http://app.local:8081"
    assert plan.env["SECRET_KEY"] == "dev"
    for key in ("OPERATIONS_API_KEY", "GITLAB_TOKEN", "COMPOSE_FILE", "DEPLOYMENT"):
        assert key not in plan.env
    assert plan.hosts == ["app.local", "api.app.local"]
    assert not plan.prod_data


def test_inherit_production_rewrites_urls_and_forces_no_migrate(repo):
    plan = resolve(rc(repo), "staging-local", is_example=False, port_suffix="")
    env = plan.env
    assert plan.prod_data
    assert env["SQLALCHEMY_DATABASE_URI_CORE"] == "postgresql://u:p@db.example.com:25060/app"
    assert env["ENVIRONMENT"] == "production"
    assert env["NEXTAUTH_URL"] == "http://staging.app.local"
    assert env["NEXT_PUBLIC_API_URL"] == "http://api.staging.app.local/api/v1"
    assert env["CORS_ORIGINS"] == "http://staging.app.local,http://www.staging.app.local"
    assert env["EMAIL_FROM"] == "noreply@app.example.com"  # not a URL: untouched
    assert env["SECRET_KEY"] == "override"  # the section wins over what it inherits
    assert env["APP_DOMAIN"] == "staging.app.local"
    assert env["AUTO_MIGRATE"] == "0"
    assert plan.notes  # says it forced AUTO_MIGRATE off
    assert not any(k.startswith("DROPLET_") for k in env)
    assert "CORS_ORIGINS" in plan.rewritten and "SQLALCHEMY_DATABASE_URI_CORE" not in plan.rewritten


def test_inherit_refused_from_the_tracked_example(repo):
    with pytest.raises(click.UsageError, match="needs the real rc"):
        resolve(rc(repo), "staging-local", is_example=True)


def test_unknown_section_lists_runnable_ones(repo):
    with pytest.raises(click.UsageError) as e:
        resolve(rc(repo), "staging", is_example=False)
    assert "development" in str(e.value) and "images" not in str(e.value)


@pytest.mark.parametrize("value,expected", [
    ("https://app.example.com", "http://app.local:8081"),
    ("https://api.app.example.com/api/v1", "http://api.app.local:8081/api/v1"),
    ("https://app.example.com:443/x", "http://app.local:8081/x"),
    ("https://app.example.com.evil.io", "https://app.example.com.evil.io"),
    ("https://myapp.example.com", "https://myapp.example.com"),
    ("http://core-backend:5000", "http://core-backend:5000"),
])
def test_rewrite_domain(value, expected):
    assert rewrite_domain(value, "app.example.com", "app.local", ":8081") == expected


def test_missing_hosts_reads_both_loopbacks_and_ignores_comments():
    text = "127.0.0.1\tlocalhost app.local\n::1 api.app.local\n# 127.0.0.1 www.app.local\n"
    assert missing_hosts(["app.local", "api.app.local", "www.app.local"], text) == ["www.app.local"]


def test_hosts_refuse_real_domains():
    check_local_names(["app.local", "api.app.test"])
    with pytest.raises(click.UsageError, match="shadow"):
        check_local_names(["app.local", "app.example.com"])


def test_parse_flags_and_aliases():
    names, rest = parse_flags(["--core", "--staging", "--", "--no-deps", "core-backend"])
    assert rest == ["--no-deps", "core-backend"]
    assert split_names(names, {"core"}) == ("core", "staging")
    # no alias is built in: `--dev` is a section only if the rc says RUN_ALIAS = dev
    assert split_names(["dev"], {"core"}) == (None, "dev")
    assert split_names(["dev"], {"core"}, {"dev": "development"}) == (None, "development")
    with pytest.raises(click.UsageError):
        parse_flags(["core-backend"])
    with pytest.raises(click.UsageError):
        split_names(["dev", "staging-local"], set())


def test_run_alias_comes_from_the_rc(tmp_path):
    from operations.commands.run import section_aliases
    rc_file = tmp_path / "x.operationsdorc"
    rc_file.write_text("[DEFAULT]\nRUN_ALIAS = nope\n[development]\nRUN_ALIAS = dev, d\n[local]\n[prod-local]\n")
    # [DEFAULT]'s RUN_ALIAS is not every section's alias; only a section's own counts
    assert section_aliases(rc_file) == {"dev": "development", "d": "development"}


def test_run_alias_may_not_shadow_a_section(tmp_path):
    from operations.commands.run import section_aliases
    rc_file = tmp_path / "x.operationsdorc"
    rc_file.write_text("[development]\nRUN_ALIAS = local\n[local]\n")
    with pytest.raises(click.UsageError, match="already a section"):
        section_aliases(rc_file)


def test_choose_rc_prefers_real_over_example_and_walks_up(repo):
    (repo / "devops/operationsdo/core.operationsdorc.example").write_text(RC)
    sub = repo / "backends/core"
    sub.mkdir(parents=True)
    path, is_example = choose_rc(None, None, sub)
    assert path.name == "core.operationsdorc" and not is_example
    (repo / "devops/operationsdo/billing.operationsdorc.example").write_text(RC)
    with pytest.raises(click.UsageError, match="--billing"):
        choose_rc(None, None, repo)
    assert choose_rc(None, "billing", repo)[1] is True


def test_mask_keeps_url_shape():
    assert mask("SQLALCHEMY_DATABASE_URI_CORE", "postgresql://u:pw@h:5432/d") == "postgresql://u:***@h:5432/d"
    assert mask("SECRET_KEY", "abcdefghijkl") == "abc***"
    assert mask("APP_DOMAIN", "app.local") == "app.local"
    # password-only URL (redis): the user part is empty, the password must still go
    assert mask("REDIS_URL", "redis://:s3cr3tpassword@redis:6379/0") == "redis://:***@redis:6379/0"


def test_suite_layout_repo_root_and_stems(tmp_path: Path):
    agros_rc = tmp_path / "devops/agros/operationsdo/core.operationsdorc"
    agros_rc.parent.mkdir(parents=True)
    agros_rc.write_text(RC)
    assert repo_root(agros_rc) == tmp_path.resolve()
    assert _stem(agros_rc) == "agros"
    root, real, _examples = find_rcs(tmp_path)
    assert root == tmp_path
    assert agros_rc in real
    path, is_example = choose_rc(None, "agros", tmp_path)
    assert path == agros_rc and not is_example


def test_explicit_relative_rc_resolves_from_cwd(repo, monkeypatch):
    agros_dir = repo / "devops/agros/operationsdo"
    agros_dir.mkdir(parents=True)
    agros_rc = agros_dir / "core.operationsdorc"
    agros_rc.write_text(RC)
    monkeypatch.chdir(repo)
    path, _ = choose_rc("devops/agros/operationsdo/core.operationsdorc", None, repo)
    plan = resolve(path, "development", is_example=False)
    assert plan.root == repo.resolve()


APP_RC = """\
[DEFAULT]
DEPLOYMENT=none

[app]
slug = web

[development]
COMPOSE_FILE=devops/web/compose/dev.yml
APP_DOMAIN=web.local
SECRET_KEY=dev

[prod-local]
INHERIT=core:production
COMPOSE_FILE=devops/web/compose/dev.yml
APP_DOMAIN=prod.web.local
"""


def test_inherit_from_another_rc_in_the_same_folder(repo):
    """An app on a suite's droplet: its run sections in its own rc, production values from the suite rc."""
    app = repo / "devops/operationsdo/web.operationsdorc.example"
    app.write_text(APP_RC)
    plan = resolve(app, "prod-local", is_example=True)
    assert plan.prod_data
    assert plan.compose_files == ["devops/web/compose/dev.yml"]
    assert plan.env["SQLALCHEMY_DATABASE_URI_CORE"] == "postgresql://u:p@db.example.com:25060/app"
    assert plan.env["NEXTAUTH_URL"] == "http://prod.web.local"
    assert plan.env["APP_DOMAIN"] == "prod.web.local"
    assert plan.env["AUTO_MIGRATE"] == "0"
    assert not any(k.startswith("DROPLET_") for k in plan.env)
    assert "OPERATIONS_API_KEY" not in plan.env
    assert any("core.operationsdorc" in n for n in plan.notes)


def test_inherit_from_another_rc_needs_that_rc_to_be_real(repo):
    app = repo / "devops/operationsdo/web.operationsdorc.example"
    app.write_text(APP_RC.replace("core:production", "suite:production"))
    with pytest.raises(click.UsageError, match="suite.operationsdorc"):
        resolve(app, "prod-local", is_example=True)


def test_inherit_with_own_stem_is_the_same_rc(repo):
    text = rc(repo).read_text().replace("INHERIT=production", "INHERIT=core:production")
    rc(repo).write_text(text)
    plan = resolve(rc(repo), "staging-local", is_example=False)
    assert plan.prod_data and plan.env["NEXTAUTH_URL"] == "http://staging.app.local"
    assert not any("values from" in n for n in plan.notes)


def test_app_flag_picks_the_app_rc_beside_the_suite_rc(repo):
    (repo / "devops/operationsdo/web.operationsdorc.example").write_text(APP_RC)
    _, real, examples = find_rcs(repo)
    stems = {_stem(p) for p in real + examples}
    assert split_names(["prod-local", "web"], stems) == ("web", "prod-local")
    path, is_example = choose_rc(None, "web", repo)
    assert path.name == "web.operationsdorc.example" and is_example


def test_a_section_that_sets_a_default_key_again_keeps_its_own_value_over_the_inherited_one(tmp_path):
    """Found 2026-12-07: the database URI is in [DEFAULT] (production) and [development]
    inherits it; [local] = INHERIT development + its own local URI. Its own value must win."""
    path = tmp_path / "devops/operationsdo/shop.operationsdorc"
    path.parent.mkdir(parents=True)
    path.write_text(
        "[DEFAULT]\n"
        "DATABASE_URI=postgresql://u:p@production.example.com:25060/app\n"
        "SHARED=from-default\n"
        "\n"
        "[development]\n"
        "COMPOSE_FILE=dev.yml\n"
        "ADMIN_USERNAME=theadmin\n"
        "\n"
        "[local]\n"
        "INHERIT=development\n"
        "COMPOSE_FILE=dev.yml\n"
        "DATABASE_URI=postgresql://shop:shop@shop-postgres:5432/shop_local\n"
    )
    plan = resolve(path, "local", is_example=False)
    assert plan.env["DATABASE_URI"] == "postgresql://shop:shop@shop-postgres:5432/shop_local"
    assert plan.env["ADMIN_USERNAME"] == "theadmin"  # still inherited
    assert plan.env["SHARED"] == "from-default"


def test_legacy_spellings_still_work_when_the_rc_does_not_declare_them():
    """Backwards compatible with ≤ 0.66: an rc with no RUN_ALIAS still answers to --dev and --prod."""
    from operations.commands.run import legacy_aliases
    sections = ["development", "production", "local"]
    assert legacy_aliases({}, sections) == {"dev": "development", "prod": "production"}
    # an rc that declares its own `dev` (or aliases [development] otherwise) gets no built-in one
    assert "dev" not in legacy_aliases({"dev": "local"}, sections)
    assert "dev" not in legacy_aliases({"d": "development"}, sections)
    # no [development] → no --dev (financials after the rename to [local])
    assert "dev" not in legacy_aliases({}, ["local", "prod-local"])
