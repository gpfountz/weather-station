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

from fastapi.testclient import TestClient

from webapp.app import create_app


def test_web_placeholder_and_health():
    client = TestClient(create_app())
    assert client.get("/health-web").text == "ok\n"
    page = client.get("/")
    assert page.status_code == 200 and "viewport" in page.text
