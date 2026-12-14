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

from conftest import SAMPLE_QUERY
from weather_common.parse import BadUpload, mask_password, parse_upload


def test_parses_a_console_upload():
    up = parse_upload(SAMPLE_QUERY, received_at=1_800_000_000.4)
    assert up.station_id == "KTEST1"
    assert up.ts == 1_800_000_000  # dateutc=now uses the arrival time
    assert up.values["tempf"] == 51.8
    assert up.values["uv"] == 0.0  # the console sends "UV" in capitals
    assert up.values["baromin"] == 30.191
    assert up.values["humidity2"] == 49.0


def test_password_is_masked_but_nothing_else_changes():
    masked = mask_password(SAMPLE_QUERY)
    assert "secretpw" not in masked
    assert "PASSWORD=***&tempf=51.8" in masked
    assert mask_password(masked) == masked
    assert masked.replace("PASSWORD=***", "PASSWORD=secretpw") == SAMPLE_QUERY


def test_password_mask_is_case_insensitive_and_works_at_the_start():
    assert mask_password("password=abc&ID=K1") == "password=***&ID=K1"


def test_password_mask_catches_a_percent_encoded_key():
    assert mask_password("ID=K1&PASS%57ORD=abc&tempf=1") == "ID=K1&PASS%57ORD=***&tempf=1"
    assert parse_upload("ID=K1&PASS%57ORD=abc", 0.0).password == "abc"  # it is read as PASSWORD


def test_the_password_is_kept_for_checking_but_never_shown():
    up = parse_upload(SAMPLE_QUERY, 0.0)
    assert up.password == "secretpw" and "secretpw" not in repr(up) and "secretpw" not in up.raw_masked


def test_station_id_is_upper_cased():
    assert parse_upload("ID=kvabentm9", 0.0).station_id == "KVABENTM9"


def test_explicit_dateutc_is_used():
    up = parse_upload("ID=K1&dateutc=2026-12-06+20:38:18", received_at=5.0)
    assert up.ts == 1796589498


@pytest.mark.parametrize("query", ["tempf=1", "ID=", "ID=bad id", "ID=" + "A" * 33, "ID=a/b"])
def test_rejects_missing_or_odd_station_ids(query):
    with pytest.raises(BadUpload):
        parse_upload(query, 1.0)


def test_missing_and_invalid_values_become_none():
    up = parse_upload("ID=K1&tempf=-9999&humidity=abc&baromin=29.9", 1.0)
    assert up.values["tempf"] is None
    assert up.values["humidity"] is None
    assert up.values["baromin"] == 29.9
    assert up.values["windspeedmph"] is None


def test_a_dateutc_far_from_arrival_is_replaced_by_the_arrival_time():
    now = 1_800_000_000
    far = parse_upload("ID=K1&dateutc=2020-01-01+00:00:00", now, max_skew_s=86400)
    assert far.ts == now and far.ts_adjusted
    near = parse_upload("ID=K1&dateutc=2027-01-15+07:59:00", now, max_skew_s=86400)
    assert not near.ts_adjusted and near.ts != now
    assert parse_upload("ID=K1&dateutc=2020-01-01+00:00:00", now).ts_adjusted is False  # no limit by default
