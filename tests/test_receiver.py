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
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

from conftest import SAMPLE_QUERY, UPLOAD_PATH, wait_for
from receiver.app import create_app
from weather_common import db


def upload(client, query=SAMPLE_QUERY):
    return client.get(f"{UPLOAD_PATH}?{query}")


def minutes_ago(n):
    """A dateutc n minutes in the past, so readings sent in one burst do not share a timestamp."""
    return time.strftime("%Y-%m-%d+%H:%M:%S", time.gmtime(time.time() - 60 * n))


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
    monkeypatch.setattr("receiver.service.db.ingest_live", lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("disk gone")))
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
            upload(client, f"ID=KTEST1&tempf={40 + i}&dateutc={minutes_ago(8 - i)}")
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
        upload(client, f"ID=KTEST1&tempf=1&dateutc={minutes_ago(2)}")
        assert client.get("/health/proxy/KTEST1").status_code == 200  # not failing until the window is used up
        assert wait_for(lambda: client.get("/health/proxy/KTEST1").status_code == 503)
        body = client.get("/health/proxy/KTEST1").text
        assert "KTEST1" in body and "HTTP 500" in body
        assert wait_for(lambda: db.pending_wu(db.connect(cfg.db_path)) == [])  # dropped, queue moves on
        assert client.get("/health").status_code == 503

        wu.mode = "ok"
        upload(client, f"ID=KTEST1&tempf=2&dateutc={minutes_ago(1)}")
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
    real = db.ingest_live
    broken = {"on": True}

    def flaky(*args, **kwargs):
        if broken["on"]:
            raise sqlite3.OperationalError("disk gone")
        return real(*args, **kwargs)

    monkeypatch.setattr("receiver.service.db.ingest_live", flaky)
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
        assert r.status_code == 400 and r.text == "bad request: missing or invalid station ID\n"
        assert client.get("/nope").status_code == 404
        time.sleep(0.2)
    assert readings(cfg) == [] and wu.requests == []


def test_a_head_request_is_not_an_upload(cfg, wu):
    with TestClient(create_app(cfg)) as client:
        r = client.head(f"{UPLOAD_PATH}?{SAMPLE_QUERY}")
        assert r.status_code == 405 and r.headers["allow"] == "GET"
        other = client.post(UPLOAD_PATH)
        assert other.status_code == 405 and "GET" in other.headers["allow"]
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
    no_skew_limit = type(cfg)(**{**cfg.__dict__, "max_clock_skew_s": 1e12})
    with TestClient(create_app(no_skew_limit)) as client:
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
        assert upload(client, "ID=KTEST2&tempf=7&dateutc=now").text == "success\n"
        assert wait_for(lambda: any(r["tempf"] == 7.0 for r in readings(cfg)))
        assert client.get("/health/db").status_code == 200


def test_a_station_id_cannot_smuggle_anything(cfg, wu):
    with TestClient(create_app(cfg)) as client:
        for bad in ("ID=../../etc&tempf=1", "ID=a%20b&tempf=1", "ID=" + "A" * 33 + "&tempf=1", "ID=&tempf=1"):
            assert upload(client, bad).status_code == 400
    assert readings(cfg) == [] and wu.requests == []

def test_the_ack_does_not_wait_for_a_locked_database(cfg, wu):
    with TestClient(create_app(cfg)) as client:
        blocker = sqlite3.connect(cfg.db_path, isolation_level=None)
        blocker.execute("BEGIN IMMEDIATE")  # holds the write lock
        try:
            started = time.monotonic()
            assert upload(client).text == "success\n"
            assert time.monotonic() - started < 0.5  # the busy timeout is 5 s
        finally:
            blocker.execute("ROLLBACK")
            blocker.close()
        assert wait_for(lambda: len(wu.requests) == 1)
        assert wait_for(lambda: len(readings(cfg)) == 1)


def test_an_unsaved_forward_that_is_delivered_first_leaves_no_row_behind(cfg, wu):
    with TestClient(create_app(cfg)) as client:
        for i in range(5):
            upload(client, f"ID=KTEST1&tempf={i}&dateutc=now")
        assert wait_for(lambda: len(wu.requests) == 5)
    assert wait_for(lambda: db.pending_wu(db.connect(cfg.db_path)) == [])


