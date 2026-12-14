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


"""Retention and snapshots."""

from __future__ import annotations

import sqlite3
from pathlib import Path

# ---- Maintenance -----------------------------------------------------------------


def clear_old_raw(conn: sqlite3.Connection, now: float, years: float) -> int:
    """Clear the raw request text from readings older than `years`. Parsed values stay."""
    cutoff = int(now - years * 365.25 * 86400)
    with conn:
        cur = conn.execute(
            "UPDATE readings SET raw_query = NULL WHERE raw_query IS NOT NULL AND ts < ?", (cutoff,)
        )
    return cur.rowcount


def snapshot(conn: sqlite3.Connection, backup_dir: Path, stamp: str, keep: int, prefix: str = "weather") -> Path:
    """Write a consistent copy of the database using SQLite's backup API, then prune."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    for leftover in backup_dir.glob(f"{prefix}-*.sqlite3.partial"):  # from a run that died half way
        leftover.unlink(missing_ok=True)
    final = backup_dir / f"{prefix}-{stamp}.sqlite3"
    partial = final.with_suffix(".sqlite3.partial")
    target = sqlite3.connect(partial)
    try:
        conn.backup(target)
    except BaseException:
        target.close()
        partial.unlink(missing_ok=True)
        raise
    target.close()
    partial.replace(final)
    for old in sorted(backup_dir.glob(f"{prefix}-*.sqlite3"))[:-max(keep, 1)]:  # [:-0] would keep them all
        old.unlink()
    return final


def newest_snapshot_time(backup_dir: Path) -> float | None:
    """Modification time of the newest finished snapshot, or None when there is none."""
    times = [p.stat().st_mtime for p in backup_dir.glob("weather-*.sqlite3")] if backup_dir.is_dir() else []
    return max(times, default=None)
