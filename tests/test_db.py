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

import math
import sqlite3

import pytest

from weather_common import db
from weather_common.parse import parse_upload


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "w.sqlite3")
    db.init_db(c)
    return c


def put(conn, query, ts, source="live"):
    up = parse_upload(f"{query}&dateutc={ts}", ts)  # dateutc not a date -> arrival time
    return db.ingest_reading(conn, up, ts, source)


def test_new_station_is_registered_once(conn):
    assert put(conn, "ID=K1&tempf=50", 1_800_000_000) is True
    assert put(conn, "ID=K1&tempf=51", 1_800_000_060) is False
    row = conn.execute("SELECT * FROM stations").fetchone()
    assert (row["id"], row["display_name"]) == ("K1", "K1")
    assert row["first_seen"] == 1_800_000_000 and row["last_seen"] == 1_800_000_060


def test_hourly_summary_aggregates(conn):
    base = 1_800_000_000 - 1_800_000_000 % 3600
    put(conn, "ID=K1&tempf=50&humidity=90&windspeedmph=2&windgustmph=4", base + 10)
    put(conn, "ID=K1&tempf=60&humidity=80&windspeedmph=4&windgustmph=9", base + 70)
    put(conn, "ID=K1&tempf=55&windgustmph=6", base + 130)
    h = conn.execute("SELECT * FROM hourly").fetchone()
    assert h["hour_start"] == base and h["n"] == 3
    assert (h["temp_min"], h["temp_max"], h["temp_sum"], h["temp_n"]) == (50, 60, 165, 3)
    assert (h["humidity_min"], h["humidity_max"], h["humidity_n"]) == (80, 90, 2)
    assert h["wind_sum"] == 6 and h["wind_n"] == 2
    assert h["gust_max"] == 9
    assert h["baro_min"] is None and h["baro_n"] == 0


def test_a_new_hour_gets_its_own_row(conn):
    base = 1_800_000_000 - 1_800_000_000 % 3600
    put(conn, "ID=K1&tempf=50", base + 3599)
    put(conn, "ID=K1&tempf=51", base + 3600)
    assert conn.execute("SELECT COUNT(*) FROM hourly").fetchone()[0] == 2


def test_wind_direction_averages_as_a_vector(conn):
    base = 1_800_000_000 - 1_800_000_000 % 3600
    put(conn, "ID=K1&winddir=350", base + 1)
    put(conn, "ID=K1&winddir=10", base + 61)
    h = conn.execute("SELECT dir_sin, dir_cos, dir_n FROM hourly").fetchone()
    mean = math.degrees(math.atan2(h["dir_sin"], h["dir_cos"])) % 360
    assert h["dir_n"] == 2
    assert min(mean, 360 - mean) < 0.001  # north, not 180


def test_rain_comes_from_the_daily_counter_and_handles_the_midnight_reset(conn):
    base = 1_800_000_000 - 1_800_000_000 % 3600
    for i, daily in enumerate([0.10, 0.10, 0.25, 0.30, 0.00, 0.05]):  # 0.00 = midnight reset
        put(conn, f"ID=K1&dailyrainin={daily}", base + i * 60)
    deltas = [r[0] for r in conn.execute("SELECT rain_delta_in FROM readings ORDER BY ts")]
    assert deltas == [0.0, 0.0, 0.15, 0.05, 0.0, 0.05]
    assert conn.execute("SELECT rain_in FROM hourly").fetchone()[0] == pytest.approx(0.25)


def test_rebuild_matches_the_incremental_summaries(conn):
    base = 1_800_000_000 - 1_800_000_000 % 3600
    for i in range(130):
        put(conn, f"ID=K1&tempf={50 + i % 7}&winddir={i * 11 % 360}&windspeedmph={i % 5}&dailyrainin={i / 100}", base + i * 60)
        put(conn, f"ID=K2&tempf={40 + i % 3}", base + i * 60)

    def snapshot():
        return [tuple(r) for r in conn.execute("SELECT * FROM hourly ORDER BY station_id, hour_start")]

    before = snapshot()
    assert db.rebuild_hourly(conn) == 260
    after = snapshot()
    assert len(before) == len(after)
    for a, b in zip(before, after):
        assert a == pytest.approx(b)


