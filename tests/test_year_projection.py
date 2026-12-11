r"""Unit tests for the Year in Review annual cost projection.

History:
- v3.2 (#53 follow-up): scaling the recorded days' own £/kWh ratio up to a
  full year turned a summer-only install into a projected net EARNER. The fix
  netted the seasonal curves' monthly solar against consumption for days not
  yet recorded (`_remaining_import_export_kwh`).
- Dec 2026 (tester feedback): that curve netting priced winter as pure import
  at the all-day average rate with no export, blind to a battery charging in
  the cheap window and exporting in the evening, so a Flux household's
  December came out too dear. The remaining days now use, in order: the same
  date last year scaled by this year's change, the household's own recent
  per-day import and export, and only then the curves. Today is still
  part-way through, so it is estimated rather than counted as "to date".

Run: venv\Scripts\python.exe -m pytest tests\test_year_projection.py
"""
import os
import sys
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import dashboard_server as ds  # noqa: E402

_PATCHED = ("DB_PATH", "TARIFF_SOURCE", "TARIFF_TOU", "TARIFF_IMPORT_P",
            "TARIFF_EXPORT_P", "TARIFF_STANDING_P", "YR_CONSUMPTION_OVERRIDE_KWH",
            "YR_SOLAR_OVERRIDE_KWH", "datetime")


@pytest.fixture
def db(tmp_path):
    saved = {k: getattr(ds, k) for k in _PATCHED}
    ds.DB_PATH = tmp_path / "history.db"
    ds.init_db()
    ds.YR_CONSUMPTION_OVERRIDE_KWH = 0.0
    ds.YR_SOLAR_OVERRIDE_KWH = 0.0
    yield
    for k, v in saved.items():
        setattr(ds, k, v)


def _set_flat_tariff(import_p, export_p, standing_p=0.0):
    ds.TARIFF_SOURCE     = "manual"
    ds.TARIFF_TOU        = []
    ds.TARIFF_IMPORT_P   = import_p
    ds.TARIFF_EXPORT_P   = export_p
    ds.TARIFF_STANDING_P = standing_p


