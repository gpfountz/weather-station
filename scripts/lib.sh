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

# Shared steps for deploy_proxy.sh, deploy_web.sh and deploy_all.sh. Source it; do not run it.
#
# Each deploy: check this is the DiskStation, pull main, build the image tagged with the
# short commit (the running container is untouched while it builds), then swap: stop the old
# container (through DSM's API, so Container Manager sees an expected stop), fix data/
# ownership if needed, start the new one, and wait for it to be healthy.
# If it is not, the previously deployed image is put back. Images are kept for the last
# KEEP_IMAGES deploys, and .deployed/<service>.history lists the good ones, newest last.

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
EXPECTED_HOSTNAME="${WS_EXPECTED_HOSTNAME:-diskstation}"  # DSM's default host name
SYNOINFO="${WS_SYNOINFO:-/etc/synoinfo.conf}"
HEALTH_TIMEOUT="${WS_HEALTH_TIMEOUT:-90}"
POLL_SECONDS="${WS_POLL_SECONDS:-3}"
KEEP_IMAGES=5
# DSM's own API client. Stopping through it tells Container Manager the stop is expected, so it
# does not email "Container ... stopped unexpectedly" on every deploy.
SYNOWEBAPI="${WS_SYNOWEBAPI:-/usr/syno/bin/synowebapi}"
STOP_TIMEOUT="${WS_STOP_TIMEOUT:-60}"
STATE_DIR="$ROOT/.deployed"

log() { printf '[deploy] %s\n' "$*"; }
die() { printf '[deploy] ERROR: %s\n' "$*" >&2; exit 1; }

# Re-run the calling script through sudo when it was started without root, so sudo asks for
# the password instead of the script failing. Call it first, with the script's arguments.
require_root() {
  [ "$(id -u)" -eq 0 ] && return 0
  command -v sudo >/dev/null 2>&1 || die "this needs root, and sudo was not found"
  local script
  script="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"
  log "root is needed; re-running with sudo"
  exec sudo -- bash "$script" "$@"
}

require_diskstation() {
  [ "$(hostname)" = "$EXPECTED_HOSTNAME" ] \
    || die "this host is '$(hostname)', not '$EXPECTED_HOSTNAME'; refusing to deploy"
  [ -f "$SYNOINFO" ] \
    || die "$SYNOINFO not found, so this does not look like DSM; refusing to deploy"
}

require_config() {
  [ -f "$ROOT/config/.env" ] || die "$ROOT/config/.env is missing (see config.example/.env.example)"
  if [ ! -f "$ROOT/config/config.toml" ]; then
    # The containers mount this one file (not the whole folder, which holds .env), and Docker
    # would make a directory in its place if it were missing. Empty means every default.
    log "note: config/config.toml not found; creating an empty one, so the defaults are used"
    : > "$ROOT/config/config.toml" || die "could not create $ROOT/config/config.toml"
  fi
  mkdir -p "$ROOT/data"
}

# Run git as the user who ran sudo, so that user's read-only deploy key is used.
run_git() {
  if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != "root" ]; then
    sudo -u "$SUDO_USER" git -C "$ROOT" "$@"
  else
    git -C "$ROOT" "$@"
  fi
}

pull_latest() {
  local branch
  branch="$(run_git rev-parse --abbrev-ref HEAD)"
  [ "$branch" = "main" ] || die "the clone is on '$branch', not main"
  # Ignored paths (config/, data/) do not show up here; anything else is a local change.
  [ -z "$(run_git status --porcelain)" ] || die "the clone has local changes; commit or discard them first"
  log "pulling main from GitHub"
  run_git fetch --quiet origin main
  run_git merge --ff-only --quiet origin/main
  log "now at $(run_git rev-parse --short HEAD)"
}

compose() {
  if docker compose version >/dev/null 2>&1; then
    docker compose --env-file "$ROOT/config/.env" -f "$ROOT/docker-compose.yml" "$@"
  else
    docker-compose --env-file "$ROOT/config/.env" -f "$ROOT/docker-compose.yml" "$@"
  fi
}

# env_value NAME FILE: the last NAME=value in FILE, the way Docker reads it, without surrounding
# quotes, spaces or a Windows line ending. Empty when it is not set.
env_value() {
  grep -E "^[[:space:]]*$1[[:space:]]*=" "$2" 2>/dev/null | tail -1 | cut -d= -f2- \
    | tr -d '\r' | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'$/\1/" || true
}

