# Security policy

## Supported versions

Only the latest commit on `main` is supported. Fixes are made there; there are no maintained release branches.

## Reporting a vulnerability

Please report security problems privately, not in a public issue, pull request or discussion.

1. Go to the repository's **Security** tab and choose **Report a vulnerability** (GitHub private vulnerability reporting).
2. Describe the problem, the affected file or endpoint, how to reproduce it, and what an attacker could do with it.

You should get an acknowledgement within 7 days. Once the problem is confirmed, a fix is made on `main` and a GitHub security advisory is published, crediting you unless you ask not to be named. Please allow up to 90 days for a fix before disclosing the problem publicly.

## Scope

In scope: the receiver (`proxy/`), the web page (`web/`), the shared library (`common/`), the Dockerfiles, `docker-compose.yml` and the deploy scripts (`scripts/`).

Out of scope: Weather Underground, Ambient Weather and other third-party services; vulnerabilities in dependencies that are already public (report those upstream; Dependabot tracks them here); and problems that need an attacker to already control the host or the local network segment the receiver listens on.

## Deployment notes

The receiver is designed to run on a private network and is not meant to be exposed to the internet. The console's upload protocol is plain HTTP with the station key in the query string, a limitation of the Weather Underground upload format. To accept uploads only from your own stations, list them in `allowed_stations` in `config.toml` and set their keys in `WS_STATION_KEYS` in `config/.env`.
