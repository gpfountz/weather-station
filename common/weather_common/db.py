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

"""SQLite storage: schema, ingest, hourly summaries, snapshots and retention."""

from __future__ import annotations

import json
import logging
import math
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path

from .parse import WEATHER_FIELDS, Upload, parse_upload

log = logging.getLogger(__name__)

# The schema in SCHEMA below is version 1. Every later change is a migration (see MIGRATIONS),
# so a new database and an old one both end up at SCHEMA_VERSION by the same route.
BASE_SCHEMA_VERSION = 1

# Hourly summary measures: name -> readings column.
HOURLY_METRICS: dict[str, str] = {
    "temp": "tempf",
    "humidity": "humidity",
    "baro": "baromin",
    "dewpt": "dewptf",
    "uv": "uv",
    "solar": "solarradiation",
}

_READING_COLUMNS = ", ".join(f"{name} REAL" for name in WEATHER_FIELDS)

HOURLY_COLUMNS: list[str] = ["n"]
for _m in HOURLY_METRICS:
    HOURLY_COLUMNS += [f"{_m}_min", f"{_m}_max", f"{_m}_sum", f"{_m}_n"]
HOURLY_COLUMNS += ["wind_sum", "wind_n", "gust_max", "dir_sin", "dir_cos", "dir_n", "rain_in"]

