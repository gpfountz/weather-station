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


"""Schema versions: the ordered migrations and init_db."""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path

from .hourly import rebuild_hourly
from .layout import BASE_SCHEMA_VERSION, SCHEMA
from .maintenance import snapshot

log = logging.getLogger(__name__)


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


def _migrate_3_minute_rows(conn: sqlite3.Connection) -> None:
    """Live uploads are merged into one row per minute. `samples` counts the uploads in a row;
    `hourly_done` is 0 while the row's minute is still open and it is not yet in the hourly
    summaries. Every existing row is already in them."""
    conn.execute("ALTER TABLE readings ADD COLUMN samples INTEGER NOT NULL DEFAULT 1")
    conn.execute("ALTER TABLE readings ADD COLUMN hourly_done INTEGER NOT NULL DEFAULT 1")
    conn.execute("CREATE INDEX readings_open ON readings(station_id, ts) WHERE hourly_done = 0")


def _migrate_4_rain_rate(conn: sqlite3.Connection) -> None:
    """The hourly summaries keep the peak rain rate (in/h), for the History rain chart at hour
    and day resolution. Filled from the stored readings, which already hold the console's rate."""
    conn.execute("ALTER TABLE hourly ADD COLUMN rain_rate_max REAL")
    conn.execute(
        "UPDATE hourly SET rain_rate_max = (SELECT MAX(rainin) FROM readings r WHERE r.station_id = hourly.station_id "
        "AND r.ts >= hourly.hour_start AND r.ts < hourly.hour_start + 3600 AND r.hourly_done = 1)"
    )


# (version, description, function). A function runs inside a transaction together with the
# user_version bump, and may return the stations whose hourly summaries need a rebuild.
# Never edit or reorder an entry that has shipped; add a new one.
MIGRATIONS: list[tuple[int, str, Callable[[sqlite3.Connection], set[str] | None]]] = [
    (2, "one reading per station, timestamp and source", _migrate_2_unique_readings),
    (3, "one live row per minute: samples and hourly_done columns", _migrate_3_minute_rows),
    (4, "peak rain rate in the hourly summaries", _migrate_4_rain_rate),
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

    rebuild: set[str] = set()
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
            rebuild |= migrate(conn) or set()
            conn.execute(f"PRAGMA user_version={target}")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        version = target
        log.info("migrated the database to schema %d: %s", target, description)
    # Rebuilds wait until every migration has run: rebuild_hourly expects the newest schema.
    for station in sorted(rebuild):
        log.info("rebuilding hourly summaries for %s", station)
        rebuild_hourly(conn, station)
