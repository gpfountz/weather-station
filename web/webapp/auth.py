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

"""Optional read-only keys for /api/v1 and /mcp (WS_API_KEYS). With no keys set, both stay open,
like the page: access is limited by the network (LAN and VPN) instead."""

from __future__ import annotations

import hmac
import json
import logging
import time
from urllib.parse import parse_qs

from starlette.types import ASGIApp, Receive, Scope, Send

log = logging.getLogger(__name__)
# A refused key is logged at most this often per client address.
LOG_EVERY_S = 3600


def protected(path: str) -> bool:
    return path.startswith("/api/v1/") or path == "/mcp"


class ApiKeyMiddleware:
    """Pure ASGI, so it never buffers a streamed reply. A key comes as `Authorization: Bearer <key>`
    or, for /api/v1 only, as `?key=<key>` for clients that cannot set headers."""

    def __init__(self, app: ASGIApp, keys: tuple[tuple[str, str], ...] = ()) -> None:
        self.app = app
        self.keys = keys
        self._logged: dict[str, float] = {}

    def client_name(self, key: str) -> str | None:
        found = None
        for name, wanted in self.keys:  # check every key, so the time taken says nothing about which matched
            if hmac.compare_digest(key.encode(), wanted.encode()):
                found = name
        return found

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not self.keys or not protected(scope["path"]):
            await self.app(scope, receive, send)
            return
        key = ""
        for name, value in scope.get("headers", []):
            if name == b"authorization":
                scheme, _, token = value.decode("latin-1").partition(" ")
                if scheme.lower() == "bearer":
                    key = token.strip()
        if not key and scope["path"].startswith("/api/v1/"):
            key = parse_qs(scope.get("query_string", b"").decode("latin-1")).get("key", [""])[0]
        if key and self.client_name(key) is not None:
            await self.app(scope, receive, send)
            return
        client = (scope.get("client") or ("unknown", 0))[0]
        now = time.monotonic()
        if now - self._logged.get(client, -LOG_EVERY_S) >= LOG_EVERY_S:
            if len(self._logged) > 1000:
                self._logged.clear()
            self._logged[client] = now
            log.warning("refused %s from %s: %s API key", scope["path"], client, "wrong" if key else "no")
        body = json.dumps({"error": "unauthorized", "detail": "a valid API key is required"}).encode()
        await send({"type": "http.response.start", "status": 401, "headers": [
            (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
            (b"www-authenticate", b"Bearer"), (b"cache-control", b"no-store")]})
        await send({"type": "http.response.body", "body": body})
