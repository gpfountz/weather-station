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

"""Configuration loading.

The config file is TOML, mounted read-only into the containers. Every setting has a
default, so a missing or empty file is valid. Secrets do not belong here; they go in
the .env file, which compose passes to the containers as environment variables.
"""

from __future__ import annotations

import logging
import os
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Config:
    # Where the database, logs, backups and fallback files live.
    data_dir: Path = Path("/data")

    # Receiver listener.
    host: str = "0.0.0.0"
    port: int = 8090

    # Weather Underground upstream. The console's request is forwarded here unchanged.
    wu_host: str = "weatherstation.wunderground.com"
    wu_scheme: str = "http"
    # 0 means the scheme's usual port: 80 for http, 443 for https. The other scheme's usual
    # port (https on 80, http on 443) can never work, so it is corrected with a warning.
    wu_port: int = 0

    # Retry behaviour. An item is retried every retry_interval_s, each attempt timing
    # out after attempt_timeout_s, until retry_window_s has passed since it arrived.
    attempt_timeout_s: float = 10.0
    retry_interval_s: float = 5.0
    retry_window_s: float = 300.0

    # /health/proxy fails once a forward has been failing this long since it arrived. It is still
    # retried until retry_window_s; this only makes the alert come sooner than the drop.
    proxy_fail_after_s: float = 60.0

    # /health/console fails when a station has been silent this long.
    console_silence_s: float = 300.0

    # How long shutdown waits for the database queue to drain.
    drain_timeout_s: float = 25.0

    # Stations that are stored but never forwarded to Weather Underground, and that
    # are left out of the overall /health result.
    local_only_stations: tuple[str, ...] = ("TEST",)

    # Stations the receiver accepts. Empty means any station ID is accepted and registered on
    # first upload. Set it to lock the receiver down to the listed IDs.
    allowed_stations: tuple[str, ...] = ()
    # Most stations the receiver will register; uploads from further new IDs are refused.
    max_stations: int = 10
    # A dateutc further than this from the arrival time is ignored; the arrival time is used.
    max_clock_skew_s: float = 600.0
    # At most one upload per station is forwarded to Weather Underground in this many seconds;
    # the uploads in between are stored but not forwarded. 0 forwards every upload.
    wu_min_interval_s: float = 60.0
    # A Weather Underground worker with nothing to send for this long is stopped (it restarts on demand).
    wu_idle_timeout_s: float = 600.0

    # Raw request text is cleared after this many years; parsed readings are kept.
    raw_retention_years: float = 3.0

    # Nightly SQLite snapshots: local hour to start after, and how many to keep.
    timezone: str = "America/New_York"
    snapshot_after_hour: int = 2
    snapshots_to_keep: int = 7
    # /health/snapshot fails when the newest snapshot is older than this many hours.
    snapshot_max_age_h: float = 36.0

    # Web page.
    web_host: str = "0.0.0.0"
    web_port: int = 8091
    # Leave the local-only stations (see local_only_stations) out of the station picker.
    hide_test_station: bool = False
    # One history response holds at most this many points; finer resolutions are coarsened to fit.
    max_history_points: int = 20000
    # The same limit for a CSV export, which is streamed, so it can be larger.
    max_export_points: int = 250000
    # Host header values the MCP endpoint (/mcp) accepts, e.g. ["weather.example.com", "10.0.0.5:8091"],
    # against DNS rebinding. Empty skips the Host check; a request with an Origin header (a web
    # page) is refused either way.
    mcp_allowed_hosts: tuple[str, ...] = ()

    # Read-only keys for /api/v1 and /mcp from WS_API_KEYS in config/.env, as (client name, key)
    # pairs. None set (the default) leaves both open, like the page. Never in repr.
    api_keys: tuple[tuple[str, str], ...] = field(default=(), repr=False)

    # Station keys from WS_STATION_KEYS in config/.env, as (station ID, key) pairs. A station
    # listed here must send that key as PASSWORD, or its uploads are refused. Never in repr.
    station_keys: tuple[tuple[str, str], ...] = field(default=(), repr=False)

    def __post_init__(self) -> None:
        usual, other = (443, 80) if self.wu_scheme == "https" else (80, 443)
        if self.wu_port == other:
            log.warning("wu_port %d does not work with wu_scheme %r; using %d", other, self.wu_scheme, usual)
        if not self.wu_port or self.wu_port == other:
            object.__setattr__(self, "wu_port", usual)

    def station_key(self, station_id: str) -> str | None:
        """The key a station must send, or None when it has none set."""
        return dict(self.station_keys).get(station_id)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "weather.sqlite3"

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def backup_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def fallback_path(self) -> Path:
        return self.data_dir / "fallback" / "db_failed.jsonl"

    def is_local_only(self, station_id: str) -> bool:
        return station_id in self.local_only_stations


_SECTIONS = ("receiver", "retry", "health", "retention", "web", "paths")


