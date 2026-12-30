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

"""The receiver's HTTP application."""

from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from weather_common.config import Config
from weather_common.parse import BadUpload, parse_upload

from . import health
from .service import Receiver

log = logging.getLogger(__name__)

UPLOAD_PATH = "/weatherstation/updateweatherstation.php"


def _verdict(result: tuple[bool, str] | None) -> PlainTextResponse:
    if result is None:
        return PlainTextResponse("unknown station\n", status_code=404)
    ok, text = result
    return PlainTextResponse(text + "\n", status_code=200 if ok else 503)


def create_app(cfg: Config) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.receiver = Receiver(cfg)
        log.info("receiver started on port %d, data in %s", cfg.port, cfg.data_dir)
        try:
            yield
        finally:
            log.info("receiver stopping")
            app.state.receiver.shutdown()

    app = FastAPI(title="Weather station receiver", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get(UPLOAD_PATH)
    def upload(request: Request) -> PlainTextResponse:
        raw_query = request.scope["query_string"].decode("latin-1")
        received_at = time.time()
        try:
            parsed = parse_upload(raw_query, received_at, cfg.max_clock_skew_s)
        except BadUpload:
            # A fixed reply: exception text never goes back to the client.
            return PlainTextResponse("bad request: missing or invalid station ID\n", status_code=400)
        refusal = request.app.state.receiver.refusal(parsed.station_id, parsed.password)
        if refusal:
            return PlainTextResponse(f"refused: {refusal}\n", status_code=403)
        if parsed.ts_adjusted:
            log.warning("%s sent a dateutc more than %.0f s from now; using the arrival time", parsed.station_id, cfg.max_clock_skew_s)
        request.app.state.receiver.submit(parsed, request.url.path, raw_query, received_at)
        # The same body Weather Underground returns, so the console is satisfied at once.
        return PlainTextResponse("success\n")

    @app.head(UPLOAD_PATH)
    def refuse_head_upload() -> PlainTextResponse:
        """FastAPI answers HEAD by running the GET route, which here would store and forward a reading."""
        # Declared after the GET route, so that other methods are still answered for GET.
        return PlainTextResponse(status_code=405, headers={"Allow": "GET"})

    @app.get("/health-proxy")
    def health_proxy_process() -> PlainTextResponse:
        return PlainTextResponse("ok\n")

    @app.get("/health")
    def overall(request: Request) -> JSONResponse:
        ok, body = health.overall(request.app.state.receiver.state, cfg)
        return JSONResponse(body, status_code=200 if ok else 503)

    @app.get("/health/db")
    def health_db(request: Request) -> PlainTextResponse:
        return _verdict(health.db_check(request.app.state.receiver.state))

    @app.get("/health/snapshot")
    def health_snapshot(request: Request) -> PlainTextResponse:
        return _verdict(health.snapshot_check(request.app.state.receiver.state, cfg))

    @app.get("/health/console/{station_id}")
    def health_console(station_id: str, request: Request) -> PlainTextResponse:
        return _verdict(health.console_check(request.app.state.receiver.state, cfg, station_id))

    @app.get("/health/proxy/{station_id}")
    def health_proxy(station_id: str, request: Request) -> PlainTextResponse:
        return _verdict(health.proxy_check(request.app.state.receiver.state, cfg, station_id))

    return app
