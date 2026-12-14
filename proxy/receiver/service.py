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

An upload is acknowledged at once, from memory: nothing on the request path touches
SQLite. It is then put on two independent FIFO queues: one worker writes to SQLite,
keeping one row per station and minute, and one worker per station forwards to Weather
Underground, at most one upload per wu_min_interval_s. A small persister thread
saves each pending forward to the wu_queue table so a restart does not lose it.

A failed item is retried every few seconds until its retry window, counted from the
moment it arrived, has passed. Then a failed forward is logged and dropped. A database
write that fails for a temporary reason (busy, locked, I/O) is retried the same way; a
write that can never succeed goes to a fallback file at once, for later replay.
"""

from __future__ import annotations

import hmac
import logging
import queue
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from weather_common import db
from weather_common.config import Config
from weather_common.parse import Upload

from .forward import send_to_wu
from .state import HealthState

log = logging.getLogger(__name__)

# Errors that mean "this reading can never be stored", as opposed to a busy or broken database.
_PERMANENT_SQLITE = (sqlite3.IntegrityError, sqlite3.DataError, sqlite3.ProgrammingError, sqlite3.NotSupportedError)

# After the drain deadline, how long shutdown waits for the database worker to finish the
# reading it is writing before it gives up and saves the rest to the fallback file.
FINISH_GRACE_S = 8.0
# Refused uploads from one station are logged at most this often.
REFUSAL_LOG_EVERY_S = 3600.0
# How long after a failed maintenance run the next attempt is made.
MAINTENANCE_RETRY_S = 3600.0
# While the database queue is idle, minute rows whose minute ended this long ago are closed
# (added to the hourly summaries), checked at most every CLOSE_EVERY_S.
CLOSE_GRACE_S = 5.0
CLOSE_EVERY_S = 10.0


def is_transient(exc: BaseException) -> bool:
    """True for errors worth retrying: the database is busy, locked, unreachable or failing I/O."""
    if isinstance(exc, OSError):
        return True
    return isinstance(exc, sqlite3.Error) and not isinstance(exc, _PERMANENT_SQLITE)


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
    received_at: float = 0.0
    done: bool = False  # delivered or dropped; guarded by `lock`
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)


class Receiver:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.state = HealthState()
        self.stop = threading.Event()
        self._abandon = threading.Event()  # shutdown ran out of time; the database worker must stop now

        self._db_queue: queue.Queue[DbItem] = queue.Queue()
        self._persist_queue: queue.Queue[WuItem] = queue.Queue()
        self._wu_queues: dict[str, queue.Queue[WuItem]] = {}
        self._wu_threads: dict[str, threading.Thread] = {}
        self._lock = threading.Lock()  # guards _wu_queues and _wu_threads
        self._refused: dict[str, float] = {}  # station ID -> monotonic time its refusal was last logged
        # Monotonic arrival time of the last upload queued for Weather Underground, per station.
        self._last_forward: dict[str, float] = {}

        conn = db.connect(cfg.db_path)
        try:
            db.init_db(conn, cfg.backup_dir)
            self.state.seed_last_upload(db.last_seen_map(conn))
            self.state.seed_snapshot(db.newest_snapshot_time(cfg.backup_dir))
            pending = db.pending_wu(conn)
            self.state.db_ok()
            self._restore_pending_forwards(conn, pending)
        finally:
            conn.close()

        self._db_thread = threading.Thread(target=self._db_loop, name="db-worker", daemon=True)
        self._persist_thread = threading.Thread(target=self._persist_loop, name="wu-persist", daemon=True)
        self._maintenance_thread = threading.Thread(target=self._maintenance_loop, name="maintenance", daemon=True)
        for thread in (self._db_thread, self._persist_thread, self._maintenance_thread):
            thread.start()

    # ---- intake -----------------------------------------------------------------

    def refusal(self, station_id: str, password: str | None = None) -> str | None:
        """Why an upload is refused, or None when it is accepted. A station with a key in
        WS_STATION_KEYS must send it as PASSWORD; the comparison takes the same time either way."""
        expected = self.cfg.station_key(station_id)
        if self.cfg.allowed_stations and station_id not in self.cfg.allowed_stations:
            reason = "station is not in allowed_stations"
        elif expected is not None and not hmac.compare_digest(
            (password or "").encode("utf-8", "surrogateescape"), expected.encode("utf-8", "surrogateescape")
        ):
            reason = "wrong or missing station key (PASSWORD)"
        elif not self.state.has_room_for(station_id, self.cfg.max_stations):
            reason = f"already {self.cfg.max_stations} stations registered (max_stations)"
        else:
            return None
        now = time.monotonic()
        with self._lock:
            last = self._refused.get(station_id)
            due = (last is None and len(self._refused) < 1000) or (last is not None and now - last >= REFUSAL_LOG_EVERY_S)
            if due:
                self._refused[station_id] = now
        if due:
            log.warning("refusing uploads from %s: %s", station_id, reason)
        return reason

    def submit(self, upload: Upload, path: str, raw_query: str, received_at: float) -> None:
        """Queue an upload. Touches memory only, so it never waits on the database or on
        Weather Underground."""
        self.state.note_upload(upload.station_id, received_at)
        t0 = time.monotonic()
        if not self.cfg.is_local_only(upload.station_id):
            with self._lock:
                item = None
                if self._forward_due(upload.station_id, t0):
                    self._last_forward[upload.station_id] = t0
                    item = WuItem(None, upload.station_id, path, raw_query, t0, received_at)
                    self._wu_queue(upload.station_id).put(item)
            if item is not None:
                self._persist_queue.put(item)
        self._db_queue.put(DbItem(upload, received_at, t0))

    def _forward_due(self, station_id: str, t0: float) -> bool:
        """True when this upload should go to Weather Underground: at least wu_min_interval_s
        since the last one forwarded for the station. The rest are stored but not forwarded,
        so a console that uploads every 16 s still reaches Weather Underground about once a
        minute. Hold self._lock."""
        last = self._last_forward.get(station_id)
        return last is None or t0 - last >= self.cfg.wu_min_interval_s

    def _wu_queue(self, station_id: str) -> queue.Queue[WuItem]:
        """The forward queue for a station, starting its worker on first use. Hold self._lock."""
        q = self._wu_queues.get(station_id)
        if q is None:
            q = self._wu_queues[station_id] = queue.Queue()
            thread = threading.Thread(target=self._wu_loop, args=(station_id, q), name=f"wu-{station_id}", daemon=True)
            self._wu_threads[station_id] = thread
            thread.start()
        return q

    def _restore_pending_forwards(self, conn: sqlite3.Connection, pending: list[sqlite3.Row]) -> None:
        """Re-queue forwards left from before a restart. A forward older than the retry window
        is dropped and logged: it would reach Weather Underground stamped "now", long after the
        reading was taken."""
        if not pending:
            return
        now = time.time()
        kept = stale = 0
        with self._lock:
            for row in pending:
                age = max(0.0, now - row["received_at"])
                if self.cfg.is_local_only(row["station_id"]):
                    db.delete_wu(conn, row["id"])
                elif age > self.cfg.retry_window_s:
                    log.error(
                        "dropping a forward for %s left from before the restart: it is %.0f s old, past the %.0f s window",
                        row["station_id"], age, self.cfg.retry_window_s,
                    )
                    db.delete_wu(conn, row["id"])
                    stale += 1
                else:
                    # Keep timing the retry window from when the reading arrived.
                    item = WuItem(row["id"], row["station_id"], row["path"], row["raw_query"],
                                  time.monotonic() - age, row["received_at"])
                    self._wu_queue(row["station_id"]).put(item)
                    self._last_forward[row["station_id"]] = max(item.t0, self._last_forward.get(row["station_id"], item.t0))
                    kept += 1
        log.info("restart: %d forward(s) restored, %d stale one(s) dropped", kept, stale)

    # ---- saving pending forwards ------------------------------------------------

    def _persist_loop(self) -> None:
        conn = None
        while True:
            try:
                item = self._persist_queue.get(timeout=0.5)
            except queue.Empty:
                if self.stop.is_set():
                    break
                continue
            conn = self._persist(item, conn)
        if conn is not None:
            conn.close()

    def _persist(self, item: WuItem, conn):
        """Save one pending forward, unless it has already been delivered or dropped."""
        with item.lock:
            if item.done:
                return conn
            try:
                if conn is None:
                    conn = db.connect(self.cfg.db_path)
                item.row_id = db.enqueue_wu(conn, item.station_id, item.received_at, item.path, item.raw_query)
            except Exception:
                log.exception("could not persist forward for %s; keeping it in memory only", item.station_id)
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        log.debug("closing the failed database connection also failed", exc_info=True)
                conn = None
        return conn

    # ---- database worker ----------------------------------------------------------

    def _db_loop(self) -> None:
        conn = None
        next_close = 0.0
        while not self._abandon.is_set():
            try:
                item = self._db_queue.get(timeout=0.5)
            except queue.Empty:
                if self.stop.is_set():
                    break
                if time.monotonic() >= next_close:
                    next_close = time.monotonic() + CLOSE_EVERY_S
                    conn = self._close_finished_minutes(conn)
                continue
            conn = self._process_db(item, conn)
        if conn is not None:
            conn.close()

    def _close_finished_minutes(self, conn):
        """Add minute rows whose minute is over to the hourly summaries. A station that stops
        uploading would otherwise leave its last minute open. A failure is retried on the next
        idle pass; the rows stay open meanwhile and nothing is lost."""
        now = time.time() - CLOSE_GRACE_S
        try:
            if conn is None:
                conn = db.connect(self.cfg.db_path)
            db.close_minutes(conn, int(now - now % 60))
        except Exception as exc:
            log.warning("could not close finished minutes, will retry: %s: %s", type(exc).__name__, exc)
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    log.debug("closing the failed database connection also failed", exc_info=True)
            conn = None
        return conn

    def _process_db(self, item: DbItem, conn):
        while True:
            try:
                if conn is None:
                    conn = db.connect(self.cfg.db_path)
                if db.ingest_live(conn, item.upload, item.received_at):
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
                if not is_transient(exc):
                    # Retrying cannot help, and the database itself is fine, so health is untouched.
                    log.error("reading could not be stored, saving it to the fallback file: %s", error)
                    self._save_fallback(item)
                    return conn

            elapsed = time.monotonic() - item.t0
            if self.stop.is_set() or elapsed + self.cfg.retry_interval_s > self.cfg.retry_window_s:
                log.error("database write failed after %.0f s, saving to the fallback file: %s", elapsed, error)
                self._save_fallback(item)
                self.state.db_fail(error)
                return conn
            log.warning("database write failed, retrying: %s", error)
            self.stop.wait(self.cfg.retry_interval_s)

    def _save_fallback(self, item: DbItem) -> None:
        try:
            db.write_fallback(self.cfg.fallback_path, item.upload, item.received_at)
        except OSError:
            log.exception("fallback file write failed; this reading is lost")

    # ---- Weather Underground workers ------------------------------------------------

    def _wu_loop(self, station_id: str, q: queue.Queue[WuItem]) -> None:
        """Forward a station's uploads in order. Nothing that goes wrong with one item may end
        this thread: its queue would then fill with forwards nobody sends while health said ok."""
        conn = None  # opened when a saved row first needs removing, as the database worker does
        idle_since = time.monotonic()
        try:
            while True:
                try:
                    item = q.get(timeout=0.5)
                except queue.Empty:
                    if self.stop.is_set():
                        break
                    if time.monotonic() - idle_since > self.cfg.wu_idle_timeout_s and self._retire_wu_worker(station_id, q):
                        break
                    continue
                if self.stop.is_set():
                    break  # the row stays in wu_queue and is sent after the restart
                try:
                    conn = self._process_wu(item, conn)
                except Exception as exc:
                    log.exception("forwarding worker for %s hit an unexpected error; dropping this forward", station_id)
                    self.state.proxy_result(station_id, False, f"internal error: {type(exc).__name__}", failing=True)
                    conn = self._finish_wu(item, conn)
                idle_since = time.monotonic()
        finally:
            if conn is not None:
                conn.close()

    def _retire_wu_worker(self, station_id: str, q: queue.Queue[WuItem]) -> bool:
        """Remove an idle worker's queue. submit() puts items under the same lock, so an item
        can never be left in a queue nobody reads. Returns False if one just arrived."""
        with self._lock:
            if not q.empty():
                return False
            if self._wu_queues.get(station_id) is q:
                del self._wu_queues[station_id]
                self._wu_threads.pop(station_id, None)
        log.info("stopped the idle forwarding worker for %s", station_id)
        return True

    def _process_wu(self, item: WuItem, conn):
        """Send one forward until it succeeds or its window ends. Returns the worker's connection."""
        while True:
            ok, detail = send_to_wu(self.cfg, item.path, item.raw_query)
            if ok:
                conn = self._finish_wu(item, conn)
                self.state.proxy_result(item.station_id, True, detail)
                return conn
            if self.stop.is_set():
                return conn  # leave the row for the next start
            elapsed = time.monotonic() - item.t0
            if elapsed + self.cfg.retry_interval_s > self.cfg.retry_window_s:
                log.error(
                    "forward for %s failed for %.0f s, dropping it: %s", item.station_id, elapsed, detail
                )
                conn = self._finish_wu(item, conn)
                self.state.proxy_result(item.station_id, False, detail, failing=True, since=item.received_at or None)
                return conn
            # Still retried, but the health check fails once it has been failing a while,
            # so Monit alerts well before the forward is dropped.
            self.state.proxy_result(item.station_id, False, detail, failing=elapsed >= self.cfg.proxy_fail_after_s, since=item.received_at or None)
            log.warning("forward for %s failed, retrying: %s", item.station_id, detail)
            self.stop.wait(self.cfg.retry_interval_s)

    def _finish_wu(self, item: WuItem, conn):
        """Mark a forward delivered or dropped and remove its saved row, if it has one yet.
        Returns the worker's connection (None after a failure, so the next use reopens it)."""
        with item.lock:
            item.done = True
            row_id = item.row_id
        if row_id is None:
            return conn
        try:
            if conn is None:
                conn = db.connect(self.cfg.db_path)
            db.delete_wu(conn, row_id)
        except Exception:
            log.exception("could not remove finished forward %s from the queue table", row_id)
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    log.debug("closing the failed database connection also failed", exc_info=True)
            conn = None
        return conn

    # ---- nightly maintenance ----------------------------------------------------------

    def _maintenance_loop(self) -> None:
        zone = ZoneInfo(self.cfg.timezone)
        last_done = None
        retry_at = 0.0
        while not self.stop.wait(60):
            now = datetime.now(zone)
            if now.hour < self.cfg.snapshot_after_hour or last_done == now.date():
                continue
            if time.monotonic() < retry_at:
                continue
            if self.run_maintenance(now.strftime("%Y%m%d")):
                last_done = now.date()
            else:
                retry_at = time.monotonic() + MAINTENANCE_RETRY_S
                log.error("nightly maintenance failed; trying again in %.0f min", MAINTENANCE_RETRY_S / 60)

    def run_maintenance(self, stamp: str) -> bool:
        """Snapshot the database, then clear raw request text past its retention.
        Returns True when the snapshot was written."""
        try:
            conn = db.connect(self.cfg.db_path)
            try:
                path = db.snapshot(conn, self.cfg.backup_dir, stamp, self.cfg.snapshots_to_keep)
                self.state.snapshot_ok()
                log.info("wrote snapshot %s", path.name)
                cleared = db.clear_old_raw(conn, time.time(), self.cfg.raw_retention_years)
                if cleared:
                    log.info("cleared raw request text from %d old readings", cleared)
            finally:
                conn.close()
            return True
        except Exception as exc:
            log.exception("nightly maintenance failed")
            self.state.snapshot_fail(f"{type(exc).__name__}: {exc}")
            return False

    # ---- shutdown --------------------------------------------------------------------

    def shutdown(self, timeout: float | None = None) -> None:
        """Stop the workers without losing a reading.

        The database worker drains its queue first, up to `timeout` seconds. If it is still
        busy then, it is told to stop after the reading it is writing, and given a short grace
        to finish that one. Whatever is left in the queue goes to the fallback file. Unsent
        forwards stay in the wu_queue table for the next start.
        """
        timeout = self.cfg.drain_timeout_s if timeout is None else timeout
        self.stop.set()
        deadline = time.monotonic() + timeout
        self._db_thread.join(max(0.0, deadline - time.monotonic()))
        if self._db_thread.is_alive():
            log.error("the database queue did not drain in %.0f s; finishing the current reading", timeout)
            self._abandon.set()
            self._db_thread.join(FINISH_GRACE_S)
            if self._db_thread.is_alive():
                log.error("the database worker is still busy; the reading it holds may be lost")
        with self._lock:
            wu_threads = list(self._wu_threads.values())
        for thread in [self._persist_thread, self._maintenance_thread, *wu_threads]:
            thread.join(max(0.0, deadline - time.monotonic()))
        if not self._db_thread.is_alive():
            leftover = self._db_queue.qsize()
            if leftover:
                log.error("%d reading(s) were still queued at shutdown; saving them to the fallback file", leftover)
                while True:
                    try:
                        item = self._db_queue.get_nowait()
                    except queue.Empty:
                        break
                    self._save_fallback(item)
