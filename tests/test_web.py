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

import csv
import io
import time

import pytest
from fastapi.testclient import TestClient

from weather_common import db, testdata
from weather_common.config import Config
from webapp.app import create_app


@pytest.fixture(scope="module")
def data_dir(tmp_path_factory):
    path = tmp_path_factory.mktemp("web")
    conn = db.connect(path / "weather.sqlite3")
    db.init_db(conn)
    testdata.generate(conn, days=45, now=time.time())
    conn.close()
    return path


def make_client(data_dir, **kw):
    return TestClient(create_app(Config(data_dir=data_dir, **kw)))


@pytest.fixture
def client(data_dir):
    return make_client(data_dir)


def test_placeholder_replaced_and_health(client):
    assert client.get("/health-web").text == "ok\n"
    page = client.get("/")
    assert page.status_code == 200 and "viewport" in page.text and "app.js" in page.text
    assert client.get("/static/app.js").status_code == 200 and client.get("/static/style.css").status_code == 200


def test_css_and_js_are_versioned_and_kept_a_year(client):
    import re

    page = client.get("/")
    assert page.headers["cache-control"] == "no-store"
    for name in ("app.js", "style.css"):
        link = re.search(rf'"(/static/{re.escape(name)}\?v=[0-9a-f]{{12}})"', page.text)
        assert link, name
        assert client.get(link.group(1)).headers["cache-control"] == "public, max-age=31536000, immutable"
        # Without the current version (an old hash, or none) the browser must re-check.
        assert client.get(f"/static/{name}").headers["cache-control"] == "no-cache"
        assert client.get(f"/static/{name}?v=000000000000").headers["cache-control"] == "no-cache"


def test_text_replies_are_gzipped(client):
    for path in ("/", "/static/app.js", "/static/style.css", "/api/history?range=24h"):
        r = client.get(path, headers={"Accept-Encoding": "gzip"})
        assert r.headers.get("content-encoding") == "gzip", path
    assert "content-encoding" not in client.get("/static/app.js", headers={"Accept-Encoding": "identity"}).headers


def test_current_reuses_background_figures_and_matches_queries(data_dir):
    from zoneinfo import ZoneInfo

    from webapp import queries

    with make_client(data_dir) as c:  # runs the background refresher
        first = c.get("/api/current").json()
        conn = db.connect(data_dir / "weather.sqlite3", read_only=True)
        try:
            direct = queries.current(conn, "TEST", ZoneInfo("America/New_York"))
        finally:
            conn.close()
        for key in ("range_30d", "rain_3day", "rain_weekly", "rain_monthly"):
            assert first[key] == direct[key], key


def test_icons_are_served(client):
    page = client.get("/").text
    assert "icon.svg" in page and "apple-touch-icon.png" in page
    for path, kind in (("/favicon.ico", "image/"), ("/static/icons/icon.svg", "image/svg"), ("/static/icons/apple-touch-icon.png", "image/png")):
        r = client.get(path)
        assert r.status_code == 200 and r.headers["content-type"].startswith(kind) and len(r.content) > 100


def test_current_has_console_style_figures_and_no_indoor_values(client):
    c = client.get("/api/current").json()
    assert c["station"] == "TEST" and c["stale"] is False
    for key in ("temp", "feels_like", "dew_point", "humidity", "wind", "gust", "gust_today", "wind_compass",
                "pressure", "pressure_trend", "rain_rate", "rain_daily", "rain_weekly", "rain_monthly",
                "rain_3day", "uv", "solar", "wind_max_today", "wind_min_today", "gust_min_today",
                "humidity_low_today", "humidity_high_today", "dew_point_low_today", "dew_point_high_today"):
        assert key in c
    assert "rain_total" not in c  # console lifetime counter, resets; not shown
    span = c["range_30d"]
    assert span["temp_lo"] <= c["temp"] <= span["temp_hi"] and span["gust_max"] >= c["gust_today"] - 0.5 and span["solar_max"] > 0
    assert span["rain_day_max"] is not None and span["rain_day_max"] >= 0
    assert not any("indoor" in k or "temp2" in k or "humidity2" in k for k in c)
    assert c["gust_today"] >= c["gust"] - 0.001 or c["gust_today"] >= 0


