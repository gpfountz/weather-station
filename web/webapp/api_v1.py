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

"""The versioned, read-only REST API for widgets and other clients: /api/v1/...

Within v1, changes are additive only: fields may be added, but never renamed, removed or given a
new meaning, unit or type. Clients should ignore fields they do not know. The page keeps its own
unversioned /api/... endpoints, which may change with the page."""

from __future__ import annotations

import hashlib
import json
import time
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, FastAPI, Query, Request, Response
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from .service import WeatherData

PREFIX = "/api/v1"
API_VERSION = "1.0"
UNITS = {"temp": "F", "humidity": "%", "wind": "mph", "pressure": "inHg", "rain": "in", "rain_rate": "in/h",
         "solar": "W/m2", "uv": "index"}
# The compact widget reply: these fields of the current reading, in this order.
WIDGET_FIELDS = ("temp", "feels_like", "temp_high_today", "temp_low_today", "humidity", "wind", "gust", "wind_dir",
                 "wind_compass", "pressure", "pressure_trend", "rain_today", "rain_rate", "uv")
RANGE_PATTERN = "^(24h|3d|5d|7d|14d|30d|3m|6m|1y|2y|all|custom)$"
RES_PATTERN = "^(minute|5min|hour|day)$"
DAY_PATTERN = r"^\d{4}-\d{2}-\d{2}$"
ERROR_CODES = {400: "bad_request", 401: "unauthorized", 404: "not_found", 405: "method_not_allowed",
               422: "bad_request", 503: "unavailable"}


def is_v1(request: Request) -> bool:
    return request.url.path.startswith(PREFIX + "/")


def error_response(status: int, detail: str) -> JSONResponse:
    status = 400 if status == 422 else status
    return JSONResponse({"error": ERROR_CODES.get(status, "error"), "detail": detail}, status_code=status,
                        headers={"Cache-Control": "no-store", "X-API-Version": API_VERSION})


def install_error_handlers(app: FastAPI) -> None:
    """v1 errors have one shape, {"error": code, "detail": text}; the page's endpoints keep FastAPI's."""

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
        if is_v1(request):
            return error_response(exc.status_code, str(exc.detail))
        return await http_exception_handler(request, exc)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> Response:
        if is_v1(request):
            problems = "; ".join(f"{'.'.join(str(p) for p in e['loc'][1:])}: {e['msg']}" for e in exc.errors())
            return error_response(400, problems or "bad request")
        return await request_validation_exception_handler(request, exc)


def _etag(payload: dict) -> str:
    """Weak, and blind to age_seconds, which changes on every request while the reading does not."""
    stable = {k: v for k, v in payload.items() if k != "age_seconds"}
    return 'W/"' + hashlib.sha256(json.dumps(stable, sort_keys=True).encode()).hexdigest()[:20] + '"'


def _reply(request: Request, payload: Any, max_age: int, etag: bool = False) -> Response:
    headers = {"Cache-Control": f"max-age={max_age}", "X-API-Version": API_VERSION}
    if etag:
        tag = _etag(payload)
        headers["ETag"] = tag
        wanted = [t.strip() for t in request.headers.get("if-none-match", "").split(",")]
        if tag in wanted or tag[2:] in wanted:
            return Response(status_code=304, headers=headers)
    return JSONResponse(payload, headers=headers)


def observation(reading: dict, info: dict, zone: ZoneInfo) -> dict:
    """A current reading in v1 form: ts becomes observed_at (plus observed_local), rain_daily becomes rain_today."""
    ts = reading["ts"]
    out = {"station": info["id"], "name": info["name"], "observed_at": ts,
           "observed_local": datetime.fromtimestamp(ts, zone).isoformat(timespec="seconds"),
           "age_seconds": reading["age_seconds"], "stale": reading["stale"]}
    for key, value in reading.items():
        if key not in ("ts", "station", "age_seconds", "stale"):
            out["rain_today" if key == "rain_daily" else key] = value
    out["units"] = UNITS
    return out


