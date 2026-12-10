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

import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from weather_common.config import Config

# An upload as the console sends it (password is a made-up value).
SAMPLE_QUERY = (
    "ID=KTEST1&PASSWORD=secretpw&tempf=51.8&humidity=99&dewptf=51.4&windchillf=51.8"
    "&winddir=131&windspeedmph=3.80&windgustmph=5.82&rainin=0.000&dailyrainin=0.000"
    "&weeklyrainin=0.000&monthlyrainin=0.280&yearlyrainin=0.831&totalrainin=0.831"
    "&solarradiation=6.48&UV=0&indoortempf=70.5&indoorhumidity=44&absbaromin=27.106"
    "&baromin=30.191&temp2f=67.3&humidity2=49&lowbatt=0&dateutc=now"
    "&softwaretype=AMBWeatherPro_V5.2.8&action=updateraw&realtime=1&rtfreq=5"
)
UPLOAD_PATH = "/weatherstation/updateweatherstation.php"


class FakeWu:
    """A stand-in for Weather Underground that records what it is sent."""

    def __init__(self) -> None:
        self.requests: list[str] = []
        self.mode = "ok"  # ok | fail | wrong-body
        self.fail_first = 0
        self._lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                with outer._lock:
                    outer.requests.append(self.path)
                    failing = outer.mode == "fail" or outer.fail_first > 0
                    if outer.fail_first > 0:
                        outer.fail_first -= 1
                body = b"INVALID PASSWORD\n" if outer.mode == "wrong-body" else b"success\n"
                self.send_response(500 if failing else 200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def wu():
    server = FakeWu()
    yield server
    server.close()


@pytest.fixture
def cfg(tmp_path, wu):
    return Config(
        data_dir=tmp_path,
        wu_host="127.0.0.1",
        wu_port=wu.port,
        attempt_timeout_s=1.0,
        retry_interval_s=0.05,
        retry_window_s=0.6,
        console_silence_s=300.0,
        drain_timeout_s=3.0,
        # Most tests send uploads in quick bursts and check that each is forwarded; the
        # once-a-minute limit has its own tests.
        wu_min_interval_s=0.0,
    )


def wait_for(condition, timeout=5.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(interval)
    return condition()