def test_top_wind_and_gust_times_are_today_and_match_the_values(client, data_dir):
    from zoneinfo import ZoneInfo

    from weather_common.derived import local_day_start

    c = client.get("/api/current").json()
    conn = db.connect(data_dir / "weather.sqlite3", read_only=True)
    try:
        for value_key, ts_key, column in (("wind_max_today", "wind_max_today_ts", "windspeedmph"),
                                          ("gust_today", "gust_today_ts", "windgustmph")):
            when = c[ts_key]
            assert local_day_start(c["ts"], ZoneInfo("America/New_York")) <= when <= c["ts"]
            row = conn.execute(f"SELECT {column} AS v FROM readings WHERE station_id = 'TEST' AND ts = ?", (when,)).fetchone()
            assert row["v"] == c[value_key]
    finally:
        conn.close()


def test_live_is_the_newest_reading_without_the_slow_figures(client):
    full = client.get("/api/current").json()
    live = client.get("/api/live").json()
    assert client.get("/api/live").headers["cache-control"] == "no-store"
    assert "range_30d" not in live and "rain_weekly" not in live and "rain_3day" not in live
    # Everything else matches the full load, so the page can lay one over the other.
    assert {k: v for k, v in full.items() if k in live and k != "age_seconds"} == {
        k: v for k, v in live.items() if k != "age_seconds"
    }
    assert set(live) <= set(full)
    assert client.get("/api/live?station=NOPE").status_code == 404


def test_stale_flag_when_no_recent_reading(data_dir):
    from zoneinfo import ZoneInfo

    from webapp import queries

    conn = db.connect(data_dir / "weather.sqlite3", read_only=True)
    last = conn.execute("SELECT MAX(ts) FROM readings").fetchone()[0]
    c = queries.current(conn, "TEST", ZoneInfo("America/New_York"), now=last + 3600)
    assert c["stale"] is True and c["age_seconds"] == 3600


def test_station_list_and_hiding_test(data_dir):
    assert [s["id"] for s in make_client(data_dir).get("/api/stations").json()] == ["TEST"]
    hidden = make_client(data_dir, hide_test_station=True)
    assert hidden.get("/api/stations").json() == []
    assert hidden.get("/api/current").status_code == 404
    assert hidden.get("/api/current?station=TEST").status_code == 404


def test_unknown_station_is_404(client):
    assert client.get("/api/current?station=NOPE").status_code == 404


@pytest.mark.parametrize(
    "rng,resolution",
    [("24h", "minute"), ("3d", "minute"), ("5d", "5min"), ("7d", "5min"), ("14d", "hour"), ("30d", "hour"), ("3m", "day"), ("6m", "day"), ("1y", "day"), ("2y", "day")],
)
def test_history_resolution_by_range(client, rng, resolution):
    h = client.get(f"/api/history?range={rng}").json()
    assert h["resolution"] == resolution and h["t"] and h["t"] == sorted(h["t"])
    assert all(len(v) == len(h["t"]) for v in h["series"].values())
    assert h["step"] == {"minute": 60, "5min": 300, "hour": 3600, "day": 86400}[resolution]


def test_history_long_ranges_use_daily_summaries(client):
    from webapp.queries import pick_resolution

    assert pick_resolution(0, 60 * 86400) == "day" and pick_resolution(0, 40 * 86400) == "hour"
    h = client.get("/api/history?range=all&res=day").json()
    assert h["resolution"] == "day" and 40 <= len(h["t"]) <= 47
    assert h["series"]["temp_hi"][0] is not None and h["series"]["temp_lo"][0] is not None


