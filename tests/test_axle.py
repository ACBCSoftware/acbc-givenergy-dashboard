r"""Unit tests for the Axle Energy feed and event planner (no network/inverter).

Run:  venv\Scripts\python.exe -m pytest tests\test_axle.py
"""
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import dashboard_server as ds  # noqa: E402

_ORIG = {k: getattr(ds, k) for k in (
    "MAX_DISCHARGE_W", "MAX_CHARGE_W", "SCHEDULER_BASELINE_SOC_RESERVE", "AXLE_MIN_SOC",
    "AXLE_MAX_SOC", "AXLE_DEEP_FLOOR_WINDOW", "AXLE_NO_CHARGE_WINDOW", "_log_event", "_axle_event")}
CAP = 19.0   # kWh


def setup_function(_):
    ds.MAX_DISCHARGE_W = ds.MAX_CHARGE_W = 3000
    ds.SCHEDULER_BASELINE_SOC_RESERVE = 40
    ds.AXLE_MIN_SOC, ds.AXLE_MAX_SOC = 20, 100
    ds.AXLE_DEEP_FLOOR_WINDOW = ("19:00", "02:00")
    ds.AXLE_NO_CHARGE_WINDOW = ("16:00", "19:00")
    ds._axle_finished.clear()


def teardown_function(_):
    for k, v in _ORIG.items():
        setattr(ds, k, v)
    ds._axle_finished.clear()


def T(day, h, m=0):
    """Local epoch on Dec <day> 2026."""
    return datetime(2026, 12, day, h, m).timestamp()


def ev(s, e, typ="export", opted_out=False):
    return {"start": s, "end": e, "type": typ, "opted_out": opted_out, "updated_at": None}


CHARGE_0200 = {"enabled": True, "action": "charge", "start": "02:00", "end": "05:00",
               "days_mask": 127, "target_soc": 95, "power_pct": 50}
HOLD = {"mode": "hold"}
ECO = {"mode": "baseline"}
PEAK = {"mode": "export", "stop_soc": 40, "power_pct": 50, "slot_start": "16:00", "slot_end": "19:00"}


PREP = "Getting ready for the Axle event "     # + the event's day and start time


def is_prep(o):
    return isinstance(o, dict) and o["axle"].startswith(PREP)


def is_prep_hold(o):
    return is_prep(o) and o["mode"] == "hold" and len(o) == 2


def plan(base, e, now, soc, rules=()):
    return ds._axle_plan(base, e, now, soc, list(rules), CAP)


# ── feed parsing ──────────────────────────────────────────────────────────────

def test_parse_empty_feed():
    assert ds._axle_parse({"start_time": None, "end_time": None, "import_export": None,
                           "opted_out": False, "updated_at": "2026-12-04T09:09:28+00:00"}) is None


def test_parse_event():
    e = ds._axle_parse({"start_time": "2026-12-04T18:00:00+00:00",
                        "end_time": "2026-12-04T19:00:00Z", "import_export": "export",
                        "opted_out": False, "updated_at": "x"})
    assert e["end"] - e["start"] == 3600 and e["type"] == "export" and not e["opted_out"]


def test_parse_rejects_backwards_event():
    assert ds._axle_parse({"start_time": "2026-12-04T19:00:00Z",
                           "end_time": "2026-12-04T18:00:00Z"}) is None


# ── event tracking ────────────────────────────────────────────────────────────

def test_update_announce_cancel_and_in_progress():
    logged = []
    ds._log_event = lambda kind, msg: logged.append(msg)
    ds._axle_event = None
    e = ev(T(4, 18), T(4, 19))
    ds._axle_update(e, T(4, 9))
    assert ds._axle_event == e and "announced" in logged[-1]
    ds._axle_update(dict(e), T(4, 9, 10))
    assert len(logged) == 1                       # unchanged: no repeat
    ds._axle_update(None, T(4, 18, 20))           # feed moved on mid-event
    assert ds._axle_event == e
    ds._axle_update(None, T(4, 19, 1))            # ended
    assert ds._axle_event is None and ds._axle_finished == [e]
    ds._axle_update(ev(T(5, 18), T(5, 19)), T(5, 9))
    ds._axle_update(None, T(5, 10))
    assert ds._axle_event is None and "cancelled" in logged[-1]


# ── planner ───────────────────────────────────────────────────────────────────

