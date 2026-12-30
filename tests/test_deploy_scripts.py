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
  "image inspect")
    for missing in ${STUB_MISSING_TAGS:-}; do [[ "$*" == *":$missing" ]] && exit 1; done
    [[ "$*" == *"--format"* ]] && echo "sha256:0123456789abcdef"
    exit "${STUB_HAS_IMAGE:-0}" ;;
esac
RUNNING="$(dirname "$STUB_LOG")/running"
if [ "$1" = "inspect" ] && [[ "$*" == *".State.Running"* ]]; then cat "$RUNNING" 2>/dev/null || echo true; exit 0; fi
if [ "$1" = "compose" ] && [[ " $* " == *" stop "* ]]; then echo false > "$RUNNING"; fi
if [ "$1" = "compose" ] && [[ " $* " == *" up "* ]]; then echo true > "$RUNNING"; fi
if [ "$1" = "inspect" ]; then echo "${STUB_STATE:-running healthy}"; exit 0; fi
if [ "$1" = "exec" ] && [[ "$*" == *weather_common* ]]; then
  [[ " ${STUB_NOT_RUNNING:-} " == *" $2 "* ]] && exit 1
  echo "${STUB_VERSION-0.2.5 abc1234}"; exit 0
fi
if [ "$1" = "exec" ]; then exit "${STUB_GATE_FAILS:-0}"; fi
if [ "$1" = "images" ]; then printf '%s\n' latest ${STUB_TAGS:-}; exit 0; fi
if [ "$1" = "compose" ] && [[ "$*" == *"build"* ]] && [ -n "${STUB_BUILD_FAILS:-}" ]; then exit 1; fi
exit 0
"""

# Stands in for DSM's /usr/syno/bin/synowebapi. STUB_SYNO_REPLY is its answer; a successful
# stop marks the container stopped unless STUB_SYNO_NO_STOP is set.
SYNOWEBAPI = r"""#!/bin/bash
echo "synowebapi $*" >> "$STUB_LOG"
reply="${STUB_SYNO_REPLY-{\"success\":true}}"
if [[ "$reply" == *'"success":true'* ]] && [ -z "${STUB_SYNO_NO_STOP:-}" ]; then
  echo false > "$(dirname "$STUB_LOG")/running"
fi
echo "$reply"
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
    for name in ("lib.sh", "deploy_proxy.sh", "deploy_web.sh", "deploy_all.sh", "rollback.sh"):
        shutil.copy(REPO / "scripts" / name, root / "scripts" / name)
    for service in ("proxy", "web"):
        (root / service).mkdir()
        (root / service / "Dockerfile").write_text("FROM scratch\n")
    (root / "docker-compose.yml").write_text("services: {}\n")
    (root / "data").mkdir()
    (root / "config").mkdir()
    (root / "config" / ".env").write_text("BIND_ADDR=127.0.0.1\n")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in {"docker": DOCKER, "git": GIT, "synowebapi": SYNOWEBAPI}.items():
        (bin_dir / name).write_text(body)
    (bin_dir / "chown").write_text('#!/bin/bash\necho "chown $*" >> "$STUB_LOG"\n')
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
        "WS_STOP_TIMEOUT": "1",
        # Not DSM by default; the tests below that cover DSM point this at the stub.
        "WS_SYNOWEBAPI": str(tmp_path / "no-synowebapi"),
    }
    environment.pop("SUDO_USER", None)
    return root, environment, log


