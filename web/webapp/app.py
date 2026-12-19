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

"""The web page, its JSON endpoints, the read-only /api/v1 REST API and the MCP endpoint."""

from __future__ import annotations

import hashlib
import logging
import sqlite3
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from weather_common.config import Config, load_config

from . import api_v1, queries
from .auth import ApiKeyMiddleware
from .mcp_tools import build_mcp, mcp_security
from .service import REFRESH_SECONDS, WeatherData

log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "static"
NO_CACHE = {"Cache-Control": "no-store"}
KEEP_A_YEAR = "public, max-age=31536000, immutable"
# The page links these with ?v=<content hash>, so a deploy changes their address.
VERSIONED = ("style.css", "app.js")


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
    data = WeatherData(cfg)
    zone = data.zone
    versions = {name: file_version(STATIC / name) for name in VERSIONED}
    index_page = versioned_index(versions)
    mcp = build_mcp(data)
    mcp_app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        transport_security=mcp_security(cfg),
    )

    def refresher(stop: threading.Event) -> None:
        started = time.monotonic()
        first = True
        while not stop.is_set():
            try:
                data.refresh_once()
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
        async with mcp.session_manager.run():
            yield
        stop.set()

    app = FastAPI(title="Weather station web", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    # Compress JSON, HTML, CSS and JS; small replies are not worth it.
    app.add_middleware(GZipMiddleware, minimum_size=1000)
    # Read-only keys (WS_API_KEYS) for /api/v1 and /mcp; with none set, both are open like the page.
    app.add_middleware(ApiKeyMiddleware, keys=cfg.api_keys)

    def reply(payload) -> JSONResponse:
        return JSONResponse(payload, headers=NO_CACHE)

    @app.exception_handler(sqlite3.Error)
    async def database_error(request: Request, exc: sqlite3.Error) -> JSONResponse:
        """A database that is unreadable mid-request (not just unopenable) is a 503, not a crash."""
        log.warning("database error on %s: %s", request.url.path, exc)
        if api_v1.is_v1(request):
            return api_v1.error_response(503, "database not available")
        return JSONResponse({"detail": "database not available"}, status_code=503, headers=NO_CACHE)

    api_v1.install_error_handlers(app)
    app.include_router(api_v1.create_router(data))
    # The MCP endpoint is a plain route of this app, so it shares the port and the middleware.
    app.router.routes.extend(mcp_app.routes)

    @app.get("/health-web")
    def health_web() -> PlainTextResponse:
        """Healthy only when the database can be opened read-only and read."""
        conn = data.open_db()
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
        return reply({"timezone": cfg.timezone})

    @app.get("/api/stations")
    def api_stations():
        conn = data.open_db()
        try:
            return reply(data.stations(conn))
        finally:
            conn.close()

    @app.get("/api/current")
    def api_current(station: str | None = None):
        conn = data.open_db()
        try:
            return reply(data.current(conn, data.visible(conn, station)))
        finally:
            conn.close()

    @app.get("/api/live")
    def api_live(station: str | None = None):
        conn = data.open_db()
        try:
            return reply(data.live(conn, data.visible(conn, station)))
        finally:
            conn.close()

    @app.get("/api/history")
    def api_history(
        station: str | None = None,
        range: str = Query("24h", alias="range"),
        start: str | None = None,
        end: str | None = None,
        res: str | None = Query(None, pattern="^(minute|5min|hour|day)$"),
    ):
        conn = data.open_db()
        try:
            return reply(data.history(conn, data.visible(conn, station), range, start, end, res))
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
        conn = data.open_db(shared=True)
        try:
            sid = data.visible(conn, station)
            try:
                first, last = queries.resolve_range(conn, sid, range, start, end, zone)
            except queries.BadRange as exc:
                raise HTTPException(400, str(exc)) from exc
            wanted = queries.pick_resolution(first, last, res)
            resolution = queries.fit_resolution(first, last, wanted, cfg.max_export_points)
            if resolution == "minute":
                lines = queries.minute_csv_lines(conn, sid, first, last, zone)
            else:
                hist = queries.history(conn, sid, first, last, zone, resolution)
                lines = queries.csv_lines(hist, zone)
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

    @app.get("/api/records")
    def api_records(station: str | None = None):
        conn = data.open_db()
        try:
            return reply(data.records(conn, data.visible(conn, station)))
        finally:
            conn.close()

    @app.get("/api/daily")
    def api_daily(station: str | None = None, month: str | None = Query(None, pattern=r"^\d{4}-\d{2}$")):
        conn = data.open_db()
        try:
            days = data.daily(conn, data.visible(conn, station))
        finally:
            conn.close()
        months = sorted({d["day"][:7] for d in days}, reverse=True)
        month = month or (months[0] if months else None)
        return reply({"months": months, "month": month, "days": [d for d in days if d["day"][:7] == month]})

    @app.get("/", include_in_schema=False)
    def index():
        return HTMLResponse(index_page, headers=NO_CACHE)

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        return FileResponse(STATIC / "icons" / "favicon.ico", headers={"Cache-Control": "no-cache"})

    app.mount("/static", VersionedFiles(directory=STATIC, versions=versions), name="static")
    return app
