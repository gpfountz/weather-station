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

"""Read-only queries behind the web page. Every figure is imperial; times are UTC
epoch seconds, and days are local days in the configured time zone."""

from __future__ import annotations

import math
import sqlite3
import threading
import time
from collections import defaultdict
from collections.abc import Collection
from datetime import date, datetime, timedelta
from datetime import time as dtime
from zoneinfo import ZoneInfo

from weather_common.derived import compass_point, feels_like_f, local_day_start, pressure_trend

STALE_AFTER_SECONDS = 300
RANGES = {"24h": 1, "3d": 3, "5d": 5, "7d": 7, "14d": 14, "30d": 30, "3m": 91, "6m": 182, "1y": 365, "2y": 730}
SERIES = ("temp", "temp_lo", "temp_hi", "dewpt", "humidity", "baro", "wind", "gust", "dir", "rain", "rain_rate", "solar", "uv")
STEP_SECONDS = {"minute": 60, "5min": 300, "hour": 3600, "day": 86400}


class BadRange(ValueError):
    pass


def _r(value: float | None, digits: int) -> float | None:
    return None if value is None else round(value, digits)


def _degrees(sin_sum: float, cos_sum: float, n: int) -> float | None:
    if not n or (abs(sin_sum) < 1e-9 and abs(cos_sum) < 1e-9):
        return None
    return round(math.degrees(math.atan2(sin_sum, cos_sum)) % 360)


# ---------------------------------------------------------------- stations / current


def list_stations(conn: sqlite3.Connection, local_only: Collection[str] = (), hide_local_only: bool = False) -> list[dict]:
    """Stations for the picker. Local-only ones (the TEST station) go last, or are left out."""
    rows = conn.execute("SELECT id, display_name, first_seen, last_seen FROM stations ORDER BY id").fetchall()
    out = [
        {"id": r["id"], "name": r["display_name"], "first_seen": r["first_seen"], "last_seen": r["last_seen"]}
        for r in rows
        if not (hide_local_only and r["id"] in local_only)
    ]
    out.sort(key=lambda s: (s["id"] in local_only, s["id"]))  # real stations first
    return out


def live(conn: sqlite3.Connection, station: str, zone: ZoneInfo, now: float | None = None) -> dict | None:
    """The newest reading with today's ranges and the 3-hour pressure change: everything on the
    Now view that changes from one upload to the next. Cheap enough to poll every few seconds;
    current() adds the slower 30-day ranges and rain totals."""
    now = time.time() if now is None else now
    row = conn.execute("SELECT * FROM readings WHERE station_id = ? ORDER BY ts DESC LIMIT 1", (station,)).fetchone()
    if row is None:
        return None
    ts = row["ts"]
    day_start = local_day_start(ts, zone)
    day = conn.execute(
        "SELECT MAX(windgustmph) AS gust, MAX(windspeedmph) AS wind, MIN(windgustmph) AS gust_lo, MIN(windspeedmph) AS wind_lo, MAX(tempf) AS hi, MIN(tempf) AS lo, MAX(humidity) AS hum_hi, MIN(humidity) AS hum_lo, MAX(dewptf) AS dew_hi, MIN(dewptf) AS dew_lo FROM readings "
        "WHERE station_id = ? AND ts >= ? AND ts <= ?",
        (station, day_start, ts),
    ).fetchone()
    def first_at(column: str, value: float | None) -> int | None:
        """When today's top value was first reached."""
        if value is None:
            return None
        hit = conn.execute(
            f"SELECT MIN(ts) AS ts FROM readings WHERE station_id = ? AND ts >= ? AND ts <= ? AND {column} >= ?",
            (station, day_start, ts, value),
        ).fetchone()
        return hit["ts"] if hit else None

    earlier = conn.execute(
        "SELECT baromin FROM readings WHERE station_id = ? AND ts BETWEEN ? AND ? AND baromin IS NOT NULL "
        "ORDER BY ABS(ts - ?) LIMIT 1",
        (station, ts - 10800 - 600, ts - 10800 + 600, ts - 10800),
    ).fetchone()
    change = row["baromin"] - earlier["baromin"] if earlier and row["baromin"] is not None else None
    wind = row["windspeedmph"]
    return {
        "station": station,
        "ts": ts,
        "age_seconds": max(0, int(now - ts)),
        "stale": now - ts > STALE_AFTER_SECONDS,
        "temp": row["tempf"],
        "feels_like": feels_like_f(row["tempf"], row["humidity"], wind),
        "dew_point": row["dewptf"],
        "humidity": row["humidity"],
        "wind": wind,
        "gust": row["windgustmph"],
        "gust_today": day["gust"],
        "wind_max_today": day["wind"],
        "wind_max_today_ts": first_at("windspeedmph", day["wind"]),
        "gust_today_ts": first_at("windgustmph", day["gust"]),
        "wind_min_today": day["wind_lo"],
        "gust_min_today": day["gust_lo"],
        "wind_dir": row["winddir"],
        "wind_compass": compass_point(row["winddir"]),
        "pressure": row["baromin"],
        "pressure_change_3h": _r(change, 3),
        "pressure_trend": pressure_trend(change),
        "temp_high_today": day["hi"],
        "humidity_high_today": day["hum_hi"],
        "humidity_low_today": day["hum_lo"],
        "dew_point_high_today": day["dew_hi"],
        "dew_point_low_today": day["dew_lo"],
        "temp_low_today": day["lo"],
        "rain_rate": row["rainin"],
        "rain_daily": row["dailyrainin"],
        "uv": row["uv"],
        "solar": row["solarradiation"],
    }


