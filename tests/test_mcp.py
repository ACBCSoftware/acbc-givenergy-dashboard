r"""Tests for the MCP (AI assistant) endpoint. No network, no inverter.

Run:  venv\Scripts\python.exe -m pytest tests\test_mcp.py
"""
import configparser
import json
import os
import sys
import time
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import dashboard_server as ds  # noqa: E402

_PATCHED = ("_CONFIG_PATH", "_authorised", "DB_PATH", "MCP_ENABLED", "MCP_TOKEN_HASH",
            "_ensure_daily_totals", "TARIFF_SOURCE", "TARIFF_TOU", "TARIFF_IMPORT_P",
            "TARIFF_EXPORT_P", "TARIFF_STANDING_P", "ECOFLOW_ENABLED", "AXLE_ENABLED",
            "_cached")
TOKEN = "acbc_test-token"


@pytest.fixture
def mcp(tmp_path):
    saved = {k: getattr(ds, k) for k in _PATCHED}
    cfgp = tmp_path / "config.ini"
    cfgp.write_text("[server]\nweb_port = 7890\n")
    ds._CONFIG_PATH = str(cfgp)
    ds.DB_PATH = tmp_path / "history.db"
    ds.init_db()
    ds._authorised = lambda: True
    ds._ensure_daily_totals = lambda: None
    ds.MCP_ENABLED, ds.MCP_TOKEN_HASH = True, ds._mcp_token_hash(TOKEN)
    ds.TARIFF_SOURCE, ds.TARIFF_TOU = "manual", []
    ds.TARIFF_IMPORT_P, ds.TARIFF_EXPORT_P, ds.TARIFF_STANDING_P = 30.0, 15.0, 50.0
    ds.ECOFLOW_ENABLED = ds.AXLE_ENABLED = False
    ds._cached = {}
    ds._mcp_hits.clear()
    yield ds.app.test_client(), cfgp
    for k, v in saved.items():
        setattr(ds, k, v)
    ds._mcp_hits.clear()


H = {"Authorization": f"Bearer {TOKEN}"}


def rpc(c, method, params=None, mid=1, headers=H):
    msg = {"jsonrpc": "2.0", "id": mid, "method": method}
    if params is not None:
        msg["params"] = params
    return c.post("/mcp", json=msg, headers=headers)


def call(c, tool, args=None):
    r = rpc(c, "tools/call", {"name": tool, "arguments": args or {}})
    res = r.get_json()["result"]
    text = res["content"][0]["text"]
    return res["isError"], (text if res["isError"] else json.loads(text))


def seed_days(rows):
    with ds._db() as conn:
        for day, s, gi, go_, bc, bd in rows:
            conn.execute("INSERT INTO daily_totals (day,last_ts,s,gi,go_,bc,bd,p) "
                         "VALUES (?,?,?,?,?,?,?,0)", (day, 0, s, gi, go_, bc, bd))
        conn.commit()


# ── access ────────────────────────────────────────────────────────────────────

def test_off_means_not_found(mcp):
    c, _ = mcp
    ds.MCP_ENABLED = False
    assert rpc(c, "ping").status_code == 404


def test_token_required(mcp):
    c, _ = mcp
    r = rpc(c, "ping", headers={})
    assert r.status_code == 401 and "Bearer" in r.headers["WWW-Authenticate"]
    assert rpc(c, "ping", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert rpc(c, "ping").status_code == 200


def test_no_token_set_refuses_everything(mcp):
    c, _ = mcp
    ds.MCP_TOKEN_HASH = ""
    assert rpc(c, "ping", headers={"Authorization": "Bearer "}).status_code == 401


def test_foreign_browser_origin_refused(mcp):
    c, _ = mcp
    assert rpc(c, "ping", headers={**H, "Origin": "http://evil.example"}).status_code == 403
    assert rpc(c, "ping", headers={**H, "Origin": "http://localhost"}).status_code == 200


def test_get_and_delete_are_405(mcp):
    c, _ = mcp
    assert c.get("/mcp", headers=H).status_code == 405
    assert c.delete("/mcp", headers=H).status_code == 405


def test_rate_limit(mcp):
    c, _ = mcp
    now = time.time()
    ds._mcp_hits[:] = [now] * ds._MCP_RATE_MAX
    assert rpc(c, "ping").status_code == 429
    ds._mcp_hits[:] = [now - 61] * ds._MCP_RATE_MAX       # a minute later
    assert rpc(c, "ping").status_code == 200


def test_unknown_protocol_header_rejected(mcp):
    c, _ = mcp
    assert rpc(c, "ping", headers={**H, "MCP-Protocol-Version": "1999-01-01"}).status_code == 400


# ── protocol ──────────────────────────────────────────────────────────────────

def test_initialize_negotiates_version(mcp):
    c, _ = mcp
    r = rpc(c, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                              "clientInfo": {"name": "test", "version": "1"}}).get_json()
    assert r["result"]["protocolVersion"] == "2025-06-18"
    assert r["result"]["capabilities"] == {"tools": {"listChanged": False}}
    assert r["result"]["serverInfo"]["version"] == ds.APP_VERSION
    r = rpc(c, "initialize", {"protocolVersion": "2099-01-01"}).get_json()
    assert r["result"]["protocolVersion"] == ds._MCP_VERSIONS[0]


