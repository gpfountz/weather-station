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

"""Serve the web page on 127.0.0.1:8099 from a scratch database of TEST data.

    python scripts/ui_serve.py [data_dir]      # then: node scripts/ui_check.js
"""

import sys
import uvicorn
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "common"), str(ROOT / "web")]

from weather_common import db, testdata  # noqa: E402
from weather_common.config import Config  # noqa: E402
from webapp.app import create_app  # noqa: E402

data = Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/ws-ui-data")
data.mkdir(parents=True, exist_ok=True)
cfg = Config(data_dir=data)
if not cfg.db_path.exists():
    conn = db.connect(cfg.db_path)
    db.init_db(conn)
    testdata.generate(conn, 730)
    conn.close()
uvicorn.run(create_app(cfg), host="127.0.0.1", port=8099, log_level="warning")
