r"""Tests for EV off-peak pricing (#62): import while the EV charges is costed
at the off-peak rate, as on Intelligent Octopus Go.

Run:  venv\Scripts\python.exe -m pytest tests\test_ev_offpeak.py
"""
import os
import sys
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import dashboard_server as ds  # noqa: E402

_PATCHED = ("_CONFIG_PATH", "_authorised", "DB_PATH", "EV_ENABLED", "TARIFF_SOURCE",
            "TARIFF_TOU", "TARIFF_IMPORT_P", "TARIFF_EXPORT_P", "TARIFF_STANDING_P",
            "TARIFF_EV_OFFPEAK", "TARIFF_EV_OFFPEAK_P", "_tariff_dirty")

GO_WINDOW = [{"name": "Off-peak", "start": "23:30", "end": "05:30",
              "rate_p": 7.0, "export_rate_p": 0.0}]


@pytest.fixture
def env(tmp_path):
    saved = {k: getattr(ds, k) for k in _PATCHED}
    cfgp = tmp_path / "config.ini"
    cfgp.write_text("[server]\nweb_port = 7890\n")
    ds._CONFIG_PATH = str(cfgp)
    ds._authorised = lambda: True
    ds.DB_PATH = tmp_path / "history.db"
    ds.init_db()
    ds.EV_ENABLED = True
    ds.TARIFF_SOURCE = "manual"
    ds.TARIFF_TOU = [dict(w) for w in GO_WINDOW]
    ds.TARIFF_IMPORT_P, ds.TARIFF_EXPORT_P, ds.TARIFF_STANDING_P = 25.0, 15.0, 0.0
    ds.TARIFF_EV_OFFPEAK, ds.TARIFF_EV_OFFPEAK_P = True, 0.0
    yield ds.app.test_client(), cfgp
    for k, v in saved.items():
        setattr(ds, k, v)


def _at(day, hhmm):
    return datetime.strptime(f"{day} {hhmm}", "%Y-%m-%d %H:%M").timestamp()


def _day_with_ev_charge(day, ev_w=7000, grid_w=7500, starts=None):
    """One hour of import at 14:00-15:00 (peak) with the EV charging, plus one
    hour at 18:00-19:00 with no EV. 60 s snapshots; register = 15 kWh."""
    rows = []
    starts = starts or (_at(day, "14:00"), _at(day, "18:00"))
    for t0, ev in zip(starts, (ev_w, None)):
        for i in range(61):
            rows.append((int(t0 + i * 60), grid_w, 1, 0, ev, 15.0, 0.0))
    with ds._db() as conn:
        conn.executemany(
            "INSERT INTO snapshots (ts, grid_w, grid_importing, grid_exporting, ev_w, "
            "grid_in_today, grid_out_today) VALUES (?,?,?,?,?,?,?)", rows)
        conn.commit()


def _cost(day):
    ds._batch_compute_and_store_costs([day])
    with ds._db() as conn:
        return conn.execute("SELECT import_cost_p FROM daily_costs WHERE date=?",
                            (day,)).fetchone()[0]


def test_rate_off_none_explicit_and_cheapest(env):
    ds.TARIFF_EV_OFFPEAK = False
    assert ds._ev_offpeak_rate() is None
    ds.TARIFF_EV_OFFPEAK = True
    assert ds._ev_offpeak_rate() == 7.0                # cheapest window rate
    ds.TARIFF_EV_OFFPEAK_P = 8.5
    assert ds._ev_offpeak_rate() == 8.5                # explicit rate wins
    ds.TARIFF_EV_OFFPEAK_P, ds.TARIFF_TOU = 0.0, []
    assert ds._ev_offpeak_rate() is None               # nothing to take it from


def test_import_rate_needs_charging_and_is_never_dearer(env):
    day = "2026-11-10"
    peak = _at(day, "14:30")
    assert ds._ev_import_rate(peak, None) is None
    assert ds._ev_import_rate(peak, 200) is None       # idle / trickle
    assert ds._ev_import_rate(peak, 7000) == 7.0
    ds.TARIFF_EV_OFFPEAK_P = 30.0                      # dearer than peak
    assert ds._ev_import_rate(peak, 7000) == 25.0


def test_history_cost_prices_ev_hour_at_offpeak(env):
    day = (datetime.now().date() - timedelta(days=3)).isoformat()
    _day_with_ev_charge(day)
    # 7.5 kWh EV hour at 7p + rest of the 15 kWh register at 25p
    assert _cost(day) == pytest.approx(7.5 * 7.0 + 7.5 * 25.0, rel=1e-3)


def test_history_cost_unchanged_when_off(env):
    ds.TARIFF_EV_OFFPEAK = False
    day = (datetime.now().date() - timedelta(days=3)).isoformat()
    _day_with_ev_charge(day)
    assert _cost(day) == pytest.approx(15.0 * 25.0, rel=1e-3)


def test_flat_tariff_with_explicit_rate(env):
    ds.TARIFF_TOU = []
    ds.TARIFF_EV_OFFPEAK_P = 7.5
    day = (datetime.now().date() - timedelta(days=3)).isoformat()
    _day_with_ev_charge(day)
    assert _cost(day) == pytest.approx(7.5 * 7.5 + 7.5 * 25.0, rel=1e-3)


def test_today_recompute_uses_ev_rate(env):
    now = datetime.now()
    if now.hour < 3:
        pytest.skip("needs two hours of today behind us")
    ds.TARIFF_TOU, ds.TARIFF_EV_OFFPEAK_P = [], 7.0     # flat 25p, so time of day is irrelevant
    t = now.timestamp()
    _day_with_ev_charge(now.date().isoformat(), starts=(t - 7300, t - 3650))
    ds._recompute_today_cost(15.0, 0.0)
    assert ds._today_import_cost_p == pytest.approx(7.5 * 7.0 + 7.5 * 25.0, rel=1e-3)


def test_settings_round_trip_and_clear_cached_costs(env):
    client, cfgp = env
    with ds._db() as conn:
        conn.execute("INSERT INTO daily_costs (date, import_cost_p) VALUES ('2026-11-01', 99)")
        conn.commit()
    r = client.post("/api/tariff", json={"ev_offpeak": True, "ev_offpeak_rate_p": 8.5})
    assert r.get_json()["ok"]
    assert "ev_offpeak = yes" in cfgp.read_text()
    assert "ev_offpeak_rate_p = 8.5" in cfgp.read_text()
    with ds._db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM daily_costs").fetchone()[0] == 0
    g = client.get("/api/tariff").get_json()
    assert g["ev_offpeak"] is True and g["ev_offpeak_effective_p"] == 8.5 and g["ev_enabled"]


@pytest.mark.parametrize("bad", [-1, 201, "abc"])
def test_settings_reject_bad_rate(env, bad):
    client, _ = env
    r = client.post("/api/tariff", json={"ev_offpeak_rate_p": bad})
    assert r.status_code == 400
