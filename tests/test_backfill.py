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

import json
import threading
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

import pytest

from weather_common import backfill, db
from weather_common.parse import parse_upload

ZONE = ZoneInfo("America/New_York")
STATION = "KTEST1"


def obs(day: date, hour: int, minute: int, temp=60.0, precip=0.0, **extra):
    ts = int(datetime(day.year, day.month, day.day, hour, minute, tzinfo=ZONE).timestamp())
    item = {
        "stationID": STATION, "epoch": ts, "qcStatus": 1, "humidityAvg": 70, "winddirAvg": 200,
        "solarRadiationHigh": 120.0, "uvHigh": 2.0,
        "imperial": {"tempAvg": temp, "dewptAvg": 50.0, "windspeedAvg": 4.0, "windgustHigh": 9.0,
                     "windchillAvg": temp, "pressureMax": 30.0, "pressureMin": 29.98,
                     "precipRate": 0.0, "precipTotal": precip},
    }
    item.update(extra)
    return item


class FakeClient:
    def __init__(self, days: dict[str, backfill.DayResult]):
        self.days, self.calls = days, []

    def fetch_day(self, station, day):
        self.calls.append(day.isoformat())
        return self.days.get(day.isoformat(), backfill.DayResult("empty"))


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "w.sqlite3")
    db.init_db(c)
    return c


def ok(day, *items):
    return backfill.DayResult("ok", list(items))


def load(conn, client, newest, oldest, **kw):
    return backfill.run(conn, client, STATION, ZONE, newest, oldest, delay=0, sleep=lambda s: None, **kw)


def test_observation_mapping():
    d = date(2025, 6, 1)
    ts, values, daily = backfill.observation_values(obs(d, 12, 5, temp=71.5, precip=0.2))
    assert values["tempf"] == 71.5 and values["humidity"] == 70 and values["windgustmph"] == 9.0
    assert values["baromin"] == 29.99 and values["uv"] == 2.0 and daily == 0.2
    assert not any("indoor" in k for k in values)


def test_unusable_observations_are_dropped():
    d = date(2025, 6, 1)
    assert backfill.observation_values(obs(d, 1, 0, qcStatus=-1)) is None
    assert backfill.observation_values({"imperial": {}}) is None
    old = obs(d, 1, 0)
    old["epoch"] *= 1000  # old records hold milliseconds
    assert backfill.observation_values(old)[0] == obs(d, 1, 0)["epoch"]


def test_loads_days_newest_first_with_hourly_summaries_and_rain(conn):
    d1, d2 = date(2025, 6, 2), date(2025, 6, 1)
    client = FakeClient({
        d1.isoformat(): ok(d1, obs(d1, 0, 5, precip=0.1), obs(d1, 0, 10, precip=0.3), obs(d1, 1, 0, precip=0.3)),
        d2.isoformat(): ok(d2, obs(d2, 23, 55, temp=80.0, precip=1.0)),
    })
    summary = load(conn, client, d1, d2)
    assert client.calls == ["2025-06-02", "2025-06-01"]
    assert summary["loaded"] == 2 and summary["readings"] == 4 and summary["stopped"] == "finished"
    first_day = conn.execute("SELECT rain_delta_in FROM readings WHERE source='wu-history' AND ts >= ? ORDER BY ts", (obs(d1, 0, 0)["epoch"],)).fetchall()
    assert [round(r[0], 3) for r in first_day] == [0.1, 0.2, 0.0]  # counter restarts at midnight
    assert conn.execute("SELECT SUM(rain_in) FROM hourly").fetchone()[0] == pytest.approx(1.3)
    assert conn.execute("SELECT source FROM readings").fetchone()[0] == "wu-history"
    assert conn.execute("SELECT COUNT(*) FROM stations WHERE id=?", (STATION,)).fetchone()[0] == 1


def test_rerun_skips_loaded_days_and_never_double_counts(conn):
    d = date(2025, 6, 1)
    client = FakeClient({d.isoformat(): ok(d, obs(d, 3, 0, temp=50.0), obs(d, 3, 5, temp=52.0))})
    load(conn, client, d, d)
    again = load(conn, client, d, d)
    assert again["skipped"] == 1 and len(client.calls) == 1
    # Force the day to be loaded again, as after a crash: the hour must still count twice, not four times.
    with conn:
        conn.execute("DELETE FROM backfill_days")
    load(conn, client, d, d)
    assert conn.execute("SELECT n FROM hourly").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0] == 2


def test_history_stops_at_the_first_live_reading(conn):
    d = date(2025, 6, 1)
    live = parse_upload(f"ID={STATION}&PASSWORD=x&tempf=70&humidity=50&baromin=30&dateutc=now", obs(d, 12, 0)["epoch"])
    db.ingest_reading(conn, live, live.ts)
    client = FakeClient({d.isoformat(): ok(d, obs(d, 10, 0), obs(d, 12, 0), obs(d, 13, 0))})
    load(conn, client, d + timedelta(days=1), d)
    sources = [tuple(r) for r in conn.execute("SELECT source, ts FROM readings ORDER BY ts")]
    assert [s for s, _ in sources] == ["wu-history", "live"]  # 12:00 and later come from the receiver only
    assert conn.execute("SELECT SUM(n) FROM hourly").fetchone()[0] == 2