def test_a_reading_that_can_never_be_stored_goes_straight_to_the_fallback_file(cfg, wu, monkeypatch):
    real = db.ingest_live

    def picky(conn, upload_, received_at, *args, **kwargs):
        if upload_.values["tempf"] == 99.0:
            raise sqlite3.IntegrityError("constraint failed")
        return real(conn, upload_, received_at, *args, **kwargs)

    monkeypatch.setattr("receiver.service.db.ingest_live", picky)
    with TestClient(create_app(cfg)) as client:
        started = time.monotonic()
        upload(client, "ID=KTEST1&tempf=99&dateutc=now")
        assert wait_for(lambda: cfg.fallback_path.exists())
        assert time.monotonic() - started < cfg.retry_window_s  # no retries
        upload(client, "ID=KTEST1&tempf=5&dateutc=now")
        assert wait_for(lambda: len(readings(cfg)) == 1)  # the queue is not blocked
        assert client.get("/health/db").status_code == 200  # the database itself is fine


def test_transient_errors_are_the_busy_and_io_kind():
    from receiver.service import is_transient

    assert is_transient(sqlite3.OperationalError("database is locked"))
    assert is_transient(OSError("disk"))
    assert not is_transient(sqlite3.IntegrityError("x"))
    assert not is_transient(ValueError("x"))


def test_old_forwards_are_dropped_on_restart_and_recent_ones_are_kept(cfg, wu, caplog):
    wu.mode = "fail"
    long_window = type(cfg)(**{**cfg.__dict__, "retry_window_s": 60.0})
    conn = db.connect(cfg.db_path)
    db.init_db(conn)
    now = time.time()
    db.enqueue_wu(conn, "KTEST1", now - 3600, UPLOAD_PATH, "ID=KTEST1&tempf=1&dateutc=now")
    db.enqueue_wu(conn, "KTEST1", now - 5, UPLOAD_PATH, "ID=KTEST1&tempf=2&dateutc=now")
    conn.close()
    with caplog.at_level(logging.ERROR):
        with TestClient(create_app(long_window)):
            assert wait_for(lambda: len(wu.requests) >= 1)
            assert all("tempf=2" in r for r in wu.requests)  # the hour-old one was never sent
            rows = db.pending_wu(db.connect(cfg.db_path))
            assert [r["raw_query"] for r in rows] == ["ID=KTEST1&tempf=2&dateutc=now"]
    assert "dropping a forward for KTEST1" in caplog.text


def test_shutdown_keeps_the_reading_being_written_and_saves_the_rest(cfg, wu, monkeypatch):
    real = db.ingest_live

    def slow(*args, **kwargs):
        time.sleep(0.5)
        return real(*args, **kwargs)

    monkeypatch.setattr("receiver.service.db.ingest_live", slow)
    short = type(cfg)(**{**cfg.__dict__, "drain_timeout_s": 0.2})
    with TestClient(create_app(short)) as client:
        for i in range(4):
            upload(client, f"ID=KTEST1&tempf={i}&dateutc=now")
        time.sleep(0.1)  # the first one is now being written
    stored = len(readings(cfg))
    saved = len(cfg.fallback_path.read_text().splitlines()) if cfg.fallback_path.exists() else 0
    assert stored >= 1 and stored + saved == 4


def test_a_failed_snapshot_is_retried_and_reported(cfg, wu, monkeypatch):
    real = db.snapshot
    calls = {"fail": True}

    def flaky(*args, **kwargs):
        if calls["fail"]:
            raise OSError("no space left")
        return real(*args, **kwargs)

    monkeypatch.setattr("receiver.service.db.snapshot", flaky)
    with TestClient(create_app(cfg)) as client:
        receiver = client.app.state.receiver
        assert receiver.run_maintenance("20261207") is False
        r = client.get("/health/snapshot")
        assert r.status_code == 503 and "no space left" in r.text
        assert client.get("/health").status_code == 503
        calls["fail"] = False
        assert receiver.run_maintenance("20261207") is True
        assert client.get("/health/snapshot").status_code == 200
        assert client.get("/health").json()["snapshot"]["ok"] is True


