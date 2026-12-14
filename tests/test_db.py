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
from weather_common.db.hourly import _hourly_upsert_sql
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
    for a, b in zip(before, after, strict=True):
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


def test_a_snapshot_keep_of_zero_still_prunes_to_one(conn, tmp_path):
    put(conn, "ID=K1&tempf=50", 1_800_000_000)
    for day in range(1, 4):
        db.snapshot(conn, tmp_path / "backups", f"202612{day:02d}", keep=0)
    assert [p.name for p in (tmp_path / "backups").iterdir()] == ["weather-20261203.sqlite3"]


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
    for a, b in zip(good, rebuilt, strict=True):
        assert [round(x, 9) if isinstance(x, float) else x for x in a] == [round(x, 9) if isinstance(x, float) else x for x in b]
    assert not any(r[0] == "GONE" for r in after)
    assert all(r[1] >= base for r in after)


def test_snapshot_removes_a_partial_file_left_by_a_dead_run(conn, tmp_path):
    backups = tmp_path / "backups"
    backups.mkdir()
    (backups / "weather-20261201.sqlite3.partial").write_bytes(b"junk")
    db.snapshot(conn, backups, "20261202", keep=7)
    assert [p.name for p in backups.iterdir()] == ["weather-20261202.sqlite3"]


def test_a_reading_stored_twice_is_ignored_and_counted_once(conn):
    assert put(conn, "ID=K1&tempf=50&dailyrainin=0.1", 1_800_000_000) is True
    assert put(conn, "ID=K1&tempf=99&dailyrainin=0.1", 1_800_000_000) is False
    assert conn.execute("SELECT COUNT(*), MAX(tempf) FROM readings").fetchone()[:] == (1, 50.0)
    h = conn.execute("SELECT n, temp_sum FROM hourly").fetchone()
    assert (h["n"], h["temp_sum"]) == (1, 50.0)
    # a different source at the same time is a different reading
    put(conn, "ID=K1&tempf=60", 1_800_000_000, source="wu-history")
    assert conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0] == 2


def test_replaying_the_fallback_twice_does_not_double_count(conn, tmp_path):
    path = tmp_path / "fb.jsonl"
    up = parse_upload("ID=K1&tempf=50&dateutc=now", 1_800_000_000)
    db.write_fallback(path, up, 1_800_000_000)
    first = path.read_text()
    assert db.replay_fallback(conn, path) == 1
    path.write_text(first)  # as if the first run had been interrupted before the rename
    assert db.replay_fallback(conn, path) == 1
    assert conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0] == 1
    assert conn.execute("SELECT n FROM hourly").fetchone()[0] == 1


def test_unreadable_fallback_lines_are_kept_aside(conn, tmp_path):
    path = tmp_path / "fb.jsonl"
    up = parse_upload("ID=K1&tempf=50&dateutc=now", 1_800_000_000)
    db.write_fallback(path, up, 1_800_000_000)
    with path.open("a") as f:
        f.write("not json\n")
    assert db.replay_fallback(conn, path) == 1
    assert any(p.name.startswith("fb.jsonl.unreadable-") for p in tmp_path.iterdir())


def _version_1_database(tmp_path, duplicates=True):
    """A database as the first release left it: schema version 1, no unique index."""
    c = db.connect(tmp_path / "old.sqlite3")
    c.executescript(db.SCHEMA)
    c.execute("PRAGMA user_version=1")
    base = 1_800_000_000 - 1_800_000_000 % 3600
    for i in range(5):
        put_old(c, base + i * 60, 50 + i)
        if duplicates and i in (1, 3):
            put_old(c, base + i * 60, 99)  # a second copy, which the migration must drop
    c.commit()
    return c, base


def put_old(c, ts, temp):
    """Store a reading the way version 1 did, with no duplicate check."""
    c.execute("INSERT OR IGNORE INTO stations (id, display_name, first_seen, last_seen) VALUES ('K1', 'K1', ?, ?)", (ts, ts))
    cols = ", ".join(db.WEATHER_FIELDS)
    values = [temp if name == "tempf" else None for name in db.WEATHER_FIELDS]
    c.execute(
        f"INSERT INTO readings (station_id, ts, received_at, source, rain_delta_in, {cols}) "
        f"VALUES ('K1', ?, ?, 'live', 0, {', '.join('?' * len(db.WEATHER_FIELDS))})",
        (ts, ts, *values),
    )
    c.execute(_V1_UPSERT, db.hourly_row("K1", ts, {"tempf": temp}, 0.0)[:-1])  # no rain_rate_max in version 1


_V1_UPSERT = _hourly_upsert_sql(db.HOURLY_COLUMNS[:-1])