def test_notification_gets_202(mcp):
    c, _ = mcp
    r = c.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=H)
    assert r.status_code == 202 and r.data == b""


def test_batch(mcp):
    c, _ = mcp
    r = c.post("/mcp", headers=H, json=[
        {"jsonrpc": "2.0", "id": 1, "method": "ping"},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "nope"}]).get_json()
    assert [x["id"] for x in r] == [1, 2]
    assert r[1]["error"]["code"] == -32601


def test_parse_error(mcp):
    c, _ = mcp
    r = c.post("/mcp", data=b"{nope", headers={**H, "Content-Type": "application/json"})
    assert r.status_code == 400 and r.get_json()["error"]["code"] == -32700


def test_tools_list_is_read_only(mcp):
    c, _ = mcp
    tools = rpc(c, "tools/list").get_json()["result"]["tools"]
    names = {t["name"] for t in tools}
    assert names == {"get_live_status", "get_energy_history", "get_hourly", "get_year_review",
                     "get_schedule", "get_tariff", "get_forecast", "get_event_log"}
    for t in tools:
        assert t["annotations"]["readOnlyHint"] is True
        assert t["inputSchema"]["type"] == "object"


def test_unknown_tool(mcp):
    c, _ = mcp
    r = rpc(c, "tools/call", {"name": "set_reserve", "arguments": {}}).get_json()
    assert r["error"]["code"] == -32602


# ── tools ─────────────────────────────────────────────────────────────────────

def test_energy_history_by_month_with_flat_costs(mcp):
    c, _ = mcp
    seed_days([("2025-10-30", 5, 10, 1, 4, 3), ("2025-10-31", 3, 8, 0, 2, 2),
               ("2025-11-01", 4, 6, 2, 3, 3)])
    err, d = call(c, "get_energy_history", {"start_date": "2025-10-01",
                                            "end_date": "2025-11-30", "group_by": "month"})
    assert not err
    oct_, nov = d["periods"]
    assert oct_["period"] == "2025-10" and oct_["days_with_data"] == 2
    assert oct_["solar_kwh"] == 8 and oct_["grid_import_kwh"] == 18
    assert oct_["home_kwh"] == 8 + 18 + 5 - 1 - 6
    assert oct_["import_cost_p"] == 18 * 30 and oct_["standing_charge_p"] == 100
    assert oct_["net_cost_p"] == 540 + 100 - 15
    assert nov["period"] == "2025-11"
    assert d["total"]["grid_import_kwh"] == 24 and d["total"]["days_with_data"] == 3
    assert d["currency_symbol"] == ds.TARIFF_CURRENCY


def test_energy_history_by_week_starts_monday(mcp):
    c, _ = mcp
    seed_days([("2025-11-17", 1, 1, 0, 0, 0), ("2025-11-23", 1, 1, 0, 0, 0),
               ("2025-11-24", 1, 1, 0, 0, 0)])                 # Mon, Sun, Mon
    _, d = call(c, "get_energy_history", {"start_date": "2025-11-17",
                                          "end_date": "2025-11-24", "group_by": "week"})
    assert [p["period"] for p in d["periods"]] == ["2025-11-17", "2025-11-24"]
    assert d["periods"][0]["days_with_data"] == 2


def test_energy_history_bad_input(mcp):
    c, _ = mcp
    assert call(c, "get_energy_history", {})[0]
    assert call(c, "get_energy_history", {"start_date": "04/12/2026"})[0]
    assert call(c, "get_energy_history", {"start_date": "2026-01-01", "group_by": "hour"})[0]
    err, msg = call(c, "get_energy_history", {"start_date": "2020-01-01", "end_date": "2026-01-01"})
    assert err and "400 days" in msg


def test_energy_history_empty_range_says_so(mcp):
    c, _ = mcp
    _, d = call(c, "get_energy_history", {"start_date": "2026-01-01", "end_date": "2026-01-02"})
    assert d["periods"] == [] and "No data" in d["note"]


def test_live_status_without_data_is_an_error(mcp):
    c, _ = mcp
    err, msg = call(c, "get_live_status")
    assert err and "No live data" in msg


