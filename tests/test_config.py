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

import pytest

from weather_common.config import load_config


def test_missing_file_gives_defaults(tmp_path):
    cfg = load_config(tmp_path / "nope.toml")
    assert cfg.port == 8090 and cfg.local_only_stations == ("TEST",)


def test_sections_and_flat_keys_both_work(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text('[receiver]\nport = 9000\n[retry]\nretry_window_s = 60\n[web]\nhide_test_station = true\nlocal_only_stations = ["TEST", "DEMO"]\n')
    cfg = load_config(f)
    assert cfg.port == 9000 and cfg.retry_window_s == 60 and cfg.hide_test_station
    assert cfg.is_local_only("DEMO") and not cfg.is_local_only("KVABENTM9")


def test_unknown_setting_is_an_error(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text("prot = 9000\n")
    with pytest.raises(ValueError, match="prot"):
        load_config(f)


def test_data_dir_comes_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("WS_DATA_DIR", str(tmp_path / "d"))
    assert load_config(tmp_path / "nope.toml").db_path == tmp_path / "d" / "weather.sqlite3"
