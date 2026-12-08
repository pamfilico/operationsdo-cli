"""The clean-up script itself, run by sh against a `docker` that only prints and records."""

import os
import subprocess

import pytest

from operations import disk

APP = "registry.example.com/shop/backend"
IMAGES = f"""{APP}|v5|sha256:5
{APP}|main|sha256:5
{APP}|v4|sha256:4
{APP}|v3|sha256:3
{APP}|v2|sha256:2
{APP}|<none>|sha256:1
other/tool|2|sha256:t2
other/tool|1|sha256:t1
other/tool|0|sha256:t0
redis|7|sha256:r
"""


@pytest.fixture
def box(tmp_path):
    (tmp_path / "images").write_text(IMAGES)
    docker = tmp_path / "docker"
    docker.write_text(f"""#!/bin/sh
case "$1 $2" in
  "ps -a") [ -f {tmp_path}/broken ] && exit 1; echo "{APP}:v4"; echo redis:7 ;;
  "ps -aq") echo c1; echo c2 ;;
  "inspect --format") echo sha256:4; echo sha256:r ;;
  "images --no-trunc") cat {tmp_path}/images ;;
  *) echo "$@" >> {tmp_path}/changes ;;
esac
""")
    docker.chmod(0o755)

    def run(cmd):
        done = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True,
                              env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"})
        changes = tmp_path / "changes"
        return done, changes.read_text().splitlines() if changes.exists() else []
    run.folder = tmp_path
    return run


def test_what_runs_and_the_newest_other_version_stay(box):
    done, changes = box(disk.list_cmd())
    assert done.stdout.split() == [f"{APP}:v3", f"{APP}:v2", "other/tool:1", "other/tool:0"] and changes == []


def test_reclaim_removes_exactly_the_list_and_says_how_much_is_free(box):
    done, changes = box(disk.reclaim_cmd())
    assert changes == [f"rmi {APP}:v3 {APP}:v2 other/tool:1 other/tool:0", "image prune -f"]
    assert disk.free_gb(done.stdout) is not None


def test_on_a_shared_host_only_this_apps_images_go(box):
    _, changes = box(disk.reclaim_cmd("registry.example.com/shop/"))
    assert changes == [f"rmi {APP}:v3 {APP}:v2"]


def test_nothing_goes_when_docker_does_not_answer(box):
    (box.folder / "broken").touch()
    done, changes = box(disk.reclaim_cmd())
    assert done.returncode == 3 and changes == []
