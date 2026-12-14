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

"""In-memory health state, updated by the workers and read by the health endpoints."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field


@dataclass
class Failure:
    reason: str
    since: float


@dataclass
class ProxyState:
    failure: Failure | None = None
    last_result: str | None = None
    last_result_at: float | None = None


@dataclass
class DbState:
    failure: Failure | None = None
    last_ok_at: float | None = None


@dataclass
class SnapshotState:
    last_ok_at: float | None = None  # when the newest snapshot was written
    failure: Failure | None = None
    started_at: float = field(default_factory=time.time)


@dataclass
class HealthState:
    last_upload: dict[str, float] = field(default_factory=dict)
    proxy: dict[str, ProxyState] = field(default_factory=dict)
    db: DbState = field(default_factory=DbState)
    snapshot: SnapshotState = field(default_factory=SnapshotState)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def note_upload(self, station_id: str, when: float) -> None:
        with self.lock:
            self.last_upload[station_id] = max(when, self.last_upload.get(station_id, 0.0))

    def has_room_for(self, station_id: str, limit: int) -> bool:
        """True for a station already known, or while fewer than `limit` stations are known."""
        with self.lock:
            return station_id in self.last_upload or len(self.last_upload) < limit

    def seed_last_upload(self, seen: dict[str, int]) -> None:
        with self.lock:
            for station_id, ts in seen.items():
                self.last_upload.setdefault(station_id, float(ts))

    def seed_snapshot(self, newest: float | None) -> None:
        """Start from the newest snapshot file on disk, so a restart does not forget it."""
        with self.lock:
            self.snapshot.last_ok_at = newest

    def snapshot_ok(self) -> None:
        with self.lock:
            self.snapshot.last_ok_at = time.time()
            self.snapshot.failure = None

    def snapshot_fail(self, reason: str) -> None:
        with self.lock:
            if self.snapshot.failure is None:
                self.snapshot.failure = Failure(reason, time.time())
            else:
                self.snapshot.failure.reason = reason

    def db_ok(self) -> None:
        with self.lock:
            self.db.failure = None
            self.db.last_ok_at = time.time()

    def db_fail(self, reason: str) -> None:
        with self.lock:
            if self.db.failure is None:
                self.db.failure = Failure(reason, time.time())
            else:
                self.db.failure.reason = reason

    def proxy_result(self, station_id: str, ok: bool, detail: str, failing: bool = False,
                     since: float | None = None) -> None:
        """Record an attempt. A failed attempt marks the station failing only when `failing` is
        set (the forward has failed for proxy_fail_after_s, or was dropped); `since` is when that
        forward arrived. The next success clears it."""
        with self.lock:
            state = self.proxy.setdefault(station_id, ProxyState())
            state.last_result = detail if not ok else "ok"
            state.last_result_at = time.time()
            if ok:
                state.failure = None
            elif failing:
                if state.failure is None:
                    state.failure = Failure(detail, since or time.time())
                else:
                    state.failure.reason = detail