# The user the containers run as. config/.env may set WS_UID / WS_GID; otherwise it is the
# user who ran sudo (who owns the clone), otherwise the owner of data/.
resolve_container_user() {
  local env_file="$ROOT/config/.env" uid gid
  uid="$(env_value WS_UID "$env_file")"
  gid="$(env_value WS_GID "$env_file")"
  if [ -z "$uid" ] && [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != "root" ]; then
    uid="$(id -u "$SUDO_USER")"
    gid="$(id -g "$SUDO_USER")"
  fi
  [ -n "$uid" ] || uid="$(stat -c %u "$ROOT/data")"
  [ -n "$gid" ] || gid="$(stat -c %g "$ROOT/data")"
  case "$uid:$gid" in
    *[!0-9:]*|:*|*:) die "WS_UID and WS_GID must be numbers (got '$uid' and '$gid'); check config/.env" ;;
  esac
  [ "$uid" != "0" ] || log "warning: the containers would run as root; set WS_UID and WS_GID in config/.env"
  export WS_UID="$uid" WS_GID="$gid"
}

# Give data/ to the container user, always. The containers used to run as root and left
# root-owned files behind (database, logs, backups); a new file can also appear any time before
# the swap. chown -R over data/ is quick, and there is deliberately no "is it needed" check:
# a check built on find options did not work on every DSM.
ensure_data_owner() {
  log "giving data/ to $WS_UID:$WS_GID"
  chown -R "$WS_UID:$WS_GID" "$ROOT/data" || { log "ERROR: could not change the owner of $ROOT/data"; return 1; }
}

build_tag() {
  run_git rev-parse --short HEAD
}

history_file() { printf '%s/%s.history' "$STATE_DIR" "$1"; }
current_tag() { tail -n 1 "$(history_file "$1")" 2>/dev/null || true; }
previous_tag() {  # the newest good tag that is not the current one and still has an image
  local service="$1" current tag
  current="$(current_tag "$service")"
  while read -r tag; do
    [ -n "$tag" ] && [ "$tag" != "$current" ] && docker image inspect "weather-station-$service:$tag" >/dev/null 2>&1 \
      && { printf '%s\n' "$tag"; return 0; }
  done < <(awk '{ a[NR] = $0 } END { for (i = NR; i > 0; i--) print a[i] }' "$(history_file "$service")" 2>/dev/null || true)
  return 1
}

# The first run after this scheme was introduced: remember the image that is running.
seed_history() {
  local service="$1" image="weather-station-$1" id
  mkdir -p "$STATE_DIR"
  [ -s "$(history_file "$service")" ] && return 0
  if docker image inspect "$image:latest" >/dev/null 2>&1; then
    id="$(docker image inspect --format '{{.Id}}' "$image:latest" | sed 's/^sha256://' | cut -c1-12)"
    docker tag "$image:latest" "$image:legacy-$id" || return 1
    printf 'legacy-%s\n' "$id" >> "$(history_file "$service")"
  fi
}

prune_images() {
  local service="$1" image="weather-station-$1" current tag kept=0
  current="$(current_tag "$service")"
  while read -r tag; do
    case "$tag" in latest|"<none>"|"") continue ;; esac
    kept=$((kept + 1))
    if [ "$kept" -gt "$KEEP_IMAGES" ] && [ "$tag" != "$current" ]; then
      docker rmi "$image:$tag" >/dev/null 2>&1 || true
    fi
  done < <(docker images --format '{{.Tag}}' "$image")
}

wait_healthy() {
  local container="$1" deadline=$((SECONDS + HEALTH_TIMEOUT)) status
  while [ "$SECONDS" -lt "$deadline" ]; do
    status="$(docker inspect --format '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$container" 2>/dev/null || echo 'missing none')"
    case "$status" in
      "running healthy") return 0 ;;
      exited*|dead*|missing*) return 1 ;;
    esac
    sleep "$POLL_SECONDS"
  done
  return 1
}

# Beyond "the process answers": the receiver must also report its database healthy. (The web
# container's own health check already reads the database.)
wait_ready() {
  local service="$1" container="weather-station-$1"
  wait_healthy "$container" || return 1
  [ "$service" = "proxy" ] || return 0
  docker exec "$container" python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8090/health/db', timeout=4)" >/dev/null 2>&1
}

container_running() {
  [ "$(docker inspect --format '{{.State.Running}}' "$1" 2>/dev/null || true)" = "true" ]
}

wait_stopped() {
  local container="$1" deadline=$((SECONDS + STOP_TIMEOUT))
  while container_running "$container"; do
    [ "$SECONDS" -lt "$deadline" ] || return 1
    sleep "$POLL_SECONDS"
  done
}

