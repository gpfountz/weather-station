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

"""The /api/v1 REST API and the /mcp endpoint of the web container."""

import json
import time

import pytest
from fastapi.testclient import TestClient

from weather_common import db, testdata
from weather_common.config import Config
from webapp.app import create_app

KEY = "0123456789abcdef0123"
META = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
    "io.modelcontextprotocol/clientCapabilities": {},
}


@pytest.fixture(scope="module")
def data_dir(tmp_path_factory):
    path = tmp_path_factory.mktemp("api")
    conn = db.connect(path / "weather.sqlite3")
    db.init_db(conn)
    testdata.generate(conn, days=20, now=time.time())
    conn.close()
    return path


@pytest.fixture
def client(data_dir):
    with TestClient(create_app(Config(data_dir=data_dir))) as c:  # the lifespan runs the MCP manager
        yield c


def mcp_call(client, method, params=None, name=None, headers=None):
    head = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2026-07-28",
            "Mcp-Method": method, **({"Mcp-Name": name} if name else {}), **(headers or {})}
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": {**(params or {}), "_meta": META}}
    return client.post("/mcp", headers=head, json=body)


def tool(client, name, **arguments):
    r = mcp_call(client, "tools/call", {"name": name, "arguments": arguments}, name=name)
    assert r.status_code == 200, r.text
    return r.json()["result"]


def tool_data(client, name, **arguments):
    """A successful tool's result: its JSON text block."""
    result = tool(client, name, **arguments)
    assert not result.get("isError"), result
    return json.loads(result["content"][0]["text"])


# ---------------------------------------------------------------- REST


def test_stations(client):
    r = client.get("/api/v1/stations")
    assert r.status_code == 200 and r.headers["x-api-version"] == "1.0"
    assert r.headers["cache-control"] == "max-age=300"
    assert [s["id"] for s in r.json()["stations"]] == ["TEST"]


def test_widget_is_small_fresh_and_matches_current(client):
    w = client.get("/api/v1/stations/TEST/widget").json()
    assert list(w) == ["station", "name", "observed_at", "observed_local", "age_seconds", "stale", "temp", "feels_like",
                       "temp_high_today", "temp_low_today", "humidity", "wind", "gust", "wind_dir", "wind_compass",
                       "pressure", "pressure_trend", "rain_today", "rain_rate", "uv", "units"]
    assert w["stale"] is False and 0 <= w["age_seconds"] < 300 and w["units"]["temp"] == "F"
    full = client.get("/api/v1/stations/TEST/current").json()
    for key in w:
        if key != "age_seconds":
            assert full[key] == w[key], key
    assert "ts" not in full and "rain_daily" not in full
    assert {"range_30d", "dew_point", "rain_weekly"} <= set(full)


def test_station_ids_are_case_insensitive(client):
    assert client.get("/api/v1/stations/test/widget").json()["station"] == "TEST"


def test_current_replies_carry_an_etag_and_honour_it(client):
    first = client.get("/api/v1/stations/TEST/widget")
    assert first.headers["cache-control"] == "max-age=30" and first.headers["etag"].startswith('W/"')
    again = client.get("/api/v1/stations/TEST/widget", headers={"If-None-Match": first.headers["etag"]})
    assert again.status_code == 304 and again.content == b""
    other = client.get("/api/v1/stations/TEST/widget", headers={"If-None-Match": 'W/"nope"'})
    assert other.status_code == 200


def test_history_matches_the_page_and_caches_by_age(client):
    v1 = client.get("/api/v1/stations/TEST/history?range=3d").json()
    page = client.get("/api/history?station=TEST&range=3d").json()
    assert v1["t"][:10] == page["t"][:10] and v1["resolution"] == page["resolution"] and v1["units"]["wind"] == "mph"
    assert client.get("/api/v1/stations/TEST/history?range=24h").headers["cache-control"] == "max-age=60"
    past = client.get("/api/v1/stations/TEST/history?range=custom&start=2020-01-01&end=2020-01-02")
    assert past.status_code == 200 and past.headers["cache-control"] == "max-age=3600"


def test_daily_range_defaults_and_limits(client):
    d = client.get("/api/v1/stations/TEST/daily").json()
    assert 15 <= len(d["days"]) <= 31 and d["days"] == sorted(d["days"], key=lambda x: x["day"])
    assert all(d["from"] <= x["day"] <= d["to"] for x in d["days"])
    one = client.get(f"/api/v1/stations/TEST/daily?from={d['days'][2]['day']}&to={d['days'][2]['day']}").json()
    assert one["days"] == [d["days"][2]]
    assert client.get("/api/v1/stations/TEST/daily?from=2020-01-02&to=2020-01-01").json()["error"] == "bad_request"


def test_records_one_period_or_all(client):
    every = client.get("/api/v1/stations/TEST/records").json()["periods"]
    assert set(every) == {"week", "month", "year", "all"}
    assert client.get("/api/v1/stations/TEST/records?period=year").json()["periods"] == {"year": every["year"]}


@pytest.mark.parametrize(("path", "status", "code"), [
    ("/api/v1/stations/NOPE/widget", 404, "not_found"),
    ("/api/v1/stations/TEST/history?range=bad", 400, "bad_request"),
    ("/api/v1/stations/TEST/history?range=custom", 400, "bad_request"),
    ("/api/v1/stations/TEST/records?period=decade", 400, "bad_request"),
    ("/api/v1/nothing-here", 404, "not_found"),
])
def test_errors_have_one_shape(client, path, status, code):
    r = client.get(path)
    assert r.status_code == status and r.json()["error"] == code and r.json()["detail"]


