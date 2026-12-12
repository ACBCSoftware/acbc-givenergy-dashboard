r"""Tests for the EV charger and heat pump split of Home (#62).

Run:  venv\Scripts\python.exe -m pytest tests\test_ev_heatpump.py
"""
import configparser
import io
import json
import os
import sys
import time
import urllib.error

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import dashboard_server as ds  # noqa: E402

# Real replies from a tester's Zappi (serials removed), charging and idle.
ZAPPI_CHARGING = {"zappi": [{"deviceClass": "ZAPPI", "sno": 1, "ectp1": 7192, "ectt1": "Internal Load",
                             "div": 7192, "grd": 10957, "sta": 4, "pst": "C2", "zmo": 3, "che": 2.99}]}
ZAPPI_IDLE = {"zappi": [{"deviceClass": "ZAPPI", "sno": 1, "ectp1": 0, "div": 0, "grd": 0,
                         "sta": 1, "pst": "A", "zmo": 3, "che": 15.01}]}


def emon_inputs(value=774.2, age=5):
    now = time.time()
    return [
        {"id": "117", "nodeid": "heatpump", "name": "electric_Power", "value": value, "time": now - age},
        {"id": "127", "nodeid": "heatpump", "name": "heatmeter_Power", "value": 4317, "time": now - age},
        {"id": "3", "nodeid": "sensors", "name": "DHW Top temp", "value": 45.5, "time": now - age},
    ]


_PATCHED = ("_CONFIG_PATH", "_authorised", "DB_PATH", "EV_ENABLED", "EV_HUB_SERIAL", "EV_API_KEY",
            "HP_ENABLED", "HP_EMONCMS_URL", "HP_API_KEY", "HP_INPUT", "_myenergi_host",
            "_emoncms_inputs", "HOME_EXCLUDES_LOADS")


@pytest.fixture
def env(tmp_path):
    saved = {k: getattr(ds, k) for k in _PATCHED}
    cfgp = tmp_path / "config.ini"
    cfgp.write_text("[server]\nweb_port = 7890\n")
    ds._CONFIG_PATH = str(cfgp)
    ds._authorised = lambda: True
    ds.DB_PATH = tmp_path / "history.db"
    ds.init_db()
    ds.EV_ENABLED = ds.HP_ENABLED = False
    ds.EV_HUB_SERIAL = ds.EV_API_KEY = ds.HP_EMONCMS_URL = ds.HP_API_KEY = ds.HP_INPUT = ""
    ds._myenergi_host = None
    ds._ef_kwh_cache.clear()
    ds._ev.off(); ds._hp.off()
    yield ds.app.test_client(), cfgp
    for k, v in saved.items():
        setattr(ds, k, v)
    ds._ev.off(); ds._hp.off()
    ds._ef_kwh_cache.clear()


# ── myenergi ──────────────────────────────────────────────────────────────────

def test_zappi_charging_and_idle():
    w, d = ds._zappi_parse(ZAPPI_CHARGING)
    assert w == 7192 and d["plug"] == "charging" and d["mode"] == "Eco+" and d["session_kwh"] == 2.99
    w, d = ds._zappi_parse(ZAPPI_IDLE)
    assert w == 0 and d["plug"] == "not connected"


def test_two_zappis_add_up_and_none_is_an_error():
    two = {"zappi": ZAPPI_CHARGING["zappi"] + [dict(ZAPPI_CHARGING["zappi"][0], div=1000)]}
    assert ds._zappi_parse(two)[0] == 8192
    with pytest.raises(ds._LoadError):
        ds._zappi_parse({"eddi": []})


class _Resp(io.BytesIO):
    def __init__(self, body, headers):
        super().__init__(json.dumps(body).encode())
        self.headers = headers

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def fake_opener(monkeypatch, replies, seen):
    class Opener:
        def open(self, req, timeout=None):
            seen.append(req.full_url)
            r = replies.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
    monkeypatch.setattr(ds.urllib.request, "build_opener", lambda *a: Opener())


def test_myenergi_follows_its_own_servers_only(env, monkeypatch):
    seen = []
    fake_opener(monkeypatch, [
        _Resp(ZAPPI_IDLE, {"X_MYENERGI-asn": "s18.myenergi.net"}),
        _Resp(ZAPPI_IDLE, {"X_MYENERGI-asn": "evil.example.com"}),
    ], seen)
    ds._myenergi_get("/cgi-jstatus-Z")
    assert ds._myenergi_host == "https://s18.myenergi.net"
    ds._myenergi_get("/cgi-jstatus-Z")
    assert seen == ["https://director.myenergi.net/cgi-jstatus-Z",
                    "https://s18.myenergi.net/cgi-jstatus-Z"]
    assert ds._myenergi_host == "https://s18.myenergi.net"     # bad asn ignored


