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
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

ARG GIT_SHA=dev
ENV PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    WS_BUILD=$GIT_SHA \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app/common:/app/proxy

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY common/ common/
COPY proxy/ proxy/

# docker-compose.yml sets the real user (WS_UID:WS_GID) so it can write the mounted data folder.
USER 1000:1000
EXPOSE 8090
CMD ["python", "-m", "receiver"]
