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


"""Storing readings: live ingest, bulk loading, lookups and removing a station."""

from __future__ import annotations

import sqlite3

from ..parse import WEATHER_FIELDS, Upload
from .hourly import _HOURLY_UPSERT, hourly_row, rain_delta


def ingest_reading(
    conn: sqlite3.Connection, upload: Upload, received_at: float, source: str = "live"
) -> bool:
    """Store one reading and update its hourly summary. Returns True for a new station.
    A reading already stored for the same station, timestamp and source is ignored."""
    v = upload.values
    with conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO stations (id, display_name, first_seen, last_seen) VALUES (?, ?, ?, ?)",
            (upload.station_id, upload.station_id, upload.ts, upload.ts),
        )
        new_station = cur.rowcount == 1
        conn.execute(
            "UPDATE stations SET last_seen = MAX(last_seen, ?) WHERE id = ?",
            (upload.ts, upload.station_id),
        )
        prev = conn.execute(
            "SELECT dailyrainin FROM readings WHERE station_id = ? AND ts <= ? "
            "AND dailyrainin IS NOT NULL ORDER BY ts DESC, id DESC LIMIT 1",
            (upload.station_id, upload.ts),
        ).fetchone()
        delta = rain_delta(prev["dailyrainin"] if prev else None, v.get("dailyrainin"))
        cur = conn.execute(
            f"INSERT OR IGNORE INTO readings (station_id, ts, received_at, source, raw_query, rain_delta_in, "
            f"{', '.join(WEATHER_FIELDS)}) VALUES (?, ?, ?, ?, ?, ?, {', '.join('?' * len(WEATHER_FIELDS))})",
            (
                upload.station_id,
                upload.ts,
                int(received_at),
                source,
                upload.raw_masked,
                delta,
                *[v.get(name) for name in WEATHER_FIELDS],
            ),
        )
        if cur.rowcount == 1:  # a duplicate is skipped, so it must not be counted again
            conn.execute(_HOURLY_UPSERT, hourly_row(upload.station_id, upload.ts, v, delta))
    return new_station


def last_seen_map(conn: sqlite3.Connection) -> dict[str, int]:
    return {r["id"]: r["last_seen"] for r in conn.execute("SELECT id, last_seen FROM stations")}


# ---- Bulk loading and removal (test data, imports) ---------------------------------


def insert_readings_bulk(
    conn: sqlite3.Connection,
    station_id: str,
    rows,
    source: str,
    display_name: str | None = None,
    batch_size: int = 20000,
) -> int:
    """Insert many readings quickly, with their hourly summaries.

    `rows` yields (ts, values, rain_delta) in any order; `values` maps column names to
    numbers or None. Raw request text is not stored. Returns the number of readings.
    """
    columns = ", ".join(WEATHER_FIELDS)
    marks = ", ".join("?" * len(WEATHER_FIELDS))
    insert_sql = (
        f"INSERT INTO readings (station_id, ts, received_at, source, raw_query, rain_delta_in, {columns}) "
        f"VALUES (?, ?, ?, ?, NULL, ?, {marks})"
    )
    total, first, last = 0, None, None
    batch: list[tuple] = []

    def flush() -> None:
        reading_rows = [
            (station_id, ts, ts, source, rain, *[v.get(name) for name in WEATHER_FIELDS]) for ts, v, rain in batch
        ]
        with conn:
            conn.executemany(insert_sql, reading_rows)
            conn.executemany(_HOURLY_UPSERT, [hourly_row(station_id, ts, v, rain) for ts, v, rain in batch])

    with conn:
        conn.execute(
            "INSERT OR IGNORE INTO stations (id, display_name, first_seen, last_seen) VALUES (?, ?, ?, ?)",
            (station_id, display_name or station_id, 0, 0),
        )
    for item in rows:
        batch.append(item)
        total += 1
        first = item[0] if first is None else min(first, item[0])
        last = item[0] if last is None else max(last, item[0])
        if len(batch) >= batch_size:
            flush()
            batch = []
    if batch:
        flush()
    if total:
        with conn:
            conn.execute(
                "UPDATE stations SET first_seen = CASE WHEN first_seen = 0 THEN ? ELSE MIN(first_seen, ?) END, "
                "last_seen = MAX(last_seen, ?) WHERE id = ?",
                (first, first, last, station_id),
            )
    return total


def delete_station_data(conn: sqlite3.Connection, station_id: str) -> dict[str, int]:
    """Remove a station and everything stored for it. Returns rows removed per table."""
    removed = {}
    with conn:
        for table, column in (
            ("readings", "station_id"),
            ("hourly", "station_id"),
            ("wu_queue", "station_id"),
            ("stations", "id"),
        ):
            removed[table] = conn.execute(f"DELETE FROM {table} WHERE {column} = ?", (station_id,)).rowcount
    return removed


def first_live_ts(conn: sqlite3.Connection, station_id: str) -> int | None:
    row = conn.execute(
        "SELECT MIN(ts) FROM readings WHERE station_id = ? AND source = 'live'", (station_id,)
    ).fetchone()
    return row[0]