def current(conn: sqlite3.Connection, station: str, zone: ZoneInfo, now: float | None = None,
            max_points: int | None = None) -> dict | None:
    """live() plus the 30-day ranges behind the tile bars and the 3-day, weekly and monthly rain."""
    now = time.time() if now is None else now
    out = live(conn, station, zone, now)
    if out is None:
        return None
    out.update(current_extras(conn, station, zone, out["ts"], now, max_points))
    return out


def current_extras(conn: sqlite3.Connection, station: str, zone: ZoneInfo, ts: int, now: float,
                   max_points: int | None = None) -> dict:
    """The slow part of current(): the 30-day ranges and the 3-day, weekly and monthly rain.
    They change slowly, so the web page computes them in the background and reuses them."""
    out: dict = {}
    span = conn.execute(
        "SELECT MIN(temp_min) AS lo, MAX(temp_max) AS hi, MAX(gust_max) AS gust, MAX(solar_max) AS solar FROM hourly "
        "WHERE station_id = ? AND hour_start >= ? AND hour_start <= ?",
        (station, ts - 30 * 86400, ts),
    ).fetchone()
    wet_days = [d["rain"] for d in daily_summaries(conn, station, zone, ts - 30 * 86400, ts) if d["rain"] is not None]
    out["range_30d"] = {"temp_lo": span["lo"], "temp_hi": span["hi"], "gust_max": span["gust"],
                        "solar_max": span["solar"], "rain_day_max": max(wet_days, default=None)}
    out.update({f"rain_{name}": total for name, total in rain_totals(conn, station, zone, now, max_points).items()})
    return out


RAIN_TOTAL_RANGES = {"3day": "3d", "weekly": "7d", "monthly": "30d"}


def rain_totals(conn: sqlite3.Connection, station: str, zone: ZoneInfo, now: float,
                max_points: int | None = None) -> dict[str, float | None]:
    """Rain in the last 3, 7 and 30 days: the same figures as the end of the cumulative
    line on the History view's 3d, 7d and 30d rain charts, built by the same query.

    Summed from the stored history (live and backfilled readings alike) rather than the
    console's weekly and monthly counters. None when the range has no rain data.
    """
    out = {}
    for name, range_name in RAIN_TOTAL_RANGES.items():
        first, last = resolve_range(conn, station, range_name, None, None, zone, now)
        rain = [v for v in history(conn, station, first, last, zone, None, max_points)["series"]["rain"] if v is not None]
        out[name] = round(sum(rain), 2) if rain else None
    return out


# ---------------------------------------------------------------- ranges and history


def _parse_when(text: str, zone: ZoneInfo, end_of_day: bool) -> int:
    try:
        if len(text) == 10:
            d = date.fromisoformat(text)
            if end_of_day:
                d += timedelta(days=1)
            return int(datetime.combine(d, dtime.min, tzinfo=zone).timestamp())
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=zone)
        return int(parsed.timestamp())
    except (ValueError, OverflowError) as exc:  # OverflowError: a date such as 9999-12-31 plus a day
        raise BadRange(f"bad date: {text}") from exc


