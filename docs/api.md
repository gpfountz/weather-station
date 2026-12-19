# REST API and MCP

The web container (port 8091) serves two read-only interfaces next to the page:

- **`/api/v1/...`**, a small versioned REST API for widgets, scripts and other clients.
- **`/mcp`**, an MCP endpoint, so an assistant such as Claude can answer questions about current and past weather.

Both read the same data as the page, through the same code, so they always agree with it. Neither can change anything: uploads go only to the receiver (port 8090). The page keeps its own unversioned `/api/...` endpoints, which may change whenever the page does; build clients on `/api/v1`.

Examples use `weather.example.com` for the web container (directly, or through a reverse proxy) and `KEXAMPLE1` as the station ID.

## Access

By default both are open to anyone who can reach the web container, like the page: keep the container on the LAN and reach it from outside over a VPN. To require a key, set `WS_API_KEYS` in `config/.env` and redeploy:

```
WS_API_KEYS=widget:<key>,claude:<another key>
```

Comma-separated `NAME:KEY` pairs, one per client, so one can be revoked alone; each key at least 16 characters (for example `openssl rand -hex 24`). The name only labels the client in the log. With keys set, `/api/v1/...` and `/mcp` need `Authorization: Bearer <key>`; `/api/v1/...` also accepts `?key=<key>` for clients that cannot send headers. The page and the health checks never need a key. A missing or wrong key gets 401.

## REST API (v1)

Every reply is JSON and carries `X-API-Version: 1.0`. Times are Unix seconds (UTC), with an ISO 8601 local time beside the observation time; daily summaries are by local day. Units are imperial and listed in each reply's `units` object. Station IDs are matched in any case.

| Endpoint | Returns | Cache-Control |
| --- | --- | --- |
| `GET /api/v1/stations` | `{"stations": [{id, name, first_seen, last_seen}]}` | `max-age=300` |
| `GET /api/v1/stations/{id}/widget` | Compact current conditions (below) | `max-age=30` plus `ETag` |
| `GET /api/v1/stations/{id}/current` | Everything the page's Now view shows: the widget fields plus dew point, gust and wind tops with times, humidity and dew point ranges, pressure change over 3 h, solar, 30-day ranges, 3-day, weekly and monthly rain | `max-age=30` plus `ETag` |
| `GET /api/v1/stations/{id}/history?range=&start=&end=&res=` | Parallel arrays: `t` and one list per measure under `series`; `range` is `24h`, `3d`, `5d`, `7d`, `14d`, `30d`, `3m`, `6m`, `1y`, `2y`, `all` or `custom` (with `start` and optional `end`, as `YYYY-MM-DD` or an ISO 8601 time); `res` is `minute`, `5min`, `hour` or `day`, chosen from the span when left out, and coarsened to at most `max_history_points` | `max-age=60`; `3600` for a range wholly in the past |
| `GET /api/v1/stations/{id}/daily?from=&to=` | One summary per local day between `from` and `to` (`YYYY-MM-DD`; default the last 30 days): high and low with times, average, rain, strongest gust with time, average wind, pressure high and low, highest UV | `max-age=300`; `3600` when `to` is before today |
| `GET /api/v1/stations/{id}/records?period=` | Records for `week` (from Sunday), `month`, `year` and `all`, or one of them | `max-age=300` |
| `GET /api/v1/openapi.json` | OpenAPI description of the endpoints above | `max-age=3600` |

The widget reply:

```json
{
  "station": "KEXAMPLE1", "name": "Backyard",
  "observed_at": 1797691200, "observed_local": "2026-12-19T09:40:00-05:00",
  "age_seconds": 42, "stale": false,
  "temp": 38.4, "feels_like": 33.1, "temp_high_today": 41.2, "temp_low_today": 29.8,
  "humidity": 71, "wind": 6.3, "gust": 11.0, "wind_dir": 315, "wind_compass": "NW",
  "pressure": 30.12, "pressure_trend": "rising", "rain_today": 0.0, "rain_rate": 0.0, "uv": 1,
  "units": {"temp": "F", "humidity": "%", "wind": "mph", "pressure": "inHg", "rain": "in", "rain_rate": "in/h", "solar": "W/m2", "uv": "index"}
}
```

`stale` is true when no reading has arrived for 5 minutes. `age_seconds` is worked out when the reply is made, so a cached reply's age can be behind; a client that shows the age should count it from `observed_at`. A sensor that reports nothing gives `null`. Sending the `ETag` back as `If-None-Match` gets `304 Not Modified` until a new reading arrives.

**Errors** all have one shape, `{"error": "<code>", "detail": "<text>"}`: `bad_request` (400, a bad parameter), `unauthorized` (401), `not_found` (404, an unknown station or no readings yet), `unavailable` (503, the database cannot be read).

**Compatibility.** Within v1, changes are additive only: new fields and endpoints may appear, but no field is renamed or removed or changes meaning, unit or type. Ignore fields you do not know. A change that breaks this would come as `/api/v2`, with v1 kept alongside.

## MCP

`/mcp` speaks MCP over Streamable HTTP, stateless, with plain JSON replies, for both the current protocol (2026-07-28) and the earlier one (2025-11-25). Tools, all read-only:

| Tool | Answers |
| --- | --- |
| `list_stations` | which stations there are |
| `get_current_conditions` | conditions now (the same as `/current`) |
| `get_history` | readings over a range; at most 1,000 points per call, coarsened to fit |
| `get_daily_summaries` | one summary per day; at most 400 days per call |
| `get_records` | records for this week, month, year and all time |

`station` is optional in each; the first station is used when it is left out.

**Which Claude apps can use it.** A connector added on claude.ai (including in the Claude desktop and mobile apps, under Settings > Connectors) is called from Anthropic's cloud, not from your device, so it cannot reach a server that is only on your LAN or VPN. Use an app that runs on a computer on the LAN or VPN:

- **Claude Code:**

  ```
  claude mcp add --transport http --scope user weather https://weather.example.com/mcp
  ```

  With keys set, add `--header "Authorization: Bearer <key>"`.

- **Claude Desktop**, through a local server entry in `claude_desktop_config.json` (on a Mac, `~/Library/Application Support/Claude/`) that runs the [mcp-remote](https://github.com/geelen/mcp-remote) bridge (needs Node):

  ```json
  {
    "mcpServers": {
      "weather": {
        "command": "npx",
        "args": ["-y", "mcp-remote", "https://weather.example.com/mcp"]
      }
    }
  }
  ```

  For a plain `http://` address add `"--allow-http"` to `args`; with keys set, add `"--header", "Authorization:Bearer ${WEATHER_KEY}"` and `"env": {"WEATHER_KEY": "<key>"}`. Restart Claude Desktop afterwards.

**DNS rebinding.** `/mcp` refuses any request that carries an `Origin` header (403): those come from web pages, and assistants' clients do not send one. Set `mcp_allowed_hosts` in `config.toml` to the names and addresses clients use (for example `["weather.example.com", "192.0.2.10:8091"]`) to refuse every other `Host` as well (421).