def _flatten(raw: dict[str, Any]) -> dict[str, Any]:
    """Accept both flat keys and the [section] layout used by config.example."""
    flat: dict[str, Any] = {}
    for key, value in raw.items():
        if key in _SECTIONS and isinstance(value, dict):
            flat.update(value)
        else:
            flat[key] = value
    return flat


def parse_station_keys(text: str) -> tuple[tuple[str, str], ...]:
    """WS_STATION_KEYS: comma-separated STATION:KEY pairs, e.g. "KEXAMPLE1:abc123,TEST:test".
    The key is everything after the first colon. Station IDs are matched in upper case."""
    pairs = []
    for item in text.split(","):
        item = item.strip()
        if not item:
            continue
        station, sep, key = item.partition(":")
        if not sep or not station.strip() or not key:
            raise ValueError("WS_STATION_KEYS must be comma-separated STATION:KEY pairs")
        pairs.append((station.strip().upper(), key))
    return tuple(pairs)


def parse_api_keys(text: str) -> tuple[tuple[str, str], ...]:
    """WS_API_KEYS: comma-separated NAME:KEY pairs, one per client, e.g. "widget:abc123,mcp:def456".
    The name only labels the client in the log; the key is everything after the first colon."""
    pairs = []
    for item in text.split(","):
        item = item.strip()
        if not item:
            continue
        name, sep, key = item.partition(":")
        if not sep or not name.strip() or len(key) < 16:
            raise ValueError("WS_API_KEYS must be comma-separated NAME:KEY pairs, each key at least 16 characters")
        pairs.append((name.strip(), key))
    return tuple(pairs)


def load_config(path: str | os.PathLike[str] | None = None) -> Config:
    """Load settings from TOML, then apply WS_DATA_DIR, WS_STATION_KEYS and WS_API_KEYS from the environment."""
    path = path or os.environ.get("WS_CONFIG") or "/config/config.toml"
    raw: dict[str, Any] = {}
    p = Path(path)
    if p.is_file():
        with p.open("rb") as handle:
            raw = tomllib.load(handle)

    flat = _flatten(raw)
    known = {f.name for f in fields(Config)} - {"station_keys", "api_keys"}
    unknown = sorted(set(flat) - known)
    if unknown:
        raise ValueError(f"unknown setting(s) in {p}: {', '.join(unknown)}")

    values: dict[str, Any] = dict(flat)
    if "data_dir" in values:
        values["data_dir"] = Path(values["data_dir"])
    for name in ("local_only_stations", "allowed_stations"):
        if isinstance(values.get(name), str):  # "TEST" would otherwise become ("T", "E", "S", "T")
            raise ValueError(f'{name} must be a list, e.g. {name} = ["{values[name]}"]')
        if name in values:  # upper case, as uploads' station IDs are
            values[name] = tuple(str(station).upper() for station in values[name])
    if "mcp_allowed_hosts" in values:
        if isinstance(values["mcp_allowed_hosts"], str):
            raise ValueError('mcp_allowed_hosts must be a list, e.g. mcp_allowed_hosts = ["weather.example.com"]')
        values["mcp_allowed_hosts"] = tuple(str(host) for host in values["mcp_allowed_hosts"])

    env_dir = os.environ.get("WS_DATA_DIR")
    if env_dir:
        values["data_dir"] = Path(env_dir)
    values["station_keys"] = parse_station_keys(os.environ.get("WS_STATION_KEYS", ""))
    values["api_keys"] = parse_api_keys(os.environ.get("WS_API_KEYS", ""))

    cfg = Config(**values)
    check(cfg)
    return cfg


# Settings that must be above zero (a zero or negative one would retry in a tight loop, alert at
# once, or never keep anything).
_POSITIVE = ("attempt_timeout_s", "retry_interval_s", "retry_window_s", "proxy_fail_after_s", "console_silence_s",
             "drain_timeout_s", "max_clock_skew_s", "wu_idle_timeout_s", "raw_retention_years", "snapshot_max_age_h")


def check(cfg: Config) -> None:
    """Refuse settings that cannot work, with a message naming the setting."""
    if cfg.wu_scheme not in ("http", "https"):
        raise ValueError("wu_scheme must be 'http' or 'https'")
    for name in _POSITIVE:
        if not getattr(cfg, name) > 0:
            raise ValueError(f"{name} must be more than 0")
    if cfg.wu_min_interval_s < 0:
        raise ValueError("wu_min_interval_s must not be negative")
    if cfg.max_stations < 1 or cfg.max_history_points < 100 or cfg.max_export_points < 100:
        raise ValueError("max_stations must be at least 1 and the point limits at least 100")
    if cfg.snapshots_to_keep < 1:
        raise ValueError("snapshots_to_keep must be at least 1")
    if not 0 <= cfg.snapshot_after_hour <= 23:
        raise ValueError("snapshot_after_hour must be 0 to 23")
    for name in ("port", "web_port", "wu_port"):
        if not 1 <= getattr(cfg, name) <= 65535:
            raise ValueError(f"{name} must be 1 to 65535")
    try:
        ZoneInfo(cfg.timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"timezone {cfg.timezone!r} is not a known time zone") from exc
