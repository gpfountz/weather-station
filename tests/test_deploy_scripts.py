# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 Greg Pfountz
#
# This program is free software: you can redistribute it and/or modify it under
# the terms of the GNU General Public License as published by the Free Software
# Foundation, version 3.
#
# This program is distributed in the hope that it will be useful, but WITHOUT
# ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS
# FOR A PARTICULAR PURPOSE. See the GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License along with
# this program. If not, see <https://www.gnu.org/licenses/>.

"""Run the real deploy scripts against stand-in docker, git, id and hostname commands."""

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

DOCKER = r"""#!/bin/bash
echo "docker $*" >> "$STUB_LOG"
case "$1 $2" in
  "compose version") exit 0 ;;
  "image inspect") exit "${STUB_HAS_IMAGE:-0}" ;;
esac
if [ "$1" = "inspect" ]; then echo "${STUB_STATE:-running healthy}"; exit 0; fi
if [ "$1" = "compose" ] && [[ "$*" == *"build"* ]] && [ -n "${STUB_BUILD_FAILS:-}" ]; then exit 1; fi
exit 0
"""

GIT = r"""#!/bin/bash
echo "git $*" >> "$STUB_LOG"
case "$*" in
  *"rev-parse --abbrev-ref HEAD"*) echo "${STUB_BRANCH:-main}" ;;
  *"status --porcelain"*) echo "${STUB_DIRTY:-}" ;;
  *"rev-parse --short HEAD"*) echo abc1234 ;;
esac
exit 0
"""


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "weather-station"
    (root / "scripts").mkdir(parents=True)
    for name in ("lib.sh", "deploy_proxy.sh", "deploy_web.sh", "deploy_all.sh"):
        shutil.copy(REPO / "scripts" / name, root / "scripts" / name)
    for service in ("proxy", "web"):
        (root / service).mkdir()
        (root / service / "Dockerfile").write_text("FROM scratch\n")
    (root / "docker-compose.yml").write_text("services: {}\n")
    (root / "config").mkdir()
    (root / "config" / ".env").write_text("BIND_ADDR=127.0.0.1\n")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in {"docker": DOCKER, "git": GIT}.items():
        (bin_dir / name).write_text(body)
    (bin_dir / "id").write_text('#!/bin/bash\necho "${STUB_UID:-0}"\n')
    (bin_dir / "hostname").write_text('#!/bin/bash\necho "${STUB_HOSTNAME:-diskstation}"\n')
    for f in bin_dir.iterdir():
        f.chmod(f.stat().st_mode | stat.S_IEXEC)

    synoinfo = tmp_path / "synoinfo.conf"
    synoinfo.write_text("unique=synology\n")
    log = tmp_path / "calls.log"
    log.write_text("")
    environment = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "STUB_LOG": str(log),
        "WS_SYNOINFO": str(synoinfo),
        "WS_POLL_SECONDS": "0",
        "WS_HEALTH_TIMEOUT": "1",
    }
    environment.pop("SUDO_USER", None)
    return root, environment, log


