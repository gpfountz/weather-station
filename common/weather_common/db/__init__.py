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


"""SQLite storage, split by job. Everything is re-exported here, so callers keep writing
`from weather_common import db` and `db.ingest_reading(...)`.

- layout:      table definitions and column lists
- connection:  opening the database
- migrations:  schema versions and init_db
- hourly:      hourly summaries and rebuilding them
- readings:    storing readings, lookups, bulk loading
- forwards:    the Weather Underground queue and the fallback file
- maintenance: snapshots and retention
- history:     days of past data loaded from an outside service
"""

from __future__ import annotations

from ..parse import WEATHER_FIELDS
from .connection import connect
from .forwards import delete_wu, enqueue_wu, pending_wu, replay_fallback, write_fallback
from .history import backfill_days, replace_history_day
from .hourly import _HOURLY_UPSERT, REBUILD_CHUNK_S, hourly_row, rain_delta, rebuild_hourly
from .layout import BASE_SCHEMA_VERSION, HOURLY_COLUMNS, HOURLY_METRICS, SCHEMA
from .maintenance import clear_old_raw, newest_snapshot_time, snapshot
from .migrations import MIGRATIONS, SCHEMA_VERSION, init_db
from .readings import (
    close_minutes,
    delete_station_data,
    first_live_ts,
    ingest_live,
    ingest_reading,
    insert_readings_bulk,
    last_seen_map,
)

__all__ = [
    "BASE_SCHEMA_VERSION",
    "HOURLY_COLUMNS",
    "HOURLY_METRICS",
    "MIGRATIONS",
    "REBUILD_CHUNK_S",
    "SCHEMA",
    "SCHEMA_VERSION",
    "WEATHER_FIELDS",
    "_HOURLY_UPSERT",
    "backfill_days",
    "clear_old_raw",
    "close_minutes",
    "connect",
    "delete_station_data",
    "delete_wu",
    "enqueue_wu",
    "first_live_ts",
    "hourly_row",
    "ingest_live",
    "ingest_reading",
    "init_db",
    "insert_readings_bulk",
    "last_seen_map",
    "newest_snapshot_time",
    "pending_wu",
    "rain_delta",
    "rebuild_hourly",
    "replace_history_day",
    "replay_fallback",
    "snapshot",
    "write_fallback",
]
