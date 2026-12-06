r"""Tests for schedule profiles (v3.6): stored whole schedules with a switch.

Run:  venv\Scripts\python.exe -m pytest tests\test_schedule_profiles.py
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import dashboard_server as ds  # noqa: E402

_PATCHED = ("_CONFIG_PATH", "_action_authorised", "DB_PATH", "SCHEDULER_ENABLED",
            "SCHEDULER_BASELINE", "SCHEDULER_BASELINE_SOC_RESERVE",
            "_PROFILES_PATH", "_PROFILE_UNDO_PATH")

WINTER = [
    {"action": "charge", "start": "02:00", "end": "05:00", "days_mask": 127,
     "target_soc": 95, "power_pct": 50},
    {"action": "hold", "start": "05:00", "end": "16:00", "days_mask": 127},
    {"action": "export", "start": "16:00", "end": "19:00", "days_mask": 127,
     "target_soc": 40, "power_pct": 50},
]
SUMMER = [
    {"action": "charge", "start": "02:00", "end": "05:00", "days_mask": 127,
     "target_soc": 30, "power_pct": 50},
]


@pytest.fixture
def c(tmp_path):
    saved = {k: getattr(ds, k) for k in _PATCHED}
    cfgp = tmp_path / "config.ini"
    cfgp.write_text("[server]\nweb_port = 7890\n")
    ds._CONFIG_PATH = str(cfgp)
    ds.DB_PATH = tmp_path / "history.db"
    ds.init_db()
    ds._action_authorised = lambda: True
    ds.SCHEDULER_ENABLED = True
    ds.SCHEDULER_BASELINE = "eco"
    ds.SCHEDULER_BASELINE_SOC_RESERVE = 40
    ds._PROFILES_PATH = tmp_path / "schedule_profiles.json"
    ds._PROFILE_UNDO_PATH = tmp_path / "schedule_profile_undo.json"
    yield ds.app.test_client()
    for k, v in saved.items():
        setattr(ds, k, v)


def put_rules(client, rules):
    with ds._db() as conn:
        conn.execute("DELETE FROM schedules")
        conn.commit()
    for r in rules:
        assert client.post("/api/schedules", json=r).get_json()["ok"]


def rules_now():
    return sorted((r["action"], r["start"], r["end"], r["target_soc"]) for r in ds._mcp_all_rules())


def events():
    with ds._db() as conn:
        return [r["message"] for r in conn.execute("SELECT message FROM event_log ORDER BY id")]


def save(client, name, **kw):
    return client.post("/api/schedules/profiles", json=dict(name=name, **kw)).get_json()


def test_empty_state(c):
    d = c.get("/api/schedules/profiles").get_json()
    assert d["ok"] and d["profiles"] == [] and d["current"] is None and d["undo"] is None


def test_save_marks_current_and_logs(c):
    put_rules(c, WINTER)
    d = save(c, "  Winter   (Flux) ")
    assert d["ok"] and d["current"] == "Winter (Flux)"
    p = d["profiles"][0]
    assert p["rules"] == 3 and p["baseline"] == "eco" and p["baseline_soc_reserve"] == 40
    assert "Schedule profile 'Winter (Flux)' saved" in events()[-1]


def test_switch_replaces_rules_and_settings_not_master(c):
    put_rules(c, SUMMER)
    ds._sched_set_config({"baseline_soc_reserve": 20})
    save(c, "Summer")
    put_rules(c, WINTER)
    ds._sched_set_config({"baseline_soc_reserve": 40, "baseline": "storage"})
    save(c, "Winter")
    ds._sched_set_config({"master_enabled": False})

    d = c.post("/api/schedules/profiles/apply", json={"name": "summer"}).get_json()
    assert d["ok"] and d["current"] == "Summer" and d["last_applied"] == "Summer"
    assert rules_now() == [("charge", "02:00", "05:00", 30)]
    assert ds.SCHEDULER_BASELINE_SOC_RESERVE == 20 and ds.SCHEDULER_BASELINE == "eco"
    assert ds.SCHEDULER_ENABLED is False                      # master untouched
    assert "Schedule switched to profile 'Summer' (1 rule)" in events()[-1]


def test_undo_puts_back_unsaved_schedule(c):
    put_rules(c, SUMMER)
    save(c, "Summer")
    put_rules(c, WINTER)                                      # not saved anywhere
    before = rules_now()
    d = c.post("/api/schedules/profiles/apply", json={"name": "Summer"}).get_json()
    assert d["undo"]["to"] == "Summer"
    d = c.post("/api/schedules/profiles/undo", json={}).get_json()
    assert d["ok"] and d["message"] == "the previous schedule"
    assert rules_now() == before and d["undo"] is None and d["current"] is None
    r = c.post("/api/schedules/profiles/undo", json={})
    assert r.status_code == 400


def test_undo_names_previous_profile(c):
    put_rules(c, WINTER)
    save(c, "Winter")
    put_rules(c, SUMMER)
    save(c, "Summer")
    c.post("/api/schedules/profiles/apply", json={"name": "Winter"})
    d = c.post("/api/schedules/profiles/undo", json={}).get_json()
    assert d["message"] == "profile 'Summer'" and d["current"] == "Summer"
    assert d["last_applied"] == "Summer"


def test_editing_after_switch_shows_changed(c):
    put_rules(c, WINTER)
    save(c, "Winter")
    rid = ds._mcp_all_rules()[0]["id"]
    c.post("/api/schedules", json=dict(WINTER[0], id=rid, target_soc=80))
    d = c.get("/api/schedules/profiles").get_json()
    assert d["current"] is None and d["last_applied"] == "Winter"


def test_rule_order_and_ids_do_not_matter(c):
    put_rules(c, WINTER)
    save(c, "Winter")
    put_rules(c, list(reversed(WINTER)))                      # same rules, new ids
    assert c.get("/api/schedules/profiles").get_json()["current"] == "Winter"


def test_duplicate_name_needs_overwrite(c):
    put_rules(c, WINTER)
    save(c, "Winter")
    put_rules(c, SUMMER)
    r = c.post("/api/schedules/profiles", json={"name": "WINTER"})
    assert r.status_code == 400 and "already" in r.get_json()["error"]
    d = save(c, "WINTER", overwrite=True)
    assert [p["name"] for p in d["profiles"]] == ["WINTER"] and d["profiles"][0]["rules"] == 1


def test_name_and_count_limits(c):
    assert c.post("/api/schedules/profiles", json={"name": "  "}).status_code == 400
    assert c.post("/api/schedules/profiles", json={"name": "x" * 31}).status_code == 400
    for i in range(ds._PROFILE_MAX):
        assert save(c, f"P{i}")["ok"]
    r = c.post("/api/schedules/profiles", json={"name": "one more"})
    assert r.status_code == 400 and "at most" in r.get_json()["error"]


def test_apply_unknown_profile_changes_nothing(c):
    put_rules(c, WINTER)
    before = rules_now()
    r = c.post("/api/schedules/profiles/apply", json={"name": "Nope"})
    assert r.status_code == 400 and rules_now() == before
    assert not ds._PROFILE_UNDO_PATH.exists()


def test_delete_keeps_schedule(c):
    put_rules(c, WINTER)
    save(c, "Winter")
    before = rules_now()
    d = c.post("/api/schedules/profiles/delete", json={"name": "winter"}).get_json()
    assert d["ok"] and d["profiles"] == [] and d["last_applied"] is None
    assert rules_now() == before


def test_empty_profile_clears_rules(c):
    save(c, "Off season")                                     # no rules at all
    put_rules(c, WINTER)
    d = c.post("/api/schedules/profiles/apply", json={"name": "Off season"}).get_json()
    assert d["ok"] and rules_now() == []
    assert "(0 rules)" in events()[-1]


def test_corrupt_file_reads_as_empty(c):
    ds._PROFILES_PATH.write_text("{not json", encoding="utf-8")
    assert c.get("/api/schedules/profiles").get_json()["profiles"] == []
    assert save(c, "Winter")["ok"]
    assert json.loads(ds._PROFILES_PATH.read_text(encoding="utf-8"))["profiles"]["Winter"]


def test_needs_auth(c):
    ds._action_authorised = lambda: False
    assert c.get("/api/schedules/profiles").status_code == 401
    assert c.post("/api/schedules/profiles/apply", json={"name": "x"}).status_code == 401
