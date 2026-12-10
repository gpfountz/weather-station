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


"""Days of past data loaded from an outside service."""

from __future__ import annotations

import sqlite3
import time

from ..parse import WEATHER_FIELDS
from .hourly import _HOURLY_UPSERT, hourly_row


def backfill_days(conn: sqlite3.Connection, station_id: str, source: str) -> dict[str, str]:
    """Days already loaded from `source`, as {YYYY-MM-DD: status}."""
    return {
        r["day"]: r["status"]
        for r in conn.execute(
            "SELECT day, status FROM backfill_days WHERE station_id = ? AND source = ?", (station_id, source)
        )
    }


def replace_history_day(
    conn: sqlite3.Connection,
    station_id: str,
    day: str,
    first_ts: int,
    last_ts: int,
    rows: list,
    source: str,
    display_name: str | None = None,
) -> int:
    """Store one local day of past readings, replacing any earlier load of the same day.

    `rows` is a list of (ts, values, rain_delta) inside [first_ts, last_ts). The day's
    hourly summaries are rebuilt from every stored reading in that span in the same
    transaction, so a run that stops half way never leaves a double-counted hour.
    """
    columns = ", ".join(WEATHER_FIELDS)
    marks = ", ".join("?" * len(WEATHER_FIELDS))
    hour_first, hour_last = first_ts - first_ts % 3600, (last_ts + 3599) // 3600 * 3600
    with conn:
        conn.execute(
            "INSERT OR IGNORE INTO stations (id, display_name, first_seen, last_seen) VALUES (?, ?, 0, 0)",
            (station_id, display_name or station_id),
        )
        conn.execute(
            "DELETE FROM readings WHERE station_id = ? AND source = ? AND ts >= ? AND ts < ?",
            (station_id, source, first_ts, last_ts),
        )
        conn.executemany(
            f"INSERT INTO readings (station_id, ts, received_at, source, raw_query, rain_delta_in, {columns}) "
            f"VALUES (?, ?, ?, ?, NULL, ?, {marks})",
            [(station_id, ts, ts, source, rain, *[v.get(n) for n in WEATHER_FIELDS]) for ts, v, rain in rows],
        )
        conn.execute(
            "DELETE FROM hourly WHERE station_id = ? AND hour_start >= ? AND hour_start < ?",
            (station_id, hour_first, hour_last),
        )
        for r in conn.execute(
            f"SELECT ts, rain_delta_in, {columns} FROM readings WHERE station_id = ? AND ts >= ? AND ts < ? "
            f"AND hourly_done = 1 ORDER BY ts, id",
            (station_id, hour_first, hour_last),
        ).fetchall():
            conn.execute(
                _HOURLY_UPSERT,
                hourly_row(station_id, r["ts"], {n: r[n] for n in WEATHER_FIELDS}, r["rain_delta_in"]),
            )
        conn.execute(
            "INSERT OR REPLACE INTO backfill_days (station_id, day, source, status, rows, done_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (station_id, day, source, "done" if rows else "empty", len(rows), int(time.time())),
        )
        span = conn.execute(
            "SELECT MIN(ts), MAX(ts) FROM readings WHERE station_id = ?", (station_id,)
        ).fetchone()
        if span[0] is not None:
            conn.execute(
                "UPDATE stations SET first_seen = ?, last_seen = MAX(last_seen, ?) WHERE id = ?",
                (span[0], span[1], station_id),
            )
    return len(rows)
