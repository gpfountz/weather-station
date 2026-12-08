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

import logging
import time

import pytest
from fastapi.testclient import TestClient

from conftest import SAMPLE_QUERY, UPLOAD_PATH, wait_for
from receiver.app import create_app
from weather_common import db


def upload(client, query=SAMPLE_QUERY):
    return client.get(f"{UPLOAD_PATH}?{query}")


def readings(cfg):
    conn = db.connect(cfg.db_path, read_only=True)
    try:
        return conn.execute("SELECT * FROM readings ORDER BY id").fetchall()
    finally:
        conn.close()


def test_upload_gets_the_same_reply_weather_underground_gives(cfg, wu):
    with TestClient(create_app(cfg)) as client:
        r = upload(client)
    assert r.status_code == 200
    assert r.text == "success\n"
    assert r.headers["content-type"].startswith("text/plain")


def test_reading_is_stored_and_forwarded_unchanged(cfg, wu):
    with TestClient(create_app(cfg)) as client:
        upload(client)
        assert wait_for(lambda: len(readings(cfg)) == 1 and len(wu.requests) == 1)
    # The forward is byte for byte what the console sent, password included.
    assert wu.requests == [f"{UPLOAD_PATH}?{SAMPLE_QUERY}"]
    row = readings(cfg)[0]
    assert row["station_id"] == "KTEST1" and row["tempf"] == 51.8 and row["uv"] == 0.0
    assert row["indoortempf"] == 70.5 and row["temp2f"] == 67.3  # stored even though not shown
    assert "secretpw" not in row["raw_query"] and "PASSWORD=***" in row["raw_query"]


