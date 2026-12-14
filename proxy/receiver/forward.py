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

"""Forwarding of an upload to Weather Underground."""

from __future__ import annotations

import http.client

from weather_common.config import Config
from weather_common.parse import mask_password


def send_to_wu(cfg: Config, path: str, raw_query: str) -> tuple[bool, str]:
    """Send the query string to Weather Underground exactly as the console sent it.

    Returns (ok, detail); never raises. Success means HTTP 200 with a body starting "success".
    The detail never contains the query string, which holds the station password: it is built
    from the status and reply only, and an exception gives just its type (some, such as
    http.client.InvalidURL, quote the whole request line in their message).
    """
    factory = http.client.HTTPSConnection if cfg.wu_scheme == "https" else http.client.HTTPConnection
    conn = factory(cfg.wu_host, cfg.wu_port, timeout=cfg.attempt_timeout_s)
    try:
        conn.request(
            "GET",
            f"{path}?{raw_query}",
            headers={"Host": cfg.wu_host, "Accept": "*/*", "Connection": "close"},
        )
        response = conn.getresponse()
        body = response.read(1024).decode("latin-1", "replace").strip()
        if response.status == 200 and body.lower().startswith("success"):
            return True, "ok"
        return False, f"HTTP {response.status}: {mask_password(body[:80])}"
    except OSError as exc:
        # Network errors (refused, timed out, DNS, TLS): their text names the host, never the URL.
        return False, f"{type(exc).__name__}: {exc}"
    except Exception as exc:
        # Anything else (InvalidURL, UnicodeEncodeError, a bad reply): the type alone.
        return False, type(exc).__name__
    finally:
        conn.close()
