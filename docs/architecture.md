# Architecture

How the weather station service fits together, and why it is built the way it is. Day-to-day procedures are in [runbook.md](runbook.md); deployment is in [deployment.md](deployment.md).

## The flow

```
Ambient Weather console ─HTTP GET once a minute──▶ receiver (weather-station-proxy, :8090)
   (IoT VLAN, Wi-Fi)                                   │ 1. replies "success" at once
                                                       ├─▶ database worker ──▶ SQLite (data/weather.sqlite3)
                                                       └─▶ forwarding worker ──▶ Weather Underground (unchanged request)

Browser ──▶ Caddy (on the router) ──▶ web page (weather-station-web, :8091) ──▶ SQLite (read-only)

Monit (on the router) polls the receiver's /health URLs and sends the alert mail.
```

- The console's "Customized" upload server is set to the receiver instead of Weather Underground. The Ambient Weather Network upload is separate and untouched.
- Both containers listen only on the DiskStation's IoT-network address (`BIND_ADDR`). The network is segmented by VLAN: the main network can reach the IoT network, not the reverse, so the receiver and the web page both sit on the IoT side, and Caddy proxies the web page for the main network and for VPN clients (WireGuard on the router, using its DNS names).
- There is no login on the web page; it is reachable from the LAN and over the VPN only.
- Two containers are built from one repository (shared `common/`), so the receiver can be redeployed without touching the web page.

## The receiver

Source: `proxy/receiver/` (`app.py` HTTP, `service.py` queues and workers, `forward.py` WU client, `health.py` and `state.py` health checks).

**Acknowledge first.** The upload handler parses the query, replies `success` (the same body Weather Underground sends) and puts the reading on two in-memory queues. It never touches SQLite or the network, so a slow disk or an unreachable Weather Underground cannot make the console time out.

**Two independent workers**, each with its own FIFO queue:

- The **database worker** keeps one row per station and minute. The first upload in a minute inserts the row; later ones update it: wind gust and low battery keep the maximum, wind speed the mean, the rain since the previous reading is summed, and every other field takes the newest value (an earlier value stays when the new upload lacks it). `ts` follows the newest upload and `samples` counts them. A row is added to its hourly summary once, when its minute is over: when the station's next minute starts, or, for a station that went quiet, by a check the worker makes every 10 s while idle (`hourly_done` marks it). So the hourly summaries count minutes, exactly as `rebuild_hourly` does, and lag the newest minute by up to a minute. A temporary failure (database busy, locked, I/O error) is retried every 5 s for up to 5 minutes, counted from arrival. After that, or at once for an error that retrying cannot fix, the reading is appended to `data/fallback/db_failed.jsonl` for later replay, with the password masked.
- One **forwarding worker per station** sends the original request to Weather Underground byte for byte, including `dateutc=now`. Success is HTTP 200 with a body starting `success`. Failures are retried every 5 s with a 10 s attempt timeout; after 5 minutes the reading is dropped and logged. `/health/proxy/<id>` fails once a forward has been failing for `proxy_fail_after_s` (60 s), so Monit hears about an outage well before anything is dropped; the next success clears it. Idle workers stop after 10 minutes and restart on demand. Only one upload per station is queued for forwarding in each `wu_min_interval_s` (60 s): the first upload at least 60 s after the last one forwarded. With the console at 16 s that is every 64 s. The uploads in between are stored, not forwarded.

**Persistence of pending forwards.** A persister thread writes each pending forward to the `wu_queue` table, so a restart does not lose it; the row is deleted when the forward is delivered or dropped. On start, rows older than the retry window are dropped and logged (they would reach Weather Underground stamped "now", long after the reading), and newer ones keep timing their window from when they arrived.

**Shutdown.** The database queue is drained for up to 25 s (the container has a 40 s stop grace). If the worker is still busy, it finishes the reading it is writing, and whatever is left in the queue goes to the fallback file. Unsent forwards stay in `wu_queue`.

**Maintenance** (once a night after 2 AM New York time): write a snapshot with SQLite's backup API (`data/backups/weather-YYYYMMDD.sqlite3`, newest 7 kept), then clear the raw request text from readings older than 3 years. A failed run is retried hourly and shows on `/health/snapshot`.

