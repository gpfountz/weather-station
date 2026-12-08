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

"""Maintenance commands, run inside the receiver container.

    docker exec weather-station-proxy python -m weather_common.cli rebuild-hourly
"""

from __future__ import annotations

import argparse
import logging
import time

from . import db
from .config import load_config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="weather_common.cli", description=__doc__)
    parser.add_argument("--config", help="path to config.toml (default: $WS_CONFIG or /config/config.toml)")
    sub = parser.add_subparsers(dest="command", required=True)
    rebuild = sub.add_parser("rebuild-hourly", help="recompute hourly summaries from readings")
    rebuild.add_argument("--station", help="only this station")
    sub.add_parser("replay-fallback", help="store readings from the fallback file")
    sub.add_parser("clear-raw", help="clear raw request text past the retention period")
    sub.add_parser("snapshot", help="write a database snapshot now")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    cfg = load_config(args.config)
    conn = db.connect(cfg.db_path)
    db.init_db(conn, cfg.backup_dir)

    if args.command == "rebuild-hourly":
        print(f"rebuilt hourly summaries from {db.rebuild_hourly(conn, args.station)} readings")
    elif args.command == "replay-fallback":
        print(f"replayed {db.replay_fallback(conn, cfg.fallback_path)} readings")
    elif args.command == "clear-raw":
        print(f"cleared raw text from {db.clear_old_raw(conn, time.time(), cfg.raw_retention_years)} readings")
    elif args.command == "snapshot":
        print(db.snapshot(conn, cfg.backup_dir, time.strftime("%Y%m%d-%H%M%S"), cfg.snapshots_to_keep))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
