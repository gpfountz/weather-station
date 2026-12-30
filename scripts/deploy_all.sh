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

# Deploy both containers, receiver first. Run on the DiskStation: ./scripts/deploy_all.sh
set -euo pipefail
# shellcheck source=lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

require_root "$@"
require_diskstation
require_config
pull_latest

failed=0
deploy_service proxy || failed=1
deploy_service web || failed=1
if [ "$failed" -ne 0 ]; then
  report_versions web proxy
  die "one or more deployments failed; see above"
fi
log "all done"
report_versions web proxy