def test_live_status(mcp):
    c, _ = mcp
    ds._cached = {"ok": True, "ts": time.time() - 5, "soc": 62, "solar_w": 0, "home_w": 450,
                  "battery_w": 450, "battery_discharging": True, "grid_w": 0,
                  "solar_today": 1.2, "grid_in_today": 8.0, "import_cost_p": 120.0049123,
                  "export_income_p": 0.015003, "status": "1"}
    err, d = call(c, "get_live_status")
    assert not err
    assert d["battery_soc_pct"] == 62 and d["battery"] == "discharging" and d["grid"] == "idle"
    assert d["today"]["grid_import_kwh"] == 8.0 and d["today"]["import_cost_p"] == 120.0
    assert d["today"]["export_income_p"] == 0.02 and d["inverter_status"] == "Normal"
    assert d["rate_now"]["import_p_per_kwh"] == 30.0
    assert 4 <= d["data_age_s"] <= 7


def test_schedule_is_readable(mcp):
    c, _ = mcp
    with ds._db() as conn:
        conn.execute("INSERT INTO schedules (enabled, action, start_hhmm, end_hhmm, days_mask, "
                     "target_soc, power_pct, predictive, created) VALUES (1,'charge','02:00',"
                     "'05:00',127,95,50,0,0)")
        conn.execute("INSERT INTO schedules (enabled, action, start_hhmm, end_hhmm, days_mask, "
                     "target_soc, power_pct, predictive, created) VALUES (1,'hold','05:00',"
                     "'16:00',31,NULL,50,0,0)")
        conn.commit()
    _, d = call(c, "get_schedule")
    charge, hold = d["rules"]
    assert charge["days"] == "every day" and charge["power_pct_of_max"] == 100
    assert hold["days"] == "Mon, Tue, Wed, Thu, Fri"


def test_tariff_flat(mcp):
    c, _ = mcp
    _, d = call(c, "get_tariff", {"hours": 2})
    assert d["import_now_p_per_kwh"] == 30.0 and len(d["price_bands"]) == 1
    assert "cheapest_2h_import" not in d          # meaningless on a flat rate


def test_tariff_bands_merge_tou(mcp):
    c, _ = mcp
    ds.TARIFF_TOU = [{"start": "02:00", "end": "05:00", "rate_p": 18.0},
                     {"start": "16:00", "end": "19:00", "rate_p": 40.0}]
    _, d = call(c, "get_tariff", {"hours": 48})
    rates = [b["import_p_per_kwh"] for b in d["price_bands"]]
    assert set(rates) == {18.0, 30.0, 40.0}
    assert all(a != b for a, b in zip(rates, rates[1:]))     # neighbours always differ
    assert len(rates) <= 9
    assert d["cheapest_2h_import"]["average_p_per_kwh"] == 18.0


def test_tariff_not_set_up(mcp):
    c, _ = mcp
    ds.TARIFF_IMPORT_P = 0.0
    assert call(c, "get_tariff")[0]


def test_event_log(mcp):
    c, _ = mcp
    ds._log_event("info", "Scheduler: hold 05:00-16:00")
    _, d = call(c, "get_event_log", {"limit": 5})
    assert d["entries"][0]["message"] == "Scheduler: hold 05:00-16:00"


def test_hourly_no_data(mcp):
    c, _ = mcp
    err, msg = call(c, "get_hourly", {"date": "2026-01-01"})
    assert err and "No data" in msg


# ── token and settings ────────────────────────────────────────────────────────

def test_token_made_once_and_only_hash_stored(mcp):
    c, cfgp = mcp
    ds.MCP_TOKEN_HASH = ""
    tok = c.post("/api/mcp/token", json={"action": "new"}).get_json()["token"]
    assert tok.startswith("acbc_") and len(tok) > 40
    cfg = configparser.ConfigParser()
    cfg.read(cfgp)
    assert cfg.get("mcp", "token_hash") == ds._mcp_token_hash(tok)
    assert tok not in cfgp.read_text()
    assert rpc(c, "ping", headers={"Authorization": f"Bearer {tok}"}).status_code == 200
    assert rpc(c, "ping").status_code == 401           # the old token no longer works
    g = c.get("/api/settings").get_json()
    assert g["mcp_configured"] and tok not in json.dumps(g)


def test_revoke_switches_off(mcp):
    c, cfgp = mcp
    r = c.post("/api/mcp/token", json={"action": "revoke"}).get_json()
    assert r["token"] is None and not r["enabled"]
    assert not ds.MCP_ENABLED and ds.MCP_TOKEN_HASH == ""


def test_enable_needs_a_token(mcp):
    c, _ = mcp
    ds.MCP_ENABLED, ds.MCP_TOKEN_HASH = False, ""
    assert c.post("/api/settings", json={"mcp_enabled": True}).status_code == 400
    ds.MCP_TOKEN_HASH = ds._mcp_token_hash(TOKEN)
    assert c.post("/api/settings", json={"mcp_enabled": True}).get_json()["ok"]
    assert ds.MCP_ENABLED


def test_token_endpoint_needs_admin(mcp):
    c, _ = mcp
    ds._authorised = lambda: False
    assert c.post("/api/mcp/token", json={}).status_code == 401
