# Deploying on the DiskStation

Everything runs from one clone at `/volume1/docker/weather-station`. Deploying is: SSH in, change to that folder, run a script with `sudo`.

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

6. **Deploy:** `sudo ./scripts/deploy_all.sh`

## Every time

```
cd /volume1/docker/weather-station
sudo ./scripts/deploy_proxy.sh   # the receiver only
sudo ./scripts/deploy_web.sh     # the web page only
sudo ./scripts/deploy_all.sh     # both, pulling once
```

Each script checks it is running as root on the host named `diskstation` with DSM's `/etc/synoinfo.conf`, pulls `main` using your deploy key (git runs as the user who ran `sudo`), tags the running image as `previous`, builds, recreates its container, and waits for Docker to report it healthy. If it does not become healthy, the previous image is put back and the script exits with an error. A failed build leaves the running container alone.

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
