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
            "_cached", "MCP_ALLOW_CONTROL", "QUICK_ACTIONS_ENABLED", "_quick_action_apply",
            "SCHEDULER_ENABLED", "SCHEDULER_BASELINE_SOC_RESERVE", "_sched_hold_until",
            "_execute_control", "_axle_event", "AXLE_NO_CHARGE_WINDOW",
            "_quick_charge_until", "_quick_discharge_until", "_MCP_UNDO_PATH",
            "SCHEDULER_BASELINE")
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
    ds._mcp_control_hits.clear()
    ds.MCP_ALLOW_CONTROL = False
    ds._sched_hold_until = 0.0
    ds._axle_event = None
    ds._MCP_UNDO_PATH = tmp_path / "ai_schedule_undo.json"
    ds.SCHEDULER_BASELINE = "eco"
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


# ── control tools (phase 2) ───────────────────────────────────────────────────

CONTROL = {"quick_charge", "quick_export", "hold_battery", "set_rule_enabled",
           "set_rule_target", "set_reserve"}


@pytest.fixture
def ctl(mcp):
    c, cfgp = mcp
    calls = []

    def fake_quick(action, start):
        calls.append(("quick", action, start))
        if start:
            setattr(ds, "_quick_charge_until" if action == "charge" else "_quick_discharge_until",
                    time.time() + 3600)
        return {"ok": True}

    def fake_control(cmd, params):
        calls.append((cmd, params))
        return {"ok": True}

    ds.MCP_ALLOW_CONTROL = True
    ds.QUICK_ACTIONS_ENABLED = True
    ds.SCHEDULER_ENABLED = True
    ds.SCHEDULER_BASELINE_SOC_RESERVE = 40
    ds.AXLE_ENABLED = False
    ds._quick_action_apply = fake_quick
    ds._execute_control = fake_control
    return c, calls


def events():
    with ds._db() as conn:
        return [r[0] for r in conn.execute("SELECT message FROM event_log ORDER BY id")]


def add_rule(action, start, end, target, predictive=0):
    with ds._db() as conn:
        cur = conn.execute("INSERT INTO schedules (enabled, action, start_hhmm, end_hhmm, "
                           "days_mask, target_soc, power_pct, predictive, created) "
                           "VALUES (1,?,?,?,127,?,50,?,0)", (action, start, end, target, predictive))
        conn.commit()
        return cur.lastrowid


def axle_event(start_in_s, end_in_s):
    now = time.time()
    ds.AXLE_ENABLED = True
    ds._axle_event = {"start": now + start_in_s, "end": now + end_in_s, "type": "export",
                      "opted_out": False, "updated_at": None}


def test_control_tools_hidden_and_refused_when_off(mcp):
    c, _ = mcp
    names = {t["name"] for t in rpc(c, "tools/list").get_json()["result"]["tools"]}
    assert not names & CONTROL
    r = rpc(c, "tools/call", {"name": "quick_charge", "arguments": {}}).get_json()
    assert r["error"]["code"] == -32602


def test_control_tools_listed_when_allowed(ctl):
    c, _ = ctl
    tools = {t["name"]: t for t in rpc(c, "tools/list").get_json()["result"]["tools"]}
    assert CONTROL <= set(tools)
    assert tools["quick_charge"]["annotations"]["readOnlyHint"] is False
    assert tools["get_schedule"]["annotations"]["readOnlyHint"] is True


def test_quick_charge_start_and_cancel(ctl):
    c, calls = ctl
    err, d = call(c, "quick_charge")
    assert not err and d["done"] and calls[-1] == ("quick", "charge", True)
    err, d = call(c, "quick_charge", {"action": "cancel"})
    assert not err and calls[-1] == ("quick", "charge", False)
    assert events()[0].startswith("AI: quick charge started")
    assert events()[1] == "AI: quick charge cancelled"


def test_quick_export_says_where_it_stops(ctl):
    c, calls = ctl
    _, d = call(c, "quick_export")
    assert calls[-1] == ("quick", "discharge", True) and "down to 40%" in d["message"]


