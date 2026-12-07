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

"""Start the receiver the way the container does and talk to it over a real socket."""

import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from conftest import SAMPLE_QUERY, UPLOAD_PATH, wait_for

REPO = Path(__file__).resolve().parent.parent


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_receiver_process_serves_uploads_and_keeps_the_password_out_of_its_output(tmp_path, wu):
    port = free_port()
    config = tmp_path / "config.toml"
    config.write_text(
        f'[receiver]\nhost = "127.0.0.1"\nport = {port}\nwu_host = "127.0.0.1"\nwu_port = {wu.port}\n'
    )
    data = tmp_path / "data"
    env = {
        **os.environ,
        "WS_CONFIG": str(config),
        "WS_DATA_DIR": str(data),
        "PYTHONPATH": os.pathsep.join(str(REPO / p) for p in ("common", "proxy")),
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "receiver"], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    try:
        def up():
            try:
                return urllib.request.urlopen(f"http://127.0.0.1:{port}/health-proxy", timeout=1).status == 200
            except OSError:
                return False

        assert wait_for(up, timeout=15)
        reply = urllib.request.urlopen(f"http://127.0.0.1:{port}{UPLOAD_PATH}?{SAMPLE_QUERY}", timeout=5)
        assert reply.read() == b"success\n"
        assert wait_for(lambda: len(wu.requests) == 1)
        assert urllib.request.urlopen(f"http://127.0.0.1:{port}/health/db", timeout=5).status == 200
    finally:
        proc.send_signal(signal.SIGTERM)
        output, _ = proc.communicate(timeout=20)

    # Uvicorn shuts down cleanly on SIGTERM, then re-raises the signal for the exit status.
    assert proc.returncode in (0, -signal.SIGTERM)
    assert "secretpw" not in output  # uvicorn's access log is off
    log_file = data / "logs" / "receiver.log"
    assert "receiver stopping" in log_file.read_text()  # the lifespan shutdown ran
    assert "registered new station KTEST1" in log_file.read_text()
    assert "secretpw" not in log_file.read_text()
