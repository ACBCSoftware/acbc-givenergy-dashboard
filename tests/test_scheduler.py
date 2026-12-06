r"""Unit tests for the scheduler's pure decision logic (no inverter/network).

Run:  venv\Scripts\python.exe tests\test_scheduler.py
   or: venv\Scripts\python.exe -m pytest tests\test_scheduler.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import dashboard_server as ds  # noqa: E402

MON, TUE, WED, THU, FRI, SAT, SUN = range(7)
EVERY_DAY = 127
WEEKDAYS  = 31          # Mon-Fri
WEEKENDS  = 96          # Sat+Sun


def _rule(action, start, end, days=EVERY_DAY, soc=None, power_pct=None, enabled=True):
    """Create a scheduler rule dict matching _sched_load_rules() output.
    start and end are 'HH:MM' strings (matching the start_hhmm/end_hhmm DB columns).
    t_min values passed to _sched_desired_state are integers (minutes from midnight)."""
    return {"enabled": enabled, "action": action,
            "start": start, "end": end,
            "days_mask": days, "target_soc": soc,
            "power_pct": power_pct or 50}


# ── _mins_to_hhmm ─────────────────────────────────────────────────────────────

def test_mins_to_hhmm_basic():
    assert ds._mins_to_hhmm(30)   == 30      # 00:30
    assert ds._mins_to_hhmm(270)  == 430     # 04:30
    assert ds._mins_to_hhmm(960)  == 1600    # 16:00
    assert ds._mins_to_hhmm(1140) == 1900    # 19:00
    assert ds._mins_to_hhmm(1380) == 2300    # 23:00
    assert ds._mins_to_hhmm(1439) == 2359    # 23:59

def test_mins_to_hhmm_midnight_clamped():
    # 0 = 00:00 = disabled on inverter firmware — must clamp to 1 (00:01)
    assert ds._mins_to_hhmm(0)    == 1       # clamped 00:00 → 00:01
    assert ds._mins_to_hhmm(1440) == 1       # mod 1440 = 0 → clamped 00:01

def test_mins_to_hhmm_non_zero_pass_through():
    assert ds._mins_to_hhmm(1)    == 1       # 00:01 unchanged
    assert ds._mins_to_hhmm(60)   == 100     # 01:00


# ── _block_contains ───────────────────────────────────────────────────────────
# start/end are "HH:MM" strings; t_min is integer minutes from midnight.

def test_block_contains_basic():
    assert ds._block_contains("00:30", "04:30", 60)  is True     # 01:00 inside
    assert ds._block_contains("00:30", "04:30", 30)  is True     # start inclusive
    assert ds._block_contains("00:30", "04:30", 270) is False    # 04:30 end exclusive
    assert ds._block_contains("00:30", "04:30", 0)   is False    # before start
    assert ds._block_contains("00:30", "04:30", 600) is False    # after end

def test_block_contains_zero_width():
    assert ds._block_contains("02:00", "02:00", 120) is False

def test_block_contains_wraps_midnight():
    # 23:00 → 01:00 window
    assert ds._block_contains("23:00", "01:00", 23 * 60) is True    # 23:00 in
    assert ds._block_contains("23:00", "01:00", 30)       is True    # 00:30 in
    assert ds._block_contains("23:00", "01:00", 60)       is False   # 01:00 exclusive
    assert ds._block_contains("23:00", "01:00", 12 * 60)  is False   # midday out


# ── _sched_desired_state ──────────────────────────────────────────────────────

def test_no_rules_is_baseline():
    assert ds._sched_desired_state([], MON, 120) == {"mode": "baseline"}

def test_single_charge_active():
    # 02:00 (t_min=120) is inside "00:30"-"04:30"
    d = ds._sched_desired_state([_rule("charge", "00:30", "04:30", soc=90)], MON, 120)
    assert d["mode"]       == "charge"
    assert d["target_soc"] == 90
    # Slot times are "HH:MM" strings, passed straight from the winning rule.
    assert d["slot_start"] == "00:30"
    assert d["slot_end"]   == "04:30"

def test_charge_passes_slot_times():
    d = ds._sched_desired_state([_rule("charge", "23:00", "00:30", soc=80)], MON, 23 * 60)
    assert d["mode"]       == "charge"
    assert d["slot_start"] == "23:00"
    assert d["slot_end"]   == "00:30"

def test_export_passes_slot_times():
    d = ds._sched_desired_state([_rule("export", "16:00", "19:00", soc=20)], MON, 960)
    assert d["mode"]       == "export"
    assert d["slot_start"] == "16:00"
    assert d["slot_end"]   == "19:00"

def test_day_mask_excludes():
    rules = [_rule("charge", "00:30", "04:30", days=WEEKDAYS, soc=90)]
    assert ds._sched_desired_state(rules, SAT, 120) == {"mode": "baseline"}
    assert ds._sched_desired_state(rules, FRI, 120)["mode"] == "charge"

def test_outside_window_is_baseline():
    rules = [_rule("charge", "00:30", "04:30", soc=90)]
    assert ds._sched_desired_state(rules, MON, 600) == {"mode": "baseline"}

def test_disabled_rule_ignored():
    rules = [_rule("charge", "00:30", "04:30", soc=90, enabled=False)]
    assert ds._sched_desired_state(rules, MON, 120) == {"mode": "baseline"}

def test_hold_action():
    d = ds._sched_desired_state([_rule("hold", "16:00", "19:00")], MON, 17 * 60)
    assert d == {"mode": "hold"}

def test_precedence_charge_beats_hold():
    rules = [_rule("hold", "00:00", "06:00"), _rule("charge", "00:30", "04:30", soc=80)]
    assert ds._sched_desired_state(rules, MON, 120)["mode"] == "charge"

def test_precedence_export_beats_charge():
    rules = [_rule("charge", "00:00", "06:00", soc=80), _rule("export", "00:30", "04:30")]
    assert ds._sched_desired_state(rules, MON, 120)["mode"] == "export"

def test_wrap_midnight_charge_picked():
    rules = [_rule("charge", "23:00", "01:00", soc=100)]
    assert ds._sched_desired_state(rules, TUE, 30)["mode"] == "charge"


# ── _sched_compute_writes (hardware register mapping) ─────────────────────────
# slot_start / slot_end in the desired dict are "HH:MM" strings.

def _gen2():
    """Patch _detect_inverter to return GIV-AC3.0 (single_phase_2slot) profile."""
    ds._detect_inverter = lambda: (0x11, "single_phase_2slot", "GIV-AC3.0")


# Slot register addresses (GIV-AC3.0 uses slot 1 only — slot 2 at HR 31/32 times out)
_HR94, _HR95 = 94, 95    # charge slot 1 start/end
_HR56, _HR57 = 56, 57    # discharge slot 1 start/end


def test_compute_charge_writes_slot1():
    """Charge mode must write HR 94/95 (charge slot 1) before ENABLE_CHARGE."""
    _gen2()
    # "00:30"-"04:30" → slot reg values: 30 (00:30) and 430 (04:30)
    _, w, summary = ds._sched_compute_writes(
        {"mode": "charge", "target_soc": 90, "power_pct": 50,
         "slot_start": "00:30", "slot_end": "04:30"})
    regs = {r: v for r, v in w}
    assert regs[_HR94] == 30    # charge slot 1 start = 00:30
    assert regs[_HR95] == 430   # charge slot 1 end   = 04:30
    assert regs[96]    == 1     # ENABLE_CHARGE = ON
    assert regs[116]   == 90    # CHARGE_TARGET_SOC
    assert regs[59]    == 0     # ENABLE_DISCHARGE = OFF
    # Slot must be written BEFORE ENABLE_CHARGE (firmware gate: no slot → EN_CH rejected)
    slot_idx   = next(i for i, (r, _) in enumerate(w) if r == _HR94)
    enable_idx = next(i for i, (r, _) in enumerate(w) if r == 96)
    assert slot_idx < enable_idx
    assert "Charge" in summary

def test_compute_charge_midnight_clamp():
    """Slot times of 00:00 must be clamped to 00:01 (0 = disabled on inverter)."""
    _gen2()
    _, w, _ = ds._sched_compute_writes(
        {"mode": "charge", "target_soc": 80,
         "slot_start": "00:00", "slot_end": "00:00"})
    regs = {r: v for r, v in w}
    assert regs[_HR94] == 1    # 00:00 → 00:01
    assert regs[_HR95] == 1    # 00:00 → 00:01

def test_compute_export_writes_discharge_slot1():
    """Export mode must write HR 56/57 (discharge slot 1) before ENABLE_DISCHARGE."""
    _gen2()
    _, w, summary = ds._sched_compute_writes(
        {"mode": "export", "stop_soc": 20, "power_pct": 50,
         "slot_start": "16:00", "slot_end": "19:00"})
    regs = {r: v for r, v in w}
    assert regs[_HR56] == 1600  # discharge slot 1 start = 16:00
    assert regs[_HR57] == 1900  # discharge slot 1 end   = 19:00
    assert regs[59]    == 1     # ENABLE_DISCHARGE = ON
    assert regs[27]    == 0     # BATTERY_POWER_MODE = export
    assert regs[96]    == 0     # ENABLE_CHARGE = OFF
    # Slot must be written BEFORE ENABLE_DISCHARGE
    slot_idx   = next(i for i, (r, _) in enumerate(w) if r == _HR56)
    enable_idx = next(i for i, (r, _) in enumerate(w) if r == 59)
    assert slot_idx < enable_idx
    assert "Export" in summary

def test_compute_hold_clears_slots():
    """Hold mode must clear both charge and discharge slot 1 register pairs."""
    _gen2()
    _, w, summary = ds._sched_compute_writes({"mode": "hold"})
    regs = {r: v for r, v in w}
    assert regs.get(_HR94, -1) == 0    # charge slot 1 cleared
    assert regs.get(_HR95, -1) == 0
    assert regs.get(_HR56, -1) == 0    # discharge slot 1 cleared
    assert regs.get(_HR57, -1) == 0
    assert regs[96] == 0               # ENABLE_CHARGE = OFF
    assert regs[59] == 0               # ENABLE_DISCHARGE = OFF
    assert "Hold" in summary

def test_compute_baseline_eco_clears_slots():
    """Eco baseline must clear both slot pairs and restore eco / discharge-on."""
    _gen2()
    ds.SCHEDULER_BASELINE = "eco"
    _, w, summary = ds._sched_compute_writes({"mode": "baseline"})
    regs = {r: v for r, v in w}
    assert regs.get(_HR94, -1) == 0    # charge slot 1 cleared
    assert regs.get(_HR95, -1) == 0
    assert regs.get(_HR56, -1) == 0    # discharge slot 1 cleared
    assert regs.get(_HR57, -1) == 0
    assert regs[96]  == 0              # ENABLE_CHARGE = OFF
    assert regs[59]  == 1              # ENABLE_DISCHARGE = ON  (eco)
    assert regs[27]  == 1              # BATTERY_POWER_MODE = demand/eco
    assert "Eco" in summary

def test_compute_baseline_storage_clears_slots():
    """Storage baseline must clear both slot pairs and leave both charge/discharge off."""
    _gen2()
    ds.SCHEDULER_BASELINE = "storage"
    _, w, summary = ds._sched_compute_writes({"mode": "baseline"})
    regs = {r: v for r, v in w}
    assert regs.get(_HR94, -1) == 0
    assert regs.get(_HR95, -1) == 0
    assert regs.get(_HR56, -1) == 0
    assert regs.get(_HR57, -1) == 0
    assert regs[96]  == 0              # ENABLE_CHARGE = OFF
    assert regs[59]  == 0              # ENABLE_DISCHARGE = OFF
    assert "Storage" in summary
    ds.SCHEDULER_BASELINE = "eco"      # restore

def test_compute_rejects_three_phase():
    ds._detect_inverter = lambda: (0x11, "three_phase_aio", "AIO")
    try:
        ds._sched_compute_writes({"mode": "baseline"})
        assert False, "should have raised RuntimeError"
    except RuntimeError:
        pass


# ── Battery pause (HR 318) on AC-coupled ─────────────────────────────────────

_ORIG = {k: getattr(ds, k) for k in ("_hr_read", "_log_event", "_last_soc",
         "SCHEDULER_BASELINE_SOC_RESERVE", "SCHEDULER_ENABLED", "_detect_inverter",
         "_log_control", "_inverter_profile", "_active_mode",
         "_listen_socket_read", "_hr_read_on_socket")}

def _restore():
    for k, v in _ORIG.items():
        setattr(ds, k, v)

def _ac():
    ds._detect_inverter = lambda: (0x11, "single_phase_ac_coupled", "AC Coupled Inverter")

def test_ac_hold_pauses_discharge_last():
    """AC3.0 hold = Eco settings + HR 318 = 2, written last."""
    _ac()
    ds._last_soc, ds.SCHEDULER_BASELINE_SOC_RESERVE = 90, 40
    _, w, summary = ds._sched_compute_writes({"mode": "hold"})
    regs = dict(w)
    assert w[-1] == (318, 2)
    assert regs[27] == 1 and regs[59] == 1 and regs[96] == 0
    assert regs[110] == 40                 # SOC above reserve: reserve unchanged
    assert regs[_HR56] == regs[_HR57] == regs[_HR94] == regs[_HR95] == 0
    assert "paused" in summary
    _restore()

def test_ac_hold_caps_reserve_at_soc():
    """A reserve above the SOC trickle-charges from the grid, so cap it."""
    _ac()
    ds._last_soc, ds.SCHEDULER_BASELINE_SOC_RESERVE = 31, 40
    _, w, _ = ds._sched_compute_writes({"mode": "hold"})
    assert dict(w)[110] == 31
    ds._last_soc = None
    _, w, _ = ds._sched_compute_writes({"mode": "hold"})
    assert dict(w)[110] == 40              # SOC unknown: baseline reserve
    _restore()

def test_ac_other_modes_clear_pause_first():
    _ac()
    ds.SCHEDULER_BASELINE = "eco"
    for d in ({"mode": "charge", "target_soc": 95, "slot_start": "02:00", "slot_end": "05:00"},
              {"mode": "export", "stop_soc": 40, "slot_start": "16:00", "slot_end": "19:00"},
              {"mode": "baseline"}):
        _, w, _ = ds._sched_compute_writes(d)
        assert w[0] == (318, 0), d["mode"]
        assert [r for r, _ in w].count(318) == 1

def test_floor_capped_at_soc_for_export_and_eco():
    _ac()
    ds.SCHEDULER_BASELINE = "eco"
    ds._last_soc, ds.SCHEDULER_BASELINE_SOC_RESERVE = 18, 40
    _, w, _ = ds._sched_compute_writes({"mode": "baseline"})
    assert dict(w)[110] == 18
    _, w, _ = ds._sched_compute_writes(
        {"mode": "export", "stop_soc": 40, "slot_start": "16:00", "slot_end": "19:00"})
    assert dict(w)[110] == 18
    ds._last_soc = 83
    _, w, _ = ds._sched_compute_writes({"mode": "baseline"})
    assert dict(w)[110] == 40
    _restore()

def test_limit_marked_provisional_until_capacity_known():
    _ac()
    ds._inverter_profile = "single_phase_ac_coupled"
    orig_cap, orig_write = ds._limit_capacity_wh, ds._hr_write
    ds._hr_write = lambda *a, **k: None
    ds._log_control = lambda *a, **k: None
    ds._sched_applied_regs.clear()
    try:
        ds._limit_capacity_wh = lambda: None
        ds._sched_apply({"mode": "charge", "target_soc": 20, "power_pct": 17,
                         "slot_start": "19:00", "slot_end": "00:00"})
        assert ds._sched_limit_provisional
        assert ds._sched_applied_regs[111] == 17      # old-scale fallback
        ds._limit_capacity_wh = lambda: 19000.0
        ds._sched_apply({"mode": "charge", "target_soc": 20, "power_pct": 17,
                         "slot_start": "19:00", "slot_end": "00:00"})
        assert not ds._sched_limit_provisional
        assert ds._sched_applied_regs[111] == 5       # 34% of 3 kW on 19 kWh
    finally:
        ds._limit_capacity_wh, ds._hr_write = orig_cap, orig_write
        ds._sched_applied_regs.clear()
        _restore()

def test_ac_storage_baseline_pauses():
    _ac()
    ds.SCHEDULER_BASELINE = "storage"
    _, w, summary = ds._sched_compute_writes({"mode": "baseline"})
    assert w[-1] == (318, 2) and "paused" in summary
    ds.SCHEDULER_BASELINE = "eco"

def test_non_ac_never_writes_pause():
    _gen2()
    for d in ({"mode": "hold"}, {"mode": "baseline"},
              {"mode": "export", "stop_soc": 20, "slot_start": "16:00", "slot_end": "19:00"}):
        _, w, _ = ds._sched_compute_writes(d)
        assert 318 not in dict(w)

# ── Drift check ───────────────────────────────────────────────────────────────

def _drift_setup(expected, applied, inverter):
    ds.SCHEDULER_ENABLED = True
    ds._sched_applied_sig = "x"
    ds._sched_expected_regs.clear(); ds._sched_expected_regs.update(expected)
    ds._sched_applied_regs.clear(); ds._sched_applied_regs.update(applied)
    ds._hr_read = lambda slave, base, count, timeout=5.0: [inverter.get(base + i, 0) for i in range(count)]
    ds._log_event = lambda *a, **k: None

def test_drift_ignores_registers_outside_current_block():
    """HR 116 left from a charge block must not be flagged during an export."""
    _drift_setup({59: 1, 27: 0}, {59: 1, 27: 0, 116: 95}, {59: 1, 27: 0, 116: 24})
    ds._sched_drift_check()
    assert ds._sched_applied_sig == "x"
    _restore()

def test_drift_makes_reapply_rewrite_the_register():
    """A drifted register must be re-sent, not skipped by the delta write."""
    _drift_setup({318: 2, 59: 1}, {318: 2, 59: 1}, {318: 0, 59: 1})
    ds._sched_drift_check()
    assert ds._sched_applied_sig is None
    assert ds._sched_applied_regs[318] == 0     # so the delta sees 0 != 2 and re-sends
    _restore()


def test_drift_reads_through_listen_socket_in_listen_mode():
    """In listen mode the drift check must not open its own connection."""
    _drift_setup({318: 2, 59: 1}, {318: 2, 59: 1}, {})
    ds._active_mode = "listen"
    def no_direct(*a, **k):
        raise AssertionError("direct _hr_read used in listen mode")
    ds._hr_read = no_direct
    seen = []
    def fake_sock_read(ranges, timeout=20.0):
        seen.extend(ranges)
        return {318: 0, 59: 1}
    ds._listen_socket_read = fake_sock_read
    ds._sched_drift_check()
    assert (318, 1) in seen
    assert ds._sched_applied_sig is None and ds._sched_applied_regs[318] == 0
    _restore()

def test_serve_sock_reads_answers_and_reports_errors():
    calls = []
    def fake_on_socket(sock, slave, base, count, timeout=5.0):
        calls.append((slave, base, count))
        if base == 999:
            raise TimeoutError("nope")
        return list(range(base, base + count))
    ds._hr_read_on_socket = fake_on_socket
    ok  = {"ranges": [(20, 2), (318, 1)], "done": ds.threading.Event(), "vals": {}, "error": None}
    bad = {"ranges": [(999, 1)], "done": ds.threading.Event(), "vals": {}, "error": None}
    ds._sock_read_reqs[:] = [ok, bad]
    ds._serve_sock_reads(object(), 0x32)
    assert ok["done"].is_set() and ok["vals"] == {20: 20, 21: 21, 318: 318}
    assert bad["done"].is_set() and "nope" in bad["error"]
    assert ds._sock_read_reqs == [] and calls[0][0] == 0x32
    _restore()

def test_listen_socket_read_times_out_and_withdraws():
    ds._sock_read_reqs[:] = []
    try:
        ds._listen_socket_read([(27, 1)], timeout=0.05)
        assert False, "should time out"
    except TimeoutError:
        pass
    assert ds._sock_read_reqs == []


# ── Quick export restores the pause (live test 6 Dec 2026) ───────────────────

def _qa_mocks(sock_read):
    """Mock the inverter for _quick_action_do on an AC3.0 in listen mode."""
    saved = {k: getattr(ds, k) for k in (
        "_detect_inverter", "_writes_blocked_reason", "_hr_read", "_hr_write", "_active_mode",
        "_listen_socket_read", "_snap_req", "_qa_save_state", "_limit_pct_to_reg",
        "_sched_expected_regs", "_quick_action_snapshot")}
    ds._detect_inverter = lambda: (0x32, "single_phase_ac_coupled", "AC Coupled Inverter")
    ds._writes_blocked_reason = lambda model: None
    ds._active_mode = "listen"
    ds._limit_pct_to_reg = lambda direction, pct, profile: (112, 16)

    def no_direct_read(*a, **k):
        raise AssertionError("second connection opened to the dongle")
    ds._hr_read = no_direct_read

    class Snap:                        # the listen loop answering the snapshot request
        def set(self):
            ds._snap_hr_data = [4] * 97
            ds._snap_done.set()
    ds._snap_req = Snap()
    writes, state = [], {}
    ds._hr_write = lambda slave, reg, val, *a, **k: writes.append((reg, val))
    ds._qa_save_state = lambda st: state.update(st)
    ds._listen_socket_read = sock_read
    return saved, writes, state


def test_quick_export_reads_pause_on_listen_socket():
    saved, writes, state = _qa_mocks(lambda ranges, timeout=20.0: {318: 2})
    try:
        ds._quick_action_do("discharge")
    finally:
        for k, v in saved.items():
            setattr(ds, k, v)
    assert writes[0] == (318, 0)                      # pause cleared before exporting
    assert [318, 2] in [list(x) for x in state["restore_regs"]]   # put back as paused


def test_quick_export_falls_back_to_schedule_pause():
    def fails(ranges, timeout=20.0):
        raise TimeoutError("listen loop did not serve the read")
    saved, writes, state = _qa_mocks(fails)
    ds._sched_expected_regs = {318: 2}
    try:
        ds._quick_action_do("discharge")
    finally:
        for k, v in saved.items():
            setattr(ds, k, v)
    assert writes[0] == (318, 0)
    assert [318, 2] in [list(x) for x in state["restore_regs"]]   # the schedule's hold


def _run():
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"  ok  {fn.__name__}")
    print(f"\nAll {len(fns)} scheduler tests passed.")


if __name__ == "__main__":
    _run()