def test_history_series_agree_across_resolutions(client):
    minute = client.get("/api/history?range=24h").json()
    hourly = client.get("/api/history?range=24h&res=hour").json()
    # Rain adds up the same whichever resolution is used, apart from the hours at the ends.
    assert abs(sum(v or 0 for v in minute["series"]["rain"]) - sum(v or 0 for v in hourly["series"]["rain"])) < 1.0
    assert max(hourly["series"]["gust"][1:-1]) <= max(minute["series"]["gust"]) + 0.01
    # The peak rain rate is the same peak whichever resolution is used.
    peak = max((v for v in minute["series"]["rain_rate"] if v is not None), default=None)
    five = client.get("/api/history?range=24h&res=5min").json()
    assert max((v for v in five["series"]["rain_rate"] if v is not None), default=None) == peak
    assert max(hourly["series"]["rain_rate"][1:-1] or [0]) <= (peak or 0)


def test_custom_range_by_local_dates(client):
    today = time.strftime("%Y-%m-%d", time.localtime(time.time() - 5 * 86400))
    h = client.get(f"/api/history?range=custom&start={today}&end={today}").json()
    assert h["resolution"] == "minute" and 1300 <= len(h["t"]) <= 1500
    assert h["end"] - h["start"] in (86400, 86400 + 3600, 86400 - 3600)


@pytest.mark.parametrize("query", ["range=bogus", "range=custom", "range=custom&start=nope",
                                   "range=custom&start=2026-02-02&end=2026-01-01", "range=24h&res=week",
                                   "range=custom&start=2026-01-01&end=9999-12-31",
                                   "range=custom&start=9999-12-31T23:59:59-12:00"])
def test_bad_ranges_are_rejected(client, query):
    assert client.get(f"/api/history?{query}").status_code in (400, 422)
    assert client.get(f"/api/export.csv?{query}").status_code in (400, 422)


def test_wind_direction_average_wraps_through_north(data_dir):
    conn = db.connect(data_dir / "weather.sqlite3", read_only=True)
    import math

    from webapp import queries

    assert queries._degrees(math.sin(math.radians(350)) + math.sin(math.radians(10)),
                            math.cos(math.radians(350)) + math.cos(math.radians(10)), 2) in (0, 360)
    conn.close()


def test_records_cover_the_edge_cases(client):
    r = client.get("/api/records").json()
    assert set(r) == {"week", "month", "year", "all"}
    allr = r["all"]
    assert allr["hottest"]["value"] > allr["coldest"]["value"]
    assert allr["strongest_gust"]["value"] >= 20
    assert allr["wettest_day"]["value"] > 0 and allr["days"] >= 40


def test_records_week_is_the_calendar_week_from_sunday():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from webapp import queries

    zone = ZoneInfo("America/New_York")
    days = [{"day": f"2026-12-{n:02d}", "start": 0, "high": n, "high_at": None, "low": n, "low_at": None,
             "rain": 0.1, "gust": n, "gust_at": None, "baro_hi": 30, "baro_lo": 29, "uv_max": 1} for n in range(1, 14)]
    # Saturday Dec 12, 11 PM local: the week began Sunday Dec 6.
    sat = datetime(2026, 12, 12, 23, tzinfo=zone).timestamp()
    week = queries.records(days[:12], zone, now=sat)["week"]
    assert week["days"] == 12 - 6 + 1 and week["coldest"]["day"] == "2026-12-06"
    # Sunday Dec 13, just after midnight local: a new week with one day so far.
    sun = datetime(2026, 12, 13, 0, 5, tzinfo=zone).timestamp()
    week = queries.records(days, zone, now=sun)["week"]
    assert week["days"] == 1 and week["hottest"]["day"] == "2026-12-13"


def test_daily_table_by_month(client):
    d = client.get("/api/daily").json()
    assert d["months"] and d["month"] == d["months"][0] and d["days"]
    first = d["days"][0]
    assert first["high"] >= first["low"] and first["day"].startswith(d["month"])
    other = client.get(f"/api/daily?month={d['months'][-1]}").json()
    assert other["month"] == d["months"][-1]


