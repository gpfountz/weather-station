# Deploying on the DiskStation

Everything runs from one clone at `/volume1/docker/weather-station`. Deploying is: SSH in, change to that folder, run a script (it re-runs itself through `sudo`, which asks for your password).

## First time

1. **Make a read-only deploy key** on the DiskStation, as the user you SSH in with:

   ```
   ssh-keygen -t ed25519 -N "" -C "weather-station deploy key" -f ~/.ssh/weather-station-deploy
   cat ~/.ssh/weather-station-deploy.pub
   ```

2. **Add it to GitHub:** the repo's Settings, then Deploy keys, then Add deploy key. Paste the public key and leave "Allow write access" unticked.

3. **Tell SSH to use it** for this repo, by adding this to `~/.ssh/config`:

   ```
   Host github-weather-station
     HostName github.com
     User git
     IdentityFile ~/.ssh/weather-station-deploy
     IdentitiesOnly yes
   ```

4. **Clone:**

   ```
   sudo mkdir -p /volume1/docker/weather-station && sudo chown "$USER" /volume1/docker/weather-station
   git clone git@github-weather-station:gpfountz/weather-station.git /volume1/docker/weather-station
   ```

5. **Create the config** (these two folders are not in git, so pulls never touch them):

   ```
   cd /volume1/docker/weather-station
   mkdir -p config data
   cp config.example/config.toml config/config.toml
   cp config.example/.env.example config/.env
   ```

   Edit `config/.env` and set `BIND_ADDR` to the DiskStation's IoT-network (LAN2) address.

6. **Deploy:** `./scripts/deploy_all.sh`

## Every time

```
cd /volume1/docker/weather-station
./scripts/deploy_proxy.sh   # the receiver only
./scripts/deploy_web.sh     # the web page only
./scripts/deploy_all.sh     # both, pulling once
```

Each script needs root: started without it, it re-runs itself through `sudo`, which prompts for your password (starting it with `sudo` yourself also works). It then checks it is running on the host named `diskstation` (DSM's default name; for another name run it as `sudo WS_EXPECTED_HOSTNAME=yourname ./scripts/deploy_all.sh`) with DSM's `/etc/synoinfo.conf`, pulls `main` using your deploy key (git runs as the user who ran `sudo`), and builds the image tagged with the short commit **while the running container keeps running**. Only then does it swap: stop the old container, give `data/` to the container user, start the new one, and wait for Docker to report it healthy (the receiver must also report its database healthy on `/health/db`). If that fails, the previously deployed image is put back and the script exits with an error. A failed build leaves the running container alone. The last line shows the version and build (short commit) each deployed container is running, read from inside the container, for example `[deploy] versions: web 0.2.5 (abc1234), proxy 0.2.5 (abc1234)`; `deploy_web.sh` and `deploy_proxy.sh` show only their own service, and a rollback ends with the same line. The swap takes a few seconds, so with one upload a minute at most one reading is missed.

### No "stopped unexpectedly" notices

Container Manager emails "Container ... stopped unexpectedly" whenever a container stops without DSM asking for it, even after a clean, graceful `docker stop`. So the deploy and rollback scripts stop the old container through DSM's own API (`/usr/syno/bin/synowebapi --exec api=SYNO.Docker.Container version=1 method=stop`), the same approach as the financial dashboard. Docker still sends SIGTERM and allows the `stop_grace_period` (40 s for the receiver, so its queues drain), and the script waits for the container to stop before the new one starts. If DSM does not confirm the stop, the script logs a warning and stops the container with `docker compose stop` instead, so the deploy still goes ahead; Container Manager may send its notice for that run. A container that crashes, or a new one that fails its health check and is replaced by the rollback, can still produce a notice: those are real failures.

The last 5 images per service are kept (`weather-station-proxy:<commit>`); `.deployed/<service>.history` lists the ones that ran healthy, newest last.

### Containers run unprivileged

The containers run as a normal user with a read-only root filesystem, no Linux capabilities and `no-new-privileges`. The user is `WS_UID:WS_GID` from `config/.env` if set, otherwise the user who ran `sudo` (check yours with `id`). Every deploy gives `data/` to that user (`chown -R`, after the old container has stopped and before the new one starts), because the old containers ran as root and left root-owned files behind.

## Rolling back

```
./scripts/rollback.sh                  # both services go back to their previous good deploy
./scripts/rollback.sh 1a2b3c4          # both go to the image built from that commit
./scripts/rollback.sh --only proxy     # one service
```

This swaps images only; the clone stays where it is, so the next deploy script run builds `main` again. If a release changed the database schema, read "Schema changes and rolling back" below first.

The scripts refuse to run if the clone is not on `main` or has local changes. They never run `git clean`.

## Maintenance commands

Run inside the receiver container:

```
sudo docker exec weather-station-proxy python -m weather_common.cli rebuild-hourly
sudo docker exec weather-station-proxy python -m weather_common.cli replay-fallback
sudo docker exec weather-station-proxy python -m weather_common.cli snapshot
```

`replay-fallback` stores readings that could not be written during a database failure (`data/fallback/db_failed.jsonl`).

## Schema changes and rolling back

The database records its schema version (`PRAGMA user_version`). When a release needs a newer schema, the receiver upgrades the database at startup, each step in its own transaction. If the database holds readings, it first writes `data/backups/premigrate-vN-<time>.sqlite3` (these are not pruned automatically).

A rollback that crosses a migration is not just an image swap: the older release refuses to start against a newer schema ("database schema N is newer than this code"). To go back, stop the receiver, copy the `premigrate-vN-*` snapshot over `data/weather.sqlite3` (delete the `-wal` and `-shm` files next to it), then roll back the image. Readings received after the migration are lost in that case, so prefer fixing forward.

`python -m weather_common.cli replay-fallback` is safe to repeat: readings already stored are skipped. Unreadable lines are kept in a `.unreadable-<time>` file.

## What lives where

| Path | Contents |
| --- | --- |
| `config/config.toml` | settings, mounted read-only |
| `config/.env` | `BIND_ADDR` and any secrets |
| `data/weather.sqlite3` | the database |
| `data/backups/` | nightly snapshots, newest 7 kept, written after 2 AM New York time |
| `data/logs/` | rotating log files, 10 MB by 5 files per container |

The passwords in the console's uploads are masked in stored text and in logs. The one place the real password is held is the `wu_queue` table, for forwards not yet delivered, because Weather Underground needs it. Rows are removed once delivered or dropped.
