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

"""Week, month and year rain on the Now page come from stored history, by calendar period."""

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


def test_period_starts_are_local_calendar_periods():
    starts = queries.rain_period_starts(at("2026-12-08T15:00"), NY)  # a Tuesday
    assert starts == {"weekly": at("2026-12-06T00:00"), "monthly": at("2026-12-01T00:00"),
                      "yearly": at("2026-01-01T00:00")}
    assert queries.rain_period_starts(at("2026-12-06T00:00"), NY)["weekly"] == at("2026-12-06T00:00")  # Sunday
    assert queries.rain_period_starts(at("2026-12-05T23:59"), NY)["weekly"] == at("2026-11-29T00:00")  # Saturday
    assert queries.rain_period_starts(at("2026-07-15T12:00"), NY)["yearly"] == at("2026-01-01T00:00")  # summer time


def test_totals_sum_stored_rain_by_calendar_period(conn):
    rain_on(conn, "2025-12-31", 0.70)          # last year: not counted
    rain_on(conn, "2026-01-05", 0.50)          # year
    rain_on(conn, "2026-11-30", 0.30)          # year
    rain_on(conn, "2026-12-02", 0.20)          # month, year
    rain_on(conn, "2026-12-05", 0.40, "23:30")  # Saturday night: month, year, not this week
    rain_on(conn, "2026-12-06", 0.10, "00:30")  # Sunday just after midnight: week
    rain_on(conn, "2026-12-08", 0.25, "09:00")  # today
    now = at("2026-12-08T15:00")
    put(conn, now, 0.25)

    assert queries.rain_totals(conn, "K1", NY, now) == {"weekly": 0.35, "monthly": 0.95, "yearly": 1.75}

    c = queries.current(conn, "K1", NY, now=now)
    assert (c["rain_daily"], c["rain_weekly"], c["rain_monthly"], c["rain_yearly"]) == (0.25, 0.35, 0.95, 1.75)


def test_rain_after_the_reading_shown_is_not_counted(conn):
    rain_on(conn, "2026-12-08", 0.25, "09:00")
    assert queries.rain_totals(conn, "K1", NY, at("2026-12-08T08:00"))["weekly"] == 0.0


def test_no_data_in_the_period_is_none_not_zero(conn):
    rain_on(conn, "2025-06-01", 0.5)
    assert queries.rain_totals(conn, "K1", NY, at("2026-12-08T15:00")) == {
        "weekly": None, "monthly": None, "yearly": None}
    assert queries.rain_totals(conn, "OTHER", NY, at("2025-06-01T15:00")) == {
        "weekly": None, "monthly": None, "yearly": None}
