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

from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, PlainTextResponse

PLACEHOLDER = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Weather station</title></head>
<body><h1>Weather station</h1><p>The web page is not built yet.</p></body></html>
"""


def create_app() -> FastAPI:
    app = FastAPI(title="Weather station web", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/health-web")
    def health_web() -> PlainTextResponse:
        return PlainTextResponse("ok\n")

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return PLACEHOLDER

    return app