def test_during_peak_event_exports_to_normal_reserve():
    o = plan(PEAK, ev(T(4, 18), T(4, 19)), T(4, 18, 10), 60)
    assert o["mode"] == "export" and o["stop_soc"] == 40
    assert (o["slot_start"], o["slot_end"]) == ("18:00", "19:00") and o["axle"]


def test_evening_event_may_use_the_reserve():
    o = plan(ECO, ev(T(4, 19, 30), T(4, 20, 30)), T(4, 19, 40), 45)
    assert o["mode"] == "export" and o["stop_soc"] == 20


def test_peak_export_keeps_enough_for_later_peak_event():
    o = plan(PEAK, ev(T(4, 18), T(4, 19)), T(4, 16, 30), 75)
    assert o["stop_soc"] == 56                    # 40 + 3 kWh / 19 kWh
    assert o["axle"] == PREP + "Fri 18:00"        # labelled as getting ready, not the event


def test_peak_export_untouched_when_a_charge_comes_first():
    # 14 Dec 2026: the 16:00 peak export stopped at 56% for the next day's 16:00
    # event, though the 01:00 charge refills the battery before it.
    charge_0100 = {**CHARGE_0200, "start": "01:00"}
    e = ev(T(5, 16), T(5, 17))
    assert plan(PEAK, e, T(4, 16), 95, [charge_0100]) is None
    assert plan(PEAK, e, T(4, 16), 95)["stop_soc"] == 56      # no charge: still kept


def test_no_hold_before_a_scheduled_charge():
    e = ev(T(5, 4), T(5, 5))
    assert plan(ECO, e, T(4, 22, 30), 80, [CHARGE_0200]) is None
    assert is_prep_hold(plan(ECO, e, T(4, 22, 30), 80))


def test_peak_export_untouched_when_evening_event_needs_less():
    assert plan(PEAK, ev(T(4, 19, 30), T(4, 20, 30)), T(4, 16, 30), 75) is None   # needs 36


def test_overnight_charge_target_raised():
    base = {"mode": "charge", "target_soc": 60, "power_pct": 50,
            "slot_start": "02:00", "slot_end": "05:00"}
    o = plan(base, ev(T(5, 8), T(5, 10)), T(5, 2, 10), 45)
    assert o["target_soc"] == 72                  # 40 + 2 h x 3 kW / 19 kWh


def test_ceiling_caps_target():
    ds.AXLE_MAX_SOC = 70
    base = {"mode": "charge", "target_soc": 60}
    assert plan(base, ev(T(5, 8), T(5, 10)), T(5, 2, 10), 45)["target_soc"] == 70


def test_day_top_up_charges_as_late_as_possible():
    e = ev(T(4, 15, 30), T(4, 16, 30))
    assert plan(HOLD, e, T(4, 10), 50) is None
    o = plan(HOLD, e, T(4, 14, 45), 50)
    assert o["mode"] == "charge" and o["target_soc"] == 56
    assert (o["slot_start"], o["slot_end"]) == ("14:30", "15:30")


def test_top_up_must_finish_before_the_peak():
    e = ev(T(4, 19, 30), T(4, 20, 30))            # needs 36
    assert plan(HOLD, e, T(4, 15), 30) is None
    o = plan(HOLD, e, T(4, 15, 15), 30)
    assert o["mode"] == "charge" and o["slot_end"] == "16:00"


def test_never_charges_in_the_peak():
    o = plan(ECO, ev(T(4, 19, 30), T(4, 20, 30)), T(4, 17), 25)
    assert is_prep_hold(o)    # holds, no charge


def test_after_peak_top_up_before_evening_event():
    o = plan(ECO, ev(T(4, 19, 30), T(4, 20, 30)), T(4, 19, 5), 30)
    assert o["mode"] == "charge" and (o["slot_start"], o["slot_end"]) == ("19:00", "19:30")


def test_waits_for_the_overnight_charge():
    assert plan(ECO, ev(T(5, 8), T(5, 9)), T(4, 22), 40, [CHARGE_0200]) is None


def test_holds_instead_of_eco_in_the_last_6_hours():
    assert is_prep_hold(plan(ECO, ev(T(4, 22), T(4, 23)), T(4, 19, 30), 80))
    assert plan(ECO, ev(T(5, 8), T(5, 9)), T(4, 19, 30), 80) is None


def test_ignored_events():
    for e in (ev(T(4, 18), T(4, 19), typ="import"),
              ev(T(4, 18), T(4, 19), opted_out=True),
              ev(T(5, 18), T(5, 19))):            # > 24 h away
        assert plan(PEAK, e, T(4, 16, 30), 75) is None
    assert plan(PEAK, ev(T(4, 18), T(4, 19)), T(4, 19, 1), 40) is None   # over