def run(root, environment, script, **extra):
    return subprocess.run(
        ["bash", str(root / "scripts" / script)],
        env={**environment, **{k: str(v) for k, v in extra.items()}},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def calls(log):
    return log.read_text().splitlines()


def test_happy_path_pulls_tags_builds_starts_and_waits(env):
    root, environment, log = env
    result = run(root, environment, "deploy_proxy.sh")
    assert result.returncode == 0, result.stderr + result.stdout
    c = calls(log)
    order = [
        next(i for i, line in enumerate(c) if needle in line)
        for needle in (
            "merge --ff-only",
            "docker tag weather-station-proxy:latest weather-station-proxy:previous",
            "build proxy",
            "up -d --no-deps --force-recreate proxy",
            "inspect --format",
        )
    ]
    assert order == sorted(order)
    assert not any("web" in line and "build" in line for line in c)
    assert "proxy is healthy" in result.stdout


def test_web_script_deploys_only_the_web_container(env):
    root, environment, log = env
    assert run(root, environment, "deploy_web.sh").returncode == 0
    assert any("build web" in line for line in calls(log))
    assert not any("build proxy" in line for line in calls(log))


def test_deploy_all_pulls_once_then_proxy_then_web(env):
    root, environment, log = env
    result = run(root, environment, "deploy_all.sh")
    assert result.returncode == 0, result.stderr + result.stdout
    c = calls(log)
    assert sum("merge --ff-only" in line for line in c) == 1
    assert next(i for i, line in enumerate(c) if "build proxy" in line) < next(i for i, line in enumerate(c) if "build web" in line)


@pytest.mark.parametrize(
    "extra, message",
    [
        ({"STUB_UID": 1000}, "run this with sudo"),
        ({"STUB_HOSTNAME": "macbook"}, "not 'diskstation'"),
        ({"STUB_BRANCH": "feature-x"}, "not main"),
        ({"STUB_DIRTY": " M proxy/receiver/app.py"}, "local changes"),
    ],
)
def test_refuses_to_run_when_a_check_fails_and_touches_nothing(env, extra, message):
    root, environment, log = env
    result = run(root, environment, "deploy_all.sh", **extra)
    assert result.returncode != 0
    assert message in result.stderr
    assert not any(" build " in line or " up " in line or "docker tag" in line for line in calls(log))
    assert not any("merge" in line for line in calls(log))


def test_refuses_when_this_is_not_dsm(env):
    root, environment, log = env
    result = run(root, environment, "deploy_proxy.sh", WS_SYNOINFO="/nonexistent/synoinfo.conf")
    assert result.returncode != 0 and "does not look like DSM" in result.stderr
    assert calls(log) == []


def test_missing_env_file_is_reported(env):
    root, environment, log = env
    (root / "config" / ".env").unlink()
    result = run(root, environment, "deploy_proxy.sh")
    assert result.returncode != 0 and ".env is missing" in result.stderr


def test_unhealthy_start_rolls_back_to_the_previous_image(env):
    root, environment, log = env
    result = run(root, environment, "deploy_proxy.sh", STUB_STATE="running starting")
    assert result.returncode == 1
    c = calls(log)
    assert "docker tag weather-station-proxy:previous weather-station-proxy:latest" in c
    assert any("up -d --no-deps --force-recreate --no-build proxy" in line for line in c)
    assert "did not become healthy" in result.stdout


def test_a_failed_first_deploy_says_there_is_nothing_to_roll_back_to(env):
    root, environment, log = env
    result = run(root, environment, "deploy_proxy.sh", STUB_STATE="exited none", STUB_HAS_IMAGE=1)
    assert result.returncode == 1
    assert "no previous proxy image" in result.stdout
    assert not any("previous weather-station-proxy:latest" in line for line in calls(log))


def test_a_failed_build_leaves_the_running_container_alone(env):
    root, environment, log = env
    result = run(root, environment, "deploy_proxy.sh", STUB_BUILD_FAILS=1)
    assert result.returncode == 1
    assert "running container was not touched" in result.stdout
    assert not any("up -d" in line for line in calls(log))


def test_deploy_all_keeps_going_after_one_service_fails_but_exits_nonzero(env):
    root, environment, log = env
    result = run(root, environment, "deploy_all.sh", STUB_BUILD_FAILS=1)
    assert result.returncode != 0
    assert any("build web" in line for line in calls(log))


def test_git_runs_as_the_sudo_user_so_their_deploy_key_is_used(env):
    root, environment, log = env
    sudo = Path(environment["PATH"].split(":")[0]) / "sudo"
    sudo.write_text('#!/bin/bash\necho "sudo $*" >> "$STUB_LOG"\nshift 2\nexec "$@"\n')
    sudo.chmod(0o755)
    assert run(root, environment, "deploy_proxy.sh", SUDO_USER="greg").returncode == 0
    assert any(line.startswith("sudo -u greg git") for line in calls(log))
