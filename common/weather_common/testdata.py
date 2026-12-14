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

"""Synthetic weather for the TEST station.

    python -m weather_common.testdata generate [--days 730] [--db PATH]
    python -m weather_common.testdata live [--url http://127.0.0.1:8090]
    python -m weather_common.testdata delete [--db PATH]

The data is invented but follows the seasons, the day and night cycle, rain events with
the console's midnight counter reset, and wind that swings through north. A few dates hold
edge cases (gaps, extremes, a missing sensor, heavy rain) so the web page and its tests
meet them. Output depends only on the date, so the same days always look the same.
"""

from __future__ import annotations

import argparse
import functools
import logging
import math
import random
import time
import urllib.parse
import urllib.request
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from zoneinfo import ZoneInfo

from . import db
from .config import load_config
from .derived import dew_point_f, wind_chill_f
from .parse import WEATHER_FIELDS

log = logging.getLogger(__name__)

STATION_ID = "TEST"
SOURCE = "testdata"
LAT, LON = 40.0, -95.0  # a neutral spot in the central US; only shapes the sun curve
EPOCH_DATE = date(2020, 1, 1)  # the total rain counter counts from here

# Edge-case days: ordinal % modulus == residue. All moduli are at most 365, so every case
# shows up at least twice in two years.
EDGE_DAYS = {
    "heavy_rain": (300, 17),
    "gap": (330, 21),
    "heat": (350, 5),
    "cold": (360, 9),
    "no_solar": (365, 40),
    "windstorm": (320, 3),
}

Row = tuple[int, dict[str, float | None], float]


def edge(day: date) -> set[str]:
    return {name for name, (mod, res) in EDGE_DAYS.items() if day.toordinal() % mod == res}


def _smooth(rng_values: list[float], x: float) -> float:
    """Cosine interpolation between daily random values."""
    i = math.floor(x)
    f = (1 - math.cos((x - i) * math.pi)) / 2
    a, b = rng_values[i % len(rng_values)], rng_values[(i + 1) % len(rng_values)]
    return a * (1 - f) + b * f


@functools.cache
def _daily(day: date, salt: int) -> float:
    return random.Random(day.toordinal() * 7919 + salt).random()


