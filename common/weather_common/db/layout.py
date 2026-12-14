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


"""The tables: schema text, column lists and the hourly summary layout."""

from __future__ import annotations

from ..parse import WEATHER_FIELDS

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
_BASE_HOURLY_COLUMNS = list(HOURLY_COLUMNS)  # the hourly table in schema version 1
HOURLY_COLUMNS += ["rain_rate_max"]  # added by migration 4

_HOURLY_DDL = ",\n  ".join(
    f"{c} {'INTEGER' if c == 'n' or c.endswith('_n') else 'REAL'}"
    + (" NOT NULL DEFAULT 0" if c == "n" or c.endswith(("_n", "_sum", "_cos", "_sin", "rain_in")) else "")
    for c in _BASE_HOURLY_COLUMNS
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