def test_myenergi_bad_key_and_moved_account(env, monkeypatch):
    seen = []
    err = lambda code: urllib.error.HTTPError("u", code, "x", {}, None)
    fake_opener(monkeypatch, [err(401)], seen)
    with pytest.raises(ds._LoadError, match="rejected"):
        ds._myenergi_get("/cgi-jstatus-Z")
    ds._myenergi_host = "https://s18.myenergi.net"
    fake_opener(monkeypatch, [err(500), _Resp(ZAPPI_IDLE, {})], seen)
    ds._myenergi_get("/cgi-jstatus-Z")                          # retried at the director
    assert seen[-1].startswith("https://director.myenergi.net")


# ── EmonCMS ───────────────────────────────────────────────────────────────────

def test_heat_pump_input_by_name_or_id(env, monkeypatch):
    monkeypatch.setattr(ds, "_emoncms_inputs", lambda url, key: emon_inputs())
    ds.HP_EMONCMS_URL = "http://emonpi"
    for want in ("heatpump/electric_Power", "117"):
        ds.HP_INPUT = want
        w, d = ds._hp_read()
        assert w == 774.2 and d["input"] == "heatpump/electric_Power"
    ds.HP_INPUT = "heatpump/nope"
    with pytest.raises(ds._LoadError, match="no input"):
        ds._hp_read()


def test_heat_pump_stale_input_is_an_error(env, monkeypatch):
    monkeypatch.setattr(ds, "_emoncms_inputs", lambda url, key: emon_inputs(age=3600))
    ds.HP_EMONCMS_URL, ds.HP_INPUT = "http://emonpi", "117"
    with pytest.raises(ds._LoadError, match="hasn't updated"):
        ds._hp_read()


def test_emoncms_refusal_is_reported(env, monkeypatch):
    class R(_Resp):
        pass
    monkeypatch.setattr(ds.urllib.request, "urlopen",
                        lambda req, timeout=None: R({"success": False, "message": "Invalid API key"}, {}))
    with pytest.raises(ds._LoadError, match="Invalid API key"):
        ds._emoncms_inputs("http://emonpi", "bad")


# ── readings, storage and kWh ─────────────────────────────────────────────────

def test_source_goes_unknown_when_stale_never_zero():
    s = ds._LoadSource("x", max_age=60)
    assert s.power_w() is None
    s.ok(-5, {})
    assert s.power_w() == 0                                     # negative clamps
    s.ok(900, {})
    assert s.power_w() == 900
    s.at -= 120
    assert s.power_w() is None                                  # stale = unknown


def _snap(ts, home=3000):
    return {"ts": ts, "solar_w": 0, "home_w": home, "battery_w": 0,
            "battery_charging": 0, "battery_discharging": 0, "grid_w": home,
            "grid_importing": 1, "grid_exporting": 0, "soc": 50,
            "solar_today": 0.0, "grid_in_today": 1.0, "grid_out_today": 0.0,
            "bat_chg_today": 0.0, "bat_dis_today": 0.0}


def test_snapshots_store_parts_and_today_kwh(env):
    ds._ev.ok(7200, {})
    ds._hp.ok(800, {})
    t0 = int(time.time()) - 3600
    for i in range(0, 3600, 60):                                 # one hour, every minute
        ds._log_snapshot(_snap(t0 + i, home=9000))
    ds._ev.off()                                                 # charger drops off
    ds._log_snapshot(_snap(t0 + 3600))
    with ds._db() as conn:
        last = conn.execute("SELECT ev_w, hp_w FROM snapshots ORDER BY ts DESC LIMIT 1").fetchone()
    assert last["ev_w"] is None and last["hp_w"] == 800          # unknown stays NULL
    day = time.strftime("%Y-%m-%d", time.localtime(t0 + 1800))
    ev = ds._load_kwh_for_day("ev_w", day)
    if time.strftime("%Y-%m-%d", time.localtime(t0)) == time.strftime("%Y-%m-%d", time.localtime(t0 + 3600)):
        assert ev == pytest.approx(7.2 * 59 / 60, rel=0.01)
    ds._ensure_daily_totals()
    with ds._db() as conn:
        tot = conn.execute("SELECT SUM(ev), SUM(hp) FROM daily_totals").fetchone()
    assert tot[0] == pytest.approx(7.2 * 59 / 60, rel=0.01)
    assert tot[1] == pytest.approx(0.8, rel=0.02)


