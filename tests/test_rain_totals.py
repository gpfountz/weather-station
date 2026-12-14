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

"""Week, month and year rain on the Now page match the History view's 7d, 30d and 1y rain."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from weather_common import db
from weather_common.parse import parse_upload
from webapp import queries

NY = ZoneInfo("America/New_York")
# The console's own counters are deliberately wrong: the page must not use them.
BOGUS = "weeklyrainin=9.99&monthlyrainin=9.99&yearlyrainin=9.99"


def at(text: str) -> int:
    return int(datetime.fromisoformat(text).replace(tzinfo=NY).timestamp())


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "w.sqlite3")
    db.init_db(c)
    return c


def put(conn, ts: int, daily: float) -> None:
    up = parse_upload(f"ID=K1&tempf=50&dailyrainin={daily}&{BOGUS}&dateutc={ts}", ts)
    db.ingest_reading(conn, up, ts, "live")


def rain_on(conn, day: str, inches: float, hour: str = "12:00") -> None:
    """A dry reading early in the local day, then `inches` on the daily counter."""
    put(conn, at(f"{day}T00:05"), 0.0)
    put(conn, at(f"{day}T{hour}"), inches)


NOW = at("2026-12-08T15:00")


def history_total(conn, range_name: str, max_points=None) -> float:
    first, last = queries.resolve_range(conn, "K1", range_name, None, None, NY, NOW)
    rain = queries.history(conn, "K1", first, last, NY, None, max_points)["series"]["rain"]
    return round(sum(v for v in rain if v is not None), 2)


@pytest.fixture
def wet(conn):
    rain_on(conn, "2025-12-01", 0.70)          # over a year ago: not counted
    rain_on(conn, "2026-01-05", 0.50)          # year
    rain_on(conn, "2026-11-05", 0.30)          # year (more than 30 days back)
    rain_on(conn, "2026-11-20", 0.20)          # month, year
    rain_on(conn, "2026-12-01", 0.40, "14:30")  # month, year (just over 7 days back)
    rain_on(conn, "2026-12-01", 0.10, "15:30")  # inside the last 7 days: week too
    rain_on(conn, "2026-12-05", 0.07, "14:30")  # just over 3 days back: week, not 3 day
    rain_on(conn, "2026-12-06", 0.05)          # inside the last 3 days
    rain_on(conn, "2026-12-08", 0.25, "09:00")  # today
    put(conn, NOW, 0.25)
    return conn


def test_totals_are_rolling_3_7_30_days_and_ignore_console_counters(wet):
    assert queries.rain_totals(wet, "K1", NY, NOW) == {"3day": 0.30, "weekly": 0.47, "monthly": 1.07}
    c = queries.current(wet, "K1", NY, now=NOW)
    assert (c["rain_daily"], c["rain_3day"], c["rain_weekly"], c["rain_monthly"]) == (0.25, 0.30, 0.47, 1.07)


@pytest.mark.parametrize("max_points", [None, 500])
def test_totals_match_the_history_view(wet, max_points):
    totals = queries.rain_totals(wet, "K1", NY, NOW, max_points)
    for name, range_name in queries.RAIN_TOTAL_RANGES.items():
        assert totals[name] == history_total(wet, range_name, max_points), name


def test_no_rain_data_in_the_range_is_none_not_zero(conn):
    rain_on(conn, "2025-06-01", 0.5)
    assert queries.rain_totals(conn, "K1", NY, NOW) == {"3day": None, "weekly": None, "monthly": None}
    assert queries.rain_totals(conn, "OTHER", NY, NOW) == {"3day": None, "weekly": None, "monthly": None}