def test_rate_limit_waits_then_retries_the_same_day(conn):
    d = date(2025, 6, 1)
    responses = [backfill.DayResult("rate_limited"), ok(d, obs(d, 5, 0))]

    class Client:
        calls = 0

        def fetch_day(self, station, day):
            self.calls += 1
            return responses.pop(0)

    waits = []
    client = Client()
    summary = backfill.run(conn, client, STATION, ZONE, d, d, delay=0, sleep=waits.append)
    assert client.calls == 2 and summary["loaded"] == 1 and 900 in waits


def test_persistent_rate_limit_stops_the_run_but_keeps_progress(conn):
    d1, d2 = date(2025, 6, 2), date(2025, 6, 1)

    class Client:
        def fetch_day(self, station, day):
            return ok(day, obs(day, 5, 0)) if day == d1 else backfill.DayResult("rate_limited")

    summary = backfill.run(conn, Client(), STATION, ZONE, d1, d2, delay=0, sleep=lambda s: None)
    assert "rate limit" in summary["stopped"] and summary["loaded"] == 1
    assert list(db.backfill_days(conn, STATION, "wu-history")) == ["2025-06-02"]


def test_bad_key_stops_at_once(conn):
    client = FakeClient({"2025-06-02": backfill.DayResult("auth", message="HTTP 401")})
    summary = load(conn, client, date(2025, 6, 2), date(2025, 5, 1))
    assert summary["stopped"] == "HTTP 401" and len(client.calls) == 1


def test_request_limit_and_empty_streak_stops(conn):
    summary = load(conn, FakeClient({}), date(2025, 6, 30), date(2025, 1, 1), stop_after_empty=5)
    assert "empty days" in summary["stopped"]
    again = load(conn, FakeClient({}), date(2025, 6, 30), date(2025, 1, 1), max_requests=2, stop_after_empty=500)
    assert "request limit" in again["stopped"] and again["requests"] == 2


def test_latest_days_with_no_data_are_asked_for_again_later(conn):
    d = date(2025, 6, 1)
    load(conn, FakeClient({}), d, d)
    assert db.backfill_days(conn, STATION, "wu-history") == {}


def test_failed_days_are_reported_and_not_recorded(conn):
    d1, d2 = date(2025, 6, 2), date(2025, 6, 1)
    client = FakeClient({d1.isoformat(): backfill.DayResult("error", message="HTTP 500"), d2.isoformat(): ok(d2, obs(d2, 1, 0))})
    summary = load(conn, client, d1, d2)
    assert summary["failed"] == ["2025-06-02"] and summary["loaded"] == 1


def test_observations_from_other_days_are_ignored(conn):
    d, other = date(2025, 6, 1), date(2025, 6, 2)
    rows = backfill.day_rows([obs(d, 5, 0), obs(other, 5, 0), obs(d, 5, 0)], *backfill.day_span(ZONE, d), None)
    assert len(rows) == 1


class _Api(BaseHTTPRequestHandler):
    seen: list[str] = []
    mode = "ok"

    def do_GET(self):  # noqa: N802
        _Api.seen.append(self.path)
        if _Api.mode == "429":
            self.send_response(429)
            self.send_header("Retry-After", "7")
            body = b""
        elif _Api.mode == "401":
            self.send_response(401)
            body = b"{}"
        elif _Api.mode == "204":
            self.send_response(204)
            body = b""
        elif _Api.mode == "errors":
            self.send_response(200)
            body = json.dumps({"errors": [{"error": {"message": "bad"}}]}).encode()
        else:
            self.send_response(200)
            body = json.dumps({"observations": [obs(date(2025, 6, 1), 1, 0)]}).encode()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture
def api():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Api)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    _Api.seen.clear()
    yield server
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize(
    "mode,status", [("ok", "ok"), ("429", "rate_limited"), ("401", "auth"), ("204", "empty"), ("errors", "error")]
)
def test_http_client_handles_each_reply(api, mode, status):
    _Api.mode = mode
    client = backfill.WuClient("sekrit", f"http://127.0.0.1:{api.server_address[1]}")
    result = client.fetch_day(STATION, date(2025, 6, 1))
    assert result.status == status
    if mode == "429":
        assert result.retry_after == 7
    query = _Api.seen[0]
    assert "stationId=KTEST1" in query and "date=20250601" in query and "units=e" in query
    assert "numericPrecision=decimal" in query and "apiKey=sekrit" in query


def test_key_is_masked_when_the_url_is_shown():
    client = backfill.WuClient("sekrit")
    assert "sekrit" not in client.url(STATION, date(2025, 6, 1), mask=True)


def test_a_second_backfill_run_is_refused_while_one_is_running(tmp_path, monkeypatch):
    import fcntl

    from weather_common import backfill

    cfg = tmp_path / "config.toml"
    cfg.write_text(f'data_dir = "{tmp_path}"\n')
    monkeypatch.setenv("WU_API_KEY", "k")
    holder = open(tmp_path / "backfill.lock", "w")
    fcntl.flock(holder, fcntl.LOCK_EX)
    with pytest.raises(SystemExit, match="another backfill is already running"):
        backfill.main(["--config", str(cfg), "run", "--station", "K1"])
    holder.close()
