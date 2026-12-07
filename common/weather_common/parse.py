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
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import parse_qsl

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
_PASSWORD_RE = re.compile(r"(?i)(^|&)(password=)[^&]*")


class BadUpload(ValueError):
    """The request is not a usable weather upload."""


@dataclass(frozen=True)
class Upload:
    station_id: str
    ts: int  # UTC epoch seconds
    values: dict[str, float | None]
    raw_masked: str  # the query string with the password replaced


def mask_password(raw_query: str) -> str:
    """Replace the PASSWORD value so the secret is never stored or logged."""
    return _PASSWORD_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}***", raw_query)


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
        return int(parsed.replace(tzinfo=timezone.utc).timestamp())
    return int(received_at)


def parse_upload(raw_query: str, received_at: float) -> Upload:
    """Parse the query string of an upload. Raises BadUpload when it has no station ID."""
    pairs = parse_qsl(raw_query, keep_blank_values=True)
    params = {key.lower(): value for key, value in pairs}

    station_id = params.get("id", "")
    if not STATION_ID_RE.match(station_id):
        raise BadUpload("missing or invalid station ID")

    values: dict[str, float | None] = {}
    for name in WEATHER_FIELDS:
        values[name] = _to_float(params[name]) if name in params else None

    return Upload(
        station_id=station_id,
        ts=_parse_dateutc(params.get("dateutc"), received_at),
        values=values,
        raw_masked=mask_password(raw_query),
    )