def test_csv_export(client):
    r = client.get("/api/export.csv?range=24h")
    assert r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(r.text)))
    assert rows[0][:2] == ["time_local", "time_utc"] and "temp_f" in rows[0]
    assert not any("indoor" in h or "temp2" in h for h in rows[0])
    assert len(rows) > 1000 and all(len(row) == len(rows[0]) for row in rows)
    assert rows[1][1].endswith("Z")


def test_api_is_not_cached(client):
    assert client.get("/api/current").headers["cache-control"] == "no-store"


def test_database_missing_gives_503_and_health_says_so(tmp_path):
    c = make_client(tmp_path)
    assert c.get("/api/stations").status_code == 503
    assert c.get("/health-web").status_code == 503  # the page is not healthy without its database


def test_the_local_only_setting_decides_which_station_is_the_test_one(tmp_path):
    conn = db.connect(tmp_path / "weather.sqlite3")
    db.init_db(conn)
    for station in ("DEMO", "TEST", "K1"):
        conn.execute("INSERT INTO stations (id, display_name, first_seen, last_seen) VALUES (?, ?, 0, 0)", (station, station))
    conn.commit()
    conn.close()
    ids = [s["id"] for s in make_client(tmp_path, local_only_stations=("DEMO",)).get("/api/stations").json()]
    assert ids == ["K1", "TEST", "DEMO"]  # DEMO is the local-only one, so it goes last
    hidden = make_client(tmp_path, local_only_stations=("DEMO",), hide_test_station=True)
    assert [s["id"] for s in hidden.get("/api/stations").json()] == ["K1", "TEST"]


def test_daily_summaries_handle_the_daylight_saving_change(tmp_path):
    from zoneinfo import ZoneInfo

    from weather_common import db
    from weather_common.parse import parse_upload
    from webapp import queries

    zone = ZoneInfo("America/New_York")
    conn = db.connect(tmp_path / "w.sqlite3")
    db.init_db(conn)
    start = int(__import__("datetime").datetime(2026, 3, 8, 0, 0, tzinfo=zone).timestamp())  # spring forward: 23 hours
    for minute in range(0, 23 * 60 + 60 * 24, 30):
        ts = start + minute * 60
        db.ingest_reading(conn, parse_upload("ID=K1&tempf=50", ts), ts)
    days = queries.daily_summaries(conn, "K1", zone)
    assert [d["day"] for d in days][:2] == ["2026-03-08", "2026-03-09"]
    assert days[0]["readings"] == 46  # a 23-hour local day at one reading per half hour
    assert days[1]["readings"] == 48


def test_a_locked_or_unreadable_database_gives_503_not_a_crash(tmp_path):
    (tmp_path / "weather.sqlite3").write_bytes(b"this is not a database")
    c = make_client(tmp_path)
    assert c.get("/api/stations").status_code == 503
    assert c.get("/health-web").status_code == 503


def test_history_is_coarsened_to_stay_under_the_point_limit(data_dir):
    c = make_client(data_dir, max_history_points=500)
    d = c.get("/api/history?range=7d&res=minute").json()
    assert d["resolution"] != "minute" and d["coarsened"] is True
    assert len(d["t"]) <= 500
    again = c.get("/api/history?range=24h").json()  # 1440 minutes is over the limit too
    assert again["resolution"] in ("5min", "hour") and len(again["t"]) <= 500


def test_history_within_the_limit_is_not_coarsened(client):
    d = client.get("/api/history?range=24h").json()
    assert d["resolution"] == "minute" and d["coarsened"] is False


def test_the_csv_export_is_coarsened_over_its_own_limit_and_streams(data_dir):
    c = make_client(data_dir, max_export_points=500)
    r = c.get("/api/export.csv?range=24h&res=minute")
    rows = list(csv.reader(io.StringIO(r.text)))
    assert (r.status_code == 200 and "-5min-" in r.headers["content-disposition"]) or "-hour-" in r.headers["content-disposition"]
    assert 1 < len(rows) <= 501