def test_the_console_is_acknowledged_at_once_even_when_both_workers_are_stuck(cfg, wu, monkeypatch):
    wu.mode = "fail"
    cfg2 = type(cfg)(**{**cfg.__dict__, "retry_window_s": 30.0})
    monkeypatch.setattr("receiver.service.db.ingest_reading", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk gone")))
    with TestClient(create_app(cfg2)) as client:
        started = time.monotonic()
        for _ in range(5):
            assert upload(client).text == "success\n"
        assert time.monotonic() - started < 1.0


def test_the_password_never_reaches_the_logs(cfg, wu, caplog):
    caplog.set_level(logging.DEBUG)
    wu.mode = "fail"
    with TestClient(create_app(cfg)) as client:
        upload(client)
        assert wait_for(lambda: len(readings(cfg)) == 1)
        assert wait_for(lambda: client.get("/health/proxy/KTEST1").status_code == 503)
    # The test client itself logs the URLs it requests, so leave its loggers out.
    ours = [r.getMessage() for r in caplog.records if not r.name.startswith("httpx")]
    assert ours and not any("secretpw" in m for m in ours)


def test_uploads_are_stored_and_forwarded_in_order(cfg, wu):
    with TestClient(create_app(cfg)) as client:
        for i in range(8):
            upload(client, f"ID=KTEST1&tempf={40 + i}&dateutc=now")
        assert wait_for(lambda: len(readings(cfg)) == 8 and len(wu.requests) == 8)
    assert [r["tempf"] for r in readings(cfg)] == [40 + i for i in range(8)]
    assert [q.split("tempf=")[1].split("&")[0] for q in wu.requests] == [str(40 + i) for i in range(8)]


def test_a_failed_forward_is_retried_until_it_succeeds(cfg, wu):
    wu.fail_first = 3
    with TestClient(create_app(cfg)) as client:
        upload(client)
        assert wait_for(lambda: len(wu.requests) == 4)
        assert wait_for(lambda: client.get("/health/proxy/KTEST1").status_code == 200)
        assert client.app.state.receiver.state.proxy["KTEST1"].last_result == "ok"
        assert db.pending_wu(db.connect(cfg.db_path)) == []


def test_a_wrong_body_counts_as_a_failure(cfg, wu):
    wu.mode = "wrong-body"
    with TestClient(create_app(cfg)) as client:
        upload(client)
        assert wait_for(lambda: client.get("/health/proxy/KTEST1").status_code == 503)
        assert "INVALID PASSWORD" in client.get("/health/proxy/KTEST1").text


def test_a_forward_is_dropped_after_the_window_and_the_proxy_recovers(cfg, wu):
    wu.mode = "fail"
    with TestClient(create_app(cfg)) as client:
        upload(client, "ID=KTEST1&tempf=1&dateutc=now")
        assert client.get("/health/proxy/KTEST1").status_code == 200  # not failing until the window is used up
        assert wait_for(lambda: client.get("/health/proxy/KTEST1").status_code == 503)
        body = client.get("/health/proxy/KTEST1").text
        assert "KTEST1" in body and "HTTP 500" in body
        assert wait_for(lambda: db.pending_wu(db.connect(cfg.db_path)) == [])  # dropped, queue moves on
        assert client.get("/health").status_code == 503

        wu.mode = "ok"
        upload(client, "ID=KTEST1&tempf=2&dateutc=now")
        assert wait_for(lambda: client.get("/health/proxy/KTEST1").status_code == 200)
        assert client.get("/health").status_code == 200
    assert len(readings(cfg)) == 2  # both are stored even though one was never forwarded


def test_failed_items_do_not_pile_up_during_an_outage(cfg, wu):
    # Each item's window is counted from when it arrived, so a backlog drains at once.
    wu.mode = "fail"
    with TestClient(create_app(cfg)) as client:
        for i in range(6):
            upload(client, f"ID=KTEST1&tempf={i}&dateutc=now")
        assert wait_for(lambda: db.pending_wu(db.connect(cfg.db_path)) == [], timeout=5)


def test_local_only_stations_are_stored_but_never_forwarded_or_checked(cfg, wu):
    with TestClient(create_app(cfg)) as client:
        upload(client, "ID=TEST&tempf=70&dateutc=now")
        assert wait_for(lambda: len(readings(cfg)) == 1)
        time.sleep(0.2)
        assert wu.requests == []
        assert client.get("/health/proxy/TEST").status_code == 200
        assert db.pending_wu(db.connect(cfg.db_path)) == []
        client.app.state.receiver.state.last_upload["TEST"] -= 10_000  # silent for hours
        assert client.get("/health/console/TEST").status_code == 503
        assert client.get("/health").status_code == 200  # but it never fails the overall check


def test_console_silence(cfg, wu):
    cfg = type(cfg)(**{**cfg.__dict__, "console_silence_s": 0.3})
    with TestClient(create_app(cfg)) as client:
        assert client.get("/health/console/KTEST1").status_code == 404
        upload(client)
        assert client.get("/health/console/KTEST1").status_code == 200
        assert wait_for(lambda: client.get("/health/console/KTEST1").status_code == 503)
        assert "no upload from KTEST1" in client.get("/health/console/KTEST1").text
        upload(client)
        assert client.get("/health/console/KTEST1").status_code == 200


def test_silence_is_remembered_across_a_restart(cfg, wu):
    with TestClient(create_app(cfg)) as client:
        upload(client)
        assert wait_for(lambda: len(readings(cfg)) == 1)
    with TestClient(create_app(cfg)) as client:  # restarted: still knows the station and when it last spoke
        assert client.get("/health/console/KTEST1").status_code == 200


def test_database_failure_goes_to_the_fallback_file_and_is_reported(cfg, wu, monkeypatch):
    real = db.ingest_reading
    broken = {"on": True}

    def flaky(*args, **kwargs):
        if broken["on"]:
            raise RuntimeError("disk gone")
        return real(*args, **kwargs)

    monkeypatch.setattr("receiver.service.db.ingest_reading", flaky)
    with TestClient(create_app(cfg)) as client:
        upload(client)
        assert wait_for(lambda: cfg.fallback_path.exists())
        assert wait_for(lambda: client.get("/health/db").status_code == 503)
        assert "disk gone" in client.get("/health/db").text
        assert "secretpw" not in cfg.fallback_path.read_text()
        assert len(wu.requests) >= 1  # forwarding is independent of the database

        broken["on"] = False
        upload(client, "ID=KTEST1&tempf=3&dateutc=now")
        assert wait_for(lambda: client.get("/health/db").status_code == 200)
    conn = db.connect(cfg.db_path)
    assert db.replay_fallback(conn, cfg.fallback_path) == 1
    assert sorted(r["tempf"] for r in conn.execute("SELECT tempf FROM readings")) == [3.0, 51.8]
    assert conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0] == 2


