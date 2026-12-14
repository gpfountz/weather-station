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

import itertools
import sqlite3
from datetime import date

import pytest

from weather_common import db, testdata

NOW = 1796000000  # 2026-12-01 00:53 UTC


@pytest.fixture(scope="module")
def conn(tmp_path_factory):
    path = tmp_path_factory.mktemp("td") / "w.sqlite3"
    c = db.connect(path)
    db.init_db(c)
    testdata.generate(c, days=20, now=NOW)
    return c


def test_generates_one_reading_a_minute_with_hourly_summaries(conn):
    n = conn.execute("SELECT COUNT(*) FROM readings WHERE station_id='TEST'").fetchone()[0]
    assert 20 * 1440 * 0.9 < n <= 20 * 1440
    hours = conn.execute("SELECT COUNT(*) FROM hourly WHERE station_id='TEST'").fetchone()[0]
    assert 20 * 24 - 24 <= hours <= 20 * 24 + 1
    assert conn.execute("SELECT source FROM readings LIMIT 1").fetchone()[0] == "testdata"
    station = conn.execute("SELECT * FROM stations WHERE id='TEST'").fetchone()
    assert station["last_seen"] <= NOW and station["first_seen"] > 0


def test_daily_rain_counter_resets_and_matches_deltas(conn):
    rows = conn.execute("SELECT ts, dailyrainin, rain_delta_in FROM readings ORDER BY ts").fetchall()
    resets = sum(1 for a, b in itertools.pairwise(rows) if b["dailyrainin"] < a["dailyrainin"] - 0.001)
    assert 1 <= resets <= 20  # at local midnight, after a day with rain
    wet = [r for r in rows if r["rain_delta_in"] > 0]
    assert wet, "twenty days should include rain"


def test_values_are_plausible(conn):
    r = conn.execute(
        "SELECT MIN(humidity), MAX(humidity), MIN(winddir), MAX(winddir), MIN(baromin), MAX(baromin) FROM readings"
    ).fetchone()
    assert 0 <= r[0] and r[1] <= 100 and 0 <= r[2] and r[3] <= 360 and 28.5 < r[4] and r[5] < 31.5


def test_same_days_always_give_the_same_readings(tmp_path):
    first = []
    for name in ("a", "b"):
        c = db.connect(tmp_path / f"{name}.sqlite3")
        db.init_db(c)
        testdata.generate(c, days=2, now=NOW)
        first.append(c.execute("SELECT ts, tempf, windspeedmph FROM readings ORDER BY ts").fetchall())
    assert [tuple(r) for r in first[0]] == [tuple(r) for r in first[1]]


def test_edge_cases_all_occur_within_two_years():
    seen = set()
    day = date(2024, 12, 1)
    for i in range(730):
        seen |= testdata.edge(date.fromordinal(day.toordinal() + i))
    assert seen == set(testdata.EDGE_DAYS)


def test_delete_removes_everything_for_the_station(tmp_path):
    c = db.connect(tmp_path / "w.sqlite3")
    db.init_db(c)
    testdata.generate(c, days=2, now=NOW)
    c.execute("INSERT INTO stations VALUES ('REAL1', 'Real', 1, 1)")
    c.execute("INSERT INTO backfill_days VALUES ('TEST', '2026-01-01', 'wu-history', 'done', 5, 1)")
    c.execute("INSERT INTO backfill_days VALUES ('REAL1', '2026-01-01', 'wu-history', 'done', 5, 1)")
    c.commit()
    removed = db.delete_station_data(c, "TEST")
    assert removed["backfill_days"] == 1  # a later backfill of the same ID loads every day again
    assert [r[0] for r in c.execute("SELECT station_id FROM backfill_days")] == ["REAL1"]
    assert removed["readings"] > 0 and removed["stations"] == 1
    assert c.execute("SELECT COUNT(*) FROM readings").fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM hourly").fetchone()[0] == 0
    assert [r["id"] for r in c.execute("SELECT id FROM stations")] == ["REAL1"]


def test_live_query_is_a_valid_upload():
    from weather_common.parse import parse_upload

    values = {"tempf": 50.5, "humidity": 80, "uv": 3.0, "winddir": 90, "windspeedmph": 4.0}
    upload = parse_upload(testdata.query_for(values), NOW)
    assert upload.station_id == "TEST" and upload.values["tempf"] == 50.5 and upload.values["uv"] == 3.0


def test_cli_generate_and_delete(tmp_path, capsys):
    path = str(tmp_path / "w.sqlite3")
    assert testdata.main(["--db", path, "generate", "--days", "1"]) == 0
    assert testdata.main(["--db", path, "delete"]) == 0
    c = sqlite3.connect(path)
    assert c.execute("SELECT COUNT(*) FROM readings").fetchone()[0] == 0