_HOURLY_DDL = ",\n  ".join(
    f"{c} {'INTEGER' if c == 'n' or c.endswith('_n') else 'REAL'}"
    + (" NOT NULL DEFAULT 0" if c == "n" or c.endswith(("_n", "_sum", "_cos", "_sin", "rain_in")) else "")
    for c in HOURLY_COLUMNS
)

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS stations (
  id           TEXT PRIMARY KEY,
  display_name TEXT NOT NULL,
  first_seen   INTEGER NOT NULL,
  last_seen    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS readings (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  station_id    TEXT NOT NULL REFERENCES stations(id),
  ts            INTEGER NOT NULL,
  received_at   INTEGER NOT NULL,
  source        TEXT NOT NULL DEFAULT 'live',
  raw_query     TEXT,
  rain_delta_in REAL,
  {_READING_COLUMNS}
);
CREATE INDEX IF NOT EXISTS readings_station_ts ON readings(station_id, ts);

-- One row per station and UTC hour. Local hours in America/New_York line up with
-- UTC hours, so daily and monthly figures are built by grouping these rows.
CREATE TABLE IF NOT EXISTS hourly (
  station_id TEXT NOT NULL REFERENCES stations(id),
  hour_start INTEGER NOT NULL,
  {_HOURLY_DDL},
  PRIMARY KEY (station_id, hour_start)
) WITHOUT ROWID;

-- Days of past data loaded from an outside service, so a run can stop and resume.
CREATE TABLE IF NOT EXISTS backfill_days (
  station_id TEXT NOT NULL,
  day        TEXT NOT NULL,   -- local date, YYYY-MM-DD
  source     TEXT NOT NULL,
  status     TEXT NOT NULL,   -- 'done' or 'empty'
  rows       INTEGER NOT NULL,
  done_at    INTEGER NOT NULL,
  PRIMARY KEY (station_id, day, source)
) WITHOUT ROWID;

-- Forwards still owed to Weather Underground. A row lives until it is delivered or
-- dropped, so a container restart does not lose it. It holds the real password
-- until then, which Weather Underground needs.
CREATE TABLE IF NOT EXISTS wu_queue (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  station_id  TEXT NOT NULL,
  received_at REAL NOT NULL,
  path        TEXT NOT NULL,
  raw_query   TEXT NOT NULL
);
"""


def connect(path: Path | str, read_only: bool = False, shared: bool = False) -> sqlite3.Connection:
    """Open the database. Each thread should use its own connection, unless `shared`
    is set and the caller serialises access with a lock."""
    if read_only:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0, check_same_thread=not shared)
    else:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, timeout=5.0, check_same_thread=not shared)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _migrate_2_unique_readings(conn: sqlite3.Connection) -> set[str]:
    """One reading per station, timestamp and source. Existing duplicates are removed, keeping
    the first copy, so a replayed or re-sent reading can no longer be stored twice."""
    affected = {
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT station_id FROM readings WHERE id NOT IN "
            "(SELECT MIN(id) FROM readings GROUP BY station_id, ts, source)"
        )
    }
    if affected:
        conn.execute(
            "DELETE FROM readings WHERE id NOT IN (SELECT MIN(id) FROM readings GROUP BY station_id, ts, source)"
        )
    conn.execute("CREATE UNIQUE INDEX readings_unique ON readings(station_id, ts, source)")
    return affected  # their hourly summaries counted the duplicates and must be rebuilt


# (version, description, function). A function runs inside a transaction together with the
# user_version bump, and may return the stations whose hourly summaries need a rebuild.
# Never edit or reorder an entry that has shipped; add a new one.
MIGRATIONS: list[tuple[int, str, Callable[[sqlite3.Connection], set[str] | None]]] = [
    (2, "one reading per station, timestamp and source", _migrate_2_unique_readings),
]
SCHEMA_VERSION = MIGRATIONS[-1][0] if MIGRATIONS else BASE_SCHEMA_VERSION


def _has_data(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM readings LIMIT 1").fetchone() is not None


def init_db(conn: sqlite3.Connection, backup_dir: Path | None = None) -> None:
    """Create the tables if needed and bring the schema up to date.

    Each pending migration runs in its own transaction. When the database holds readings and
    `backup_dir` is given, a snapshot named premigrate-vN-<time> is written first; rolling back
    to an older release past a migration means restoring that snapshot.
    """
    conn.executescript(SCHEMA)
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version == 0:
        conn.execute(f"PRAGMA user_version={BASE_SCHEMA_VERSION}")
        conn.commit()
        version = BASE_SCHEMA_VERSION
    if version > SCHEMA_VERSION:
        raise RuntimeError(f"database schema {version} is newer than this code ({SCHEMA_VERSION})")

    for target, description, migrate in MIGRATIONS:
        if version >= target:
            continue
        if backup_dir is not None and _has_data(conn):
            path = snapshot(conn, backup_dir, f"v{target}-{time.strftime('%Y%m%d-%H%M%S')}", keep=1000, prefix="premigrate")
            log.info("snapshot before migration %d: %s", target, path)
        conn.execute("BEGIN IMMEDIATE")
        try:
            if conn.execute("PRAGMA user_version").fetchone()[0] >= target:  # another process got there first
                conn.rollback()
                version = target
                continue
            rebuild = migrate(conn) or set()
            conn.execute(f"PRAGMA user_version={target}")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        version = target
        log.info("migrated the database to schema %d: %s", target, description)
        for station in sorted(rebuild):
            log.info("rebuilding hourly summaries for %s", station)
            rebuild_hourly(conn, station)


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


def _hourly_upsert_sql() -> str:
    cols = ["station_id", "hour_start", *HOURLY_COLUMNS]
    sets = []
    for c in HOURLY_COLUMNS:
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
    return row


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


REBUILD_CHUNK_S = 86400


def rebuild_hourly(conn: sqlite3.Connection, station_id: str | None = None) -> int:
    """Recompute the hourly summaries from the stored readings. Returns readings processed.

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
                    "FROM readings WHERE station_id = ? AND ts >= ? AND ts < ? ORDER BY ts, id",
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


# ---- Weather Underground queue -------------------------------------------------


def enqueue_wu(conn: sqlite3.Connection, station_id: str, received_at: float, path: str, raw_query: str) -> int:
    with conn:
        cur = conn.execute(
            "INSERT INTO wu_queue (station_id, received_at, path, raw_query) VALUES (?, ?, ?, ?)",
            (station_id, received_at, path, raw_query),
        )
    assert cur.lastrowid is not None
    return cur.lastrowid


def delete_wu(conn: sqlite3.Connection, row_id: int) -> None:
    with conn:
        conn.execute("DELETE FROM wu_queue WHERE id = ?", (row_id,))


def pending_wu(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM wu_queue ORDER BY id").fetchall()


def last_seen_map(conn: sqlite3.Connection) -> dict[str, int]:
    return {r["id"]: r["last_seen"] for r in conn.execute("SELECT id, last_seen FROM stations")}


# ---- Fallback file for writes that could not be stored ---------------------------


def write_fallback(path: Path, upload: Upload, received_at: float) -> None:
    """Append a reading that could not be stored, so it can be replayed later."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps({"received_at": received_at, "raw_query": upload.raw_masked})
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def replay_fallback(conn: sqlite3.Connection, path: Path) -> int:
    """Store every readable reading in the fallback file, then rename the file. Returns the count.

    Safe to run again after an interruption: a reading that is already stored is skipped.
    Lines that cannot be read are moved to a .unreadable file next to it, not dropped."""
    if not path.is_file():
        return 0
    count, unreadable = 0, []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
            upload = parse_upload(item["raw_query"], item["received_at"])
        except (ValueError, KeyError, TypeError) as exc:
            log.error("fallback line could not be read (%s): %.80s", exc, line)
            unreadable.append(line)
            continue
        ingest_reading(conn, upload, item["received_at"], source="replay")
        count += 1
    stamp = int(time.time())
    if unreadable:
        path.with_name(f"{path.name}.unreadable-{stamp}").write_text("\n".join(unreadable) + "\n", encoding="utf-8")
    path.rename(path.with_name(f"{path.name}.replayed-{stamp}"))
    return count


# ---- Maintenance -----------------------------------------------------------------


def clear_old_raw(conn: sqlite3.Connection, now: float, years: float) -> int:
    """Clear the raw request text from readings older than `years`. Parsed values stay."""
    cutoff = int(now - years * 365.25 * 86400)
    with conn:
        cur = conn.execute(
            "UPDATE readings SET raw_query = NULL WHERE raw_query IS NOT NULL AND ts < ?", (cutoff,)
        )
    return cur.rowcount


def snapshot(conn: sqlite3.Connection, backup_dir: Path, stamp: str, keep: int, prefix: str = "weather") -> Path:
    """Write a consistent copy of the database using SQLite's backup API, then prune."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    for leftover in backup_dir.glob(f"{prefix}-*.sqlite3.partial"):  # from a run that died half way
        leftover.unlink(missing_ok=True)
    final = backup_dir / f"{prefix}-{stamp}.sqlite3"
    partial = final.with_suffix(".sqlite3.partial")
    target = sqlite3.connect(partial)
    try:
        conn.backup(target)
    except BaseException:
        target.close()
        partial.unlink(missing_ok=True)
        raise
    target.close()
    partial.replace(final)
    for old in sorted(backup_dir.glob(f"{prefix}-*.sqlite3"))[:-keep]:
        old.unlink()
    return final


def newest_snapshot_time(backup_dir: Path) -> float | None:
    """Modification time of the newest finished snapshot, or None when there is none."""
    times = [p.stat().st_mtime for p in backup_dir.glob("weather-*.sqlite3")] if backup_dir.is_dir() else []
    return max(times, default=None)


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


# ---- Loading past data -----------------------------------------------------------


def first_live_ts(conn: sqlite3.Connection, station_id: str) -> int | None:
    row = conn.execute(
        "SELECT MIN(ts) FROM readings WHERE station_id = ? AND source = 'live'", (station_id,)
    ).fetchone()
    return row[0]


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
            f"ORDER BY ts, id",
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