def _fronts(day: date, salt: int, span: int = 4, minute: int = 0) -> float:
    """A slowly changing value in 0..1, continuous through midnight and the same
    whenever it is asked for."""
    position = day.toordinal() + minute / 1440
    base = int(position // span)
    values = [_daily(date.fromordinal(base * span + k * span), salt) for k in range(2)]
    f = (1 - math.cos((position - base * span) / span * math.pi)) / 2
    return values[0] * (1 - f) + values[1] * f


@functools.cache
def _events(day: date) -> tuple[tuple[int, int, float], ...]:
    """Rain events on a day as (start minute, length in minutes, inches)."""
    rng = random.Random(day.toordinal() * 104729 + 1)
    events = []
    if rng.random() < 0.27:
        for _ in range(rng.choice((1, 1, 1, 2))):
            total = rng.choice((0.03, 0.06, 0.1, 0.18, 0.3, 0.55, 0.9))
            events.append((rng.randrange(0, 1200), rng.randrange(25, 540), total))
    if "heavy_rain" in edge(day):
        events = [(300, 120, 4.2)]
    return tuple(events)


def day_rain(day: date) -> list[float]:
    """Inches of rain in each minute of a local day (1440 entries)."""
    minutes = [0.0] * 1440
    for start, length, total in _events(day):
        shape = [math.sin(math.pi * (i + 0.5) / length) ** 2 for i in range(length)]
        scale = total / sum(shape)
        for i, s in enumerate(shape):
            if start + i < 1440:
                minutes[start + i] += s * scale
    return minutes


def day_rain_total(day: date) -> float:
    return sum(total for _, _, total in _events(day))


def solar_geometry(ts: int, day: date) -> tuple[float, float]:
    """Solar hour (0..24) and the sine of the sun's height."""
    utc = datetime.fromtimestamp(ts, UTC)
    hour = (utc.hour + utc.minute / 60 + LON / 15) % 24
    decl = math.radians(23.44 * math.sin(2 * math.pi * (day.timetuple().tm_yday - 81) / 365))
    lat = math.radians(LAT)
    h = math.radians((hour - 12) * 15)
    sin_elev = math.sin(lat) * math.sin(decl) + math.cos(lat) * math.cos(decl) * math.cos(h)
    return hour, sin_elev


class Counters:
    """Rain counters as the console reports them, resetting at local midnight, on Sunday,
    on the first of the month and on the first of the year."""

    def __init__(self, day: date) -> None:
        self.weekly = self.monthly = self.yearly = self.total = 0.0
        d = max(EPOCH_DATE, day.replace(month=1, day=1))
        while d < day:
            r = day_rain_total(d)
            self.yearly += r
            if d.month == day.month and d.year == day.year:
                self.monthly += r
            if (day - d).days < (day.weekday() + 1) % 7:
                self.weekly += r
            d += timedelta(days=1)
        # Total since the epoch: whole earlier years, then the year so far.
        self.total = self.yearly
        d = EPOCH_DATE
        while d.year < day.year:
            self.total += day_rain_total(d)
            d += timedelta(days=1)
        self.daily = 0.0

    def next_day(self, day: date) -> None:
        self.daily = 0.0
        if day.weekday() == 6:
            self.weekly = 0.0
        if day.day == 1:
            self.monthly = 0.0
        if day.month == 1 and day.day == 1:
            self.yearly = 0.0

    def add(self, amount: float) -> None:
        for name in ("daily", "weekly", "monthly", "yearly", "total"):
            setattr(self, name, getattr(self, name) + amount)


def _reading(ts: int, day: date, minute: int, rain_min: float, c: Counters, rng: random.Random, kinds: set[str]) -> dict:
    hour, sin_elev = solar_geometry(ts, day)
    doy = day.timetuple().tm_yday
    cloud = 0.25 + 0.75 * _fronts(day, 3, 3, minute)
    wet = min(1.0, rain_min * 600)  # eases in and out with the rain rate
    sky = cloud + (0.15 - cloud) * wet
    solar = max(0.0, 1050 * sin_elev * (1 - 0.8 * sky) + rng.uniform(-15, 15)) if sin_elev > 0 else 0.0
    uv = max(0.0, round(sin_elev * 10.5 * (1 - 0.8 * sky))) if sin_elev > 0 else 0.0

    seasonal = 55 - 22 * math.cos(2 * math.pi * (doy - 15) / 365)
    swing = 7 + 5 * (1 - cloud)
    diurnal = swing * math.cos((hour - 15) / 24 * 2 * math.pi)
    temp = seasonal + diurnal + (_fronts(day, 5, 4, minute) - 0.5) * 18 + rng.uniform(-0.25, 0.25)
    temp -= 3 * wet
    if "heat" in kinds:
        temp += 22
    if "cold" in kinds:
        temp -= 32
    temp = round(temp, 1)

    humidity = 62 - 1.8 * diurnal + (cloud - 0.5) * 36 + rng.uniform(-1, 1)
    humidity += (max(humidity, 93) - humidity) * wet
    humidity = round(min(100, max(18, humidity)))
    dewpt = dew_point_f(temp, humidity)

    wind = 3 + 7 * _fronts(day, 8, 2, minute) + 3 * max(0, diurnal) / 8 + rng.uniform(-1.5, 1.5)
    if "windstorm" in kinds:
        wind += 28
    wind = round(max(0.0, wind), 1)
    gust = round(wind + max(0.0, rng.gauss(4, 2)) * (1 + wind / 15), 1)
    if "windstorm" in kinds and 840 < minute < 870:
        gust = 78.0
    direction = (330 + (_fronts(day, 11, 2, minute) - 0.5) * 220 + 25 * math.sin(minute / 90) + rng.uniform(-8, 8)) % 360

    pressure = 30.0 + 0.45 * math.sin((day.toordinal() + minute / 1440) / 2.7) + 0.05 * math.sin(minute / 1440 * 2 * math.pi) - 0.12 * wet
    pressure = round(pressure + rng.uniform(-0.004, 0.004), 3)

    values: dict[str, float | None] = {
        "tempf": temp,
        "humidity": humidity,
        "dewptf": dewpt,
        "windchillf": round(wind_chill_f(temp, wind), 1) if temp <= 50 and wind > 3 else temp,
        "winddir": round(direction),
        "windspeedmph": wind,
        "windgustmph": gust,
        "rainin": round(rain_min * 60, 3),
        "dailyrainin": round(c.daily, 3),
        "weeklyrainin": round(c.weekly, 3),
        "monthlyrainin": round(c.monthly, 3),
        "yearlyrainin": round(c.yearly, 3),
        "totalrainin": round(c.total, 3),
        "solarradiation": round(solar, 2),
        "uv": uv,
        "indoortempf": round(70 + rng.uniform(-0.6, 0.6) + (temp - 55) * 0.05, 1),
        "indoorhumidity": round(42 + rng.uniform(-1, 1)),
        "absbaromin": round(pressure - 2.9, 3),
        "baromin": pressure,
        "temp2f": round(temp - 2 + rng.uniform(-0.5, 0.5), 1),
        "humidity2": round(min(100, humidity + 3)),
        "lowbatt": 0,
    }
    if "no_solar" in kinds:
        values["uv"] = None
        values["solarradiation"] = None
    return values


def day_rows(day: date, zone: ZoneInfo, counters: Counters, until: int | None = None) -> Iterator[Row]:
    """Readings for one local day, one per minute. Advances `counters`."""
    start = datetime.combine(day, dtime.min, tzinfo=zone)
    end = datetime.combine(day + timedelta(days=1), dtime.min, tzinfo=zone)
    first, last = int(start.timestamp()), int(end.timestamp())
    kinds = edge(day)
    rain = day_rain(day)
    rng = random.Random(day.toordinal() * 31337 + 7)
    counters.next_day(day)
    for index, ts in enumerate(range(first, last, 60)):
        if until is not None and ts > until:
            return
        rain_min = rain[min(index, 1439)]
        counters.add(rain_min)
        if "gap" in kinds and 540 <= index < 900:
            continue
        if rng.random() < 0.001:
            continue
        yield ts, _reading(ts, day, index, rain_min, counters, rng, kinds), round(rain_min, 4)


def generate_rows(first_day: date, last_day: date, zone: ZoneInfo, until: int | None = None) -> Iterator[Row]:
    counters = Counters(first_day)
    day = first_day
    while day <= last_day:
        yield from day_rows(day, zone, counters, until)
        day += timedelta(days=1)


def generate(conn, days: int = 730, now: float | None = None, zone: str = "America/New_York") -> int:
    """Store `days` of history ending at `now` for the TEST station."""
    tz = ZoneInfo(zone)
    now = time.time() if now is None else now
    today = datetime.fromtimestamp(now, tz).date()
    rows = generate_rows(today - timedelta(days=days - 1), today, tz, until=int(now))
    count = db.insert_readings_bulk(conn, STATION_ID, rows, SOURCE, display_name="Test station")
    log.info("stored %d test readings", count)
    return count


def query_for(values: dict, password: str = "test") -> str:
    pairs = [("ID", STATION_ID), ("PASSWORD", password)]
    for name in WEATHER_FIELDS:
        v = values.get(name)
        if v is not None:
            pairs.append(("UV" if name == "uv" else name, f"{v:g}" if isinstance(v, float) else str(v)))
    pairs += [("dateutc", "now"), ("softwaretype", "testdata"), ("action", "updateraw"), ("realtime", "1"), ("rtfreq", "5")]
    return urllib.parse.urlencode(pairs)


def live(url: str, interval: float = 60.0, zone: str = "America/New_York", count: int | None = None) -> None:
    """Send one reading per interval through the receiver, as the console does."""
    tz = ZoneInfo(zone)
    sent = 0
    while count is None or sent < count:
        now = int(time.time())
        day = datetime.fromtimestamp(now, tz).date()
        counters = Counters(day)
        rows = list(day_rows(day, tz, counters, until=now))
        values = rows[-1][1] if rows else None
        if values:
            target = f"{url.rstrip('/')}/weatherstation/updateweatherstation.php?{query_for(values)}"
            try:
                with urllib.request.urlopen(target, timeout=10) as reply:
                    log.info("sent test reading, reply %s", reply.read().decode().strip())
            except OSError as exc:
                log.warning("send failed: %s", exc)
        sent += 1
        if count is None or sent < count:
            time.sleep(interval)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="weather_common.testdata", description=__doc__.split("\n\n")[0])
    parser.add_argument("--config", help="path to config.toml")
    parser.add_argument("--db", help="database file to use instead of the configured one")
    sub = parser.add_subparsers(dest="command", required=True)
    gen = sub.add_parser("generate", help="store synthetic history for the TEST station")
    gen.add_argument("--days", type=int, default=730)
    gen.add_argument("--replace", action="store_true", help="delete existing TEST data first")
    liv = sub.add_parser("live", help="send one reading a minute through the receiver")
    liv.add_argument("--url", default="http://127.0.0.1:8090")
    liv.add_argument("--interval", type=float, default=60.0)
    sub.add_parser("delete", help="remove every TEST reading, summary and the station")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    cfg = load_config(args.config)

    if args.command == "live":
        live(args.url, args.interval, cfg.timezone)
        return 0
    conn = db.connect(args.db or cfg.db_path)
    db.init_db(conn)
    if args.command == "delete":
        print("removed", db.delete_station_data(conn, STATION_ID))
    else:
        if args.replace:
            db.delete_station_data(conn, STATION_ID)
        print(f"stored {generate(conn, args.days, zone=cfg.timezone)} readings")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