def _days(start, n):
    base = datetime.strptime(start, "%Y-%m-%d")
    return [(base + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(n)]


def _add(days, s=0.0, gi=0.0, go=0.0, imp=0.0, exp=0.0, costs=True):
    """daily_totals rows (home = s + gi - go) plus their daily_costs rows."""
    with ds._db() as conn:
        for d in days:
            conn.execute("INSERT OR REPLACE INTO daily_totals (day, last_ts, s, gi, go_) "
                         "VALUES (?,0,?,?,?)", (d, s, gi, go))
            if costs:
                conn.execute("INSERT OR REPLACE INTO daily_costs "
                             "(date, import_cost_p, export_income_p, standing_charge_p) "
                             "VALUES (?,?,?,0)", (d, imp, exp))
        conn.commit()


def _freeze(when):
    real = ds.datetime

    class _Fixed(real):
        @classmethod
        def now(cls, tz=None):
            return when
    ds.datetime = _Fixed


def _project(year, now):
    """Run the projection the way _year_review_data does, on the test DB."""
    _freeze(now)
    with ds._db() as conn:
        rows = list(conn.execute("SELECT day, s, gi, go_, bc, bd, p FROM daily_totals "
                                 "WHERE day LIKE ? ORDER BY day", (f"{year}-%",)))

    def home(r):
        return max(0.0, (r["s"] or 0) + (r["p"] or 0) + (r["gi"] or 0) + (r["bd"] or 0)
                   - (r["go_"] or 0) - (r["bc"] or 0))
    solar = sum((r["s"] or 0) + (r["p"] or 0) for r in rows)
    return ds._project_year_totals(year, rows, solar, home)


def test_rest_of_december_uses_recent_daily_cost(db):
    """The reported case: a whole year recorded, December partly done, no
    last-year data. The rest of December must be priced at the household's
    own recent import AND export per day - not the curve's winter netting,
    which gave December no export at all."""
    _set_flat_tariff(import_p=25.0, export_p=15.0)
    _add(_days("2026-01-01", 344), s=2.0, gi=8.0, imp=300.0, exp=200.0)  # to 10 Dec
    r = _project(2026, datetime(2026, 12, 11, 15, 0))
    # 344 recorded days + 21 remaining (11-31 Dec, today included) at 100p net.
    assert r["net_cost_p"] == pytest.approx(344 * 100 + 21 * 100)
    assert r["has_enough_data"] is True


def test_today_is_estimated_not_counted(db):
    """Today's part-day must not be counted in the to-date figures: its
    evening export has not happened yet. It is estimated like any other
    remaining day, so a lopsided part-day changes nothing."""
    _set_flat_tariff(import_p=25.0, export_p=15.0)
    _add(_days("2026-01-01", 344), s=2.0, gi=8.0, imp=300.0, exp=200.0)
    before = _project(2026, datetime(2026, 12, 11, 15, 0))["net_cost_p"]
    _add(["2026-12-11"], s=1.0, gi=20.0, imp=900.0, exp=0.0)   # morning: imports only
    after = _project(2026, datetime(2026, 12, 11, 15, 0))["net_cost_p"]
    assert after == pytest.approx(before)


def test_last_year_same_dates_scaled_by_this_year(db):
    """With last year on record, the remaining days are last year's same
    dates scaled by how the recent window compares with a year earlier -
    import and export each by their own ratio."""
    _set_flat_tariff(import_p=25.0, export_p=15.0)
    _add(_days("2025-01-01", 365), s=2.0, gi=8.0, imp=200.0, exp=100.0)
    _add(_days("2026-01-01", 344), s=2.0, gi=8.0, imp=300.0, exp=120.0)
    r = _project(2026, datetime(2026, 12, 11, 15, 0))
    # Ratios: import 300/200 = 1.5, export 120/100 = 1.2.
    remaining = 21 * (200 * 1.5 - 100 * 1.2)
    assert r["net_cost_p"] == pytest.approx(344 * 180 + remaining)


def test_ratio_is_clamped(db):
    _set_flat_tariff(import_p=25.0, export_p=15.0)
    _add(_days("2025-01-01", 365), s=2.0, gi=8.0, imp=50.0, exp=0.0)
    _add(_days("2026-01-01", 344), s=2.0, gi=8.0, imp=500.0, exp=0.0)
    r = _project(2026, datetime(2026, 12, 11, 15, 0))
    # 500/50 = 10x is clamped to 2x.
    assert r["net_cost_p"] == pytest.approx(344 * 500 + 21 * 50 * ds._YR_RATIO_MAX)


def test_home_and_solar_use_last_year_for_remaining_days(db):
    _set_flat_tariff(import_p=25.0, export_p=15.0)
    _add(_days("2025-01-01", 365), s=3.0, gi=7.0)
    _add(_days("2026-01-01", 344), s=2.0, gi=8.0)
    r = _project(2026, datetime(2026, 12, 11, 15, 0))
    assert r["annual_solar_kwh"] == pytest.approx(round(344 * 2 + 21 * 3))
    assert r["annual_home_kwh"]  == pytest.approx(round(365 * 10))


def test_annual_never_below_year_to_date(db):
    """Today is estimated, not counted, so a heavy part-day could leave the
    estimate below what has already happened. The annual figure is at least
    the total so far, today's part included."""
    _set_flat_tariff(import_p=25.0, export_p=15.0)
    _add(_days("2026-01-01", 30), s=2.0, gi=8.0)
    _add(["2026-01-31"], s=40000.0, gi=60000.0)    # today, far above any estimate
    r = _project(2026, datetime(2026, 1, 31, 15, 0))
    assert r["annual_home_kwh"]  == 30 * 10 + 100000
    assert r["annual_solar_kwh"] == 30 * 2 + 40000


def test_override_ignored_once_a_full_year_is_real(db):
    """The annual overrides only stand in for days with no real data. With
    this year so far plus last year's same dates covering every remaining
    day, the real figures are used and the overrides change nothing."""
    _set_flat_tariff(import_p=25.0, export_p=15.0)
    _add(_days("2025-01-01", 365), s=3.0, gi=7.0, imp=200.0, exp=100.0)
    _add(_days("2026-01-01", 344), s=2.0, gi=8.0, imp=200.0, exp=100.0)
    now = datetime(2026, 12, 11, 15, 0)
    real = _project(2026, now)
    ds.YR_CONSUMPTION_OVERRIDE_KWH = 9999.0
    ds.YR_SOLAR_OVERRIDE_KWH = 9999.0
    over = _project(2026, now)
    assert over == real
    assert over["annual_home_kwh"] == 365 * 10


def test_override_fills_days_without_real_data(db):
    """With only a summer slice recorded and no last year, most of the year
    has no real data, so the override (not the curve's guess) sets it."""
    _set_flat_tariff(import_p=25.0, export_p=15.0)
    _add(_days("2026-06-01", 30), s=20.0, go=10.0, imp=50.0, exp=300.0)
    now = datetime(2026, 7, 1, 12, 0)
    curve = _project(2026, now)["annual_home_kwh"]
    ds.YR_CONSUMPTION_OVERRIDE_KWH = 5000.0
    over = _project(2026, now)["annual_home_kwh"]
    assert over != curve
    # 30 real June days at 10 kWh, the other 335 days from the 5000 kWh shape.
    june_share = ds._YR_CONSUMPTION_WEIGHTS[5]
    assert over == pytest.approx(round(300 + 5000 * (1 - june_share)), abs=1)


def test_summer_only_data_does_not_flip_year_to_net_earning(db):
    """v3.2 regression, kept: ~70 real days entirely in summer, with annual
    kWh overrides set, no last year. The days near today take the summer
    per-day rate (a small earning), but the rest of the year must still be
    priced from the curves, not at a summer rate, so the household's tariff
    still gives a moderate net COST for the year."""
    _set_flat_tariff(import_p=24.2, export_p=11.8, standing_p=56.3373)
    ds.YR_CONSUMPTION_OVERRIDE_KWH = 5124.0
    ds.YR_SOLAR_OVERRIDE_KWH       = 4435.0
    # 21.7 kWh solar, 11.2 kWh home a day; cheap to run, big export.
    _add(_days("2026-06-01", 69), s=21.7, go=10.5, imp=5762.6 / 69, exp=22069.9 / 69)
    r = _project(2026, datetime(2026, 8, 9, 12, 0))
    net_gbp = r["net_cost_p"] / 100
    assert 250 < net_gbp < 550, f"expected a moderate net cost, got £{net_gbp:.2f}"


def test_no_recent_data_falls_back_to_curve(db):
    """If the last few weeks hold too few complete days (downtime), the
    remaining days come from the curves, as before."""
    _set_flat_tariff(import_p=20.0, export_p=10.0)
    _add(_days("2026-06-01", 30), s=10.0, gi=0.0, go=5.0, imp=100.0, exp=200.0)
    r = _project(2026, datetime(2026, 9, 1, 12, 0))   # last data 30 Jun
    assert r["annual_solar_kwh"] > 300           # scaled up via the curve
    assert r["net_cost_p"] is not None


def test_remaining_import_export_nets_solar_against_consumption():
    """With equal annual consumption/solar totals, total netted import must
    exactly equal total netted export (a conservation check: the sum of
    monthly shortfalls must equal the sum of monthly surpluses when the two
    curves sum to the same annual total) -- while individual months still
    net asymmetrically: December (heavy consumption weight, negligible solar
    weight) must net to import, not export."""
    annual_home_kwh  = 3650.0
    annual_solar_kwh = 3650.0   # matched, so only the curve SHAPES differ

    imp_kwh, exp_kwh = ds._remaining_import_export_kwh(
        2026, day_strs=[], annual_home_kwh=annual_home_kwh, annual_solar_kwh=annual_solar_kwh)
    assert abs(imp_kwh - exp_kwh) < 0.01

    dec_cons  = annual_home_kwh  * ds._YR_CONSUMPTION_WEIGHTS[11]
    dec_solar = annual_solar_kwh * ds._YR_SOLAR_WEIGHTS[11]
    assert dec_solar < dec_cons   # December: solar can't cover its own consumption

    # Recording every month EXCEPT December leaves only December "remaining"
    # -- isolates that one month's net direction.
    all_but_dec = [datetime(2026, m, d).strftime("%Y-%m-%d")
                   for m in range(1, 12) for d in range(1, ds._days_in_month(2026, m) + 1)]
    dec_imp, dec_exp = ds._remaining_import_export_kwh(
        2026, all_but_dec, annual_home_kwh, annual_solar_kwh)
    assert dec_imp > 0 and dec_exp == 0


def test_avg_tou_export_rate_flat_tariff(db):
    _set_flat_tariff(import_p=20.0, export_p=15.0)
    assert ds._avg_tou_export_rate() == 15.0


def test_avg_tou_export_rate_tou_window(db):
    ds.TARIFF_SOURCE = "manual"
    ds.TARIFF_EXPORT_P = 10.0
    ds.TARIFF_TOU = [{"start": "00:00", "end": "12:00", "rate_p": 5.0,
                       "export_rate_p": 30.0}]
    rate = ds._avg_tou_export_rate()
    # Half the day at 30p export, half at the flat 10p fallback -> 20p avg.
    assert abs(rate - 20.0) < 0.01
