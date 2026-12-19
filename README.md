# weather-station

A receiver, database and web page for an Ambient Weather station, run in Docker on a Synology DiskStation.

The console's "Customized" upload is pointed at this service instead of Weather Underground. The receiver:

1. replies `success` to the console at once, as Weather Underground does;
2. stores the readings in SQLite, one row per minute (uploads within a minute are merged into it), with hourly summaries for the history charts;
3. forwards the request unchanged to Weather Underground, on its own queue, so neither job waits for the other. At most one upload a minute is forwarded, so the console can upload every 16 s (how often its outdoor sensors report) without Weather Underground seeing more than it did before.

The Ambient Weather Network upload is separate and is not touched.

## Layout

```
docker-compose.yml     two containers, both built from the repo root
scripts/               deploy_proxy.sh, deploy_web.sh, deploy_all.sh (run on the DiskStation)
common/weather_common  shared code: config, parsing, database schema
proxy/                 the receiver (weather-station-proxy, port 8090)
web/                   the web page (weather-station-web, port 8091)
config.example/        placeholder config.toml and .env, committed
config/                real config.toml and .env, not committed
data/                  database, backups, logs, not committed
tests/
```

## Web page

`http://<nas>:8091/` (or behind a reverse proxy such as Caddy, e.g. `weather.example.lan`). Three views:

- **Now**: one compact panel of six cells: temperature with feels like and today's high and low; humidity and dew point; wind compass with the speed in its centre, gust and today's tops with the time each was reached; rain (today, rate, and the last 3 days, 7 days and 30 days, which match the History rain charts); pressure and 3 hour trend; UV and solar. The same order (temperature, wind, rain, pressure, sun) runs through History and Records. Each reading has a thin bar with a marker for now and an outline for today's range; hovering a bar shows its scale. The newest reading refreshes every 5 seconds; the 30-day ranges and rain totals every minute. Indoor and second-sensor readings are stored but never shown.
- **History**: one stack of narrow charts on a shared time axis, with one cursor that shows every reading at the same moment, for 24 h, 3 d, 5 d, 7 d, 14 d, 1 month, 3 months, 6 months, 1 year, 2 years, all, or a custom date range, with a CSV download of the same range. The rain chart shows the running total and the rain rate on its own scale. Up to 3 days shows one point per minute, up to 7 days 5 minute averages, up to 45 days hourly summaries, beyond that daily summaries.
- **Records**: one table of the hottest, coldest, wettest day, strongest gust, pressure and UV extremes for this week, this month, this year and all time, with the date under each value, and a daily table by month with every day and column (the first column stays put when the table scrolls sideways on a phone).

The page follows the device's light or dark setting, shows imperial units and America/New_York times, and remembers the chosen station in the browser. `hide_test_station = true` in `config.toml` hides the TEST station.

### Screenshots

Taken from the synthetic TEST station (see below) with `node scripts/readme_shots.js` while `scripts/ui_serve.py` runs.

Desktop, Now:

<p>
  <img src="docs/images/desktop-light.png" alt="Now view on a desktop browser, light mode" width="49%">
  <img src="docs/images/desktop-dark.png" alt="Now view on a desktop browser, dark mode" width="49%">
</p>

iPad, Now:

<p>
  <img src="docs/images/ipad-light.png" alt="Now view on an iPad, light mode" width="49%">
  <img src="docs/images/ipad-dark.png" alt="Now view on an iPad, dark mode" width="49%">
</p>

iPhone, Now:

<p>
  <img src="docs/images/iphone-light.png" alt="Now view on an iPhone, light mode" width="32%">
  <img src="docs/images/iphone-dark.png" alt="Now view on an iPhone, dark mode" width="32%">
</p>

Desktop, History (last month) and Records:

<p>
  <img src="docs/images/desktop-history-light.png" alt="History view, last month, light mode" width="49%">
  <img src="docs/images/desktop-history-dark.png" alt="History view, last month, dark mode" width="49%">
</p>
<p>
  <img src="docs/images/desktop-records-light.png" alt="Records view, light mode" width="49%">
  <img src="docs/images/desktop-records-dark.png" alt="Records view, dark mode" width="49%">
