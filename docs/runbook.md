# Runbook

Procedures for running the weather station service day to day. Everything is run on the DiskStation, from the clone at `/volume1/docker/weather-station`, as your normal user with `sudo` where shown. First-time setup is in [deployment.md](deployment.md); how the pieces fit together is in [architecture.md](architecture.md).

## At a glance

| Thing | Where |
| --- | --- |
| Receiver (console uploads here) | `weather-station-proxy`, port 8090 on `BIND_ADDR` |
| Web page | `weather-station-web`, port 8091 on `BIND_ADDR` |
| Settings | `config/config.toml` (read-only in the containers) |
| Secrets and container user | `config/.env` |
| Database, logs, backups, fallback file | `data/` |
| Logs | `data/logs/receiver.log`, `web.log`, `backfill.log`; also `sudo docker logs weather-station-proxy` |

Quick status:

```
sudo docker ps --filter name=weather-station
curl -s http://<BIND_ADDR>:8090/health | python3 -m json.tool
tail -20 data/logs/receiver.log
```

## Deploying

```
cd /volume1/docker/weather-station
sudo ./scripts/deploy_all.sh        # or deploy_proxy.sh / deploy_web.sh
sleep 70; sudo docker logs --tail 15 weather-station-proxy
```

The image is built first while the old containers keep running; then the old one is stopped, `data/` is given to the container user, and the new one starts. Downtime is the swap only, a few seconds, so at most one reading (the console uploads once a minute) is missed. If the new container is not healthy within 90 seconds the previous image is put back automatically.

**The first deploy after a change to the deploy scripts runs the old scripts.** Bash has already loaded `deploy_*.sh` and `lib.sh` when `git pull` replaces them, so that one run follows the old logic against the new files. This caused the 8 December 2026 outage (the new compose file started the containers as uid 1000, which owns nothing in `data/`). When a release changes `scripts/`, deploy twice: the second run uses the new scripts. Check afterwards:

```
sudo docker exec weather-station-proxy id          # must show your uid, not 1000
ls -ln data | head
```

## Rolling back

```
sudo ./scripts/rollback.sh                  # both services back to the previous good deploy
sudo ./scripts/rollback.sh 1a2b3c4          # both to the image built from that commit
sudo ./scripts/rollback.sh --only proxy
```

This swaps images only; the clone stays on the newer commit, so the next deploy builds `main` again. The last 5 images are kept (`sudo docker images weather-station-proxy`). If the release included a **database migration**, an older receiver will refuse to start ("database schema N is newer than this code"); restore the pre-migration snapshot first (next section).

## Console upload interval

The console's outdoor sensors report every 16 s, so that is the useful upload interval. The receiver stores one row per minute and forwards at most one upload a minute to Weather Underground, whatever the interval.

1. Deploy the release that has `wu_min_interval_s` first. Shortening the interval on an older release would forward every upload to Weather Underground.
2. In the awnet app: Weather Server, Customized, set the upload interval to 16 seconds and save.
3. Check: the page's "Updated" time moves every 16 s or so, and the station's Weather Underground page still updates about once a minute. To see the minute rows:

   ```
   sudo docker exec weather-station-proxy python -c "from weather_common import db; c = db.connect('/data/weather.sqlite3', read_only=True); print(*[tuple(r) for r in c.execute(\"SELECT datetime(ts, 'unixepoch'), samples FROM readings WHERE source = 'live' ORDER BY ts DESC LIMIT 5\")], sep='\n')"
   ```

   One row a minute, `samples` about 4.

To go back, set the interval to 60 seconds; nothing else changes.

## Restoring the database from a snapshot

Snapshots: `data/backups/weather-YYYYMMDD.sqlite3` (nightly after 2 AM New York time, newest 7 kept) and `data/backups/premigrate-vN-*.sqlite3` (taken before a migration, never pruned). Hyper Backup also copies `/docker` to the second DiskStation at 3:00 AM.

```
cd /volume1/docker/weather-station
sudo docker stop weather-station-proxy weather-station-web
cp data/weather.sqlite3 data/weather.sqlite3.broken        # keep the damaged file for later
cp data/backups/weather-20261207.sqlite3 data/weather.sqlite3   # the snapshot you chose
rm -f data/weather.sqlite3-wal data/weather.sqlite3-shm
sudo chown -R "$(id -u):$(id -g)" data
sudo docker start weather-station-proxy weather-station-web
```

Readings between the snapshot and now are lost from the local database (Weather Underground and Ambient still have them). The backfill can re-load whole past days from Weather Underground (see below). If the snapshot is older than the current schema, the receiver migrates it again at start.

## Fallback file: readings that could not be stored

If the database cannot be written for more than 5 minutes (or a reading can never be stored), readings go to `data/fallback/db_failed.jsonl` and the receiver logs `saving it to the fallback file`. After the cause is fixed:

```
sudo docker exec weather-station-proxy python -m weather_common.cli replay-fallback
sudo docker exec weather-station-proxy python -m weather_common.cli rebuild-hourly   # only if summaries look wrong
```

Replay is safe to repeat (stored readings are skipped). Unreadable lines are set aside in `db_failed.jsonl.unreadable-<time>`. If the log says `fallback file write failed; this reading is lost`, the data folder was not writable and nothing was kept: see the ownership section.