def test_migration_keeps_the_first_copy_rebuilds_summaries_and_snapshots_first(tmp_path):
    c, base = _version_1_database(tmp_path)
    assert c.execute("SELECT n FROM hourly").fetchone()[0] == 7  # the duplicates were counted
    db.init_db(c, tmp_path / "backups")
    assert c.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    temps = [r[0] for r in c.execute("SELECT tempf FROM readings ORDER BY ts")]
    assert temps == [50, 51, 52, 53, 54]  # the first copy of each
    h = c.execute("SELECT n, temp_sum FROM hourly").fetchone()
    assert (h["n"], h["temp_sum"]) == (5, 260.0)
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("INSERT INTO readings (station_id, ts, received_at, source) VALUES ('K1', ?, 0, 'live')", (base,))
    pre = list((tmp_path / "backups").glob("premigrate-v2-*.sqlite3"))
    assert len(pre) == 1
    old = sqlite3.connect(pre[0])
    assert old.execute("SELECT COUNT(*) FROM readings").fetchone()[0] == 7  # as it was before
    assert old.execute("PRAGMA user_version").fetchone()[0] == 1


def test_a_failed_migration_changes_nothing(tmp_path, monkeypatch):
    c, _ = _version_1_database(tmp_path)

    def boom(conn):
        conn.execute("DELETE FROM readings")
        raise RuntimeError("boom")

    from weather_common.db import migrations

    monkeypatch.setattr(migrations, "MIGRATIONS", [(2, "test", boom)])
    monkeypatch.setattr(migrations, "SCHEMA_VERSION", 2)
    with pytest.raises(RuntimeError):
        db.init_db(c)
    assert c.execute("PRAGMA user_version").fetchone()[0] == 1
    assert c.execute("SELECT COUNT(*) FROM readings").fetchone()[0] == 7


def test_a_new_database_needs_no_snapshot_and_is_current(tmp_path):
    c = db.connect(tmp_path / "new.sqlite3")
    db.init_db(c, tmp_path / "backups")
    assert c.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    assert not (tmp_path / "backups").exists()
    db.init_db(c, tmp_path / "backups")  # idempotent


def test_a_database_from_a_newer_release_is_refused(tmp_path):
    c = db.connect(tmp_path / "future.sqlite3")
    db.init_db(c)
    c.execute(f"PRAGMA user_version={db.SCHEMA_VERSION + 1}")
    with pytest.raises(RuntimeError, match="newer"):
        db.init_db(c)


# ---- live uploads: one row per minute -------------------------------------------------


def live(conn, query, ts, source="live"):
    up = parse_upload(f"{query}&dateutc={ts}", ts)
    return db.ingest_live(conn, up, ts, source)


def rows(conn):
    return conn.execute("SELECT * FROM readings ORDER BY ts").fetchall()


def test_uploads_in_one_minute_are_merged_into_one_row(conn):
    m = 1_800_000_000 - 1_800_000_000 % 3600  # a minute that starts an hour
    live(conn, "ID=K1&tempf=50&windspeedmph=2&windgustmph=4&winddir=90&dailyrainin=0.10&lowbatt=0", m + 2)
    live(conn, "ID=K1&tempf=51&windspeedmph=4&windgustmph=12&winddir=100&dailyrainin=0.12&lowbatt=1", m + 18)
    live(conn, "ID=K1&tempf=52&windspeedmph=6&windgustmph=7&winddir=110&dailyrainin=0.15&lowbatt=0", m + 34)
    live(conn, "ID=K1&tempf=53&windspeedmph=8&windgustmph=9&winddir=120&dailyrainin=0.15", m + 50)
    (r,) = rows(conn)
    assert r["samples"] == 4 and r["ts"] == m + 50 and r["received_at"] == m + 50
    assert r["tempf"] == 53 and r["winddir"] == 120  # newest
    assert r["windgustmph"] == 12  # maximum
    assert r["windspeedmph"] == 5  # mean of 2, 4, 6, 8
    assert r["lowbatt"] == 1  # any low battery in the minute
    assert r["dailyrainin"] == 0.15
    assert r["rain_delta_in"] == pytest.approx(0.05)  # 0.10 was the first reading, so 0 + 0.02 + 0.03
    assert r["hourly_done"] == 0
    assert conn.execute("SELECT COUNT(*) FROM hourly").fetchone()[0] == 0  # not until the minute closes


def test_a_minute_reaches_the_hourly_summary_once_when_the_next_one_starts(conn):
    m = 1_800_000_000 - 1_800_000_000 % 3600
    for i, t in enumerate((40, 60, 45)):  # 60 is a passing extreme; the minute keeps the newest
        live(conn, f"ID=K1&tempf={t}&windgustmph={i}", m + 5 + i * 16)
    live(conn, "ID=K1&tempf=46&windgustmph=1", m + 62)
    h = conn.execute("SELECT * FROM hourly").fetchone()
    assert h["n"] == 1 and h["temp_sum"] == 45 and h["temp_max"] == 45 and h["gust_max"] == 2
    first, second = rows(conn)
    assert first["hourly_done"] == 1 and second["hourly_done"] == 0
    # The hourly summaries match a rebuild from the stored minute rows.
    assert db.close_minutes(conn, m + 120) == 1
    before = [tuple(r) for r in conn.execute("SELECT * FROM hourly")]
    db.rebuild_hourly(conn)
    assert [tuple(r) for r in conn.execute("SELECT * FROM hourly")] == before
    assert conn.execute("SELECT n FROM hourly").fetchone()[0] == 2


