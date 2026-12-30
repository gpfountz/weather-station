#!/usr/bin/env bash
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

# Put the receiver and the web page back on an earlier image. Run on the DiskStation:
#   ./scripts/rollback.sh                 # both go back to their previous good deploy
#   ./scripts/rollback.sh 1a2b3c4         # both go to the image built from that commit
#   ./scripts/rollback.sh [commit] --only proxy|web
# This swaps images only; the git clone stays where it is, so the next deploy script run
# builds main again. If a release changed the database schema, see "Schema changes and
# rolling back" in docs/deployment.md first: an older receiver will not start on a newer schema.
set -euo pipefail
# shellcheck source=lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

require_root "$@"

commit=""
only=""
while [ $# -gt 0 ]; do
  case "$1" in
    --only) only="${2:-}"; shift 2 ;;
    -*) die "unknown option $1" ;;
    *) commit="$1"; shift ;;
  esac
done
case "$only" in ""|proxy|web) ;; *) die "--only takes proxy or web" ;; esac

require_diskstation
require_config

failed=0
for service in proxy web; do
  [ -z "$only" ] || [ "$only" = "$service" ] || continue
  rollback_service "$service" "$commit" || failed=1
done
if [ -z "$only" ]; then versions=(web proxy); else versions=("$only"); fi
[ "$failed" -eq 0 ] || { report_versions "${versions[@]}"; die "one or more rollbacks failed; see above"; }
log "rolled back. The clone is still at the newer commit: the next deploy script run builds main again."
report_versions "${versions[@]}"