## Loading past data (backfill)

Needs `WU_API_KEY` in `config/.env`. Fully described in the README; the short form:

```
sudo docker exec weather-station-proxy python -m weather_common.backfill status --station <ID>
sudo docker exec -d weather-station-proxy python -m weather_common.backfill run --station <ID>
tail -f data/logs/backfill.log
```

A run is resumable (days are stored one at a time) and a lock file stops two runs overlapping. Weather Underground allows about 1500 requests a day, so a long history takes several runs on several days. It only loads days before the first live reading, so it cannot fill a gap inside the live period.

## Health URLs and Monit

All answer 200 (`ok`) or 503 with a one-line reason.

| URL | Fails when | First thing to check |
| --- | --- | --- |
| `/health-proxy` | the receiver process is down | `docker ps`, `docker logs` |
| `/health/console/<ID>` | no upload from that station for 5 minutes | the console and its Wi-Fi; is the console still pointed at the receiver? |
| `/health/proxy/<ID>` | forwarding to Weather Underground failed for a reading's whole 5-minute window | WU status, DNS and internet from the NAS; readings are still stored |
| `/health/db` | database writes failed for 5 minutes | `docker logs`, disk space, ownership of `data/` |
| `/health/snapshot` | last snapshot attempt failed or the newest is older than 36 h | log line `nightly maintenance failed`; free space in `data/backups` |
| `/health` | any of the above (JSON, one entry per station) | read the `detail` fields |
| `/health-web` (web container) | the web page cannot read the database | the same as `/health/db` |

The `TEST` station is never forwarded and never fails `/health`. Monit sends mail on failure and on recovery; a forwarding failure does not lose readings, a database failure can.

## Ownership and permission problems

The containers run as `WS_UID:WS_GID` with a read-only root filesystem, no capabilities and `no-new-privileges`. `data/` must belong to that user. Symptoms of a mismatch: `attempt to write a readonly database`, `Permission denied: '/data/...'`, an empty `receiver.log`, readings missing while WU still updates.

```
id                                                                   # your uid and gid
sudo docker inspect weather-station-proxy --format '{{.Config.User}}'
sudo docker exec weather-station-proxy id
ls -ln data data/weather.sqlite3*
```

The user comes from `WS_UID` and `WS_GID` in `config/.env`, else from the user who ran `sudo`. On a Synology the first user created is usually uid 1026 in group 100 (`users`); check yours with `id` and set them explicitly in `config/.env`, which is the safest. To repair:

```
printf 'WS_UID=%s\nWS_GID=%s\n' "$(id -u)" "$(id -g)" >> config/.env   # only if not already there
sudo ./scripts/deploy_all.sh                           # recreates the containers as that user and fixes data/
```

Do not run the receiver as root as a workaround: with all capabilities dropped, root cannot write files owned by another user.

## Settings you can change

Edit `config/config.toml` (all optional, the defaults are shown in `config.example/config.toml`), then `sudo docker restart weather-station-proxy weather-station-web`. A setting that cannot work (a zero retry interval, `snapshots_to_keep = 0`, an unknown time zone, a station list written as a single string) stops the container at start with a message naming it, so check `docker logs` if a container will not come up after an edit.

| Setting | Meaning |
| --- | --- |
| `allowed_stations` | empty accepts any station ID; list IDs to refuse all others (HTTP 403) |
| `wu_scheme`, `wu_port` | how uploads are forwarded to Weather Underground (`http`; port 0 means 80 for http, 443 for https, and the other scheme's port is corrected) |
| `max_stations` | most stations that will auto-register (10) |
| `max_clock_skew_s` | a `dateutc` further than this from arrival is replaced by the arrival time (600 s) |
| `retry_window_s`, `retry_interval_s`, `attempt_timeout_s` | retry window for database writes and forwards (300 s, 5 s, 10 s) |
| `console_silence_s` | how long before `/health/console` fails (300 s) |
| `proxy_fail_after_s` | how long a forward may keep failing before `/health/proxy` fails (60 s); it is still retried for the whole retry window |
| `snapshot_after_hour`, `snapshots_to_keep`, `snapshot_max_age_h` | nightly snapshot timing, retention and alert age |
| `wu_min_interval_s` | at most one upload per station is forwarded to Weather Underground in this many seconds (60); 0 forwards every upload |
| `wu_idle_timeout_s` | an idle forwarding worker stops after this long (600 s) |
| `max_history_points`, `max_export_points` | size limits on history and CSV responses (20000, 250000) |
| `local_only_stations`, `hide_test_station` | stations never forwarded (`TEST`), and whether the page hides them |
| `mcp_allowed_hosts` | Host header values `/mcp` accepts (empty: any); see [api.md](api.md) |

`BIND_ADDR`, `WS_UID`, `WS_GID`, `WS_STATION_KEYS`, `WS_API_KEYS` (read-only keys for `/api/v1` and `/mcp`) and the backfill API keys live in `config/.env`; changing them needs a redeploy (`sudo ./scripts/deploy_all.sh`) rather than a restart.

## Test data

`weather_common.testdata` creates a synthetic `TEST` station for trying out the web page, and deletes it again; see the README.