def test_an_old_snapshot_fails_the_health_check(cfg, wu):
    with TestClient(create_app(cfg)) as client:
        state = client.app.state.receiver.state
        assert client.get("/health/snapshot").status_code == 200  # none yet, service just started
        state.snapshot.last_ok_at = time.time() - 40 * 3600
        r = client.get("/health/snapshot")
        assert r.status_code == 503 and "old" in r.text
        state.snapshot_ok()
        assert client.get("/health/snapshot").status_code == 200


def test_the_newest_snapshot_on_disk_is_remembered_across_a_restart(cfg, wu):
    cfg.backup_dir.mkdir(parents=True)
    (cfg.backup_dir / "weather-20261201.sqlite3").write_bytes(b"x")
    with TestClient(create_app(cfg)) as client:
        assert client.app.state.receiver.state.snapshot.last_ok_at is not None


def test_a_wrong_dateutc_is_ignored_and_the_arrival_time_is_stored(cfg, wu):
    with TestClient(create_app(cfg)) as client:
        before = time.time()
        upload(client, "ID=KTEST1&tempf=1&dateutc=2020-01-01+00:00:00")
        time.sleep(1.1)  # an upload no newer than the minute's row is ignored, so keep them a second apart
        upload(client, "ID=KTEST1&tempf=2&dateutc=2999-01-01+00:00:00")
        time.sleep(1.1)
        upload(client, "ID=KTEST1&tempf=3&dateutc=now")
        # All three arrived within seconds, so they share a minute row (two if a minute ended between).
        assert wait_for(lambda: sum(r["samples"] for r in readings(cfg)) == 3)
        assert wait_for(lambda: len(wu.requests) == 3)
    assert all(before - 1 <= r["ts"] <= time.time() + 1 for r in readings(cfg))
    assert "dateutc=2020-01-01" in wu.requests[0]  # what is forwarded is still unmodified


def test_a_recent_dateutc_is_kept(cfg, wu):
    stamp = time.strftime("%Y-%m-%d+%H:%M:%S", time.gmtime(time.time() - 300))
    with TestClient(create_app(cfg)) as client:
        upload(client, f"ID=KTEST1&tempf=1&dateutc={stamp}")
        assert wait_for(lambda: len(readings(cfg)) == 1)
    assert abs(readings(cfg)[0]["ts"] - (time.time() - 300)) < 5


def test_a_dateutc_an_hour_off_is_replaced_by_the_arrival_time(cfg, wu):
    stamp = time.strftime("%Y-%m-%d+%H:%M:%S", time.gmtime(time.time() - 3600))
    with TestClient(create_app(cfg)) as client:
        upload(client, f"ID=KTEST1&tempf=1&dateutc={stamp}")
        assert wait_for(lambda: len(readings(cfg)) == 1)
    assert abs(readings(cfg)[0]["ts"] - time.time()) < 5


def test_only_allowed_stations_are_accepted_when_the_list_is_set(cfg, wu):
    locked = type(cfg)(**{**cfg.__dict__, "allowed_stations": ("KTEST1",)})
    with TestClient(create_app(locked)) as client:
        assert upload(client).status_code == 200
        r = upload(client, "ID=OTHER1&tempf=1&dateutc=now")
        assert r.status_code == 403 and "allowed_stations" in r.text
        assert wait_for(lambda: len(readings(cfg)) == 1)
        assert client.get("/health/console/OTHER1").status_code == 404
    assert len(wu.requests) == 1


def test_the_number_of_stations_is_capped(cfg, wu):
    capped = type(cfg)(**{**cfg.__dict__, "max_stations": 2})
    with TestClient(create_app(capped)) as client:
        assert upload(client, "ID=A1&tempf=1&dateutc=now").status_code == 200
        assert upload(client, "ID=B1&tempf=1&dateutc=now").status_code == 200
        assert upload(client, "ID=C1&tempf=1&dateutc=now").status_code == 403
        assert upload(client, f"ID=A1&tempf=2&dateutc={minutes_ago(1)}").status_code == 200  # known stations still work
        assert wait_for(lambda: len(readings(cfg)) == 3)


