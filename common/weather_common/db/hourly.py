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


"""Hourly summaries: the rain delta, the upsert, and rebuilding from readings."""

from __future__ import annotations

import math
import sqlite3

from ..parse import WEATHER_FIELDS
from .layout import HOURLY_COLUMNS, HOURLY_METRICS


def rain_delta(previous_daily: float | None, daily: float | None) -> float | None:
    """Rain that fell between two readings, from the console's daily rain counter.

    The counter resets at the console's local midnight, so a lower value means a
    reset and the new value is what fell since then.
    """
    if daily is None:
        return None
    if previous_daily is None:
        return 0.0
    delta = daily - previous_daily if daily >= previous_daily else daily
    return round(delta, 4)


def _hourly_upsert_sql(columns: list[str] = HOURLY_COLUMNS) -> str:
    cols = ["station_id", "hour_start", *columns]
    sets = []
    for c in columns:
        if c.endswith("_min"):
            sets.append(
                f"{c} = CASE WHEN excluded.{c} IS NULL THEN hourly.{c} "
                f"WHEN hourly.{c} IS NULL THEN excluded.{c} "
                f"ELSE MIN(hourly.{c}, excluded.{c}) END"
            )
        elif c.endswith("_max"):
            sets.append(
                f"{c} = CASE WHEN excluded.{c} IS NULL THEN hourly.{c} "
                f"WHEN hourly.{c} IS NULL THEN excluded.{c} "
                f"ELSE MAX(hourly.{c}, excluded.{c}) END"
            )
        else:
            sets.append(f"{c} = hourly.{c} + excluded.{c}")
    return (
        f"INSERT INTO hourly ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))}) "
        f"ON CONFLICT(station_id, hour_start) DO UPDATE SET {', '.join(sets)}"
    )


_HOURLY_UPSERT = _hourly_upsert_sql()


def hourly_row(station_id: str, ts: int, v: dict[str, float | None], rain: float | None) -> list:
    row: list = [station_id, ts - ts % 3600, 1]
    for column in HOURLY_METRICS.values():
        x = v.get(column)
        row += [x, x, x if x is not None else 0.0, 0 if x is None else 1]
    speed, gust, direction = v.get("windspeedmph"), v.get("windgustmph"), v.get("winddir")
    row += [speed if speed is not None else 0.0, 0 if speed is None else 1, gust]
    if direction is None:
        row += [0.0, 0.0, 0]
    else:
        radians = math.radians(direction)
        row += [math.sin(radians), math.cos(radians), 1]
    row.append(rain if rain is not None else 0.0)
    row.append(v.get("rainin"))  # rain_rate_max
    return row


REBUILD_CHUNK_S = 86400


def rebuild_hourly(conn: sqlite3.Connection, station_id: str | None = None) -> int:
    """Recompute the hourly summaries from the stored readings. Returns readings processed.

    Live minute rows that are still open are left out; they are added when their minute closes.
    Works one UTC day at a time, each in its own short transaction, so the receiver's
    writes are never held up for long. Hourly rows are per UTC hour, so a day is self-contained.
    """
    where, args = ("WHERE station_id = ?", (station_id,)) if station_id else ("", ())
    spans = conn.execute(
        f"SELECT station_id, MIN(ts) AS first, MAX(ts) AS last FROM readings {where} GROUP BY station_id", args
    ).fetchall()
    count = 0
    for span in spans:
        sid = span["station_id"]
        start = span["first"] - span["first"] % 3600
        with conn:  # rows outside the readings' span are leftovers
            conn.execute("DELETE FROM hourly WHERE station_id = ? AND (hour_start < ? OR hour_start > ?)",
                         (sid, start, span["last"]))
        while start <= span["last"]:
            end = start + REBUILD_CHUNK_S
            with conn:
                conn.execute("DELETE FROM hourly WHERE station_id = ? AND hour_start >= ? AND hour_start < ?",
                             (sid, start, end))
                for row in conn.execute(
                    f"SELECT station_id, ts, rain_delta_in, {', '.join(WEATHER_FIELDS)} "
                    "FROM readings WHERE station_id = ? AND ts >= ? AND ts < ? AND hourly_done = 1 ORDER BY ts, id",
                    (sid, start, end),
                ).fetchall():
                    values = {name: row[name] for name in WEATHER_FIELDS}
                    conn.execute(_HOURLY_UPSERT, hourly_row(sid, row["ts"], values, row["rain_delta_in"]))
                    count += 1
            start = end
    with conn:  # stations that have no readings at all
        if station_id:
            conn.execute("DELETE FROM hourly WHERE station_id = ? AND station_id NOT IN (SELECT station_id FROM readings)", (station_id,))
        else:
            conn.execute("DELETE FROM hourly WHERE station_id NOT IN (SELECT DISTINCT station_id FROM readings)")
    return count