def test_unsent_forwards_survive_a_restart(cfg, wu):
    wu.mode = "fail"
    long_window = type(cfg)(**{**cfg.__dict__, "retry_window_s": 60.0})
    with TestClient(create_app(long_window)) as client:
        upload(client)
        assert wait_for(lambda: len(wu.requests) >= 1)
    # The container stopped while Weather Underground was unreachable.
    assert len(db.pending_wu(db.connect(cfg.db_path))) == 1

    wu.mode = "ok"
    before = len(wu.requests)
    with TestClient(create_app(long_window)) as client:
        assert wait_for(lambda: db.pending_wu(db.connect(cfg.db_path)) == [])
    assert len(wu.requests) > before
    assert wu.requests[-1] == f"{UPLOAD_PATH}?{SAMPLE_QUERY}"


def test_bad_requests_are_rejected_and_not_queued(cfg, wu):
    with TestClient(create_app(cfg)) as client:
        r = client.get(f"{UPLOAD_PATH}?tempf=50")
        assert r.status_code == 400
        assert client.get("/nope").status_code == 404
        time.sleep(0.2)
    assert readings(cfg) == [] and wu.requests == []


def test_overall_health_lists_each_station(cfg, wu):
    with TestClient(create_app(cfg)) as client:
        upload(client)
        upload(client, "ID=TEST&tempf=1&dateutc=now")
        assert wait_for(lambda: len(wu.requests) == 1)
        # The forward is recorded after the reply is read, so wait for that, not just the request.
        assert wait_for(lambda: client.get("/health").json()["stations"].get("KTEST1", {}).get("proxy", {}).get("last_result") == "ok")
        r = client.get("/health")
    body = r.json()
    assert r.status_code == 200 and body["status"] == "ok" and body["db"]["ok"]
    assert body["stations"]["TEST"]["local_only"] is True
    assert body["stations"]["KTEST1"]["proxy"]["last_result"] == "ok"
    assert body["stations"]["KTEST1"]["last_upload"] > 0


def test_nightly_maintenance_snapshots_and_clears_old_raw_text(cfg, wu):
    with TestClient(create_app(cfg)) as client:
        upload(client, "ID=KTEST1&tempf=1&dateutc=2020-01-01+00:00:00")
        assert wait_for(lambda: len(readings(cfg)) == 1)
        client.app.state.receiver.run_maintenance("20261207")
    assert (cfg.backup_dir / "weather-20261207.sqlite3").is_file()
    assert readings(cfg)[0]["raw_query"] is None and readings(cfg)[0]["tempf"] == 1.0


@pytest.mark.parametrize(
    "query",
    [
        "ID=KTEST1&tempf=" + "9" * 5000 + "&dateutc=now",  # a very long value
        "ID=KTEST1&tempf=%FF%FE&note=%00%01&dateutc=now",  # bytes that are not UTF-8, control characters
        "ID=KTEST1&tempf=abc&humidity=&winddir=nan&windspeedmph=inf&dateutc=garbage",  # junk values
        "ID=KTEST1&&&=&tempf=1&tempf=2&dateutc=now",  # odd structure, repeated keys
    ],
)
def test_hostile_or_malformed_uploads_never_break_the_receiver(cfg, wu, query):
    with TestClient(create_app(cfg)) as client:
        assert upload(client, query).status_code in (200, 400)
        # whatever happened, the receiver still takes a normal upload afterwards
        assert upload(client, "ID=KTEST1&tempf=7&dateutc=now").text == "success\n"
        assert wait_for(lambda: any(r["tempf"] == 7.0 for r in readings(cfg)))
        assert client.get("/health/db").status_code == 200


def test_a_station_id_cannot_smuggle_anything(cfg, wu):
    with TestClient(create_app(cfg)) as client:
        for bad in ("ID=../../etc&tempf=1", "ID=a%20b&tempf=1", "ID=" + "A" * 33 + "&tempf=1", "ID=&tempf=1"):
            assert upload(client, bad).status_code == 400
    assert readings(cfg) == [] and wu.requests == []