**Health.** The workers update in-memory state that the `/health*` URLs report (see the runbook). Alerting is deliberately not built in: the receiver only reports, and Monit on the router decides when to mail. A database failure only shows after the 5-minute window has been used up, and a forwarding failure likewise, so a short blip does not alert.

**Stations.** Every upload carries a Weather Underground station ID. IDs are upper-cased on arrival, so `kexample1` and `KEXAMPLE1` are one station. An unknown ID auto-registers on first upload, up to `max_stations`, unless `allowed_stations` is set. A station listed in `WS_STATION_KEYS` (in `config/.env`) must send that key as `PASSWORD`, compared in constant time, or the upload gets 403 and is neither stored nor forwarded; refusals are logged at most once an hour per station. Station `TEST` (and anything in `local_only_stations`) is stored but never forwarded and never fails `/health`. A `dateutc` more than 10 minutes from arrival is ignored in favour of the arrival time (the forwarded request is still unmodified).

**Passwords.** The console's password is masked in stored text, logs and the fallback file (the key is matched in any case, percent-encoded or not). Forwarding errors report only the HTTP status and reply, or the exception's type, never the request line. The one place it is held is `wu_queue`, for forwards not yet delivered, because Weather Underground needs it. The web server's access log is off for the same reason.

## The database

SQLite in WAL mode, in a mounted volume (`data/`), UTC timestamps. The receiver writes; the web page opens it read-only. Code: `common/weather_common/db/`.

| Table | Purpose |
| --- | --- |
| `stations` | one row per station: id, display name, first and last seen |
| `readings` | one row per minute for live uploads (`samples` merged into it, `hourly_done` once it is in `hourly`), one per observation for imported history; all fields (including indoor and second-sensor values, stored but not shown), source tag (`live`, `wu-history`, `replay`), masked raw query, rain since the previous reading |
| `hourly` | one row per station and UTC hour: min, max, sum and count for each measure, vector-averaged wind direction, max gust, rain; the base for daily, monthly and long-range views |
| `backfill_days` | days already loaded from Weather Underground, so a run can resume |
| `wu_queue` | forwards still owed to Weather Underground |

- **Rain** is derived from the console's daily counter: the delta between readings, treating a drop as the midnight reset.
- **Duplicates.** `readings` has a unique index on `(station_id, ts, source)`; ingest ignores a duplicate and does not count it in `hourly`. This makes fallback replay and a re-sent upload harmless.
- **Migrations** (`db/migrations.py`) are an ordered list keyed on `PRAGMA user_version`. Each runs in its own transaction; if the database holds readings, a `premigrate-vN-*` snapshot is taken first. A database newer than the code is refused. Never edit a migration that has shipped; add a new one.
- **Size.** About 525,000 rows and 250 MB a year at one reading a minute. Readings are never purged; only the raw request text is cleared after 3 years.
- **Hourly rebuild** (`weather_common.cli rebuild-hourly`) recomputes the summaries one UTC day at a time, in short transactions, so it never blocks the receiver for long.

## Past data (backfill)

`common/weather_common/backfill.py` loads history from Weather Underground's personal weather station history API (about 5-minute observations, one request per day, newest first). Each day is stored in one transaction together with its rebuilt hourly rows, so a stopped run leaves nothing half-counted. It stops at the first live reading, never overwrites live data, honours the 1500-requests-a-day limit and pauses on rate limiting, and takes a lock so two runs cannot overlap.

## The web page

