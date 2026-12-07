# weather-station

A receiver, database and web page for an Ambient Weather WS2902 station, run in Docker on a Synology DiskStation.

The console's "Customized" upload is pointed at this service instead of Weather Underground. The receiver:

1. replies `success` to the console at once, as Weather Underground does;
2. stores every reading in SQLite, with hourly summaries for the history charts;
3. forwards the request unchanged to Weather Underground, on its own queue, so neither job waits for the other.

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

## Health checks

Each answers `200 ok`, or `503` with a one-line reason. Monit on OPNsense alerts on each separately.

| Path | Fails when |
| --- | --- |
| `/health/console/<station>` | no upload from that station for 5 minutes (`console_silence_s`) |
| `/health/proxy/<station>` | a forward to Weather Underground used up its 5-minute retry window |
| `/health/db` | a database write used up its retry window |
| `/health` | any of the above, as JSON; stations listed in `local_only_stations` never fail it |
| `/healthz` | the receiver process is not running |
| `/health-web` (web page, port 8091) | the web page process is not running |

## Development

```
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
```

## Deploying

See [docs/deployment.md](docs/deployment.md).

## License

GPL-3.0-only. See [LICENSE](LICENSE); every source file carries a short notice, which `scripts/check_headers.py` checks. Third-party components are listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

Contributions are accepted under the same license. Keep the copyright and license notices in files you change or copy. The license lets you use and modify this software privately; if you give copies to others, you must offer them the corresponding source under the same terms.