def test_raw_text_is_cleared_after_three_years_but_values_stay(conn):
    now = 1_800_000_000
    put(conn, "ID=K1&PASSWORD=pw&tempf=50", now - int(3.1 * 365.25 * 86400))
    put(conn, "ID=K1&PASSWORD=pw&tempf=51", now - 86400)
    assert db.clear_old_raw(conn, now, 3.0) == 1
    rows = conn.execute("SELECT tempf, raw_query FROM readings ORDER BY ts").fetchall()
    assert rows[0]["tempf"] == 50 and rows[0]["raw_query"] is None
    assert rows[1]["raw_query"] is not None and "pw" not in rows[1]["raw_query"]


def test_snapshot_is_consistent_and_keeps_only_the_newest(conn, tmp_path):
    put(conn, "ID=K1&tempf=50", 1_800_000_000)
    for day in range(1, 11):
        path = db.snapshot(conn, tmp_path / "backups", f"202612{day:02d}", keep=7)
    names = sorted(p.name for p in (tmp_path / "backups").iterdir())
    assert names == [f"weather-202612{d:02d}.sqlite3" for d in range(4, 11)]
    copy = sqlite3.connect(path)
    assert copy.execute("SELECT tempf FROM readings").fetchone()[0] == 50


def test_fallback_file_round_trips_through_replay(conn, tmp_path):
    fallback = tmp_path / "fallback" / "db_failed.jsonl"
    up = parse_upload("ID=K1&PASSWORD=pw&tempf=52&dateutc=now", 1_800_000_000)
    db.write_fallback(fallback, up, 1_800_000_000)
    assert "pw" not in fallback.read_text()
    assert db.replay_fallback(conn, fallback) == 1
    row = conn.execute("SELECT tempf, source, ts FROM readings").fetchone()
    assert (row["tempf"], row["source"], row["ts"]) == (52, "replay", 1_800_000_000)
    assert not fallback.exists()
    assert db.replay_fallback(conn, fallback) == 0


def test_wu_queue_rows_survive_and_are_ordered(conn):
    a = db.enqueue_wu(conn, "K1", 1.0, "/p", "ID=K1&a=1")
    b = db.enqueue_wu(conn, "K1", 2.0, "/p", "ID=K1&a=2")
    assert [r["id"] for r in db.pending_wu(conn)] == [a, b]
    db.delete_wu(conn, a)
    assert [r["id"] for r in db.pending_wu(conn)] == [b]


def test_read_only_connection_cannot_write(tmp_path, conn):
    ro = db.connect(tmp_path / "w.sqlite3", read_only=True)
    with pytest.raises(sqlite3.OperationalError):
        ro.execute("DELETE FROM stations")


def test_rebuild_works_day_by_day_and_clears_stale_rows(conn):
    base = 1_800_000_000 - 1_800_000_000 % 86400
    for i in range(0, 4 * 24 * 60, 7):
        put(conn, f"ID=K1&tempf={50 + i % 9}&dailyrainin={(i % 1440) / 5000}", base + i * 60)
    conn.execute("INSERT INTO stations (id, display_name, first_seen, last_seen) VALUES ('GONE', 'GONE', 0, 0)")
    conn.execute("INSERT INTO hourly (station_id, hour_start, n) VALUES ('GONE', ?, 1)", (base,))
    conn.execute("INSERT INTO hourly (station_id, hour_start, n) VALUES ('K1', ?, 1)", (base - 7200,))
    conn.commit()

    good = [tuple(r) for r in conn.execute("SELECT * FROM hourly WHERE station_id = 'K1' AND hour_start >= ? ORDER BY hour_start", (base,))]
    assert db.rebuild_hourly(conn) == len(range(0, 4 * 24 * 60, 7))
    after = [tuple(r) for r in conn.execute("SELECT * FROM hourly ORDER BY station_id, hour_start")]
    rebuilt = [r for r in after if r[0] == "K1"]
    assert len(rebuilt) == len(good)
    for a, b in zip(good, rebuilt):
        assert [round(x, 9) if isinstance(x, float) else x for x in a] == [round(x, 9) if isinstance(x, float) else x for x in b]
    assert not any(r[0] == "GONE" for r in after)
    assert all(r[1] >= base for r in after)


def test_snapshot_removes_a_partial_file_left_by_a_dead_run(conn, tmp_path):
    backups = tmp_path / "backups"
    backups.mkdir()
    (backups / "weather-20261201.sqlite3.partial").write_bytes(b"junk")
    db.snapshot(conn, backups, "20261202", keep=7)
    assert [p.name for p in backups.iterdir()] == ["weather-20261202.sqlite3"]
