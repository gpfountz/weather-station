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

import hashlib
import logging
import sqlite3
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from weather_common import db
from weather_common.config import Config, load_config

from . import queries

log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "static"
NO_CACHE = {"Cache-Control": "no-store"}
KEEP_A_YEAR = "public, max-age=31536000, immutable"
# The page links these with ?v=<content hash>, so a deploy changes their address.
VERSIONED = ("style.css", "app.js")
# How often the background refresher rebuilds the slow figures, and how old they may be before
# a request recomputes them itself (when the refresher is not running, as in tests).
REFRESH_SECONDS = 60
EXTRAS_MAX_AGE = 2 * REFRESH_SECONDS


def file_version(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


class VersionedFiles(StaticFiles):
    """Static files. A file asked for with its current ?v=<hash> is kept by the browser for a year
    without re-checking: a deploy that changes it also changes its address in the page. Any other
    request (icons, or an old hash) must be re-checked on every load (cheap 304 when unchanged)."""

    def __init__(self, *args, versions: dict[str, str], **kwargs):
        super().__init__(*args, **kwargs)
        self.versions = versions

    def file_response(self, full_path, stat_result, scope, status_code: int = 200):
        response = super().file_response(full_path, stat_result, scope, status_code)
        wanted = self.versions.get(Path(full_path).name)
        asked = scope.get("query_string", b"").decode("latin-1")
        response.headers["Cache-Control"] = KEEP_A_YEAR if wanted and asked == f"v={wanted}" else "no-cache"
        return response


def versioned_index(versions: dict[str, str]) -> str:
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    for name, version in versions.items():
        link = f'"/static/{name}"'
        if link not in page:
            raise RuntimeError(f"index.html does not link {link}")
        page = page.replace(link, f'"/static/{name}?v={version}"')
    return page


def create_app(cfg: Config | None = None) -> FastAPI:
    cfg = cfg or load_config()
    zone = ZoneInfo(cfg.timezone)
    days_cache = queries.DailyCache(zone)
    # station -> (time.monotonic() when computed, the slow part of /api/current)
    extras_cache: dict[str, tuple[float, dict]] = {}
    versions = {name: file_version(STATIC / name) for name in VERSIONED}
    index_page = versioned_index(versions)

    def extras(conn: sqlite3.Connection, station: str, ts: int, fresh: bool = False) -> dict:
        held = extras_cache.get(station)
        if fresh or held is None or time.monotonic() - held[0] > EXTRAS_MAX_AGE:
            held = (time.monotonic(), queries.current_extras(conn, station, zone, ts, time.time(), cfg.max_history_points))
            extras_cache[station] = held
        return held[1]

    def refresh_once() -> None:
        """Rebuild each station's daily summaries (only new days after midnight) and the slow
        figures of the Now view, so page loads find them ready. It also keeps the database's
        pages in the NAS's memory, so the first load of the morning does not wait on the disk."""
        conn = db.connect(cfg.db_path, read_only=True)
        try:
            for s in queries.list_stations(conn, cfg.local_only_stations, cfg.hide_test_station):
                days_cache.get(conn, s["id"])
                newest = conn.execute("SELECT MAX(ts) FROM readings WHERE station_id = ?", (s["id"],)).fetchone()[0]
                if newest is not None:
                    extras(conn, s["id"], newest, fresh=True)
        finally:
            conn.close()

    def refresher(stop: threading.Event) -> None:
        started = time.monotonic()
        first = True
        while not stop.is_set():
            try:
                refresh_once()
                if first:
                    log.info("daily summaries and current figures ready in %.1f s", time.monotonic() - started)
            except sqlite3.Error as exc:
                log.warning("background refresh skipped: %s", exc)
            except Exception:
                log.exception("background refresh failed")
            first = False
            stop.wait(REFRESH_SECONDS)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        stop = threading.Event()
        threading.Thread(target=refresher, args=(stop,), name="refresher", daemon=True).start()
        yield
        stop.set()

    app = FastAPI(title="Weather station web", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    # Compress JSON, HTML, CSS and JS; small replies are not worth it.
    app.add_middleware(GZipMiddleware, minimum_size=1000)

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
            sid = visible(conn, station)
            data = queries.live(conn, sid, zone)
            if data is not None:
                data.update(extras(conn, sid, data["ts"]))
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
        return HTMLResponse(index_page, headers=NO_CACHE)

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        return FileResponse(STATIC / "icons" / "favicon.ico", headers={"Cache-Control": "no-cache"})

    app.mount("/static", VersionedFiles(directory=STATIC, versions=versions), name="static")
    return app