def test_power_api_carries_parts(env):
    ds._ev.ok(7200, {})
    ts = int(time.time())
    ds._log_snapshot(_snap(ts))
    day = time.strftime("%Y-%m-%d", time.localtime(ts))
    c, _ = env
    d = c.get(f"/api/power?day={day}").get_json()
    assert d["points"][-1]["ev_w"] == 7200 and d["points"][-1]["hp_w"] is None
    assert "ev_kwh" in d and "hp_kwh" in d


# ── settings ──────────────────────────────────────────────────────────────────

def test_live_api_with_ev_and_heat_pump(env, monkeypatch):
    """Tester report: with the EV charger enabled /api/data returned 500, so
    the Live and Battery cards went blank. The Axle block assigned a local
    named _ev, which shadowed the EV source for the whole function."""
    client, _ = env
    monkeypatch.setattr(ds, "AXLE_ENABLED", False)
    monkeypatch.setattr(ds, "_cached", {"home_w": 9000, "soc": 17})
    ds.EV_ENABLED = ds.HP_ENABLED = True
    ds._ev.ok(7130, {"plug": "charging"})
    ds._hp.ok(1290, {})
    r = client.get("/api/data")
    assert r.status_code == 200
    d = r.get_json()
    assert d["ev_w"] == 7130 and d["hp_w"] == 1290 and d["home_w"] == 9000
    # And with Axle on as well.
    monkeypatch.setattr(ds, "AXLE_ENABLED", True)
    monkeypatch.setattr(ds, "_axle_event", None)
    r = client.get("/api/data")
    assert r.status_code == 200 and r.get_json()["ev_w"] == 7130


def test_hourly_rows_carry_parts(env):
    """The hourly bars get EV and heat pump kWh per hour, so the "Home without
    EV and heat pump" setting can take them off there too. They add up to the
    day's figure, and a day with no readings gets no extra keys."""
    ds._ev.ok(7200, {})
    day = "2026-10-01"
    t0 = int(time.mktime(time.strptime(day + " 10:00", "%Y-%m-%d %H:%M")))
    for i in range(0, 2 * 3600 + 60, 60):                       # 10:00 to 12:00
        ds._log_snapshot(_snap(t0 + i))
    hours = ds._hourly_rows(day)
    # The first reading has nothing before it, so 10:00-11:00 holds 59 minutes.
    assert hours[10]["ev_kwh"] == pytest.approx(7.2 * 59 / 60, rel=0.01)
    assert hours[11]["ev_kwh"] == pytest.approx(7.2, rel=0.01)
    assert hours[9]["ev_kwh"] == 0 and "hp_kwh" not in hours[10]
    assert sum(h["ev_kwh"] for h in hours) == pytest.approx(ds._load_kwh_for_day("ev_w", day), rel=0.001)
    assert "ev_kwh" not in ds._hourly_rows("2026-10-02")[10]


def test_home_excludes_loads_setting(env, monkeypatch):
    c, cfgp = env
    monkeypatch.setattr(ds, "_cached", {"home_w": 9000})
    assert c.get("/api/data").get_json()["home_excludes_loads"] is False
    r = c.post("/api/settings", json={"home_excludes_loads": True})
    assert r.status_code == 200
    assert "exclude_ev_heat_pump = yes" in cfgp.read_text()
    assert c.get("/api/settings").get_json()["home_excludes_loads"] is True
    d = c.get("/api/data").get_json()
    assert d["home_excludes_loads"] is True and d["home_w"] == 9000   # raw either way


def test_settings_validate(env):
    c, _ = env
    for bad in ({"ev_hub_serial": "12ab"}, {"hp_emoncms_url": "emonpi.local"},
                {"hp_input": "just a name"}, {"ev_api_key": "x\ny"}):
        r = c.post("/api/settings", json=bad)
        assert r.status_code == 400, bad
    r = c.post("/api/settings", json={"ev_enabled": True})
    assert r.status_code == 400 and "hub serial" in r.get_json()["error"]
    r = c.post("/api/settings", json={"hp_enabled": True, "hp_emoncms_url": "http://emonpi"})
    assert r.status_code == 400 and "input" in r.get_json()["error"]