def test_quick_actions_off_refused(ctl):
    c, calls = ctl
    ds.QUICK_ACTIONS_ENABLED = False
    err, msg = call(c, "quick_charge")
    assert err and "switched off" in msg and not calls
    assert events()[0].startswith("AI request refused")


def test_no_charging_during_axle_event(ctl):
    c, calls = ctl
    axle_event(-600, 1800)
    err, msg = call(c, "quick_charge")
    assert err and "Axle" in msg and not calls


def test_no_charging_in_no_charge_window(ctl):
    c, calls = ctl
    ds.AXLE_ENABLED = True
    t = ds._alexa_now()
    a, b = t - timedelta(minutes=30), t + timedelta(minutes=30)
    ds.AXLE_NO_CHARGE_WINDOW = (a.strftime("%H:%M"), b.strftime("%H:%M"))
    err, msg = call(c, "quick_charge")
    assert err and "no-charge window" in msg and not calls
    assert not call(c, "quick_export")[0]                # exporting is still fine


def test_hold_until_and_cancel(ctl):
    c, _ = ctl
    target = (ds._alexa_now() + timedelta(hours=2)).strftime("%H:%M")
    err, d = call(c, "hold_battery", {"until": target})
    assert not err and 6600 < ds._sched_hold_until - time.time() <= 7200
    err, d = call(c, "hold_battery", {"until": "cancel"})
    assert not err and ds._sched_hold_until == 0.0
    _, d = call(c, "hold_battery", {"until": "cancel"})
    assert d["done"] is False


def test_hold_needs_scheduler_and_a_time(ctl):
    c, _ = ctl
    assert call(c, "hold_battery", {"until": "teatime"})[0]
    ds.SCHEDULER_ENABLED = False
    err, msg = call(c, "hold_battery", {"until": "16:00"})
    assert err and "scheduler" in msg and ds._sched_hold_until == 0.0


def test_hold_refused_through_an_axle_event(ctl):
    c, _ = ctl
    axle_event(3600, 7200)                               # starts in an hour
    target = (ds._alexa_now() + timedelta(hours=3)).strftime("%H:%M")
    err, msg = call(c, "hold_battery", {"until": target})
    assert err and "Axle" in msg and ds._sched_hold_until == 0.0
    short = (ds._alexa_now() + timedelta(minutes=40)).strftime("%H:%M")
    assert not call(c, "hold_battery", {"until": short})[0]   # ends before it: fine


def test_rule_enable_and_target(ctl):
    c, _ = ctl
    rid = add_rule("charge", "02:00", "05:00", 95)
    err, d = call(c, "set_rule_enabled", {"rule_id": rid, "enabled": False})
    assert not err and d["done"]
    _, d = call(c, "set_rule_enabled", {"rule_id": rid, "enabled": False})
    assert d["done"] is False
    err, d = call(c, "set_rule_target", {"rule_id": rid, "target_soc": 80})
    assert not err
    with ds._db() as conn:
        r = conn.execute("SELECT enabled, target_soc FROM schedules WHERE id=?", (rid,)).fetchone()
    assert (r[0], r[1]) == (0, 80)
    assert "AI: rule" in events()[-1] and "target changed to 80%" in events()[-1]


def test_export_target_never_below_reserve(ctl):
    c, _ = ctl
    rid = add_rule("export", "16:00", "19:00", 40)
    err, msg = call(c, "set_rule_target", {"rule_id": rid, "target_soc": 20})
    assert err and "between 40 and 100" in msg
    assert not call(c, "set_rule_target", {"rule_id": rid, "target_soc": 50})[0]


def test_rule_target_guards(ctl):
    c, _ = ctl
    hold = add_rule("hold", "05:00", "16:00", None)
    pred = add_rule("charge", "02:00", "05:00", 90, predictive=1)
    assert call(c, "set_rule_target", {"rule_id": hold, "target_soc": 50})[0]
    assert call(c, "set_rule_target", {"rule_id": pred, "target_soc": 50})[0]
    assert call(c, "set_rule_target", {"rule_id": 999, "target_soc": 50})[0]
    assert call(c, "set_rule_enabled", {"rule_id": hold, "enabled": "no"})[0]


