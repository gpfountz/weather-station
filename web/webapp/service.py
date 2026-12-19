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

"""Read-side data access shared by the page's endpoints, the /api/v1 REST API and the MCP tools,
so all three give the same answers. Errors are HTTPExceptions: every caller is part of the web app."""

from __future__ import annotations

import logging
import sqlite3
import time
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from weather_common import db
from weather_common.config import Config

from . import queries

log = logging.getLogger(__name__)
# How often the background refresher rebuilds the slow figures, and how old they may be before
# a request recomputes them itself (when the refresher is not running, as in tests).
REFRESH_SECONDS = 60
EXTRAS_MAX_AGE = 2 * REFRESH_SECONDS


class WeatherData:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.zone = ZoneInfo(cfg.timezone)
        self.days_cache = queries.DailyCache(self.zone)
        # station -> (time.monotonic() when computed, the slow part of current())
        self._extras: dict[str, tuple[float, dict]] = {}

    def open_db(self, shared: bool = False) -> sqlite3.Connection:
        try:
            return db.connect(self.cfg.db_path, read_only=True, shared=shared)
        except sqlite3.Error as exc:
            log.warning("database not readable: %s", exc)
            raise HTTPException(503, "database not available") from exc

    def stations(self, conn: sqlite3.Connection) -> list[dict]:
        return queries.list_stations(conn, self.cfg.local_only_stations, self.cfg.hide_test_station)

    def visible(self, conn: sqlite3.Connection, station: str | None) -> str:
        """The station asked for, or the first one when none is named; 404 for one that is hidden or unknown."""
        stations = self.stations(conn)
        if not stations:
            raise HTTPException(404, "no stations yet")
        if station is None:
            return stations[0]["id"]
        if station not in {s["id"] for s in stations}:
            raise HTTPException(404, f"unknown station: {station}")
        return station

    def station_info(self, conn: sqlite3.Connection, station: str | None) -> dict:
        sid = self.visible(conn, station)
        return next(s for s in self.stations(conn) if s["id"] == sid)

    def extras(self, conn: sqlite3.Connection, station: str, ts: int, fresh: bool = False) -> dict:
        held = self._extras.get(station)
        if fresh or held is None or time.monotonic() - held[0] > EXTRAS_MAX_AGE:
            held = (time.monotonic(), queries.current_extras(conn, station, self.zone, ts, time.time(),
                                                             self.cfg.max_history_points))
            self._extras[station] = held
        return held[1]

    def live(self, conn: sqlite3.Connection, station: str) -> dict:
        data = queries.live(conn, station, self.zone)
        if data is None:
            raise HTTPException(404, "no readings yet")
        return data

    def current(self, conn: sqlite3.Connection, station: str) -> dict:
        data = self.live(conn, station)
        data.update(self.extras(conn, station, data["ts"]))
        return data

    def history(self, conn: sqlite3.Connection, station: str, range_: str, start: str | None, end: str | None,
                res: str | None, max_points: int | None = None) -> dict:
        try:
            first, last = queries.resolve_range(conn, station, range_, start, end, self.zone)
            return queries.history(conn, station, first, last, self.zone, res, max_points or self.cfg.max_history_points)
        except queries.BadRange as exc:
            raise HTTPException(400, str(exc)) from exc

    def daily(self, conn: sqlite3.Connection, station: str) -> list[dict]:
        return self.days_cache.get(conn, station)

    def records(self, conn: sqlite3.Connection, station: str) -> dict:
        return queries.records(self.daily(conn, station), self.zone)

    def refresh_once(self) -> None:
        """Rebuild each station's daily summaries (only new days after midnight) and the slow
        figures of the Now view, so page loads find them ready. It also keeps the database's
        pages in the NAS's memory, so the first load of the morning does not wait on the disk."""
        conn = db.connect(self.cfg.db_path, read_only=True)
        try:
            for s in self.stations(conn):
                self.days_cache.get(conn, s["id"])
                newest = conn.execute("SELECT MAX(ts) FROM readings WHERE station_id = ?", (s["id"],)).fetchone()[0]
                if newest is not None:
                    self.extras(conn, s["id"], newest, fresh=True)
        finally:
            conn.close()
