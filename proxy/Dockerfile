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

# Pinned by digest; Dependabot proposes updates.
FROM python:3.15-slim@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a

ARG GIT_SHA=dev
ENV PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    WS_BUILD=$GIT_SHA \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app/common:/app/proxy

WORKDIR /app
# requirements.txt is the full lock (every package, with hashes), built from requirements.in.
COPY requirements.txt .
RUN pip install --no-cache-dir --require-hashes --no-deps -r requirements.txt

COPY common/ common/
COPY proxy/ proxy/

# docker-compose.yml sets the real user (WS_UID:WS_GID) so it can write the mounted data folder.
USER 1000:1000
EXPOSE 8090
CMD ["python", "-m", "receiver"]
