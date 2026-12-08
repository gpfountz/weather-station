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

"""The receiver's queues and background workers.

An upload is acknowledged at once. It is then put on two independent FIFO queues:
one worker writes to SQLite, and one worker per station forwards to Weather
Underground. A failed item is retried every few seconds until its retry window,
counted from the moment it arrived, has passed. Then a failed forward is logged and
dropped, and a failed database write goes to a fallback file for later replay.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from weather_common import db
from weather_common.config import Config
from weather_common.parse import Upload

from .forward import send_to_wu
from .state import HealthState

log = logging.getLogger(__name__)


@dataclass
class DbItem:
    upload: Upload
    received_at: float
    t0: float  # monotonic arrival time


@dataclass
class WuItem:
    row_id: int | None
    station_id: str
    path: str
    raw_query: str
    t0: float


class Receiver:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.state = HealthState()
        self.stop = threading.Event()

        self._db_queue: queue.Queue[DbItem] = queue.Queue()
        self._wu_queues: dict[str, queue.Queue[WuItem]] = {}
        self._wu_threads: dict[str, threading.Thread] = {}
        self._lock = threading.Lock()

        self._conn = db.connect(cfg.db_path, shared=True)
        db.init_db(self._conn)
        self.state.seed_last_upload(db.last_seen_map(self._conn))
        self.state.db_ok()

        self._threads = [
            threading.Thread(target=self._db_loop, name="db-worker", daemon=True),
            threading.Thread(target=self._maintenance_loop, name="maintenance", daemon=True),
        ]
        self._restore_pending_forwards()
        for thread in self._threads:
            thread.start()

    # ---- intake -----------------------------------------------------------------

    def submit(self, upload: Upload, path: str, raw_query: str, received_at: float) -> None:
        """Queue an upload. Never blocks on the database or on Weather Underground."""
        self.state.note_upload(upload.station_id, received_at)
        t0 = time.monotonic()
        if not self.cfg.is_local_only(upload.station_id):
            with self._lock:
                row_id = None
                try:
                    row_id = db.enqueue_wu(self._conn, upload.station_id, received_at, path, raw_query)
                except Exception:
                    log.exception("could not persist forward for %s; keeping it in memory only", upload.station_id)
                self._wu_queue(upload.station_id).put(WuItem(row_id, upload.station_id, path, raw_query, t0))
        self._db_queue.put(DbItem(upload, received_at, t0))

    def _wu_queue(self, station_id: str) -> queue.Queue[WuItem]:
        """The forward queue for a station, starting its worker on first use. Hold self._lock."""
        q = self._wu_queues.get(station_id)
        if q is None:
            q = self._wu_queues[station_id] = queue.Queue()
            thread = threading.Thread(target=self._wu_loop, args=(station_id, q), name=f"wu-{station_id}", daemon=True)
            self._wu_threads[station_id] = thread
            thread.start()
        return q

    def _restore_pending_forwards(self) -> None:
        pending = db.pending_wu(self._conn)
        if not pending:
            return
        log.info("restoring %d forward(s) left from before the restart", len(pending))
        with self._lock:
            for row in pending:
                if self.cfg.is_local_only(row["station_id"]):
                    db.delete_wu(self._conn, row["id"])
                    continue
                item = WuItem(row["id"], row["station_id"], row["path"], row["raw_query"], time.monotonic())
                self._wu_queue(row["station_id"]).put(item)

    # ---- database worker ----------------------------------------------------------

    def _db_loop(self) -> None:
        conn = None
        while True:
            try:
                item = self._db_queue.get(timeout=0.5)
            except queue.Empty:
                if self.stop.is_set():
                    break
                continue
            conn = self._process_db(item, conn)
        if conn is not None:
            conn.close()

    def _process_db(self, item: DbItem, conn):
        error = ""
        while True:
            try:
                if conn is None:
                    conn = db.connect(self.cfg.db_path)
                if db.ingest_reading(conn, item.upload, item.received_at):
                    log.info("registered new station %s", item.upload.station_id)
                self.state.db_ok()
                return conn
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        log.debug("closing the failed database connection also failed", exc_info=True)
                conn = None

            elapsed = time.monotonic() - item.t0
            if self.stop.is_set() or elapsed + self.cfg.retry_interval_s > self.cfg.retry_window_s:
                log.error("database write failed after %.0f s, saving to the fallback file: %s", elapsed, error)
                try:
                    db.write_fallback(self.cfg.fallback_path, item.upload, item.received_at)
                except OSError:
                    log.exception("fallback file write failed; this reading is lost")
                self.state.db_fail(error)
                return conn
            log.warning("database write failed, retrying: %s", error)
            self.stop.wait(self.cfg.retry_interval_s)

    # ---- Weather Underground workers ------------------------------------------------

    def _wu_loop(self, station_id: str, q: queue.Queue[WuItem]) -> None:
        conn = db.connect(self.cfg.db_path)
        try:
            while True:
                try:
                    item = q.get(timeout=0.5)
                except queue.Empty:
                    if self.stop.is_set():
                        break
                    continue
                if self.stop.is_set():
                    break  # the row stays in wu_queue and is sent after the restart
                self._process_wu(item, conn)
        finally:
            conn.close()

    def _process_wu(self, item: WuItem, conn) -> None:
        while True:
            ok, detail = send_to_wu(self.cfg, item.path, item.raw_query)
            if ok:
                self._finish_wu(item, conn)
                self.state.proxy_result(item.station_id, True, detail)
                return
            if self.stop.is_set():
                return  # leave the row for the next start
            elapsed = time.monotonic() - item.t0
            if elapsed + self.cfg.retry_interval_s > self.cfg.retry_window_s:
                log.error(
                    "forward for %s failed for %.0f s, dropping it: %s", item.station_id, elapsed, detail
                )
                self._finish_wu(item, conn)
                self.state.proxy_result(item.station_id, False, detail, exhausted=True)
                return
            self.state.proxy_result(item.station_id, False, detail)
            log.warning("forward for %s failed, retrying: %s", item.station_id, detail)
            self.stop.wait(self.cfg.retry_interval_s)

    @staticmethod
    def _finish_wu(item: WuItem, conn) -> None:
        if item.row_id is None:
            return
        try:
            db.delete_wu(conn, item.row_id)
        except Exception:
            log.exception("could not remove delivered forward %s from the queue table", item.row_id)

    # ---- nightly maintenance ----------------------------------------------------------

    def _maintenance_loop(self) -> None:
        zone = ZoneInfo(self.cfg.timezone)
        last_done = None
        while not self.stop.wait(60):
            now = datetime.now(zone)
            if now.hour < self.cfg.snapshot_after_hour or last_done == now.date():
                continue
            self.run_maintenance(now.strftime("%Y%m%d"))
            last_done = now.date()

    def run_maintenance(self, stamp: str) -> None:
        """Snapshot the database, then clear raw request text past its retention."""
        try:
            conn = db.connect(self.cfg.db_path)
            try:
                path = db.snapshot(conn, self.cfg.backup_dir, stamp, self.cfg.snapshots_to_keep)
                log.info("wrote snapshot %s", path.name)
                cleared = db.clear_old_raw(conn, time.time(), self.cfg.raw_retention_years)
                if cleared:
                    log.info("cleared raw request text from %d old readings", cleared)
            finally:
                conn.close()
        except Exception:
            log.exception("nightly maintenance failed")

    # ---- shutdown --------------------------------------------------------------------

    def shutdown(self, timeout: float | None = None) -> None:
        """Stop the workers. The database queue is drained first, up to `timeout` seconds;
        unsent forwards stay in the wu_queue table for the next start."""
        timeout = self.cfg.drain_timeout_s if timeout is None else timeout
        self.stop.set()
        deadline = time.monotonic() + timeout
        for thread in [*self._threads, *self._wu_threads.values()]:
            thread.join(max(0.0, deadline - time.monotonic()))
        leftover = self._db_queue.qsize()
        if leftover:
            log.error("%d reading(s) were still queued at shutdown; saving them to the fallback file", leftover)
            while True:
                try:
                    item = self._db_queue.get_nowait()
                except queue.Empty:
                    break
                db.write_fallback(self.cfg.fallback_path, item.upload, item.received_at)
        self._conn.close()
