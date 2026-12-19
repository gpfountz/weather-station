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

"""The MCP endpoint (/mcp): a few read-only tools so an assistant such as Claude can answer
questions about current and past weather. A thin layer over the same data as /api/v1.

It speaks Streamable HTTP, stateless, with plain JSON replies. Claude reaches it only from apps
running on a computer on the LAN or VPN (Claude Code, or Claude Desktop through a local server
entry): connectors added on claude.ai are called from Anthropic's cloud, which cannot reach it."""

from __future__ import annotations

import os
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any, TypeVar

from fastapi import HTTPException
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

from weather_common import __version__
from weather_common.config import Config

from . import api_v1
from .service import WeatherData

# Smaller than the page's limits: an assistant reads every number it is given.
MAX_HISTORY_POINTS = 1000
MAX_DAILY_DAYS = 400
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
INSTRUCTIONS = (
    "Data from a personal weather station. Imperial units (see each result's units). Times are Unix seconds "
    "(UTC); *_local fields and daily 'day' values are in the station's time zone. Use get_current_conditions "
    "for now, get_daily_summaries or get_records for questions about days, weeks, months or years, and "
    "get_history only when you need readings within a day. Station is optional: the first station is used."
)
T = TypeVar("T")


def mcp_security(cfg: Config) -> TransportSecuritySettings:
    """Against DNS rebinding: refuse any request from a web page (it has an Origin header), and check
    the Host header when mcp_allowed_hosts is set."""
    hosts = list(cfg.mcp_allowed_hosts)
    return TransportSecuritySettings(enable_dns_rebinding_protection=True, validate_host=bool(hosts),
                                     allowed_hosts=hosts, allowed_origins=[])


def build_mcp(data: WeatherData) -> MCPServer:
    build = os.environ.get("WS_BUILD")
    mcp: MCPServer = MCPServer(
        name="weather-station",
        title="Weather station",
        instructions=INSTRUCTIONS,
        version=f"{__version__}+{build}" if build and build != "dev" else __version__,
        log_level=None,  # the app's own logging setup stays in charge
        subscriptions=False,  # stateless: no long-lived change streams
    )
    zone = data.zone

    def read(fn: Callable[[Any], T]) -> T:
        """Run fn(conn) on a read-only connection; errors become tool errors the assistant can read."""
        try:
            conn = data.open_db()
            try:
                return fn(conn)
            finally:
                conn.close()
        except HTTPException as exc:
            raise ToolError(str(exc.detail)) from exc

    def current(conn: Any, station: str | None) -> dict:
        info = data.station_info(conn, station and station.upper())
        return api_v1.observation(data.current(conn, info["id"]), info, zone)

    @mcp.tool(annotations=READ_ONLY)
    def list_stations() -> dict:
        """List the weather stations, with the times of their first and last readings."""
        return read(lambda conn: {"stations": data.stations(conn)})

    @mcp.tool(annotations=READ_ONLY)
    def get_current_conditions(station: str | None = None) -> dict:
        """Current conditions: temperature, feels like, humidity, dew point, wind and gusts, pressure and its
        3-hour trend, rain today and its rate, UV, solar; today's highs and lows; 30-day ranges; 3-day,
        weekly and monthly rain. 'stale' is true when no reading has arrived for 5 minutes."""
        return read(lambda conn: current(conn, station))

    @mcp.tool(annotations=READ_ONLY)
    def get_history(station: str | None = None, range: str = "24h", start: str | None = None,
                    end: str | None = None, resolution: str | None = None) -> dict:
        """Readings over time as parallel arrays: t (Unix seconds) and one series per measure.
        range: 24h, 3d, 5d, 7d, 14d, 30d, 3m, 6m, 1y, 2y, all, or custom with start (and optional end) as
        YYYY-MM-DD or an ISO 8601 time. resolution: minute, 5min, hour or day; chosen from the span if left
        out, and coarsened so the result has at most 1000 points."""
        if resolution is not None and resolution not in ("minute", "5min", "hour", "day"):
            raise ToolError("resolution must be minute, 5min, hour or day")

        def run(conn: Any) -> dict:
            sid = data.visible(conn, station and station.upper())
            out = data.history(conn, sid, range, start, end, resolution, MAX_HISTORY_POINTS)
            out["units"] = api_v1.UNITS
            return out

        return read(run)

    @mcp.tool(annotations=READ_ONLY)
    def get_daily_summaries(station: str | None = None, start_day: str | None = None,
                            end_day: str | None = None) -> dict:
        """One summary per local day: high and low with times, average temperature, rain, strongest gust
        with time, average wind, pressure high and low, highest UV. Days are YYYY-MM-DD. end_day defaults
        to today, start_day to 30 days before end_day; at most 400 days per call."""
        try:
            last = date.fromisoformat(end_day) if end_day else datetime.now(zone).date()
            first = date.fromisoformat(start_day) if start_day else last - timedelta(days=30)
        except ValueError as exc:
            raise ToolError(f"days must be YYYY-MM-DD: {exc}") from exc
        if first > last:
            raise ToolError("start_day must not be after end_day")
        if (last - first).days >= MAX_DAILY_DAYS:
            raise ToolError(f"at most {MAX_DAILY_DAYS} days per call; ask for a shorter span, or use get_records")
        lo, hi = first.isoformat(), last.isoformat()

        def run(conn: Any) -> dict:
            sid = data.visible(conn, station and station.upper())
            days = [d for d in data.daily(conn, sid) if lo <= d["day"] <= hi]
            return {"station": sid, "start_day": lo, "end_day": hi, "days": days, "units": api_v1.UNITS}

        return read(run)

    @mcp.tool(annotations=READ_ONLY)
    def get_records(station: str | None = None, period: str | None = None) -> dict:
        """Records for this calendar week (from Sunday), month, year and all time: hottest, coldest, wettest
        day, strongest gust, highest and lowest pressure, highest UV, total rain, and days counted.
        period: week, month, year or all; all four if left out."""
        if period is not None and period not in ("week", "month", "year", "all"):
            raise ToolError("period must be week, month, year or all")

        def run(conn: Any) -> dict:
            sid = data.visible(conn, station and station.upper())
            found = data.records(conn, sid)
            return {"station": sid, "periods": {period: found[period]} if period else found, "units": api_v1.UNITS}

        return read(run)

    return mcp
