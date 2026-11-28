"""Noun-first namespaces (operations/namespaces.py) and their backwards compatibility.

Every moved command must answer at its new path AND its old flat name, be the same
command at both, and the old name must stay out of the top-level help.
"""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from operations.cli import cli
from operations.namespaces import NAMESPACES, RENAMES, SUB_RENAMES, new_path

MOVES = [(group, old, new) for group, moves in NAMESPACES.items() for old, new in moves]


@pytest.mark.parametrize("group,old,new", MOVES, ids=[f"{o}->{g} {n}" for g, o, n in MOVES])
def test_moved_command_answers_at_both_paths_as_the_same_command(group, old, new):
    namespaced = cli.commands[group].commands[new]
    legacy = cli.commands[old]
    assert legacy.hidden, f"`{old}` should be hidden from the top-level help"
    assert legacy.callback is namespaced.callback
    assert [p.name for p in legacy.params] == [p.name for p in namespaced.params]

    runner = CliRunner()
    a = runner.invoke(cli, [group, new, "--help"])
    b = runner.invoke(cli, [old, "--help"])
    assert a.exit_code == 0, a.output
    assert b.exit_code == 0, b.output


def test_top_level_help_lists_nouns_not_the_old_verbs():
    out = CliRunner().invoke(cli, ["--help"]).output
    listed = {line.split()[0] for line in out.split("Commands:")[1].splitlines() if line.strip()}
    for _g, old, _n in MOVES:
        assert old not in listed, f"old flat name `{old}` is still listed at the top level"
    for group in NAMESPACES:
        assert group in listed
    assert len(listed) <= 25, sorted(listed)


def test_old_name_really_runs_the_command_and_says_where_it_moved(monkeypatch, tmp_path):
    """`describe` runs for real (it only reads the rc) through its OLD name."""
    rc = tmp_path / "x.operationsdorc"
    rc.write_text("[production]\nDROPLET_IP=\n\n[deployment_description]\nsummary = one droplet behind caddy\n")
    runner = CliRunner()
    new = runner.invoke(cli, ["-c", str(rc), "rc", "describe"])
    old = runner.invoke(cli, ["-c", str(rc), "describe"])
    assert new.exit_code == old.exit_code == 0, (new.output, old.output)
    assert "one droplet behind caddy" in new.output
    assert "is now `operationsdo rc describe`" in old.output
    assert old.output.replace("note: `describe` is now `operationsdo rc describe` (the old name still works)\n", "") == new.output

    monkeypatch.setenv("OPERATIONSDO_NO_RENAME_HINT", "1")
    silenced = runner.invoke(cli, ["-c", str(rc), "describe"])
    assert silenced.output == new.output


def test_new_path_lookup():
    assert new_path("verify") == "droplet verify"
    assert new_path("deploy") == "stack deploy"
    assert new_path("api-health") == "api health"
    assert new_path("dns") == "do dns"
    assert new_path("db") == "do databases"
    assert new_path("digitalocean") == "app"
    assert new_path("crypto") is None


def test_namespaced_groups_keep_their_own_subcommands():
    """Moving commands in must not shadow what the groups already had."""
    assert {"create", "list", "destroy", "reap", "sizes"} <= set(cli.commands["droplet"].commands)
    assert {"pipelines", "vars", "runner", "adopt"} <= set(cli.commands["gitlab"].commands)
    assert {"show", "list", "stamp", "keys"} <= set(cli.commands["rc"].commands)


@pytest.mark.parametrize("old,new", list(RENAMES.items()))
def test_renamed_top_level_group_answers_at_both_names(old, new):
    assert cli.commands[new] is not None and not cli.commands[new].hidden
    assert cli.commands[old].hidden
    runner = CliRunner()
    assert runner.invoke(cli, [new, "--help"]).exit_code == 0
    assert runner.invoke(cli, [old, "--help"]).exit_code == 0


def test_do_holds_every_digitalocean_resource_and_keeps_machines_snapshots():
    do = cli.commands["do"]
    assert {"machines", "snapshots", "databases", "redis", "spaces", "dns", "apps", "appspec"} <= set(do.commands)
    # nested commands resolve through the new path AND the old one
    runner = CliRunner()
    for args in (["do", "databases", "list", "--help"], ["db", "list", "--help"],
                 ["do", "databases", "dbs", "--help"], ["db", "databases", "--help"],
                 ["do", "databases", "databases", "--help"], ["do", "dns", "--help"], ["dns", "--help"],
                 ["app", "--help"], ["digitalocean", "--help"]):
        r = runner.invoke(cli, args)
        assert r.exit_code == 0, (args, r.output)


@pytest.mark.parametrize("path,old,new", SUB_RENAMES)
def test_sub_rename_hides_the_old_name(path, old, new):
    group = cli
    for part in path:
        group = group.commands[part]
    assert group.commands[old].hidden and not group.commands[new].hidden
    assert group.commands[old].callback is group.commands[new].callback


def test_old_group_name_prints_the_new_path(monkeypatch):
    monkeypatch.delenv("OPERATIONSDO_NO_RENAME_HINT", raising=False)
    # --help exits before invoke, so check the hint on a real invoke of the alias helper
    from operations.namespaces import _legacy_alias
    import click
    @click.command("x")
    def x():
        click.echo("ran")
    out = CliRunner().invoke(_legacy_alias(x, "x-old", "do x"), [])
    assert "is now `operationsdo do x`" in out.output and "ran" in out.output
