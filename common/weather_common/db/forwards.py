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


"""The Weather Underground forward queue and the fallback file for readings that could not be stored."""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from pathlib import Path

from ..parse import Upload, parse_upload
from .readings import ingest_reading

log = logging.getLogger(__name__)

# ---- Weather Underground queue -------------------------------------------------


def enqueue_wu(conn: sqlite3.Connection, station_id: str, received_at: float, path: str, raw_query: str) -> int:
    with conn:
        cur = conn.execute(
            "INSERT INTO wu_queue (station_id, received_at, path, raw_query) VALUES (?, ?, ?, ?)",
            (station_id, received_at, path, raw_query),
        )
    assert cur.lastrowid is not None
    return cur.lastrowid


def delete_wu(conn: sqlite3.Connection, row_id: int) -> None:
    with conn:
        conn.execute("DELETE FROM wu_queue WHERE id = ?", (row_id,))


def pending_wu(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM wu_queue ORDER BY id").fetchall()


# ---- Fallback file for writes that could not be stored ---------------------------


def write_fallback(path: Path, upload: Upload, received_at: float) -> None:
    """Append a reading that could not be stored, so it can be replayed later."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps({"received_at": received_at, "raw_query": upload.raw_masked})
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def replay_fallback(conn: sqlite3.Connection, path: Path) -> int:
    """Store every readable reading in the fallback file, then rename the file. Returns the count.

    Safe to run again after an interruption: a reading that is already stored is skipped.
    Lines that cannot be read are moved to a .unreadable file next to it, not dropped."""
    if not path.is_file():
        return 0
    count, unreadable = 0, []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
            upload = parse_upload(item["raw_query"], item["received_at"])
        except (ValueError, KeyError, TypeError) as exc:
            log.error("fallback line could not be read (%s): %.80s", exc, line)
            unreadable.append(line)
            continue
        ingest_reading(conn, upload, item["received_at"], source="replay")
        count += 1
    stamp = int(time.time())
    if unreadable:
        path.with_name(f"{path.name}.unreadable-{stamp}").write_text("\n".join(unreadable) + "\n", encoding="utf-8")
    path.rename(path.with_name(f"{path.name}.replayed-{stamp}"))
    return count