def resolve_range(
    conn: sqlite3.Connection,
    station: str,
    name: str,
    start: str | None,
    end: str | None,
    zone: ZoneInfo,
    now: float | None = None,
) -> tuple[int, int]:
    """Start (inclusive) and end (exclusive) of a named or custom range, in epoch seconds."""
    now = time.time() if now is None else now
    stop = int(now) + 1
    if name in RANGES:
        return int(now - RANGES[name] * 86400), stop
    if name == "all":
        row = conn.execute("SELECT MIN(ts) AS first FROM readings WHERE station_id = ?", (station,)).fetchone()
        return (row["first"] if row and row["first"] is not None else int(now) - 86400), stop
    if name == "custom":
        if not start:
            raise BadRange("custom range needs a start date")
        first = _parse_when(start, zone, False)
        last = _parse_when(end, zone, True) if end else stop
        if last <= first:
            raise BadRange("end must be after start")
        return first, min(last, stop)
    raise BadRange(f"unknown range: {name}")


def pick_resolution(first: int, last: int, requested: str | None = None) -> str:
    if requested in STEP_SECONDS:
        return requested
    span = (last - first) / 86400
    if span <= 3.1:
        return "minute"
    if span <= 7.1:
        return "5min"
    if span <= 45:
        return "hour"
    return "day"


RESOLUTION_ORDER = ("minute", "5min", "hour", "day")


def fit_resolution(first: int, last: int, resolution: str, max_points: int) -> str:
    """The requested resolution, or the next coarser ones until the range has at most
    `max_points` points ("day" is the coarsest and is always allowed)."""
    index = RESOLUTION_ORDER.index(resolution)
    while index < len(RESOLUTION_ORDER) - 1 and (last - first) / STEP_SECONDS[RESOLUTION_ORDER[index]] > max_points:
        index += 1
    return RESOLUTION_ORDER[index]


def _empty() -> dict[str, list]:
    return {name: [] for name in SERIES}


def _minute_series(conn, station, first, last) -> tuple[list[int], dict[str, list]]:
    times, out = [], _empty()
    cur = conn.execute(
        "SELECT ts, tempf, dewptf, humidity, baromin, windspeedmph, windgustmph, winddir, rain_delta_in, rainin, "
        "solarradiation, uv FROM readings WHERE station_id = ? AND ts >= ? AND ts < ? ORDER BY ts",
        (station, first, last),
    )
    for r in cur:
        times.append(r["ts"])
        out["temp"].append(r["tempf"])
        out["temp_lo"].append(None)
        out["temp_hi"].append(None)
        out["dewpt"].append(r["dewptf"])
        out["humidity"].append(r["humidity"])
        out["baro"].append(r["baromin"])
        out["wind"].append(r["windspeedmph"])
        out["gust"].append(r["windgustmph"])
        out["dir"].append(r["winddir"])
        out["rain"].append(r["rain_delta_in"])
        out["rain_rate"].append(r["rainin"])
        out["solar"].append(r["solarradiation"])
        out["uv"].append(r["uv"])
    return times, out


class _Bucket:
    __slots__ = ("cos", "gust", "has_rain", "hi", "lo", "n", "nd", "rain", "rate", "sin", "sums")

    def __init__(self) -> None:
        self.sums: dict[str, float] = defaultdict(float)
        self.n: dict[str, int] = defaultdict(int)
        self.lo = self.hi = self.gust = self.rate = None
        self.sin = self.cos = 0.0
        self.nd = 0
        self.rain = 0.0
        self.has_rain = False


