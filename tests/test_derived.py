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

from zoneinfo import ZoneInfo

from weather_common.derived import (
    compass_point,
    dew_point_f,
    feels_like_f,
    local_day_start,
    pressure_trend,
)


def test_dew_point_matches_known_values():
    assert abs(dew_point_f(77, 50) - 57.0) < 0.5
    assert abs(dew_point_f(50, 100) - 50) < 0.2


def test_feels_like_uses_wind_chill_heat_index_or_temperature():
    assert feels_like_f(30, 60, 15) < 22  # wind chill
    assert feels_like_f(90, 70, 5) > 100  # heat index
    assert feels_like_f(65, 50, 10) == 65.0
    assert feels_like_f(40, 50, 2) == 40.0  # too calm for wind chill
    assert feels_like_f(None, 50, 5) is None


def test_pressure_trend_thresholds():
    assert pressure_trend(0.05) == "rising"
    assert pressure_trend(-0.05) == "falling"
    assert pressure_trend(0.01) == "steady"
    assert pressure_trend(None) is None


def test_compass_points_wrap_around_north():
    assert compass_point(0) == "N" and compass_point(359) == "N"
    assert compass_point(90) == "E" and compass_point(225) == "SW"
    assert compass_point(None) is None


def test_local_day_start_follows_daylight_saving():
    zone = ZoneInfo("America/New_York")
    summer = local_day_start(1783000000, zone)  # July 2026
    winter = local_day_start(1796000000, zone)  # December 2026
    assert summer % 3600 == 0 and (summer // 3600) % 24 == 4  # midnight EDT is 04:00 UTC
    assert (winter // 3600) % 24 == 5  # midnight EST is 05:00 UTC
