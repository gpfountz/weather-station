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

"""Quantities worked out from the console's readings, and local-time helpers."""

from __future__ import annotations

import math
from datetime import datetime
from datetime import time as dtime
from zoneinfo import ZoneInfo


def dew_point_f(temp_f: float, humidity: float) -> float | None:
    """Dew point from temperature and relative humidity (Magnus formula)."""
    if humidity <= 0:
        return None
    t_c = (temp_f - 32) * 5 / 9
    a, b = 17.625, 243.04
    gamma = math.log(humidity / 100) + a * t_c / (b + t_c)
    return round((b * gamma / (a - gamma)) * 9 / 5 + 32, 1)


def heat_index_f(temp_f: float, humidity: float) -> float:
    """NWS heat index (Rothfusz regression with its published adjustments)."""
    t, rh = temp_f, humidity
    simple = 0.5 * (t + 61.0 + (t - 68.0) * 1.2 + rh * 0.094)
    if (simple + t) / 2 < 80:
        return simple
    hi = (
        -42.379
        + 2.04901523 * t
        + 10.14333127 * rh
        - 0.22475541 * t * rh
        - 0.00683783 * t * t
        - 0.05481717 * rh * rh
        + 0.00122874 * t * t * rh
        + 0.00085282 * t * rh * rh
        - 0.00000199 * t * t * rh * rh
    )
    if rh < 13 and 80 <= t <= 112:
        hi -= ((13 - rh) / 4) * math.sqrt((17 - abs(t - 95.0)) / 17)
    elif rh > 85 and 80 <= t <= 87:
        hi += ((rh - 85) / 10) * ((87 - t) / 5)
    return hi


def wind_chill_f(temp_f: float, wind_mph: float) -> float:
    """NWS wind chill, defined for 50 F or colder and wind over 3 mph."""
    v = wind_mph**0.16
    return 35.74 + 0.6215 * temp_f - 35.75 * v + 0.4275 * temp_f * v


def feels_like_f(temp_f: float | None, humidity: float | None, wind_mph: float | None) -> float | None:
    if temp_f is None:
        return None
    if temp_f <= 50 and wind_mph is not None and wind_mph > 3:
        return round(wind_chill_f(temp_f, wind_mph), 1)
    if temp_f >= 80 and humidity is not None:
        return round(heat_index_f(temp_f, humidity), 1)
    return round(temp_f, 1)


def pressure_trend(change_3h: float | None) -> str | None:
    """Rising, falling or steady, from the change in inches of mercury over 3 hours."""
    if change_3h is None:
        return None
    if change_3h >= 0.02:
        return "rising"
    if change_3h <= -0.02:
        return "falling"
    return "steady"


COMPASS = ("N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW")


def compass_point(degrees: float | None) -> str | None:
    if degrees is None:
        return None
    return COMPASS[int((degrees % 360) / 22.5 + 0.5) % 16]


def local_day_start(ts: float, zone: ZoneInfo) -> int:
    """Epoch seconds of midnight, in `zone`, on the local day containing `ts`."""
    local = datetime.fromtimestamp(ts, zone)
    return int(datetime.combine(local.date(), dtime.min, tzinfo=zone).timestamp())