def test_reserve_only_when_scheduler_off(ctl):
    c, calls = ctl
    err, msg = call(c, "set_reserve", {"percent": 30})
    assert err and "scheduler" in msg and not calls
    ds.SCHEDULER_ENABLED = False
    assert call(c, "set_reserve", {"percent": 2})[0]
    err, d = call(c, "set_reserve", {"percent": 30})
    assert not err and calls[-1] == ("set_soc_reserve", {"value": 30})


def test_control_rate_limit(ctl):
    c, calls = ctl
    for _ in range(ds._MCP_CONTROL_MAX):
        assert not call(c, "quick_export", {"action": "cancel"})[0]
    err, msg = call(c, "quick_export", {"action": "cancel"})
    assert err and "control actions" in msg
    assert not call(c, "get_schedule")[0]               # reading is not limited


def test_settings_allow_control(ctl):
    c, _ = ctl
    cfgp = ds._CONFIG_PATH
    assert c.post("/api/settings", json={"mcp_allow_control": False}).get_json()["ok"]
    assert not ds.MCP_ALLOW_CONTROL
    cfg = configparser.ConfigParser()
    cfg.read(cfgp)
    assert cfg.get("mcp", "allow_control") == "no"
    assert c.get("/api/settings").get_json()["mcp_allow_control"] is False


def test_live_status_shows_hold(ctl):
    c, _ = ctl
    ds._cached = {"ok": True, "ts": time.time(), "soc": 80}
    ds._sched_hold_until = time.time() + 600
    _, d = call(c, "get_live_status")
    assert d["hold_until"] and d["ai_control_allowed"] is True


# ── schedule programming ──────────────────────────────────────────────────────

def rules():
    return [(r["action"], r["start"], r["end"], r["days_mask"], r["target_soc"], r["power_pct"],
             r["enabled"]) for r in ds._mcp_all_rules()]


FLUX = [{"action": "charge", "start": "02:00", "end": "05:00", "target_soc": 95},
        {"action": "hold", "start": "05:00", "end": "16:00", "days": ["Mon", "Tue", "Wed", "Thu", "Fri"]},
        {"action": "export", "start": "16:00", "end": "19:00", "target_soc": 40, "power_pct": 50}]


def test_schedule_tools_listed(ctl):
    c, _ = ctl
    names = {t["name"] for t in rpc(c, "tools/list").get_json()["result"]["tools"]}
    assert {"create_rule", "update_rule", "delete_rule", "replace_schedule",
            "set_schedule_settings", "undo_schedule_change"} <= names


def test_replace_schedule_and_undo(ctl):
    c, _ = ctl
    add_rule("charge", "00:00", "04:00", 80)
    before = rules()
    err, d = call(c, "replace_schedule", {"rules": FLUX})
    assert not err and len(d["rule_ids"]) == 3
    assert rules() == [("charge", "02:00", "05:00", 127, 95, 50, True),
                       ("hold", "05:00", "16:00", 31, None, 50, True),
                       ("export", "16:00", "19:00", 127, 40, 25, True)]
    assert "schedule replaced with 3 rule(s)" in events()[-1]
    err, d = call(c, "undo_schedule_change")
    assert not err and rules() == before
    assert call(c, "undo_schedule_change")[1]["done"] is False      # only one level


def test_replace_schedule_all_or_nothing(ctl):
    c, _ = ctl
    add_rule("charge", "00:00", "04:00", 80)
    before = rules()
    bad = FLUX + [{"action": "export", "start": "19:00", "end": "20:00", "target_soc": 10}]
    err, msg = call(c, "replace_schedule", {"rules": bad})
    assert err and msg.startswith("Rule 4:") and "reserve" in msg
    assert rules() == before


def test_rule_checks(ctl):
    c, _ = ctl
    for spec, why in [({"action": "charge", "start": "02:00", "end": "05:00"}, "target_soc"),
                      ({"action": "boost", "start": "02:00", "end": "05:00"}, "Unknown action"),
                      ({"action": "hold", "start": "02:00", "end": "02:00"}, "30-minute"),
                      ({"action": "hold", "start": "25:00", "end": "02:00"}, "Invalid time"),
                      ({"action": "hold", "start": "01:00", "end": "02:00", "days": ["Funday"]}, "Unknown day"),
                      ({"action": "hold", "start": "01:00", "end": "02:00", "power_pct": 0}, "power_pct")]:
        err, msg = call(c, "create_rule", spec)
        assert err and why in msg, (spec, msg)
    assert rules() == []


