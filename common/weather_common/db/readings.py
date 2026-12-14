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

# How each field of a live minute row is merged when another upload arrives in the same minute.
# Every other field keeps the newest value (or the earlier one when the new upload lacks it).
_MAX_FIELDS = frozenset({"windgustmph", "lowbatt"})
_MEAN_FIELDS = frozenset({"windspeedmph"})


def ingest_reading(
    conn: sqlite3.Connection, upload: Upload, received_at: float, source: str = "live"
) -> bool:
    """Store one reading as its own row and update its hourly summary at once. Returns True for
    a new station. A reading already stored for the same station, timestamp and source is
    ignored. Used for replays and tests; live uploads go through ingest_live."""
    v = upload.values
    with conn:
        new_station = _register(conn, upload)
        delta = rain_delta(_previous_daily_rain(conn, upload.station_id, upload.ts), v.get("dailyrainin"))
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


def _register(conn: sqlite3.Connection, upload: Upload) -> bool:
    cur = conn.execute(
        "INSERT OR IGNORE INTO stations (id, display_name, first_seen, last_seen) VALUES (?, ?, ?, ?)",
        (upload.station_id, upload.station_id, upload.ts, upload.ts),
    )
    conn.execute(
        "UPDATE stations SET last_seen = MAX(last_seen, ?) WHERE id = ?",
        (upload.ts, upload.station_id),
    )
    return cur.rowcount == 1


def _previous_daily_rain(conn: sqlite3.Connection, station_id: str, ts: int) -> float | None:
    prev = conn.execute(
        "SELECT dailyrainin FROM readings WHERE station_id = ? AND ts <= ? "
        "AND dailyrainin IS NOT NULL ORDER BY ts DESC, id DESC LIMIT 1",
        (station_id, ts),
    ).fetchone()
    return prev["dailyrainin"] if prev else None


def _merge(field: str, old: float | None, new: float | None, samples: int) -> float | None:
    """One field of a minute row after another upload. `samples` counts the uploads already merged."""
    if new is None:
        return old
    if old is None:
        return new
    if field in _MAX_FIELDS:
        return max(old, new)
    if field in _MEAN_FIELDS:
        return round(old + (new - old) / (samples + 1), 4)
    return new


def close_minutes(conn: sqlite3.Connection, before_ts: int, station_id: str | None = None) -> int:
    """Add live minute rows whose minute started before `before_ts` to the hourly summaries and
    mark them closed, in one transaction. Returns rows closed."""
    with conn:
        return _close_minutes(conn, before_ts, station_id)


def _close_minutes(conn: sqlite3.Connection, before_ts: int, station_id: str | None = None) -> int:
    """close_minutes without its own transaction, for use inside a caller's."""
    where, args = ("station_id = ? AND ", (station_id,)) if station_id else ("", ())
    rows = conn.execute(
        f"SELECT id, station_id, ts, rain_delta_in, {', '.join(WEATHER_FIELDS)} FROM readings "
        f"WHERE {where}hourly_done = 0 AND ts - ts % 60 < ? ORDER BY ts, id",
        (*args, before_ts),
    ).fetchall()
    for r in rows:
        conn.execute(
            _HOURLY_UPSERT,
            hourly_row(r["station_id"], r["ts"], {n: r[n] for n in WEATHER_FIELDS}, r["rain_delta_in"]),
        )
        conn.execute("UPDATE readings SET hourly_done = 1 WHERE id = ?", (r["id"],))
    return len(rows)


def ingest_live(conn: sqlite3.Connection, upload: Upload, received_at: float, source: str = "live") -> bool:
    """Store a live upload, keeping one row per station and minute. Returns True for a new station.

    The first upload in a minute inserts the row; later ones in the same minute update it: wind
    gust and low battery keep the maximum, wind speed the mean, the rain delta is summed, and
    every other field takes the newest value. ts and received_at follow the newest upload.
    The row reaches the hourly summaries once its minute is over (see close_minutes), so the
    summaries count minutes, exactly as rebuild_hourly does. An upload that is not newer than
    the minute's row, or whose minute is already closed, is ignored.
    """
    v = upload.values
    minute = upload.ts - upload.ts % 60
    with conn:
        new_station = _register(conn, upload)
        _close_minutes(conn, minute, upload.station_id)
        row = conn.execute(
            f"SELECT id, ts, samples, hourly_done, rain_delta_in, {', '.join(WEATHER_FIELDS)} FROM readings "
            "WHERE station_id = ? AND source = ? AND ts >= ? AND ts < ? ORDER BY ts DESC, id DESC LIMIT 1",
            (upload.station_id, source, minute, minute + 60),
        ).fetchone()
        delta = rain_delta(_previous_daily_rain(conn, upload.station_id, upload.ts), v.get("dailyrainin"))
        if row is None:
            conn.execute(
                f"INSERT OR IGNORE INTO readings (station_id, ts, received_at, source, raw_query, rain_delta_in, "
                f"samples, hourly_done, {', '.join(WEATHER_FIELDS)}) "
                f"VALUES (?, ?, ?, ?, ?, ?, 1, 0, {', '.join('?' * len(WEATHER_FIELDS))})",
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
        elif upload.ts > row["ts"] and not row["hourly_done"]:
            samples = row["samples"]
            merged = [_merge(name, row[name], v.get(name), samples) for name in WEATHER_FIELDS]
            if delta is None:
                total_rain = row["rain_delta_in"]
            else:
                total_rain = round((row["rain_delta_in"] or 0.0) + delta, 4)
            conn.execute(
                f"UPDATE readings SET ts = ?, received_at = ?, raw_query = ?, rain_delta_in = ?, "
                f"samples = samples + 1, {', '.join(f'{name} = ?' for name in WEATHER_FIELDS)} WHERE id = ?",
                (upload.ts, int(received_at), upload.raw_masked, total_rain, *merged, row["id"]),
            )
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
            ("backfill_days", "station_id"),  # so a later backfill for the same ID loads every day again
            ("stations", "id"),
        ):
            removed[table] = conn.execute(f"DELETE FROM {table} WHERE {column} = ?", (station_id,)).rowcount
    return removed


def first_live_ts(conn: sqlite3.Connection, station_id: str) -> int | None:
    row = conn.execute(
        "SELECT MIN(ts) FROM readings WHERE station_id = ? AND source = 'live'", (station_id,)
    ).fetchone()
    return row[0]