def test_settings_save_keys_write_only(env):
    c, cfgp = env
    assert c.post("/api/settings", json={
        "ev_hub_serial": "12345678", "ev_api_key": "secretkey", "ev_enabled": True,
        "hp_emoncms_url": "http://192.168.1.50/", "hp_api_key": "readkey",
        "hp_input": "heatpump/electric_Power", "hp_enabled": True}).get_json()["ok"]
    assert ds.EV_ENABLED and ds.HP_ENABLED and ds.HP_EMONCMS_URL == "http://192.168.1.50"
    g = c.get("/api/settings").get_json()
    assert g["ev_configured"] and g["hp_configured"] and g["ev_hub_serial"] == "12345678"
    assert "secretkey" not in json.dumps(g) and "readkey" not in json.dumps(g)
    # a blank key on a later save keeps the stored one
    assert c.post("/api/settings", json={"ev_api_key": "", "hp_api_key": ""}).get_json()["ok"]
    cfg = configparser.ConfigParser()
    cfg.read(cfgp)
    assert cfg.get("ev", "api_key") == "secretkey" and cfg.get("heat_pump", "api_key") == "readkey"


def test_heatpump_test_lists_power_inputs(env, monkeypatch):
    c, _ = env
    monkeypatch.setattr(ds, "_emoncms_inputs", lambda url, key: emon_inputs())
    ds.HP_EMONCMS_URL = "http://emonpi"
    d = c.post("/api/heatpump/test").get_json()
    assert d["ok"] and d["power_w"] is None
    assert [x["input"] for x in d["candidates"]] == ["heatpump/electric_Power", "heatpump/heatmeter_Power"]
    ds.HP_INPUT = "117"
    d = c.post("/api/heatpump/test").get_json()
    assert d["power_w"] == 774.2 and d["input"] == "heatpump/electric_Power"


def test_ev_test_route(env, monkeypatch):
    c, _ = env
    assert c.post("/api/ev/test").status_code == 400
    ds.EV_HUB_SERIAL, ds.EV_API_KEY = "12345678", "k"
    monkeypatch.setattr(ds, "_ev_read", lambda: ds._zappi_parse(ZAPPI_CHARGING))
    d = c.post("/api/ev/test").get_json()
    assert d["ok"] and d["power_w"] == 7192 and d["plug"] == "charging"


# ── history views ─────────────────────────────────────────────────────────────

def _totals(rows):
    """Rows of (day, home-ish kWh, ev, hp) straight into the rollup. With no
    snapshots the rollup is left as is."""
    with ds._db() as conn:
        conn.executemany(
            "INSERT INTO daily_totals (day,last_ts,s,gi,go_,bc,bd,p,ev,hp) "
            "VALUES (?,0,2,20,0,5,5,0,?,?)", [(d, ev, hp) for d, ev, hp in rows])
        conn.commit()


def test_history_api_carries_ev_and_hp(env):
    _totals([("2026-10-01", 10.0, 4.0), ("2026-10-02", 0.0, 6.5)])
    c, _ = env
    day = c.get("/api/history?period=day").get_json()[0]
    assert day["period"] == "2026-10-02" and day["ev_kwh"] == 0 and day["hp_kwh"] == 6.5
    month = c.get("/api/history?period=month").get_json()[0]
    assert month["ev_kwh"] == 10.0 and month["hp_kwh"] == 10.5
    assert month["home_kwh"] == 44.0                     # unchanged: parts are not added on


def test_history_jump_to_date(env):
    """date= opens that day (Year in Review tiles) and hands back its offset,
    counted in days that have data, for Prev/Next to carry on from."""
    _totals([("2026-10-01", 0, 0), ("2026-10-03", 0, 0), ("2026-10-04", 0, 0)])
    c, _ = env
    d = c.get("/api/history?period=day&date=2026-10-01").get_json()[0]
    assert d["period"] == "2026-10-01" and d["offset"] == 2
    prev = c.get("/api/history?period=day&offset=1").get_json()[0]
    assert prev["period"] == "2026-10-03"
    d = c.get("/api/history?period=day&date=2026-10-02").get_json()[0]   # no data: the day before
    assert d["period"] == "2026-10-01"
    d = c.get("/api/history?period=day&date=nonsense").get_json()[0]     # ignored
    assert d["period"] == "2026-10-04" and "offset" not in d


def test_year_review_loads(env):
    _totals([("2026-10-01", 10.04, 4.0), ("2026-10-02", 0.0, 6.5)])
    d = ds._year_review_data(2026)
    assert d["loads"] == {"ev_kwh": 10.0, "hp_kwh": 10.5}


def test_ai_energy_history_parts(env):
    _totals([("2026-10-01", 10.0, 0.0)])
    out = ds._mcp_energy_history({"start_date": "2026-10-01", "end_date": "2026-10-01"})
    tot = out["total"]
    assert tot["ev_charging_kwh"] == 10.0 and "heat_pump_kwh" not in tot
    ds.HP_ENABLED = True
    out = ds._mcp_energy_history({"start_date": "2026-10-01", "end_date": "2026-10-01"})
    assert out["total"]["heat_pump_kwh"] == 0
