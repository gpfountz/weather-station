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

"""Health checks, one per failure type, so Monit can alert on each separately.

Each check answers 200 with "ok", or 503 with a one-line reason.
"""

from __future__ import annotations

import time
from typing import Any

from weather_common.config import Config

from .state import HealthState


def _age_text(seconds: float) -> str:
    if seconds < 120:
        return f"{seconds:.0f} s"
    if seconds < 7200:
        return f"{seconds / 60:.0f} min"
    return f"{seconds / 3600:.1f} h"


def console_check(state: HealthState, cfg: Config, station_id: str, now: float | None = None) -> tuple[bool, str] | None:
    """None when the station is unknown."""
    now = time.time() if now is None else now
    with state.lock:
        last = state.last_upload.get(station_id)
    if last is None:
        return None
    age = now - last
    if age > cfg.console_silence_s:
        return False, f"no upload from {station_id} for {_age_text(age)}"
    return True, "ok"


def proxy_check(state: HealthState, cfg: Config, station_id: str) -> tuple[bool, str] | None:
    with state.lock:
        known = station_id in state.last_upload
        proxy = state.proxy.get(station_id)
        failure = proxy.failure if proxy else None
    if not known:
        return None
    if cfg.is_local_only(station_id):
        return True, "ok (local-only station, not forwarded)"
    if failure:
        return False, f"forwarding {station_id} to Weather Underground failing since {_age_text(time.time() - failure.since)} ago: {failure.reason}"
    return True, "ok"


def db_check(state: HealthState) -> tuple[bool, str]:
    with state.lock:
        failure = state.db.failure
    if failure:
        return False, f"database writes failing since {_age_text(time.time() - failure.since)} ago: {failure.reason}"
    return True, "ok"


def snapshot_check(state: HealthState, cfg: Config, now: float | None = None) -> tuple[bool, str]:
    """Fails when the last snapshot attempt failed, or the newest snapshot is too old.
    With no snapshot yet, the service gets the same allowance counted from its start."""
    now = time.time() if now is None else now
    with state.lock:
        failure = state.snapshot.failure
        last = state.snapshot.last_ok_at
        started = state.snapshot.started_at
    limit = cfg.snapshot_max_age_h * 3600
    if failure:
        return False, f"snapshot failing since {_age_text(now - failure.since)} ago: {failure.reason}"
    if last is None:
        if now - started > limit:
            return False, f"no snapshot has been written in {_age_text(now - started)}"
        return True, "ok (no snapshot yet)"
    if now - last > limit:
        return False, f"newest snapshot is {_age_text(now - last)} old"
    return True, "ok"


def overall(state: HealthState, cfg: Config, now: float | None = None) -> tuple[bool, dict[str, Any]]:
    """Everything at once. Local-only stations are shown but never fail the result."""
    now = time.time() if now is None else now
    db_ok, db_text = db_check(state)
    snap_ok, snap_text = snapshot_check(state, cfg, now)
    ok = db_ok and snap_ok
    stations: dict[str, Any] = {}
    with state.lock:
        known = sorted(state.last_upload)
        last_uploads = dict(state.last_upload)
        proxies = {k: v for k, v in state.proxy.items()}
    for station_id in known:
        # Both are None only for an unknown station, and these were just read from the known ones.
        console = console_check(state, cfg, station_id, now) or (False, "unknown station")
        proxy = proxy_check(state, cfg, station_id) or (False, "unknown station")
        local_only = cfg.is_local_only(station_id)
        entry = {
            "local_only": local_only,
            "console": {"ok": console[0], "detail": console[1]},
            "proxy": {
                "ok": proxy[0],
                "detail": proxy[1],
                "last_result": proxies[station_id].last_result if station_id in proxies else None,
                "last_result_at": proxies[station_id].last_result_at if station_id in proxies else None,
            },
            "last_upload": last_uploads[station_id],
        }
        stations[station_id] = entry
        if not local_only and not (console[0] and proxy[0]):
            ok = False
    return ok, {"status": "ok" if ok else "failing", "db": {"ok": db_ok, "detail": db_text},
                "snapshot": {"ok": snap_ok, "detail": snap_text}, "stations": stations}
