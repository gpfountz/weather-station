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

"""Parsing of Weather Underground style uploads."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from urllib.parse import parse_qsl, unquote_plus

# Query parameter (lower case) -> readings column. The console sends 'UV' in capitals.
WEATHER_FIELDS: tuple[str, ...] = (
    "tempf",
    "humidity",
    "dewptf",
    "windchillf",
    "winddir",
    "windspeedmph",
    "windgustmph",
    "rainin",
    "dailyrainin",
    "weeklyrainin",
    "monthlyrainin",
    "yearlyrainin",
    "totalrainin",
    "solarradiation",
    "uv",
    "indoortempf",
    "indoorhumidity",
    "absbaromin",
    "baromin",
    "temp2f",
    "humidity2",
    "lowbatt",
)

STATION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


class BadUpload(ValueError):
    """The request is not a usable weather upload."""


@dataclass(frozen=True)
class Upload:
    station_id: str
    ts: int  # UTC epoch seconds
    values: dict[str, float | None]
    raw_masked: str  # the query string with the password replaced
    ts_adjusted: bool = False  # dateutc was too far from arrival, so the arrival time was used
    # The station key the console sent, for checking against WS_STATION_KEYS. Kept out of repr
    # so a logged Upload can never show it; it is never stored.
    password: str | None = field(default=None, repr=False, compare=False)


def mask_password(raw_query: str) -> str:
    """Replace the PASSWORD value so the secret is never stored or logged. The key is matched
    the way parse_upload reads it (any case, percent-encoded or not)."""
    parts = raw_query.split("&")
    for i, part in enumerate(parts):
        key, sep, _ = part.partition("=")
        if sep and unquote_plus(key).lower() == "password":
            parts[i] = f"{key}=***"
    return "&".join(parts)


def _to_float(text: str) -> float | None:
    try:
        value = float(text)
    except ValueError:
        return None
    # Consoles report missing sensors as -9999 or non-finite values.
    if value != value or value in (float("inf"), float("-inf")) or value <= -9999:
        return None
    return value


def _parse_dateutc(text: str | None, received_at: float) -> int:
    if not text or text.strip().lower() == "now":
        return int(received_at)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d+%H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            parsed = datetime.strptime(text.strip(), fmt)
        except ValueError:
            continue
        return int(parsed.replace(tzinfo=UTC).timestamp())
    return int(received_at)


def parse_upload(raw_query: str, received_at: float, max_skew_s: float | None = None) -> Upload:
    """Parse the query string of an upload. Raises BadUpload when it has no station ID.

    With `max_skew_s`, a dateutc further than that from `received_at` (a console with a wrong
    clock) is ignored and the arrival time is used instead."""
    pairs = parse_qsl(raw_query, keep_blank_values=True)
    params = {key.lower(): value for key, value in pairs}

    # Station IDs are upper case, as Weather Underground shows them, so "kexample1" is not a second station.
    station_id = params.get("id", "").upper()
    if not STATION_ID_RE.match(station_id):
        raise BadUpload("missing or invalid station ID")

    values: dict[str, float | None] = {}
    for name in WEATHER_FIELDS:
        values[name] = _to_float(params[name]) if name in params else None

    ts = _parse_dateutc(params.get("dateutc"), received_at)
    adjusted = max_skew_s is not None and abs(ts - received_at) > max_skew_s
    return Upload(
        station_id=station_id,
        ts=int(received_at) if adjusted else ts,
        ts_adjusted=adjusted,
        values=values,
        raw_masked=mask_password(raw_query),
        password=params.get("password"),
    )