def test_idle_forwarding_workers_stop_and_restart_on_demand(cfg, wu):
    quick = type(cfg)(**{**cfg.__dict__, "wu_idle_timeout_s": 0.3})
    with TestClient(create_app(quick)) as client:
        receiver = client.app.state.receiver
        upload(client)
        assert wait_for(lambda: len(wu.requests) == 1)
        assert wait_for(lambda: receiver._wu_threads == {}, timeout=5)
        upload(client)
        assert wait_for(lambda: len(wu.requests) == 2)


# ---- uploads more often than once a minute ----------------------------------------------


def throttled(cfg, interval=60.0):
    return type(cfg)(**{**cfg.__dict__, "wu_min_interval_s": interval})


def test_weather_underground_gets_at_most_one_upload_a_minute(cfg, wu):
    cfg2 = throttled(cfg)
    with TestClient(create_app(cfg2)) as client:
        for i in range(4):
            upload(client, f"ID=KTEST1&tempf={50 + i}&dateutc=now")
            time.sleep(1.05)  # one per second, so each is newer than the minute's row
        assert wait_for(lambda: sum(r["samples"] for r in readings(cfg2)) == 4)
        time.sleep(0.3)
        # Only the first was forwarded, unchanged; all four were stored.
        assert wu.requests == [f"{UPLOAD_PATH}?ID=KTEST1&tempf=50&dateutc=now"]
        assert db.pending_wu(db.connect(cfg2.db_path)) == []
        assert client.get("/health/proxy/KTEST1").status_code == 200


def test_the_next_upload_after_the_interval_is_forwarded(cfg, wu):
    cfg2 = throttled(cfg, 0.5)
    with TestClient(create_app(cfg2)) as client:
        upload(client, "ID=KTEST1&tempf=1&dateutc=now")
        upload(client, "ID=KTEST1&tempf=2&dateutc=now")  # too soon: stored, not forwarded
        time.sleep(0.6)
        upload(client, "ID=KTEST1&tempf=3&dateutc=now")
        assert wait_for(lambda: len(wu.requests) == 2)
        time.sleep(0.2)
    assert [q.split("tempf=")[1].split("&")[0] for q in wu.requests] == ["1", "3"]


def test_the_limit_is_per_station(cfg, wu):
    cfg2 = throttled(cfg)
    with TestClient(create_app(cfg2)) as client:
        upload(client, "ID=KTEST1&tempf=1&dateutc=now")
        upload(client, "ID=KTEST2&tempf=2&dateutc=now")
        upload(client, "ID=KTEST1&tempf=3&dateutc=now")
        assert wait_for(lambda: len(wu.requests) == 2)
        time.sleep(0.2)
    assert sorted(q.split("ID=")[1].split("&")[0] for q in wu.requests) == ["KTEST1", "KTEST2"]


def test_an_idle_receiver_closes_finished_minutes(cfg, wu, monkeypatch):
    monkeypatch.setattr("receiver.service.CLOSE_EVERY_S", 0.1)
    with TestClient(create_app(cfg)) as client:
        upload(client, f"ID=KTEST1&tempf=50&dateutc={minutes_ago(3)}")

        def closed():
            conn = db.connect(cfg.db_path, read_only=True)
            try:
                return conn.execute("SELECT SUM(n) FROM hourly WHERE station_id = 'KTEST1'").fetchone()[0] == 1
            finally:
                conn.close()

        assert wait_for(closed)
    assert readings(cfg)[0]["hourly_done"] == 1


# ---- station keys, worker robustness, error text (review 2026-12-14: M1, M2, M3, L9)


def with_keys(cfg, **keys):
    return type(cfg)(**{**cfg.__dict__, "station_keys": tuple(keys.items())})