def run(root, environment, script, *args, **extra):
    return subprocess.run(
        ["bash", str(root / "scripts" / script), *args],
        env={**environment, **{k: str(v) for k, v in extra.items()}},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def calls(log):
    return log.read_text().splitlines()


def test_happy_path_pulls_builds_first_then_swaps_and_checks_the_database(env):
    root, environment, log = env
    result = run(root, environment, "deploy_proxy.sh")
    assert result.returncode == 0, result.stderr + result.stdout
    c = calls(log)
    order = [
        next(i for i, line in enumerate(c) if needle in line)
        for needle in (
            "merge --ff-only",
            "build proxy",
            "stop proxy",
            "up -d --no-deps --force-recreate --no-build proxy",
            "inspect --format {{.State.Status}}",
            "exec weather-station-proxy python -c",
            "docker tag weather-station-proxy:abc1234 weather-station-proxy:latest",
        )
    ]
    assert order == sorted(order)
    assert not any("web" in line and "build" in line for line in c)
    assert "proxy is healthy (abc1234)" in result.stdout
    assert (root / ".deployed" / "proxy.history").read_text().splitlines()[-1] == "abc1234"


def test_the_running_container_is_only_stopped_after_the_build_succeeds(env):
    root, environment, log = env
    run(root, environment, "deploy_proxy.sh")
    c = calls(log)
    assert next(i for i, line in enumerate(c) if "build proxy" in line) < next(i for i, line in enumerate(c) if "stop proxy" in line)


def test_the_first_deploy_remembers_the_image_that_was_running(env):
    root, environment, log = env
    run(root, environment, "deploy_proxy.sh")
    history = (root / ".deployed" / "proxy.history").read_text().splitlines()
    assert history[0].startswith("legacy-") and history[-1] == "abc1234"


def test_data_is_given_to_the_container_user_on_every_swap_after_the_old_container_stops(env):
    root, environment, log = env
    (root / "data" / "weather.sqlite3").write_text("x")
    (root / "config" / ".env").write_text("BIND_ADDR=127.0.0.1\nWS_UID=4242\nWS_GID=4243\n")
    result = run(root, environment, "deploy_proxy.sh")
    assert result.returncode == 0, result.stderr + result.stdout
    c = calls(log)
    assert f"chown -R 4242:4243 {root}/data" in c
    stop = next(i for i, line in enumerate(c) if "stop proxy" in line)
    chown = next(i for i, line in enumerate(c) if line.startswith("chown"))
    up = next(i for i, line in enumerate(c) if "up -d --no-deps --force-recreate --no-build proxy" in line)
    assert stop < chown < up


def test_a_failed_chown_stops_the_deploy_before_the_new_container_starts(env):
    root, environment, log = env
    (Path(environment["PATH"].split(":")[0]) / "chown").write_text('#!/bin/bash\necho "chown $*" >> "$STUB_LOG"\nexit 1\n')
    result = run(root, environment, "deploy_proxy.sh")
    assert result.returncode == 1 and "could not change the owner" in result.stdout
    assert not any("up -d" in line for line in calls(log))


def test_a_failing_database_check_counts_as_unhealthy_and_rolls_back(env):
    root, environment, log = env
    run(root, environment, "deploy_proxy.sh")  # a first good deploy
    (root / ".deployed" / "proxy.history").write_text("1111111\n")
    log.write_text("")
    result = run(root, environment, "deploy_proxy.sh", STUB_GATE_FAILS=1)
    assert result.returncode == 1
    assert "did not become healthy" in result.stdout and "putting the previous proxy image back (1111111)" in result.stdout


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
    assert not (root / ".deployed").exists()
    assert not any("merge" in line for line in calls(log))


def test_another_host_name_can_be_allowed(env):
    root, environment, log = env
    result = run(root, environment, "deploy_proxy.sh", STUB_HOSTNAME="nas", WS_EXPECTED_HOSTNAME="nas")
    assert result.returncode == 0, result.stderr + result.stdout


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
    (root / ".deployed").mkdir()
    (root / ".deployed" / "proxy.history").write_text("1111111\n")
    result = run(root, environment, "deploy_proxy.sh", STUB_STATE="running starting")
    assert result.returncode == 1
    c = calls(log)
    assert any(line.startswith("compose") or "up -d --no-deps --force-recreate --no-build proxy" in line for line in c)
    assert sum("up -d --no-deps --force-recreate --no-build proxy" in line for line in c) == 2  # new, then back
    assert "did not become healthy" in result.stdout
    assert (root / ".deployed" / "proxy.history").read_text().splitlines() == ["1111111"]  # the bad one is not recorded


def test_a_failed_first_deploy_says_there_is_nothing_to_roll_back_to(env):
    root, environment, log = env
    result = run(root, environment, "deploy_proxy.sh", STUB_STATE="exited none", STUB_HAS_IMAGE=1)
    assert result.returncode == 1
    assert "no previous proxy image" in result.stdout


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
    assert run(root, environment, "deploy_proxy.sh", SUDO_USER="deployer").returncode == 0
    assert any(line.startswith("sudo -u deployer git") for line in calls(log))


def history(root, service, *tags):
    (root / ".deployed").mkdir(exist_ok=True)
    (root / ".deployed" / f"{service}.history").write_text("".join(f"{t}\n" for t in tags))


def test_rollback_without_a_commit_goes_to_the_previous_good_image(env):
    root, environment, log = env
    history(root, "proxy", "aaa1111", "bbb2222")
    history(root, "web", "aaa1111", "bbb2222")
    result = run(root, environment, "rollback.sh")
    assert result.returncode == 0, result.stderr + result.stdout
    c = calls(log)
    assert "docker tag weather-station-proxy:aaa1111 weather-station-proxy:latest" in c
    assert "docker tag weather-station-web:aaa1111 weather-station-web:latest" in c
    assert (root / ".deployed" / "proxy.history").read_text().splitlines() == ["aaa1111", "bbb2222", "aaa1111"]
    assert not any(" build " in line for line in c)
    assert not any("git" in line for line in c)  # the clone is left alone


def test_rollback_to_a_named_commit_and_only_one_service(env):
    root, environment, log = env
    history(root, "web", "aaa1111", "bbb2222", "ccc3333")
    result = run(root, environment, "rollback.sh", "aaa1111", "--only", "web")
    assert result.returncode == 0, result.stderr + result.stdout
    c = calls(log)
    assert "docker tag weather-station-web:aaa1111 weather-station-web:latest" in c
    assert not any("proxy" in line and "up -d" in line for line in c)


def test_rollback_to_an_image_that_is_gone_is_refused_and_touches_nothing(env):
    root, environment, log = env
    history(root, "proxy", "aaa1111", "bbb2222")
    result = run(root, environment, "rollback.sh", STUB_MISSING_TAGS="aaa1111")
    assert result.returncode != 0
    assert not any(" up " in line or "stop" in line for line in calls(log) if "proxy" in line)


def test_rollback_with_no_earlier_image_says_so(env):
    root, environment, log = env
    history(root, "proxy", "bbb2222")
    history(root, "web", "bbb2222")
    result = run(root, environment, "rollback.sh")
    assert result.returncode != 0 and "no earlier proxy image" in result.stdout


def test_only_the_last_five_images_are_kept(env):
    root, environment, log = env
    result = run(root, environment, "deploy_proxy.sh", STUB_TAGS="t1 t2 t3 t4 t5 t6 t7")
    assert result.returncode == 0
    removed = [line for line in calls(log) if "docker rmi" in line]
    assert removed == ["docker rmi weather-station-proxy:t6", "docker rmi weather-station-proxy:t7"]


def dsm(environment):
    return {**environment, "WS_SYNOWEBAPI": str(Path(environment["PATH"].split(":")[0]) / "synowebapi")}


def test_on_dsm_the_old_container_is_stopped_through_dsm_before_the_swap(env):
    root, environment, log = env
    result = run(root, dsm(environment), "deploy_proxy.sh")
    assert result.returncode == 0, result.stderr + result.stdout
    c = calls(log)
    syno = next(i for i, line in enumerate(c) if line.startswith("synowebapi"))
    assert c[syno] == 'synowebapi --exec api=SYNO.Docker.Container version=1 method=stop name="weather-station-proxy"'
    assert not any("compose" in line and " stop " in f"{line} " for line in c)
    build = next(i for i, line in enumerate(c) if "build proxy" in line)
    chown = next(i for i, line in enumerate(c) if line.startswith("chown"))
    up = next(i for i, line in enumerate(c) if "up -d --no-deps --force-recreate" in line)
    assert build < syno < chown < up
    assert "proxy is healthy (abc1234)" in result.stdout


def test_on_dsm_a_refused_stop_falls_back_to_compose_stop(env):
    root, environment, log = env
    result = run(root, dsm(environment), "deploy_proxy.sh", STUB_SYNO_REPLY='{"success":false,"error":{"code":117}}')
    assert result.returncode == 0, result.stderr + result.stdout
    assert "DSM did not confirm the stop" in result.stdout
    c = calls(log)
    syno = next(i for i, line in enumerate(c) if line.startswith("synowebapi"))
    stop = next(i for i, line in enumerate(c) if "compose" in line and "stop proxy" in line)
    assert syno < stop


def test_on_dsm_a_stop_that_does_not_finish_in_time_falls_back_to_compose_stop(env):
    root, environment, log = env
    result = run(root, dsm(environment), "deploy_proxy.sh", STUB_SYNO_NO_STOP=1)
    assert result.returncode == 0, result.stderr + result.stdout
    assert "still running" in result.stdout
    assert any("compose" in line and "stop proxy" in line for line in calls(log))


def test_on_dsm_a_container_that_is_not_running_is_not_stopped_through_dsm(env):
    root, environment, log = env
    (log.parent / "running").write_text("false\n")
    result = run(root, dsm(environment), "deploy_proxy.sh")
    assert result.returncode == 0, result.stderr + result.stdout
    assert not any(line.startswith("synowebapi") for line in calls(log))


def test_on_dsm_rollback_also_stops_through_dsm(env):
    root, environment, log = env
    run(root, environment, "deploy_proxy.sh")
    (root / ".deployed" / "proxy.history").write_text("1111111\nabc1234\n")
    log.write_text("")
    result = run(root, dsm(environment), "rollback.sh", "--only", "proxy")
    assert result.returncode == 0, result.stderr + result.stdout
    assert 'synowebapi --exec api=SYNO.Docker.Container version=1 method=stop name="weather-station-proxy"' in calls(log)


@pytest.mark.parametrize("line", ['WS_UID="4242"\r\nWS_GID="4243"\r\n', "WS_UID = '4242'\nWS_GID=4243  \n"])
def test_quoted_or_windows_style_ids_in_env_still_work(env, line):
    root, environment, log = env
    (root / "config" / ".env").write_text("BIND_ADDR=127.0.0.1\n" + line)
    result = run(root, environment, "deploy_proxy.sh")
    assert result.returncode == 0, result.stderr + result.stdout
    assert f"chown -R 4242:4243 {root}/data" in calls(log)


def test_a_non_numeric_id_stops_the_deploy_before_anything_changes(env):
    root, environment, log = env
    (root / "config" / ".env").write_text("BIND_ADDR=127.0.0.1\nWS_UID=deployer\nWS_GID=100\n")
    result = run(root, environment, "deploy_proxy.sh")
    assert result.returncode != 0 and "must be numbers" in result.stderr
    assert not any(" up " in line or line.startswith("chown") for line in calls(log))


def test_a_missing_config_toml_is_created_empty(env):
    root, environment, log = env
    assert not (root / "config" / "config.toml").exists()
    assert run(root, environment, "deploy_web.sh").returncode == 0
    assert (root / "config" / "config.toml").read_text() == ""


def test_reruns_itself_through_sudo_when_not_root(env, tmp_path):
    root, environment, log = env
    sudo = tmp_path / "bin" / "sudo"
    sudo.write_text(
        '#!/bin/bash\necho "sudo $*" >> "$STUB_LOG"\n[ "$1" = "--" ] && shift\n'
        'STUB_UID=0 exec "$@"\n'
    )
    sudo.chmod(sudo.stat().st_mode | stat.S_IEXEC)
    result = run(root, environment, "deploy_proxy.sh", STUB_UID=1000)
    assert result.returncode == 0, result.stderr
    assert "re-running with sudo" in result.stdout
    assert f"sudo -- bash {root}/scripts/deploy_proxy.sh" in calls(log)


def test_rollback_passes_its_arguments_through_sudo(env, tmp_path):
    root, environment, log = env
    sudo = tmp_path / "bin" / "sudo"
    sudo.write_text('#!/bin/bash\necho "sudo $*" >> "$STUB_LOG"\n')
    sudo.chmod(sudo.stat().st_mode | stat.S_IEXEC)
    run(root, environment, "rollback.sh", "1a2b3c4", "--only", "web", STUB_UID=1000)
    assert f"sudo -- bash {root}/scripts/rollback.sh 1a2b3c4 --only web" in calls(log)


def test_stops_when_sudo_fails_and_touches_nothing(env, tmp_path):
    root, environment, log = env
    sudo = tmp_path / "bin" / "sudo"
    sudo.write_text('#!/bin/bash\necho "sudo: 3 incorrect password attempts" >&2\nexit 1\n')
    sudo.chmod(sudo.stat().st_mode | stat.S_IEXEC)
    result = run(root, environment, "deploy_all.sh", STUB_UID=1000)
    assert result.returncode != 0
    assert not any("docker" in line or "git" in line for line in calls(log))
    assert not (root / ".deployed").exists()


def last_line(result):
    return result.stdout.strip().splitlines()[-1]


def test_deploy_all_ends_with_the_web_and_proxy_versions(env):
    root, environment, log = env
    result = run(root, environment, "deploy_all.sh")
    assert result.returncode == 0, result.stderr + result.stdout
    assert last_line(result) == "[deploy] versions: web 0.2.5 (abc1234), proxy 0.2.5 (abc1234)"


@pytest.mark.parametrize("script, service", [("deploy_web.sh", "web"), ("deploy_proxy.sh", "proxy")])
def test_single_service_deploys_end_with_that_version(env, script, service):
    root, environment, log = env
    result = run(root, environment, script)
    assert result.returncode == 0, result.stderr + result.stdout
    assert last_line(result) == f"[deploy] versions: {service} 0.2.5 (abc1234)"


def test_a_failed_deploy_still_reports_what_is_running(env):
    root, environment, log = env
    result = run(root, environment, "deploy_web.sh", STUB_BUILD_FAILS=1)
    assert result.returncode == 1
    assert last_line(result) == "[deploy] versions: web 0.2.5 (abc1234)"


def test_versions_line_handles_a_stopped_container_and_a_dev_build(env):
    root, environment, log = env
    result = run(root, environment, "deploy_all.sh", STUB_VERSION="0.2.5 dev", STUB_NOT_RUNNING="weather-station-proxy")
    assert last_line(result) == "[deploy] versions: web 0.2.5, proxy not running"


def test_rollback_ends_with_the_versions(env):
    root, environment, log = env
    history(root, "web", "aaa1111", "bbb2222")
    result = run(root, environment, "rollback.sh", "--only", "web", STUB_VERSION="0.2.4 aaa1111")
    assert result.returncode == 0, result.stderr + result.stdout
    assert last_line(result) == "[deploy] versions: web 0.2.4 (aaa1111)"
