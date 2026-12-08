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

"""Load past readings from Weather Underground's personal weather station history API.

    docker exec weather-station-proxy python -m weather_common.backfill probe --station ID --date 2025-06-01
    docker exec -d weather-station-proxy python -m weather_common.backfill run --station ID
    docker exec weather-station-proxy python -m weather_common.backfill status --station ID

Days are fetched newest first, one request per day (about 5 minute observations), and each
day is stored in one transaction, so a run can be stopped and started again. The service
allows 30 requests a minute and 1500 a day, so ten years takes a few days of runs. Readings
are tagged source 'wu-history' and stop at the first live reading, so history never
overwrites what the receiver stored. The key comes from WU_API_KEY in config/.env.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from datetime import time as dtime
from typing import Any
from zoneinfo import ZoneInfo

from . import db
from .config import load_config
from .logs import setup_logging

log = logging.getLogger(__name__)

SOURCE = "wu-history"
API_BASE = "https://api.weather.com"
HISTORY_PATH = "/v2/pws/history/all"


@dataclass
class DayResult:
    status: str  # ok | empty | rate_limited | auth | error
    observations: list[dict] = field(default_factory=list)
    message: str = ""
    retry_after: float | None = None


class WuClient:
    """Fetches one local day of observations. The API key is never logged."""

    def __init__(self, api_key: str, base_url: str = API_BASE, timeout: float = 30.0) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def url(self, station: str, day: date, mask: bool = False) -> str:
        query = {
            "stationId": station,
            "format": "json",
            "units": "e",
            "numericPrecision": "decimal",
            "date": day.strftime("%Y%m%d"),
            "apiKey": "***" if mask else self.api_key,
        }
        return f"{self.base_url}{HISTORY_PATH}?{urllib.parse.urlencode(query, safe='*')}"

    def fetch_day(self, station: str, day: date) -> DayResult:
        try:
            with urllib.request.urlopen(self.url(station, day), timeout=self.timeout) as reply:
                status, body = reply.status, reply.read()
        except urllib.error.HTTPError as exc:
            status, body = exc.code, exc.read()
            if status in (401, 403):
                return DayResult("auth", message=f"HTTP {status}: the key was refused")
            if status == 429:
                after = exc.headers.get("Retry-After")
                return DayResult("rate_limited", message="HTTP 429", retry_after=float(after) if after and after.isdigit() else None)
            if status == 204:
                return DayResult("empty")
            return DayResult("error", message=f"HTTP {status}")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return DayResult("error", message=f"network: {exc}")
        if status == 204 or not body.strip():
            return DayResult("empty")
        try:
            data = json.loads(body)
        except ValueError:
            return DayResult("error", message="reply was not JSON")
        if isinstance(data, dict) and data.get("errors"):
            return DayResult("error", message=f"service error: {str(data['errors'])[:200]}")
        observations = data.get("observations") if isinstance(data, dict) else None
        return DayResult("ok" if observations else "empty", observations or [])


def day_span(zone: ZoneInfo, day: date) -> tuple[int, int]:
    first = int(datetime.combine(day, dtime.min, tzinfo=zone).timestamp())
    last = int(datetime.combine(day + timedelta(days=1), dtime.min, tzinfo=zone).timestamp())
    return first, last


def _num(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def observation_values(obs: dict) -> tuple[int, dict[str, float | None], float | None] | None:
    """One API observation as (ts, readings columns, daily rain so far); None if unusable."""
    epoch = _num(obs.get("epoch"))
    if epoch is None or obs.get("qcStatus") == -1:
        return None
    if epoch > 1e11:  # some old records hold milliseconds
        epoch /= 1000
    imp = obs.get("imperial") or {}
    high, low = _num(imp.get("pressureMax")), _num(imp.get("pressureMin"))
    baro = (high + low) / 2 if high is not None and low is not None else high if high is not None else low
    humidity = _num(obs.get("humidityAvg"))
    values = {
        "tempf": _num(imp.get("tempAvg")),
        "humidity": humidity,
        "dewptf": _num(imp.get("dewptAvg")),
        "windchillf": _num(imp.get("windchillAvg")),
        "winddir": _num(obs.get("winddirAvg")),
        "windspeedmph": _num(imp.get("windspeedAvg")),
        "windgustmph": _num(imp.get("windgustHigh")),
        "rainin": _num(imp.get("precipRate")),
        "dailyrainin": _num(imp.get("precipTotal")),
        "solarradiation": _num(obs.get("solarRadiationHigh")),
        "uv": _num(obs.get("uvHigh")),
        "baromin": None if baro is None else round(baro, 3),
    }
    return int(epoch), values, values["dailyrainin"]


def day_rows(observations: list[dict], first: int, last: int, cutoff: int | None) -> list:
    """Readings for one local day: inside the day, before the first live reading, one per
    timestamp, in order, with rain from the daily total (which restarts at midnight)."""
    parsed: dict[int, dict] = {}
    for obs in observations:
        item = observation_values(obs)
        if item and first <= item[0] < last and (cutoff is None or item[0] < cutoff):
            parsed[item[0]] = item[1]
    rows, previous = [], 0.0
    for ts in sorted(parsed):
        values = parsed[ts]
        daily = values["dailyrainin"]
        delta = db.rain_delta(previous, daily)
        if daily is not None:
            previous = daily
        rows.append((ts, values, delta))
    return rows


def run(
    conn,
    client,
    station: str,
    zone: ZoneInfo,
    newest: date,
    oldest: date,
    delay: float = 2.5,
    max_requests: int = 1400,
    stop_after_empty: int = 120,
    max_waits: int = 3,
    sleep: Callable[[float], None] = time.sleep,
) -> dict:
    """Load days from `newest` back to `oldest`. Returns a summary; see its 'stopped'."""
    done = db.backfill_days(conn, station, SOURCE)
    cutoff = db.first_live_ts(conn, station)
    summary: dict[str, Any] = {"requests": 0, "loaded": 0, "empty": 0, "skipped": 0, "readings": 0, "failed": [], "stopped": "finished"}
    empty_run, waits, day = 0, 0, newest
    while day >= oldest:
        key = day.isoformat()
        first, last = day_span(zone, day)
        if key in done:
            summary["skipped"] += 1
            empty_run = empty_run + 1 if done[key] == "empty" else 0
            day -= timedelta(days=1)
            continue
        if cutoff is not None and first >= cutoff:
            day -= timedelta(days=1)  # entirely covered by live readings
            continue
        if summary["requests"] >= max_requests:
            summary["stopped"] = "request limit for this run reached; run again later"
            break
        if empty_run >= stop_after_empty:
            summary["stopped"] = f"{stop_after_empty} empty days in a row; the station probably did not exist earlier"
            break
        if summary["requests"]:
            sleep(delay)
        summary["requests"] += 1
        result = client.fetch_day(station, day)
        if result.status == "auth":
            summary["stopped"] = result.message
            break
        if result.status == "rate_limited":
            waits += 1
            if waits > max_waits:
                summary["stopped"] = "rate limit still in force; run again later (the daily limit is 1500 requests)"
                break
            pause = result.retry_after or min(900 * 2 ** (waits - 1), 3600)
            log.warning("rate limited; waiting %d s (%d of %d)", pause, waits, max_waits)
            sleep(pause)
            continue  # same day again
        waits = 0
        if result.status == "error":
            log.warning("%s: %s", key, result.message)
            summary["failed"].append(key)
            if len(summary["failed"]) >= 10:
                summary["stopped"] = "too many failed days; check the log and run again"
                break
            day -= timedelta(days=1)
            continue
        rows = day_rows(result.observations, first, last, cutoff) if result.status == "ok" else []
        if not rows and day >= newest - timedelta(days=1):
            day -= timedelta(days=1)  # the service may not have the latest days yet; ask again next time
            continue
        db.replace_history_day(conn, station, key, first, last, rows, SOURCE)
        if rows:
            summary["loaded"] += 1
            summary["readings"] += len(rows)
            empty_run = 0
            log.info("%s: %d readings", key, len(rows))
        else:
            summary["empty"] += 1
            empty_run += 1
        day -= timedelta(days=1)
    return summary


def _resolve_station(conn, requested: str | None, local_only: tuple[str, ...]) -> str:
    if requested:
        return requested
    rows = [r["id"] for r in conn.execute("SELECT id FROM stations ORDER BY id") if r["id"] not in local_only]
    if len(rows) != 1:
        raise SystemExit("give --station (the Weather Underground station ID)")
    return rows[0]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="weather_common.backfill", description=__doc__.split("\n\n")[0])
    parser.add_argument("--config")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, text in (("run", "load past days"), ("status", "show what has been loaded"), ("probe", "fetch one day and show what came back")):
        p = sub.add_parser(name, help=text)
        p.add_argument("--station", help="station ID (default: the only real station)")
    run_p = sub.choices["run"]
    run_p.add_argument("--years", type=float, default=10.0, help="how far back to go (default 10)")
    run_p.add_argument("--since", help="oldest day to load, YYYY-MM-DD (overrides --years)")
    run_p.add_argument("--delay", type=float, default=2.5, help="seconds between requests (limit is 30 a minute)")
    run_p.add_argument("--max-requests", type=int, default=1400, help="stop after this many requests (limit is 1500 a day)")
    run_p.add_argument("--retry-empty", action="store_true", help="fetch days earlier recorded as empty again")
    sub.choices["probe"].add_argument("--date", required=True, help="YYYY-MM-DD")
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    setup_logging("backfill", cfg.log_dir)  # data/logs/backfill.log, since a detached run has no terminal
    zone = ZoneInfo(cfg.timezone)
    conn = db.connect(cfg.db_path)
    db.init_db(conn, cfg.backup_dir)
    station = _resolve_station(conn, args.station, cfg.local_only_stations)

    if args.command == "status":
        rows = conn.execute(
            "SELECT status, COUNT(*) n, SUM(rows) r, MIN(day) a, MAX(day) b FROM backfill_days "
            "WHERE station_id = ? AND source = ? GROUP BY status",
            (station, SOURCE),
        ).fetchall()
        for r in rows:
            print(f"{r['status']}: {r['n']} days, {r['r'] or 0} readings, {r['a']} to {r['b']}")
        print(f"first live reading: {db.first_live_ts(conn, station)}")
        return 0

    key = os.environ.get("WU_API_KEY", "").strip()
    if not key:
        raise SystemExit("WU_API_KEY is not set in config/.env")
    client = WuClient(key)

    if args.command == "probe":
        day = date.fromisoformat(args.date)
        result = client.fetch_day(station, day)
        print(f"GET {client.url(station, day, mask=True)}")
        print(f"result: {result.status} {result.message}; {len(result.observations)} observations")
        if result.observations:
            first, last = day_span(zone, day)
            print("first observation:", json.dumps(result.observations[0], indent=1))
            rows = day_rows(result.observations, first, last, None)
            print(f"usable readings: {len(rows)}; first mapped: {rows[0] if rows else None}")
        return 0

    lock = open(cfg.data_dir / "backfill.lock", "w")  # held until this process exits
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit("another backfill is already running (data/backfill.lock is held)") from None

    today = datetime.now(zone).date()
    oldest = date.fromisoformat(args.since) if args.since else today - timedelta(days=round(args.years * 365.25))
    if args.retry_empty:
        with conn:
            conn.execute("DELETE FROM backfill_days WHERE station_id = ? AND source = ? AND status = 'empty'", (station, SOURCE))
    log.info("backfill starting for %s, back to %s", station, oldest)
    summary = run(conn, client, station, zone, today - timedelta(days=1), oldest, args.delay, args.max_requests)
    log.info("backfill finished (%s): %s", "complete" if summary["stopped"] == "finished" else "stopped early", json.dumps(summary))
    print(json.dumps(summary, indent=1))
    return 0 if summary["stopped"] == "finished" else 2


if __name__ == "__main__":
    raise SystemExit(main())