def test_a_station_with_a_key_must_send_it(cfg, wu, caplog):
    keyed = with_keys(cfg, KTEST1="secretpw")
    with caplog.at_level(logging.WARNING), TestClient(create_app(keyed)) as client:
        assert upload(client).status_code == 200  # SAMPLE_QUERY carries PASSWORD=secretpw
        for query in ("ID=KTEST1&PASSWORD=wrong&tempf=999&dateutc=now",
                      "ID=KTEST1&tempf=999&dateutc=now",
                      "ID=ktest1&PASSWORD=wrong&tempf=999&dateutc=now"):
            r = upload(client, query)
            assert r.status_code == 403 and "station key" in r.text
        assert wait_for(lambda: len(readings(cfg)) == 1 and len(wu.requests) == 1)
        time.sleep(0.3)
    assert [r["tempf"] for r in readings(cfg)] == [51.8]  # the forged readings were neither stored
    assert len(wu.requests) == 1  # nor forwarded
    refusals = [r for r in caplog.records if "refusing uploads from KTEST1" in r.getMessage()]
    assert len(refusals) == 1  # logged once, not on every upload
    assert not any("PASSWORD=" in r.getMessage() or "secretpw" in r.getMessage() for r in caplog.records)


def test_stations_without_a_key_are_accepted_as_before(cfg, wu):
    keyed = with_keys(cfg, OTHER1="k")
    with TestClient(create_app(keyed)) as client:
        assert upload(client).status_code == 200
        assert wait_for(lambda: len(readings(cfg)) == 1)


def test_station_ids_are_upper_cased(cfg, wu):
    with TestClient(create_app(cfg)) as client:
        upload(client, f"ID=ktest1&tempf=1&dateutc={minutes_ago(2)}")
        upload(client, f"ID=KTEST1&tempf=2&dateutc={minutes_ago(1)}")
        assert wait_for(lambda: len(readings(cfg)) == 2)
    assert {r["station_id"] for r in readings(cfg)} == {"KTEST1"}


def test_a_forwarding_worker_survives_an_unexpected_error(cfg, wu, monkeypatch):
    from receiver import service

    real = service.send_to_wu
    calls = {"n": 0}

    def flaky(cfg_, path, raw_query):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        return real(cfg_, path, raw_query)

    monkeypatch.setattr(service, "send_to_wu", flaky)
    with TestClient(create_app(cfg)) as client:
        upload(client, f"ID=KTEST1&tempf=1&dateutc={minutes_ago(2)}")
        # The failure shows on the health check instead of vanishing with the thread.
        assert wait_for(lambda: client.get("/health/proxy/KTEST1").status_code == 503)
        assert "internal error: RuntimeError" in client.get("/health/proxy/KTEST1").text
        upload(client, f"ID=KTEST1&tempf=2&dateutc={minutes_ago(1)}")
        assert wait_for(lambda: len(wu.requests) == 1)  # the same worker carried on
        assert wait_for(lambda: client.get("/health/proxy/KTEST1").status_code == 200)
        conn = db.connect(cfg.db_path, read_only=True)
        try:  # the dropped forward's saved row was removed too
            assert wait_for(lambda: conn.execute("SELECT COUNT(*) FROM wu_queue").fetchone()[0] == 0)
        finally:
            conn.close()


@pytest.mark.parametrize("query", ["ID=K1&PASSWORD=secretpw&x=\xe9", "ID=K1&PASSWORD=secretpw&x=a b", "ID=K1&PASSWORD=secretpw&x=\x01"])
def test_forward_errors_never_raise_or_quote_the_request(cfg, query):
    from receiver.forward import send_to_wu

    ok, detail = send_to_wu(cfg, UPLOAD_PATH, query.encode().decode("unicode_escape"))
    assert not ok and "secretpw" not in detail and "PASSWORD" not in detail


def test_the_proxy_check_fails_after_a_minute_of_failures_not_at_the_drop(cfg, wu):
    # The retry window is long; the alert comes after proxy_fail_after_s while it is still retried.
    slow = type(cfg)(**{**cfg.__dict__, "retry_window_s": 30.0, "proxy_fail_after_s": 0.3})
    wu.mode = "fail"
    with TestClient(create_app(slow)) as client:
        upload(client, f"ID=KTEST1&tempf=1&dateutc={minutes_ago(1)}")
        assert client.get("/health/proxy/KTEST1").status_code == 200
        assert wait_for(lambda: client.get("/health/proxy/KTEST1").status_code == 503, timeout=3)
        assert db.pending_wu(db.connect(cfg.db_path)) != []  # not dropped: still being retried
        wu.mode = "ok"
        assert wait_for(lambda: client.get("/health/proxy/KTEST1").status_code == 200)  # recovers on success