Source: `web/webapp/` (`app.py` routes, `queries.py` SQL and shaping, `static/` the single-page front end). It polls `/api/live` (the newest reading, today's ranges and the pressure trend) every 5 s and `/api/current` (adds the 30-day ranges and rain totals) every 60 s, and follows the device's light or dark setting. History is served at the resolution that fits the range (minute, 5-minute average, hourly, daily) and is coarsened automatically to at most 20,000 points; CSV export streams from the database. Imperial units, America/New_York display times, a station picker that remembers the last choice. A database error during a request is a 503, and `/health-web` reports whether the database is readable.

**Speed.** A background thread in the web container rebuilds, once a minute, the slow figures behind `/api/current` (30-day ranges, 3-day, weekly and monthly rain) and the daily summaries behind Records, so page loads find them ready and the database stays in the NAS's memory. Past daily summaries are kept in memory; after midnight only the new day is added, unless older data changed (a backfill), which rebuilds them all. The page links `style.css` and `app.js` with `?v=<content hash>` and those are cached for a year, so a deploy changes their address; the page itself and every reply of its own `/api/...` endpoints are never cached (the `/api/v1` replies carry short cache times). Replies over 1 KB are gzipped. On first load the page asks for the settings, the station list and the saved station's current conditions at the same time, and shows its loading message before any reply arrives.

## REST API and MCP

The web container also serves `/api/v1/...`, a versioned read-only REST API, and `/mcp`, an MCP endpoint (the official Python SDK, stateless Streamable HTTP, JSON replies) mounted as a route of the same app on the same port. Both go through `service.py`, as the page's endpoints do, so all three agree; `api_v1.py` only renames a few fields (`ts` to `observed_at`, `rain_daily` to `rain_today`), adds units, cache headers and one error shape, and `mcp_tools.py` wraps the same calls as tools with tighter size limits. Optional read-only keys (`WS_API_KEYS`) guard both; with none set they are open like the page. The page's own `/api/...` endpoints stay separate, so page changes never break a client. Details: [api.md](api.md).

## Code layout

```
common/weather_common/
  config.py       settings (TOML plus WS_DATA_DIR), every setting has a default
  parse.py        upload parsing, password masking, clock-skew guard
  derived.py      feels-like, compass point, pressure trend, local-day helpers
  db/             layout, connection, migrations, hourly, readings, forwards, maintenance, history
                  (weather_common.db re-exports everything)
  backfill.py     history importer       cli.py   maintenance commands
  testdata.py     synthetic TEST station logs.py   rotating log files
proxy/receiver/   the receiver
web/webapp/       the web page: app.py routes, service.py shared reads, queries.py SQL,
                  api_v1.py REST API, mcp_tools.py MCP tools, auth.py API keys, static/
scripts/          deploy, rollback, header check, UI check helpers
tests/            pytest; CI also runs ruff, mypy and a container smoke test
```

Every source file carries the GPLv3 header (`scripts/check_headers.py`, enforced by a test). CI (`.github/workflows/tests.yml`) runs lint, types and tests, then builds and starts both containers and sends a test upload.

## Deployment model

One clone on the DiskStation, deployed by scripts rather than a registry: pull `main`, build commit-tagged images while the old containers run, swap, wait for healthy, roll back on failure (`scripts/lib.sh`, `rollback.sh`). The containers run unprivileged as `WS_UID:WS_GID` with a read-only root filesystem and no capabilities. Config and secrets live outside the container (`config/`, mounted read-only into the receiver; the web container gets only `config.toml` and none of `.env`); data lives in `data/`. Every Python package is pinned with hashes in `requirements.txt`, a lock built from `requirements.in` (see its header), so a build installs exactly what CI tested. GitHub Actions are pinned by commit. Backups are the nightly snapshots plus Hyper Backup of `/docker` to a second DiskStation.

## Decisions and why

- **Forward unmodified.** Weather Underground sees exactly what the console sent, so the receiver can never corrupt or reorder a station's data there, and removing the receiver is a one-line change on the console.
- **Ack from memory, workers in the background.** The console must never wait on the disk or the internet; losing a forward is better than blocking a reading, and the database write has its own fallback file.
- **Time-boxed retries, then log and drop.** A forward delivered long after the fact would be filed at the wrong time by Weather Underground (`dateutc=now`), so late items are dropped instead of replayed. The database write, by contrast, goes to a file so no reading is thrown away.
- **Auto-register stations, with an optional allow-list and a cap.** Convenient for a home setup; `allowed_stations` locks it down if it ever becomes a concern.
- **No built-in email.** Monit already watches the rest of the network; the receiver exposes honest 200/503 health URLs and Monit does the alerting, including reminders and recovery mail.
- **SQLite and one writer.** The volume is small (hundreds of thousands of rows a year); one writer process with WAL and read-only readers needs no database server.
- **Hourly summary table.** Long-range charts and records read a few thousand rows instead of millions; the summaries can always be rebuilt from `readings`.
- **Two containers, one image source.** The web page can be redeployed or fail without touching ingestion.
- **Unprivileged containers, ownership fixed on every deploy.** Limits the damage of a bug; the cost is that `data/` must belong to the container user, which the deploy script enforces.
