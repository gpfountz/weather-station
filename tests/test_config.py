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
    assert cfg.is_local_only("DEMO") and not cfg.is_local_only("KTEST1")


def test_unknown_setting_is_an_error(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text("prot = 9000\n")
    with pytest.raises(ValueError, match="prot"):
        load_config(f)


def test_data_dir_comes_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("WS_DATA_DIR", str(tmp_path / "d"))
    assert load_config(tmp_path / "nope.toml").db_path == tmp_path / "d" / "weather.sqlite3"


def test_station_keys_come_from_the_environment_and_never_show(tmp_path, monkeypatch):
    monkeypatch.setenv("WS_STATION_KEYS", " ktest1:abc:def , TEST:t ")
    cfg = load_config(tmp_path / "nope.toml")
    assert cfg.station_key("KTEST1") == "abc:def" and cfg.station_key("TEST") == "t"
    assert cfg.station_key("OTHER") is None
    assert "abc" not in repr(cfg)


@pytest.mark.parametrize("bad", ["KTEST1", ":abc", "KTEST1:"])
def test_malformed_station_keys_are_an_error(tmp_path, monkeypatch, bad):
    monkeypatch.setenv("WS_STATION_KEYS", bad)
    with pytest.raises(ValueError, match="WS_STATION_KEYS"):
        load_config(tmp_path / "nope.toml")


def test_station_keys_cannot_be_set_in_the_config_file(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text('station_keys = [["K1", "x"]]\n')
    with pytest.raises(ValueError, match="station_keys"):
        load_config(f)


def test_the_forwarding_port_follows_the_scheme(tmp_path):
    f = tmp_path / "c.toml"
    assert load_config(tmp_path / "nope.toml").wu_port == 80
    f.write_text('wu_scheme = "https"\n')
    assert load_config(f).wu_port == 443
    f.write_text('wu_scheme = "https"\nwu_port = 8443\n')
    assert load_config(f).wu_port == 8443


def test_station_lists_are_upper_cased(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text('allowed_stations = ["ktest1"]\n')
    assert load_config(f).allowed_stations == ("KTEST1",)


@pytest.mark.parametrize(("scheme", "port", "used"), [("https", 80, 443), ("http", 443, 80), ("https", 8443, 8443)])
def test_the_other_schemes_port_is_corrected(tmp_path, caplog, scheme, port, used):
    f = tmp_path / "c.toml"
    f.write_text(f'wu_scheme = "{scheme}"\nwu_port = {port}\n')
    assert load_config(f).wu_port == used
    assert ("does not work" in caplog.text) == (port != used)


def test_a_station_list_given_as_one_string_is_an_error(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text('local_only_stations = "TEST"\n')
    with pytest.raises(ValueError, match=r'local_only_stations = \["TEST"\]'):
        load_config(f)


@pytest.mark.parametrize("setting, message", [
    ("retry_interval_s = 0", "retry_interval_s must be more than 0"),
    ("retry_window_s = -5", "retry_window_s must be more than 0"),
    ("snapshots_to_keep = 0", "snapshots_to_keep must be at least 1"),
    ("snapshot_after_hour = 24", "snapshot_after_hour must be 0 to 23"),
    ("port = 70000", "port must be 1 to 65535"),
    ('timezone = "America/Nowhere"', "not a known time zone"),
])
def test_settings_that_cannot_work_are_refused(tmp_path, setting, message):
    f = tmp_path / "c.toml"
    f.write_text(setting + "\n")
    with pytest.raises(ValueError, match=message):
        load_config(f)


def test_the_example_config_is_valid():
    from pathlib import Path

    load_config(Path(__file__).resolve().parent.parent / "config.example" / "config.toml")


def test_api_keys_come_from_the_environment_and_never_show(tmp_path, monkeypatch):
    monkeypatch.setenv("WS_API_KEYS", " widget:0123456789abcdef , claude:fedcba9876543210:x ")
    cfg = load_config(tmp_path / "none.toml")
    assert cfg.api_keys == (("widget", "0123456789abcdef"), ("claude", "fedcba9876543210:x"))
    assert "0123456789abcdef" not in repr(cfg)


@pytest.mark.parametrize("bad", ["nokey", ":0123456789abcdef", "widget:short"])
def test_malformed_api_keys_are_an_error(tmp_path, monkeypatch, bad):
    monkeypatch.setenv("WS_API_KEYS", bad)
    with pytest.raises(ValueError, match="WS_API_KEYS"):
        load_config(tmp_path / "none.toml")


def test_mcp_allowed_hosts_must_be_a_list(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text('[web]\nmcp_allowed_hosts = ["weather.example.com"]\n')
    assert load_config(path).mcp_allowed_hosts == ("weather.example.com",)
    path.write_text('[web]\nmcp_allowed_hosts = "weather.example.com"\n')
    with pytest.raises(ValueError, match="must be a list"):
        load_config(path)
