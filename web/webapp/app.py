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

"""The web page and its read-only JSON API."""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from weather_common import db
from weather_common.config import Config, load_config

from . import queries

log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "static"
NO_CACHE = {"Cache-Control": "no-store"}


class RevalidatedFiles(StaticFiles):
    """Static files the browser must re-check on every load (cheap 304 when unchanged), so a deploy
    can never leave a new index.html running an old app.js or style.css."""

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


def create_app(cfg: Config | None = None) -> FastAPI:
    cfg = cfg or load_config()
    zone = ZoneInfo(cfg.timezone)
    days_cache = queries.DailyCache(zone)

    def warm_up() -> None:
        """Build each station's past daily summaries once at start, so the first Records visit is quick."""
        started = time.monotonic()
        try:
            conn = db.connect(cfg.db_path, read_only=True)
            try:
                for s in queries.list_stations(conn, cfg.local_only_stations, cfg.hide_test_station):
                    days_cache.get(conn, s["id"])
            finally:
                conn.close()
        except sqlite3.Error as exc:
            log.warning("daily summary warm-up skipped: %s", exc)
            return
        log.info("daily summaries ready in %.1f s", time.monotonic() - started)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        threading.Thread(target=warm_up, name="warm-up", daemon=True).start()
        yield

    app = FastAPI(title="Weather station web", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    def open_db(shared: bool = False) -> sqlite3.Connection:
        try:
            return db.connect(cfg.db_path, read_only=True, shared=shared)
        except sqlite3.Error as exc:
            log.warning("database not readable: %s", exc)
            raise HTTPException(503, "database not available") from exc

    def visible(conn: sqlite3.Connection, station: str | None) -> str:
        stations = queries.list_stations(conn, cfg.local_only_stations, cfg.hide_test_station)
        if not stations:
            raise HTTPException(404, "no stations yet")
        if station is None:
            return stations[0]["id"]
        if station not in {s["id"] for s in stations}:
            raise HTTPException(404, f"unknown station: {station}")
        return station

    def reply(payload) -> JSONResponse:
        return JSONResponse(payload, headers=NO_CACHE)

    @app.exception_handler(sqlite3.Error)
    async def database_error(request: Request, exc: sqlite3.Error) -> JSONResponse:
        """A database that is unreadable mid-request (not just unopenable) is a 503, not a crash."""
        log.warning("database error on %s: %s", request.url.path, exc)
        return JSONResponse({"detail": "database not available"}, status_code=503, headers=NO_CACHE)

    @app.get("/health-web")
    def health_web() -> PlainTextResponse:
        """Healthy only when the database can be opened read-only and read."""
        conn = open_db()
        try:
            conn.execute("SELECT id FROM stations LIMIT 1").fetchall()
        except sqlite3.Error as exc:
            log.warning("health check: database not readable: %s", exc)
            raise HTTPException(503, "database not readable") from exc
        finally:
            conn.close()
        return PlainTextResponse("ok\n")

    @app.get("/api/config")
    def api_config():
        return reply({"timezone": cfg.timezone, "refresh_seconds": 10, "stale_after_seconds": queries.STALE_AFTER_SECONDS})

    @app.get("/api/stations")
    def api_stations():
        conn = open_db()
        try:
            return reply(queries.list_stations(conn, cfg.local_only_stations, cfg.hide_test_station))
        finally:
            conn.close()

    @app.get("/api/current")
    def api_current(station: str | None = None):
        conn = open_db()
        try:
            data = queries.current(conn, visible(conn, station), zone, max_points=cfg.max_history_points)
        finally:
            conn.close()
        if data is None:
            raise HTTPException(404, "no readings yet")
        return reply(data)

    @app.get("/api/live")
    def api_live(station: str | None = None):
        conn = open_db()
        try:
            data = queries.live(conn, visible(conn, station), zone)
        finally:
            conn.close()
        if data is None:
            raise HTTPException(404, "no readings yet")
        return reply(data)

    def load_history(conn, station, range_, start, end, res):
        try:
            first, last = queries.resolve_range(conn, station, range_, start, end, zone)
            return queries.history(conn, station, first, last, zone, res, cfg.max_history_points)
        except queries.BadRange as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/api/history")
    def api_history(
        station: str | None = None,
        range: str = Query("24h", alias="range"),
        start: str | None = None,
        end: str | None = None,
        res: str | None = Query(None, pattern="^(minute|5min|hour|day)$"),
    ):
        conn = open_db()
        try:
            return reply(load_history(conn, visible(conn, station), range, start, end, res))
        finally:
            conn.close()

    @app.get("/api/export.csv")
    def api_export(
        station: str | None = None,
        range: str = Query("24h", alias="range"),
        start: str | None = None,
        end: str | None = None,
        res: str | None = Query(None, pattern="^(minute|5min|hour|day)$"),
    ):
        # The connection is used while the response streams, from the server's worker threads.
        conn = open_db(shared=True)
        try:
            sid = visible(conn, station)
            try:
                first, last = queries.resolve_range(conn, sid, range, start, end, zone)
            except queries.BadRange as exc:
                raise HTTPException(400, str(exc)) from exc
            wanted = queries.pick_resolution(first, last, res)
            resolution = queries.fit_resolution(first, last, wanted, cfg.max_export_points)
            if resolution == "minute":
                lines = queries.minute_csv_lines(conn, sid, first, last, zone)
            else:
                data = queries.history(conn, sid, first, last, zone, resolution)
                lines = queries.csv_lines(data, zone)
        except BaseException:
            conn.close()
            raise
        name = f"{sid}-{resolution}-{time.strftime('%Y%m%d', time.gmtime(first))}.csv"
        headers = {"Content-Disposition": f'attachment; filename="{name}"', **NO_CACHE}

        def stream():
            try:
                yield from lines
            finally:
                conn.close()

        return StreamingResponse(stream(), media_type="text/csv", headers=headers)

    def daily(conn, station):
        return days_cache.get(conn, station)

    @app.get("/api/records")
    def api_records(station: str | None = None):
        conn = open_db()
        try:
            return reply(queries.records(daily(conn, visible(conn, station)), zone))
        finally:
            conn.close()

    @app.get("/api/daily")
    def api_daily(station: str | None = None, month: str | None = Query(None, pattern=r"^\d{4}-\d{2}$")):
        conn = open_db()
        try:
            days = daily(conn, visible(conn, station))
        finally:
            conn.close()
        months = sorted({d["day"][:7] for d in days}, reverse=True)
        month = month or (months[0] if months else None)
        return reply({"months": months, "month": month, "days": [d for d in days if d["day"][:7] == month]})

    @app.get("/", include_in_schema=False)
    def index(request: Request):
        return FileResponse(STATIC / "index.html", headers=NO_CACHE)

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        return FileResponse(STATIC / "icons" / "favicon.ico", headers={"Cache-Control": "no-cache"})

    app.mount("/static", RevalidatedFiles(directory=STATIC), name="static")
    return app