</p>

## API and MCP

The web container also serves a read-only, versioned REST API at `/api/v1/` (stations, a compact widget reply, current conditions, history, daily summaries, records) and an MCP endpoint at `/mcp`, so Claude Code or Claude Desktop on the LAN or VPN can answer questions about current and past weather. Both are open like the page unless read-only keys are set in `WS_API_KEYS`. See [docs/api.md](docs/api.md).

## TEST station

`python -m weather_common.testdata` creates synthetic data for the station `TEST`, which is never forwarded to Weather Underground and never fails a health check:

```
sudo docker exec weather-station-proxy python -m weather_common.testdata generate --replace   # about 2 years
sudo docker exec -d weather-station-proxy python -m weather_common.testdata live               # one reading a minute
sudo docker exec weather-station-proxy python -m weather_common.testdata delete                # remove all TEST data
```

Add `--db /path/to/copy.sqlite3` (before the command) to work on a separate database. A few dates hold edge cases: a six hour gap, a heat spike, a cold plunge, a 78 mph gust, 4.2 inches of rain in two hours, and a day with no UV or solar readings.

## Loading past data

Past readings come from Weather Underground's history API, using `WU_API_KEY` from `config/.env`. The service allows 30 requests a minute and 1500 a day, and one request returns one day (about 5 minute observations), so ten years takes a few days of runs. A run can be stopped and started again; each day is stored in one transaction. History stops at the first reading the receiver stored itself and never overwrites it.

```
sudo docker exec weather-station-proxy python -m weather_common.backfill probe --station <ID> --date 2025-06-01
sudo docker exec -d weather-station-proxy python -m weather_common.backfill run --station <ID>
sudo docker exec weather-station-proxy python -m weather_common.backfill status --station <ID>
```

`run` started with `-d` has no terminal, so follow it in `data/logs/backfill.log` (`tail -f data/logs/backfill.log` in the clone; the last line says why it stopped), with the `status` command, or with `sudo docker top weather-station-proxy`, which lists the process while it is running. `probe` fetches one day and prints what came back (the key is masked) without storing anything. `run` goes newest to oldest, stops after 1400 requests or when the service keeps answering 429, and exits with status 2 in that case; run it again the next day. Rows are tagged `wu-history`. Values are 5 minute averages, so daily highs and lows from this period are slightly smoother than from live readings. Weekly, monthly, yearly and total rain are not in the history data and stay empty for these rows; daily rain is.

## Health checks

Each answers `200 ok`, or `503` with a one-line reason. Monit on OPNsense alerts on each separately.

| Path | Fails when |
| --- | --- |
| `/health/console/<station>` | no upload from that station for 5 minutes (`console_silence_s`) |
| `/health/proxy/<station>` | a forward to Weather Underground used up its 5-minute retry window |
| `/health/db` | a database write used up its retry window |
| `/health` | any of the above, as JSON; stations listed in `local_only_stations` never fail it |
| `/health-proxy` (receiver, port 8090) | the receiver process is not running; Docker and the deploy scripts use it |
| `/health-web` (web page, port 8091) | the web page process is not running |

## Development

```
python3 -m venv .venv && .venv/bin/pip install --require-hashes -r requirements-dev.txt
.venv/bin/python -m pytest
```

To look at the page at phone, iPad and desktop sizes (needs Node and Playwright): `python scripts/ui_serve.py &` then `node scripts/ui_check.js`. Screenshots go to `/tmp/ws-ui-shots`. `node scripts/readme_shots.js` retakes the README screenshots in `docs/images`; compress them afterwards (for example `pngquant --ext .png --force docs/images/*.png`).

## Deploying

See [docs/deployment.md](docs/deployment.md).

## License

GPL-3.0-only. See [LICENSE](LICENSE); every source file carries a short notice, which `scripts/check_headers.py` checks. Third-party components are listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

Contributions are accepted under the same license. Keep the copyright and license notices in files you change or copy. The license lets you use and modify this software privately; if you give copies to others, you must offer them the corresponding source under the same terms.