def test_next_window_start():
    w = ("16:00", "19:00")
    assert ds._next_window_start(w, T(4, 15)) == T(4, 16)
    assert ds._next_window_start(w, T(4, 17)) == T(4, 17)
    assert ds._next_window_start(w, T(4, 20)) == T(5, 16)


# ── Settings endpoints ────────────────────────────────────────────────────────

import configparser   # noqa: E402
import pytest         # noqa: E402


@pytest.fixture
def client(tmp_path):
    saved = {k: getattr(ds, k) for k in (
        "_CONFIG_PATH", "_authorised", "AXLE_ENABLED", "AXLE_TOKEN", "AXLE_MIN_SOC", "AXLE_MAX_SOC",
        "AXLE_DEEP_FLOOR_WINDOW", "AXLE_NO_CHARGE_WINDOW", "_axle_fetch", "_axle_status", "_axle_event")}
    cfgp = tmp_path / "config.ini"
    cfgp.write_text("[server]\nport = 7890\n")
    ds._CONFIG_PATH = str(cfgp)
    ds._authorised = lambda: True
    ds.AXLE_ENABLED, ds.AXLE_TOKEN = False, ""
    ds._axle_wake.clear()
    yield ds.app.test_client(), cfgp
    for k, v in saved.items():
        setattr(ds, k, v)


def _read(cfgp):
    c = configparser.ConfigParser()
    c.read(cfgp)
    return c


def test_settings_save_axle(client):
    c, cfgp = client
    r = c.post("/api/settings", json={
        "axle_token": "Bearer abc.def-1_2", "axle_enabled": True, "axle_min_soc": 15,
        "axle_max_soc": 98, "axle_deep_floor_window": "19:30-2:00",
        "axle_no_charge_window": "16:00-19:00"})
    assert r.get_json()["ok"]
    assert ds.AXLE_ENABLED and ds.AXLE_TOKEN == "abc.def-1_2"
    assert ds.AXLE_MIN_SOC == 15 and ds.AXLE_MAX_SOC == 98
    assert ds.AXLE_DEEP_FLOOR_WINDOW == ("19:30", "02:00")
    assert ds._axle_wake.is_set()                  # polls straight away
    cfg = _read(cfgp)
    assert cfg.get("axle", "token") == "abc.def-1_2"
    assert cfg.get("axle", "deep_floor_window") == "19:30-02:00"
    g = c.get("/api/settings").get_json()
    assert g["axle_configured"] and "abc" not in str(g)   # token never sent back


def test_blank_token_keeps_existing(client):
    c, cfgp = client
    ds.AXLE_TOKEN = "kept"
    assert c.post("/api/settings", json={"axle_token": "", "axle_enabled": True}).get_json()["ok"]
    assert ds.AXLE_TOKEN == "kept"


def test_enable_needs_a_token(client):
    c, _ = client
    r = c.post("/api/settings", json={"axle_enabled": True})
    assert r.status_code == 400 and not ds.AXLE_ENABLED


def test_bad_window_rejected(client):
    c, _ = client
    r = c.post("/api/settings", json={"axle_no_charge_window": "4pm-7pm"})
    assert r.status_code == 400 and ds.AXLE_NO_CHARGE_WINDOW == ("16:00", "19:00")


def test_disable_clears_event(client):
    c, _ = client
    ds.AXLE_ENABLED, ds.AXLE_TOKEN = True, "t"
    ds._axle_event = ev(T(4, 18), T(4, 19))
    assert c.post("/api/settings", json={"axle_enabled": False}).get_json()["ok"]
    assert ds._axle_event is None and ds._axle_status == "off"


def test_axle_test_endpoint(client):
    c, _ = client
    assert c.post("/api/axle/test").status_code == 400          # no token yet
    ds.AXLE_TOKEN = "t"
    ds._axle_fetch = lambda: {"start_time": "2026-12-04T18:00:00Z", "end_time": "2026-12-04T19:00:00Z",
                              "import_export": "export", "opted_out": False}
    j = c.post("/api/axle/test").get_json()
    assert j["ok"] and "export" in j["event"]
    def denied():
        raise ds.urllib.error.HTTPError("u", 401, "no", {}, None)
    ds._axle_fetch = denied
    r = c.post("/api/axle/test")
    assert r.status_code == 502 and "rejected" in r.get_json()["error"]