# stop_service proxy|web: a graceful stop that Container Manager treats as expected. On DSM the
# stop goes through SYNO.Docker.Container (as in the financial dashboard's deploy); Docker still
# sends SIGTERM and waits out the compose stop_grace_period, so queues drain as before. If DSM
# does not confirm the stop, fall back to "compose stop" (the deploy goes on, but Container
# Manager may send its notice for that run).
stop_service() {
  local service="$1" container="weather-station-$1" response
  if ! container_running "$container"; then
    compose stop "$service" >/dev/null 2>&1 || true
    return 0
  fi
  if [ -x "$SYNOWEBAPI" ]; then
    log "stopping $container through DSM (an expected stop for Container Manager)"
    response="$("$SYNOWEBAPI" --exec api=SYNO.Docker.Container version=1 method=stop "name=\"$container\"" 2>/dev/null || true)"
    if printf '%s' "$response" | grep -Eq '"success"[[:space:]]*:[[:space:]]*true'; then
      wait_stopped "$container" && return 0
      log "warning: $container is still running ${STOP_TIMEOUT}s after DSM's stop; stopping it with docker"
    elif ! container_running "$container"; then
      log "note: DSM did not confirm the stop, but $container has stopped"
      return 0
    else
      log "warning: DSM did not confirm the stop of $container; stopping it with docker (Container Manager may send a notice)"
    fi
  fi
  compose stop "$service" || true
}

# swap_service proxy|web <tag>: the only step that stops anything, so the only downtime.
swap_service() {
  local service="$1" tag="$2"
  stop_service "$service"
  ensure_data_owner || return 1
  WS_TAG="$tag" compose up -d --no-deps --force-recreate --no-build "$service"
}

# finish_good_deploy proxy <tag>: record it as the running version and tidy old images.
finish_good_deploy() {
  local service="$1" tag="$2"
  docker tag "weather-station-$service:$tag" "weather-station-$service:latest" || true
  mkdir -p "$STATE_DIR"
  printf '%s\n' "$tag" >> "$(history_file "$service")"
  prune_images "$service"
}

# report_versions web [proxy]: the last line of a deploy or rollback, with the app version and
# build (short commit) each named container is running now, read from inside the container so
# it is right after a rollback too.
report_versions() {
  local service out version build line=""
  for service in "$@"; do
    out="$(docker exec "weather-station-$service" python -c \
      'import os, weather_common as w; print(w.__version__, os.environ.get("WS_BUILD", ""))' 2>/dev/null \
      | tr -d '\r' | head -n 1 || true)"
    read -r version build <<< "$out" || true
    if [ -z "$version" ]; then
      out="$service not running"
    elif [ -n "$build" ] && [ "$build" != "dev" ]; then
      out="$service $version ($build)"
    else
      out="$service $version"
    fi
    line="${line:+$line, }$out"
  done
  log "versions: $line"
}

# deploy_service proxy|web
deploy_service() {
  local service="$1" container="weather-station-$1" tag previous
  [ -f "$ROOT/$service/Dockerfile" ] || die "$ROOT/$service/Dockerfile not found"
  cd "$ROOT"
  tag="$(build_tag)"
  resolve_container_user
  # Every step is checked by hand: deploy_all.sh calls this inside "||", where set -e is off.
  seed_history "$service" || return 1
  previous="$(current_tag "$service")"

  log "building $service ($tag); the running container is untouched meanwhile"
  WS_TAG="$tag" compose build "$service" || { log "the $service build failed; the running container was not touched"; return 1; }

  log "swapping $service"
  if swap_service "$service" "$tag" && wait_ready "$service"; then
    finish_good_deploy "$service" "$tag"
    log "$service is healthy ($tag)"
    return 0
  fi

  log "$service did not become healthy; last log lines:"
  docker logs --tail 30 "$container" 2>&1 | sed 's/^/    /' || true
  if [ -n "$previous" ] && docker image inspect "weather-station-$service:$previous" >/dev/null 2>&1; then
    log "putting the previous $service image back ($previous)"
    if swap_service "$service" "$previous" && wait_ready "$service"; then
      docker tag "weather-station-$service:$previous" "weather-station-$service:latest" || true
      log "rolled back: $service is running $previous"
    else
      log "the previous $service image is not healthy either; check 'docker logs $container'"
    fi
  else
    log "there was no previous $service image to go back to"
  fi
  return 1
}

# rollback_service proxy|web [tag]: no tag means the previous good deploy.
rollback_service() {
  local service="$1" target="${2:-}" current
  cd "$ROOT"
  resolve_container_user
  current="$(current_tag "$service")"
  if [ -z "$target" ]; then
    target="$(previous_tag "$service")" || { log "no earlier $service image to go back to"; return 1; }
  fi
  docker image inspect "weather-station-$service:$target" >/dev/null 2>&1 \
    || { log "no $service image tagged '$target' (kept: $(docker images --format '{{.Tag}}' "weather-station-$service" | grep -v '^latest$' | tr '\n' ' '))"; return 1; }
  log "rolling $service back from ${current:-unknown} to $target"
  if swap_service "$service" "$target" && wait_ready "$service"; then
    finish_good_deploy "$service" "$target"
    log "$service is running $target"
    return 0
  fi
  log "$service did not become healthy on $target"
  if [ -n "$current" ] && [ "$current" != "$target" ] && swap_service "$service" "$current" && wait_ready "$service"; then
    log "put $current back; $service is running it again"
  else
    log "check 'docker logs weather-station-$service'"
  fi
  return 1
}