def _five_minute_series(conn, station, first, last) -> tuple[list[int], dict[str, list]]:
    buckets: dict[int, _Bucket] = {}
    cur = conn.execute(
        "SELECT ts, tempf, dewptf, humidity, baromin, windspeedmph, windgustmph, winddir, rain_delta_in, rainin, "
        "solarradiation, uv FROM readings WHERE station_id = ? AND ts >= ? AND ts < ? ORDER BY ts",
        (station, first, last),
    )
    columns = (("temp", "tempf"), ("dewpt", "dewptf"), ("humidity", "humidity"), ("baro", "baromin"),
               ("wind", "windspeedmph"), ("solar", "solarradiation"), ("uv", "uv"))
    for r in cur:
        b = buckets.setdefault(r["ts"] // 300 * 300, _Bucket())
        for name, col in columns:
            if r[col] is not None:
                b.sums[name] += r[col]
                b.n[name] += 1
        t = r["tempf"]
        if t is not None:
            b.lo = t if b.lo is None else min(b.lo, t)
            b.hi = t if b.hi is None else max(b.hi, t)
        g = r["windgustmph"]
        if g is not None:
            b.gust = g if b.gust is None else max(b.gust, g)
        if r["winddir"] is not None:
            rad = math.radians(r["winddir"])
            b.sin += math.sin(rad)
            b.cos += math.cos(rad)
            b.nd += 1
        if r["rain_delta_in"] is not None:
            b.rain += r["rain_delta_in"]
            b.has_rain = True
        if r["rainin"] is not None:
            b.rate = r["rainin"] if b.rate is None else max(b.rate, r["rainin"])
    times, out = [], _empty()
    for ts in sorted(buckets):
        b = buckets[ts]

        def mean(name, digits, b=b):
            return _r(b.sums[name] / b.n[name], digits) if b.n[name] else None

        times.append(ts)
        out["temp"].append(mean("temp", 1))
        out["temp_lo"].append(b.lo)
        out["temp_hi"].append(b.hi)
        out["dewpt"].append(mean("dewpt", 1))
        out["humidity"].append(mean("humidity", 0))
        out["baro"].append(mean("baro", 3))
        out["wind"].append(mean("wind", 1))
        out["gust"].append(b.gust)
        out["dir"].append(_degrees(b.sin, b.cos, b.nd))
        out["rain"].append(_r(b.rain, 4) if b.has_rain else None)
        out["rain_rate"].append(b.rate)
        out["solar"].append(mean("solar", 0))
        out["uv"].append(mean("uv", 1))
    return times, out


_HOURLY_SQL = "SELECT * FROM hourly WHERE station_id = ? AND hour_start >= ? AND hour_start < ? ORDER BY hour_start"


def _combine(rows: list[sqlite3.Row]) -> dict[str, float | None]:
    """Merge hourly rows into one summary (a day, or a single hour)."""

    def total(col):
        return sum(r[col] or 0 for r in rows)

    def span(col, fn):
        vals = [r[col] for r in rows if r[col] is not None]
        return fn(vals) if vals else None

    def mean(metric, digits):
        n = total(f"{metric}_n")
        return _r(total(f"{metric}_sum") / n, digits) if n else None

    return {
        "temp": mean("temp", 1),
        "temp_lo": span("temp_min", min),
        "temp_hi": span("temp_max", max),
        "dewpt": mean("dewpt", 1),
        "humidity": mean("humidity", 0),
        "baro": mean("baro", 3),
        "wind": _r(total("wind_sum") / total("wind_n"), 1) if total("wind_n") else None,
        "gust": span("gust_max", max),
        "dir": _degrees(total("dir_sin"), total("dir_cos"), int(total("dir_n"))),
        "rain": _r(total("rain_in"), 4),
        # Missing until the receiver has migrated the database to schema 4.
        "rain_rate": span("rain_rate_max", max) if rows and "rain_rate_max" in rows[0].keys() else None,
        "solar": mean("solar", 0),
        "uv": mean("uv", 1),
    }


def _summary_series(conn, station, first, last, resolution, zone) -> tuple[list[int], dict[str, list]]:
    rows = conn.execute(_HOURLY_SQL, (station, first, last)).fetchall()
    groups: dict[int, list[sqlite3.Row]] = {}
    for r in rows:
        key = r["hour_start"] if resolution == "hour" else local_day_start(r["hour_start"], zone)
        groups.setdefault(key, []).append(r)
    times, out = [], _empty()
    for key in sorted(groups):
        merged = _combine(groups[key])
        times.append(key)
        for name in SERIES:
            out[name].append(merged[name])
    return times, out


def history(conn, station, first, last, zone, resolution: str | None = None, max_points: int | None = None) -> dict:
    wanted = pick_resolution(first, last, resolution)
    res = fit_resolution(first, last, wanted, max_points) if max_points else wanted
    if res == "minute":
        times, series = _minute_series(conn, station, first, last)
    elif res == "5min":
        times, series = _five_minute_series(conn, station, first, last)
    else:
        times, series = _summary_series(conn, station, first, last, res, zone)
    return {"station": station, "start": first, "end": last, "resolution": res,
            "coarsened": res != wanted, "step": STEP_SECONDS[res], "t": times, "series": series}


# ---------------------------------------------------------------- daily table and records


def daily_summaries(conn, station, zone, first: int = 0, last: int | None = None) -> list[dict]:
    """One row per local day with data, oldest first, with the hour of each extreme."""
    last = last if last is not None else int(time.time()) + 86400
    rows = conn.execute(_HOURLY_SQL, (station, first, last)).fetchall()
    days: dict[int, list[sqlite3.Row]] = {}
    for r in rows:
        days.setdefault(local_day_start(r["hour_start"], zone), []).append(r)
    out = []
    for start in sorted(days):
        group = days[start]
        merged = _combine(group)
        hi = max((r for r in group if r["temp_max"] is not None), key=lambda r: r["temp_max"], default=None)
        lo = min((r for r in group if r["temp_min"] is not None), key=lambda r: r["temp_min"], default=None)
        gu = max((r for r in group if r["gust_max"] is not None), key=lambda r: r["gust_max"], default=None)
        out.append({
            "day": datetime.fromtimestamp(start, zone).date().isoformat(),
            "start": start,
            "high": merged["temp_hi"], "high_at": hi["hour_start"] if hi else None,
            "low": merged["temp_lo"], "low_at": lo["hour_start"] if lo else None,
            "avg": merged["temp"],
            "rain": merged["rain"],
            "gust": merged["gust"], "gust_at": gu["hour_start"] if gu else None,
            "wind_avg": merged["wind"],
            "baro_hi": max((r["baro_max"] for r in group if r["baro_max"] is not None), default=None),
            "baro_lo": min((r["baro_min"] for r in group if r["baro_min"] is not None), default=None),
            "uv_max": max((r["uv_max"] for r in group if r["uv_max"] is not None), default=None),
            "readings": sum(r["n"] for r in group),
        })
    return out


class DailyCache:
    """Daily summaries with the finished days kept in memory.

    Past days only change when older data is loaded (a backfill re-run, a dedupe), so they are
    kept until the hourly rows before today change (their count or their sums). That check is one
    indexed query. When the local date moves on and nothing older changed, only the days since
    the last build are added, so the first visit after midnight is as quick as any other.
    Today, at most 24 hourly rows, is always computed fresh.
    """

    def __init__(self, zone: ZoneInfo):
        self.zone = zone
        self._past: dict[str, tuple[tuple, list[dict]]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _mark(conn: sqlite3.Connection, station: str, day: int) -> tuple:
        """What the cached days depend on. Besides the counts, a few sums of the values, so a day
        reloaded with the same number of rows but different figures is noticed too."""
        row = conn.execute(
            "SELECT COUNT(*), TOTAL(n), TOTAL(temp_sum), TOTAL(temp_min), TOTAL(temp_max), TOTAL(rain_in), "
            "TOTAL(gust_max), TOTAL(baro_min), TOTAL(baro_max), TOTAL(uv_max) "
            "FROM hourly WHERE station_id = ? AND hour_start < ?",
            (station, day),
        ).fetchone()
        return (day, *row)

    def get(self, conn: sqlite3.Connection, station: str, now: float | None = None) -> list[dict]:
        today = local_day_start(time.time() if now is None else now, self.zone)
        with self._lock:  # two first loads at once compute the past days only once
            mark = self._mark(conn, station, today)
            held = self._past.get(station)
            if held is not None and held[0] != mark:
                since = held[0][0]
                if since < today and self._mark(conn, station, since) == held[0]:
                    # Only the date moved on: add the days from the last build up to today.
                    held = (mark, held[1] + daily_summaries(conn, station, self.zone, first=since, last=today))
                else:
                    held = None
            if held is None:
                held = (mark, daily_summaries(conn, station, self.zone, last=today))
            self._past[station] = held
        return held[1] + daily_summaries(conn, station, self.zone, first=today)


def _best(days: list[dict], key: str, at: str | None, largest: bool) -> dict | None:
    candidates = [d for d in days if d[key] is not None]
    if not candidates:
        return None
    pick = (max if largest else min)(candidates, key=lambda d: d[key])
    return {"value": pick[key], "day": pick["day"], "at": pick[at] if at else pick["start"]}


def records(days: list[dict], zone: ZoneInfo, now: float | None = None) -> dict:
    """Records for this week, this month, this year and all time, from the daily summaries.

    Every period is a calendar one in the station's time zone; the week starts on Sunday.
    """
    now_local = datetime.fromtimestamp(time.time() if now is None else now, zone)
    month, year = now_local.strftime("%Y-%m"), now_local.strftime("%Y")
    sunday = (now_local.date() - timedelta(days=(now_local.weekday() + 1) % 7)).isoformat()
    scopes = {
        "week": [d for d in days if d["day"] >= sunday],
        "month": [d for d in days if d["day"].startswith(month)],
        "year": [d for d in days if d["day"].startswith(year)],
        "all": days,
    }
    out = {}
    for scope, subset in scopes.items():
        out[scope] = {
            "hottest": _best(subset, "high", "high_at", True),
            "coldest": _best(subset, "low", "low_at", False),
            "wettest_day": _best([d for d in subset if d["rain"]], "rain", None, True),
            "strongest_gust": _best(subset, "gust", "gust_at", True),
            "highest_pressure": _best(subset, "baro_hi", None, True),
            "lowest_pressure": _best(subset, "baro_lo", None, False),
            "highest_uv": _best(subset, "uv_max", None, True),
            "rain_total": round(sum(d["rain"] or 0 for d in subset), 3),
            "days": len(subset),
        }
    return out


# ---------------------------------------------------------------- CSV


CSV_COLUMNS = (
    ("temp", "temp_f"), ("temp_lo", "temp_low_f"), ("temp_hi", "temp_high_f"), ("dewpt", "dew_point_f"),
    ("humidity", "humidity_pct"), ("baro", "pressure_inhg"), ("wind", "wind_mph"), ("gust", "gust_mph"),
    ("dir", "wind_dir_deg"), ("rain", "rain_in"), ("rain_rate", "rain_rate_max_inh"), ("solar", "solar_wm2"), ("uv", "uv_index"),
)


def csv_lines(data: dict, zone: ZoneInfo):
    series = data["series"]
    used = [(k, h) for k, h in CSV_COLUMNS if any(v is not None for v in series[k])]
    yield "time_local,time_utc," + ",".join(h for _, h in used) + "\r\n"
    for i, ts in enumerate(data["t"]):
        local, utc = _local_text(ts, zone)
        cells = ["" if series[k][i] is None else f"{series[k][i]:g}" for k, _ in used]
        yield f"{local},{utc}," + ",".join(cells) + "\r\n"


def _local_text(ts: int, zone: ZoneInfo) -> tuple[str, str]:
    local = datetime.fromtimestamp(ts, zone).isoformat(timespec="seconds")
    utc = datetime.fromtimestamp(ts, ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ")
    return local, utc


MINUTE_CSV = (
    ("tempf", "temp_f"), ("dewptf", "dew_point_f"), ("humidity", "humidity_pct"), ("baromin", "pressure_inhg"),
    ("windspeedmph", "wind_mph"), ("windgustmph", "gust_mph"), ("winddir", "wind_dir_deg"),
    ("rain_delta_in", "rain_in"), ("solarradiation", "solar_wm2"), ("uv", "uv_index"),
)


def minute_csv_lines(conn: sqlite3.Connection, station: str, first: int, last: int, zone: ZoneInfo):
    """CSV of the raw readings, written row by row straight from the database cursor."""
    counts = conn.execute(
        "SELECT " + ", ".join(f"COUNT({col})" for col, _ in MINUTE_CSV)
        + " FROM readings WHERE station_id = ? AND ts >= ? AND ts < ?",
        (station, first, last),
    ).fetchone()
    used = [(col, head) for (col, head), n in zip(MINUTE_CSV, counts, strict=True) if n]
    yield "time_local,time_utc," + ",".join(h for _, h in used) + "\r\n"
    cols = ", ".join(c for c, _ in used)
    cursor = conn.execute(
        f"SELECT ts{', ' + cols if cols else ''} FROM readings WHERE station_id = ? AND ts >= ? AND ts < ? ORDER BY ts",
        (station, first, last),
    )
    for r in cursor:
        local, utc = _local_text(r["ts"], zone)
        cells = ["" if r[c] is None else f"{r[c]:g}" for c, _ in used]
        yield f"{local},{utc}," + ",".join(cells) + "\r\n"
