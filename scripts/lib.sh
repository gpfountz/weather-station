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
# Each deploy: check this is the DiskStation, pull main, tag the running image as
# "previous", build, recreate the container, wait for it to report healthy, and put
# the previous image back if it does not.

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
EXPECTED_HOSTNAME="diskstation"
SYNOINFO="${WS_SYNOINFO:-/etc/synoinfo.conf}"
HEALTH_TIMEOUT="${WS_HEALTH_TIMEOUT:-90}"
POLL_SECONDS="${WS_POLL_SECONDS:-3}"

log() { printf '[deploy] %s\n' "$*"; }
die() { printf '[deploy] ERROR: %s\n' "$*" >&2; exit 1; }

require_root() {
  [ "$(id -u)" -eq 0 ] || die "run this with sudo"
}

require_diskstation() {
  [ "$(hostname)" = "$EXPECTED_HOSTNAME" ] \
    || die "this host is '$(hostname)', not '$EXPECTED_HOSTNAME'; refusing to deploy"
  [ -f "$SYNOINFO" ] \
    || die "$SYNOINFO not found, so this does not look like DSM; refusing to deploy"
}

require_config() {
  [ -f "$ROOT/config/.env" ] || die "$ROOT/config/.env is missing (see config.example/.env.example)"
  [ -f "$ROOT/config/config.toml" ] || log "note: config/config.toml not found, the defaults will be used"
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

# deploy_service proxy|web
deploy_service() {
  local service="$1" image="weather-station-$1" container="weather-station-$1" had_previous=0
  [ -f "$ROOT/$service/Dockerfile" ] || die "$ROOT/$service/Dockerfile not found"
  cd "$ROOT"

  # Every step is checked by hand: deploy_all.sh calls this inside "||", where set -e is off.
  if docker image inspect "$image:latest" >/dev/null 2>&1; then
    docker tag "$image:latest" "$image:previous" || return 1
    had_previous=1
  fi

  log "building $service"
  compose build "$service" || { log "the $service build failed; the running container was not touched"; return 1; }

  log "starting $service"
  compose up -d --no-deps --force-recreate "$service" || { log "could not start $service"; return 1; }

  if wait_healthy "$container"; then
    log "$service is healthy"
    return 0
  fi

  log "$service did not become healthy; last log lines:"
  docker logs --tail 30 "$container" 2>&1 | sed 's/^/    /' || true
  if [ "$had_previous" -eq 1 ]; then
    log "putting the previous $service image back"
    docker tag "$image:previous" "$image:latest"
    compose up -d --no-deps --force-recreate --no-build "$service"
    if wait_healthy "$container"; then
      log "rolled back: $service is running the previous image"
    else
      log "the previous $service image is not healthy either; check 'docker logs $container'"
    fi
  else
    log "there was no previous $service image to go back to"
  fi
  return 1
}