def test_the_page_endpoints_keep_their_own_errors(client):
    assert client.get("/api/current?station=NOPE").json() == {"detail": "unknown station: NOPE"}


def test_v1_is_read_only(client):
    assert client.post("/api/v1/stations").status_code == 405


def test_openapi_lists_only_v1(client):
    spec = client.get("/api/v1/openapi.json").json()
    assert spec["info"]["version"] == "1.0"
    assert set(spec["paths"]) == {"/api/v1/stations", "/api/v1/stations/{station}/widget",
                                  "/api/v1/stations/{station}/current", "/api/v1/stations/{station}/history",
                                  "/api/v1/stations/{station}/daily", "/api/v1/stations/{station}/records"}


def test_a_missing_database_is_a_v1_503(tmp_path):
    c = TestClient(create_app(Config(data_dir=tmp_path / "missing")))
    r = c.get("/api/v1/stations")
    assert r.status_code == 503 and r.json()["error"] == "unavailable"


# ---------------------------------------------------------------- keys


@pytest.fixture
def keyed(data_dir):
    with TestClient(create_app(Config(data_dir=data_dir, api_keys=(("widget", KEY),)))) as c:
        yield c


def test_keys_guard_v1_and_mcp_but_not_the_page(keyed):
    r = keyed.get("/api/v1/stations")
    assert r.status_code == 401 and r.json()["error"] == "unauthorized" and r.headers["www-authenticate"] == "Bearer"
    assert keyed.get("/api/v1/stations", headers={"Authorization": "Bearer wrong-key-wrong-key"}).status_code == 401
    assert keyed.get("/api/v1/stations", headers={"Authorization": f"Bearer {KEY}"}).status_code == 200
    assert keyed.get(f"/api/v1/stations?key={KEY}").status_code == 200
    assert mcp_call(keyed, "tools/list").status_code == 401
    assert mcp_call(keyed, "tools/list", headers={"Authorization": f"Bearer {KEY}"}).status_code == 200
    assert keyed.get("/api/stations").status_code == 200 and keyed.get("/health-web").status_code == 200


def test_mcp_takes_no_key_in_the_address(keyed):
    head = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/list"}
    r = keyed.post(f"/mcp?key={KEY}", headers=head, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"_meta": META}})
    assert r.status_code == 401


# ---------------------------------------------------------------- MCP


def test_mcp_discover_and_tools(client):
    r = mcp_call(client, "server/discover")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/json")
    assert "weather station" in r.json()["result"]["instructions"]
    tools = mcp_call(client, "tools/list").json()["result"]["tools"]
    assert [t["name"] for t in tools] == ["list_stations", "get_current_conditions", "get_history",
                                          "get_daily_summaries", "get_records"]
    assert all(t["annotations"]["readOnlyHint"] is True for t in tools)


def test_mcp_tools_match_the_rest_api(client):
    data = tool_data(client, "get_current_conditions")
    rest = client.get("/api/v1/stations/TEST/current").json()
    assert data["observed_at"] == rest["observed_at"] and data["temp"] == rest["temp"]
    assert tool_data(client, "list_stations")["stations"][0]["id"] == "TEST"
    records = tool_data(client, "get_records", station="test", period="week")
    assert records["periods"] == client.get("/api/v1/stations/TEST/records?period=week").json()["periods"]


def test_mcp_history_is_capped_for_assistants(client):
    out = tool_data(client, "get_history", range="14d", resolution="minute")
    assert out["coarsened"] is True and len(out["t"]) <= 1000


def test_mcp_daily_summaries_and_limits(client):
    days = tool_data(client, "get_daily_summaries")["days"]
    assert days == client.get("/api/v1/stations/TEST/daily").json()["days"]
    too_long = tool(client, "get_daily_summaries", start_day="2020-01-01", end_day="2022-01-01")
    assert too_long["isError"] is True and "400 days" in too_long["content"][0]["text"]


def test_mcp_errors_are_readable(client):
    out = tool(client, "get_current_conditions", station="NOPE")
    assert out["isError"] is True and "unknown station" in out["content"][0]["text"]
    assert tool(client, "get_history", range="nonsense")["isError"] is True


def test_mcp_speaks_the_older_protocol_too(client):
    head = {"Accept": "application/json, text/event-stream"}
    init = client.post("/mcp", headers=head, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "old", "version": "1"}}})
    assert init.status_code == 200 and init.json()["result"]["protocolVersion"] == "2025-11-25"
    call = client.post("/mcp", headers={**head, "MCP-Protocol-Version": "2025-11-25"}, json={
        "jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "list_stations", "arguments": {}}})
    assert call.status_code == 200 and "TEST" in call.text


def test_mcp_refuses_web_pages_and_unknown_hosts(data_dir):
    with TestClient(create_app(Config(data_dir=data_dir, mcp_allowed_hosts=("weather.example.com",)))) as c:
        assert mcp_call(c, "tools/list", headers={"Host": "weather.example.com"}).status_code == 200
        assert mcp_call(c, "tools/list", headers={"Host": "attacker.example"}).status_code == 421
        r = mcp_call(c, "tools/list", headers={"Host": "weather.example.com", "Origin": "https://attacker.example"})
        assert r.status_code == 403
