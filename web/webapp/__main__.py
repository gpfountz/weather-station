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

"""Run the web page: python -m webapp"""

from __future__ import annotations

import logging
import os

import uvicorn

from weather_common.config import load_config
from weather_common.logs import setup_logging

from .app import create_app


def main() -> None:
    cfg = load_config()
    setup_logging("web", cfg.log_dir)
    logging.getLogger(__name__).info("starting web page (build %s)", os.environ.get("WS_BUILD", "unknown"))
    uvicorn.run(create_app(cfg), host=cfg.web_host, port=cfg.web_port, access_log=False, log_config=None)


if __name__ == "__main__":
    main()