def test_a_silent_station_has_its_last_minute_closed(conn):
    m = 1_800_000_000 - 1_800_000_000 % 3600
    live(conn, "ID=K1&tempf=50", m + 10)
    assert db.close_minutes(conn, m) == 0  # the minute is not over yet
    assert db.close_minutes(conn, m + 60) == 1
    assert db.close_minutes(conn, m + 60) == 0
    assert conn.execute("SELECT n, temp_sum FROM hourly").fetchone()[:] == (1, 50)


def test_an_open_minute_is_left_out_of_a_rebuild_until_it_closes(conn):
    m = 1_800_000_000 - 1_800_000_000 % 3600
    live(conn, "ID=K1&tempf=50", m + 10)
    live(conn, "ID=K1&tempf=51", m + 70)  # closes the first minute
    db.rebuild_hourly(conn)
    assert conn.execute("SELECT n FROM hourly").fetchone()[0] == 1
    live(conn, "ID=K1&tempf=52", m + 130)
    assert conn.execute("SELECT n, temp_sum FROM hourly").fetchone()[:] == (2, 101)


def test_a_missing_value_keeps_the_minutes_earlier_one(conn):
    m = 1_800_000_000 - 1_800_000_000 % 3600
    live(conn, "ID=K1&tempf=50&humidity=80&windspeedmph=4", m + 1)
    live(conn, "ID=K1&tempf=-9999&windspeedmph=6", m + 17)
    (r,) = rows(conn)
    assert r["tempf"] == 50 and r["humidity"] == 80 and r["windspeedmph"] == 5


def test_rain_counter_reset_inside_a_minute(conn):
    m = 1_800_000_000 - 1_800_000_000 % 3600
    live(conn, "ID=K1&dailyrainin=0.50", m - 30)
    live(conn, "ID=K1&dailyrainin=0.52", m + 1)
    live(conn, "ID=K1&dailyrainin=0.01", m + 17)  # the console's midnight reset
    r = rows(conn)[-1]
    assert r["rain_delta_in"] == pytest.approx(0.03)


def test_an_upload_not_newer_than_its_minute_row_is_ignored(conn):
    m = 1_800_000_000 - 1_800_000_000 % 3600
    live(conn, "ID=K1&tempf=50", m + 30)
    live(conn, "ID=K1&tempf=60", m + 30)
    live(conn, "ID=K1&tempf=70", m + 10)
    (r,) = rows(conn)
    assert r["tempf"] == 50 and r["samples"] == 1


def test_live_and_backfill_rows_in_one_minute_stay_apart(conn):
    m = 1_800_000_000 - 1_800_000_000 % 3600
    db.insert_readings_bulk(conn, "K1", [(m + 0, {"tempf": 40.0}, 0.0)], "wu")
    live(conn, "ID=K1&tempf=50", m + 10)
    live(conn, "ID=K1&tempf=51", m + 26)
    assert [(r["source"], r["samples"]) for r in rows(conn)] == [("wu", 1), ("live", 2)]


def test_migration_3_marks_existing_rows_as_summarised(tmp_path):
    c, _ = _version_1_database(tmp_path, duplicates=False)
    db.init_db(c)
    assert {(r["samples"], r["hourly_done"]) for r in rows(c)} == {(1, 1)}
    n = c.execute("SELECT n FROM hourly").fetchone()[0]
    db.close_minutes(c, 2_000_000_000)
    assert c.execute("SELECT n FROM hourly").fetchone()[0] == n  # nothing counted twice


def test_migration_4_fills_the_peak_rain_rate_from_stored_readings(tmp_path):
    c, base = _version_1_database(tmp_path, duplicates=False)
    c.execute("UPDATE readings SET rainin = ts % 7 * 0.1 WHERE ts < ?", (base + 240,))
    c.commit()
    db.init_db(c)
    expected = c.execute("SELECT MAX(rainin) FROM readings").fetchone()[0]
    assert c.execute("SELECT rain_rate_max FROM hourly").fetchone()[0] == pytest.approx(expected)


def test_hourly_summaries_keep_the_peak_rain_rate(conn):
    base = 1_800_000_000 - 1_800_000_000 % 3600
    for i, rate in enumerate((0.0, 0.42, 0.18)):
        put(conn, f"ID=K1&tempf=50&rainin={rate}", base + i * 60)
    db.close_minutes(conn, base + 3600)
    assert conn.execute("SELECT rain_rate_max FROM hourly").fetchone()[0] == pytest.approx(0.42)