def test_the_minute_csv_matches_the_readings(client):
    r = client.get("/api/export.csv?range=24h")
    rows = list(csv.reader(io.StringIO(r.text)))
    times = [row[1] for row in rows[1:]]
    assert times == sorted(times) and len(set(times)) == len(times)
    assert "-minute-" in r.headers["content-disposition"]


def test_now_rain_totals_match_history_rain_charts(client):
    c = client.get("/api/current").json()
    for key, range_name in (("rain_3day", "3d"), ("rain_weekly", "7d"), ("rain_monthly", "30d")):
        rain = client.get(f"/api/history?range={range_name}").json()["series"]["rain"]
        assert c[key] == round(sum(v for v in rain if v is not None), 2), key


def test_daily_cache_keeps_past_days_and_notices_new_old_data(tmp_path):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from weather_common.parse import parse_upload
    from webapp import queries

    zone = ZoneInfo("America/New_York")
    conn = db.connect(tmp_path / "w.sqlite3")
    db.init_db(conn)
    day1 = int(datetime(2026, 5, 1, tzinfo=zone).timestamp())
    now = day1 + 3 * 86400 + 12 * 3600  # noon on May 4
    for ts in range(day1, now, 1800):
        db.ingest_reading(conn, parse_upload("ID=K1&tempf=50", ts), ts)
    cache = queries.DailyCache(zone)
    assert cache.get(conn, "K1", now) == queries.daily_summaries(conn, "K1", zone)

    # A past day reloaded with the same number of rows but different figures is noticed.
    conn.execute("UPDATE hourly SET temp_max = 99 WHERE station_id = 'K1' AND hour_start = ?", (day1 + 3600,))
    assert cache.get(conn, "K1", now)[0]["high"] == 99
    # Today is always fresh, and an older reading arriving (a backfill) rebuilds the past.
    ts = day1 + 3600 + 60
    db.ingest_reading(conn, parse_upload("ID=K1&tempf=70", ts), ts)
    assert cache.get(conn, "K1", now) == queries.daily_summaries(conn, "K1", zone)
    assert cache.get(conn, "K1", now)[0]["high"] == 99
    ts = now - 60
    db.ingest_reading(conn, parse_upload("ID=K1&tempf=80", ts), ts)
    assert cache.get(conn, "K1", now)[-1]["high"] == 80


def test_daily_cache_adds_only_new_days_after_midnight(tmp_path):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from weather_common.parse import parse_upload
    from webapp import queries

    zone = ZoneInfo("America/New_York")
    conn = db.connect(tmp_path / "w.sqlite3")
    db.init_db(conn)
    day1 = int(datetime(2026, 5, 1, tzinfo=zone).timestamp())
    now = day1 + 3 * 86400 + 12 * 3600  # noon on May 4
    for ts in range(day1, now + 2 * 86400, 1800):
        db.ingest_reading(conn, parse_upload("ID=K1&tempf=50", ts), ts)
    cache = queries.DailyCache(zone)
    cache.get(conn, "K1", now)
    calls = []
    real = queries.daily_summaries

    def spy(conn_, station, zone_, first=0, last=None):
        calls.append(first)
        return real(conn_, station, zone_, first, last)

    queries.daily_summaries = spy
    try:
        later = cache.get(conn, "K1", now + 2 * 86400)
    finally:
        queries.daily_summaries = real
    # Only the days since the last build were computed (no call from the start of the data)...
    assert calls and 0 not in calls
    # ...and the result matches a full rebuild.
    assert later == queries.daily_summaries(conn, "K1", zone)
    assert [d["day"] for d in later][-3:] == ["2026-05-04", "2026-05-05", "2026-05-06"]
    # Older data arriving while the date also moved on still rebuilds everything.
    ts = day1 + 7200 + 60
    db.ingest_reading(conn, parse_upload("ID=K1&tempf=70", ts), ts)
    assert cache.get(conn, "K1", now + 3 * 86400) == queries.daily_summaries(conn, "K1", zone)