def create_router(data: WeatherData) -> APIRouter:
    router = APIRouter(prefix=PREFIX)
    zone = data.zone

    @router.get("/stations", summary="Stations with readings")
    def stations(request: Request) -> Response:
        conn = data.open_db()
        try:
            listed = data.stations(conn)
        finally:
            conn.close()
        return _reply(request, {"stations": listed}, 300)

    @router.get("/stations/{station}/widget", summary="Compact current conditions for widgets")
    def widget(request: Request, station: str) -> Response:
        conn = data.open_db()
        try:
            info = data.station_info(conn, station.upper())
            full = observation(data.live(conn, info["id"]), info, zone)
        finally:
            conn.close()
        keep = ("station", "name", "observed_at", "observed_local", "age_seconds", "stale", *WIDGET_FIELDS, "units")
        return _reply(request, {k: full.get(k) for k in keep}, 30, etag=True)

    @router.get("/stations/{station}/current", summary="Full current conditions, today's highs and lows, 30-day ranges, rain totals")
    def current(request: Request, station: str) -> Response:
        conn = data.open_db()
        try:
            info = data.station_info(conn, station.upper())
            payload = observation(data.current(conn, info["id"]), info, zone)
        finally:
            conn.close()
        return _reply(request, payload, 30, etag=True)

    @router.get("/stations/{station}/history", summary="Time series for a range")
    def history(
        request: Request,
        station: str,
        range: str = Query("24h", pattern=RANGE_PATTERN, description="Named range, or custom with start (and end)"),
        start: str | None = Query(None, description="custom range start: YYYY-MM-DD or ISO 8601 time"),
        end: str | None = Query(None, description="custom range end: YYYY-MM-DD (whole day) or ISO 8601 time"),
        res: str | None = Query(None, pattern=RES_PATTERN, description="Resolution; chosen from the span if left out"),
    ) -> Response:
        conn = data.open_db()
        try:
            sid = data.visible(conn, station.upper())
            payload = data.history(conn, sid, range, start, end, res)
        finally:
            conn.close()
        payload["units"] = UNITS
        finished = payload["end"] < time.time() - 120  # a range wholly in the past does not change
        return _reply(request, payload, 3600 if finished else 60)

    @router.get("/stations/{station}/daily", summary="Daily summaries for a date range")
    def daily(
        request: Request,
        station: str,
        from_: str | None = Query(None, alias="from", pattern=DAY_PATTERN, description="First day, YYYY-MM-DD; default 30 days before `to`"),
        to: str | None = Query(None, pattern=DAY_PATTERN, description="Last day, YYYY-MM-DD; default today"),
    ) -> Response:
        today = datetime.now(zone).date()
        try:
            last = date.fromisoformat(to) if to else today
            first = date.fromisoformat(from_) if from_ else last - timedelta(days=30)
        except ValueError as exc:
            raise StarletteHTTPException(400, f"bad date: {exc}") from exc
        if first > last:
            raise StarletteHTTPException(400, "from must not be after to")
        conn = data.open_db()
        try:
            sid = data.visible(conn, station.upper())
            days = data.daily(conn, sid)
        finally:
            conn.close()
        lo, hi = first.isoformat(), last.isoformat()
        payload = {"station": sid, "from": lo, "to": hi, "days": [d for d in days if lo <= d["day"] <= hi], "units": UNITS}
        return _reply(request, payload, 3600 if last < today else 300)

    @router.get("/stations/{station}/records", summary="Records for this week, month, year and all time")
    def records(
        request: Request,
        station: str,
        period: str | None = Query(None, pattern="^(week|month|year|all)$", description="One period; all four if left out"),
    ) -> Response:
        conn = data.open_db()
        try:
            sid = data.visible(conn, station.upper())
            found = data.records(conn, sid)
        finally:
            conn.close()
        periods = {period: found[period]} if period else found
        return _reply(request, {"station": sid, "periods": periods, "units": UNITS}, 300)

    spec: dict[str, Any] = {}

    @router.get("/openapi.json", include_in_schema=False)
    def openapi(request: Request) -> Response:
        if not spec:
            spec.update(get_openapi(title="Weather station API", version=API_VERSION, routes=router.routes,
                                    description="Read-only weather station data. Imperial units; times are Unix seconds (UTC)."))
        return _reply(request, spec, 3600)

    return router