def test_no_charge_rule_in_axle_window(ctl):
    c, _ = ctl
    ds.AXLE_ENABLED = True
    ds.AXLE_NO_CHARGE_WINDOW = ("16:00", "19:00")
    err, msg = call(c, "create_rule", {"action": "charge", "start": "18:30", "end": "20:00",
                                       "target_soc": 60})
    assert err and "no-charge window" in msg
    assert not call(c, "create_rule", {"action": "charge", "start": "19:00", "end": "20:00",
                                       "target_soc": 60})[0]
    assert not call(c, "create_rule", {"action": "hold", "start": "16:00", "end": "19:00"})[0]


def test_update_and_delete_rule(ctl):
    c, _ = ctl
    rid = add_rule("charge", "02:00", "05:00", 95)
    err, d = call(c, "update_rule", {"rule_id": rid, "start": "01:30", "power_pct": 60,
                                     "days": ["Sat", "Sun"]})
    assert not err
    assert rules() == [("charge", "01:30", "05:00", 96, 95, 30, True)]
    err, d = call(c, "update_rule", {"rule_id": rid, "action": "hold"})
    assert not err and rules()[0][4] is None
    err, d = call(c, "delete_rule", {"rule_id": rid})
    assert not err and rules() == []
    call(c, "undo_schedule_change")
    assert len(rules()) == 1


def test_power_rounds_down_and_shows_in_text(ctl):
    c, _ = ctl
    rid = add_rule("export", "16:00", "19:00", 40)
    err, d = call(c, "update_rule", {"rule_id": rid, "power_pct": 75})
    assert not err and rules()[0][5] == 37                      # 74%, never more than asked
    assert d["message"].endswith("rule %d (export 16:00-19:00 to 40%% at 100%% power) "
                                 "changed to rule %d (export 16:00-19:00 to 40%% at 74%% power)"
                                 % (rid, rid))
    err, d = call(c, "update_rule", {"rule_id": rid, "power_pct": 1})
    assert not err and rules()[0][5] == 1                       # floor of 1 = 2%
    hold = add_rule("hold", "05:00", "16:00", None)
    err, d = call(c, "set_rule_enabled", {"rule_id": hold, "enabled": False})
    assert "rule %d (hold 05:00-16:00) switched off" % hold in d["message"]


def test_create_rule_limit(ctl):
    c, _ = ctl
    for h in range(ds._MCP_MAX_RULES):
        add_rule("hold", f"{h:02d}:00", f"{h:02d}:30", None)
    err, msg = call(c, "create_rule", {"action": "hold", "start": "21:00", "end": "21:30"})
    assert err and "already has" in msg


def test_schedule_settings_and_undo(ctl):
    c, _ = ctl
    err, d = call(c, "set_schedule_settings", {"baseline": "storage", "baseline_reserve": 30})
    assert not err and ds.SCHEDULER_BASELINE == "storage" and ds.SCHEDULER_BASELINE_SOC_RESERVE == 30
    call(c, "undo_schedule_change")
    assert ds.SCHEDULER_BASELINE == "eco" and ds.SCHEDULER_BASELINE_SOC_RESERVE == 40
    assert call(c, "set_schedule_settings", {})[0]
    assert call(c, "set_schedule_settings", {"baseline": "turbo"})[0]


def test_reserve_cannot_rise_above_an_export_rule(ctl):
    c, _ = ctl
    add_rule("export", "16:00", "19:00", 40)
    err, msg = call(c, "set_schedule_settings", {"baseline_reserve": 50})
    assert err and "Raise its target" in msg and ds.SCHEDULER_BASELINE_SOC_RESERVE == 40


def test_rule_target_change_can_be_undone(ctl):
    c, _ = ctl
    rid = add_rule("charge", "02:00", "05:00", 95)
    call(c, "set_rule_target", {"rule_id": rid, "target_soc": 70})
    call(c, "undo_schedule_change")
    assert rules()[0][4] == 95
