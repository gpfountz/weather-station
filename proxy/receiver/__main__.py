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

"""Run the receiver: python -m receiver"""

from __future__ import annotations

import logging
import os

import uvicorn

from weather_common.config import load_config
from weather_common.logs import setup_logging

from .app import create_app


def main() -> None:
    cfg = load_config()
    setup_logging("receiver", cfg.log_dir)
    logging.getLogger(__name__).info("starting receiver (build %s)", os.environ.get("WS_BUILD", "unknown"))
    # access_log is off on purpose: the request line contains the station password.
    uvicorn.run(create_app(cfg), host=cfg.host, port=cfg.port, access_log=False, log_config=None)


if __name__ == "__main__":
    main()
