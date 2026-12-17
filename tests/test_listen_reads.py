"""#63: no second dongle connection from background reads in listen mode.

The Gen 3 report: live data stops after 30-60 min. The dongle is effectively
single-client, and the inverter facts check (every 30 min after a failure),
detection and the Control page all opened their own connection beside the
listen loop's. These tests pin the reads to the listen loop's socket.
"""
import importlib
import os
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture(scope="module")
def ds():
    os.environ.setdefault("ACBC_DATA_DIR", tempfile.mkdtemp(prefix="listen-test-"))
    import dashboard_server as mod
    importlib.reload(mod)
    mod.init_db()
    return mod


def _no_direct(*a, **k):
    raise AssertionError("direct _hr_read used in listen mode")


def _sock_from(table, fail=()):
    """A fake _listen_socket_read answering from {reg: value} (default 0)."""
    seen = []
    def read(ranges, timeout=20.0, partial=False):
        seen.append(list(ranges))
        out = {}
        for base, count in ranges:
            if base in fail:
                if partial:
                    continue
                raise RuntimeError(f"HR {base} failed")
            for i in range(count):
                out[base + i] = table.get(base + i, 0)
        if not out:
            raise RuntimeError("every range failed")
        return out
    return read, seen


# ── _hr_read_live ─────────────────────────────────────────────────────────────

def test_live_read_uses_listen_socket(ds, monkeypatch):
    monkeypatch.setattr(ds, "_active_mode", "listen")
    monkeypatch.setattr(ds, "_hr_read", _no_direct)
    read, seen = _sock_from({318: 2})
    monkeypatch.setattr(ds, "_listen_socket_read", read)
    assert ds._hr_read_live(0x11, 317, 2) == [0, 2]
    assert seen == [[(317, 2)]]


def test_live_read_falls_back_only_when_allowed(ds, monkeypatch):
    monkeypatch.setattr(ds, "_active_mode", "listen")
    read, _ = _sock_from({}, fail=(60,))
    monkeypatch.setattr(ds, "_listen_socket_read", read)
    direct = []
    monkeypatch.setattr(ds, "_hr_read",
                        lambda s, b, c, timeout=5.0: direct.append(b) or [7] * c)
    assert ds._hr_read_live(0x11, 60, 3) == [7, 7, 7]      # user action: fallback
    assert direct == [60]
    with pytest.raises(RuntimeError):
        ds._hr_read_live(0x11, 60, 3, fallback=False)      # background: no 2nd conn
    assert direct == [60]


def test_live_read_is_direct_outside_listen_mode(ds, monkeypatch):
    monkeypatch.setattr(ds, "_active_mode", "poll")
    monkeypatch.setattr(ds, "_listen_socket_read", lambda *a, **k: pytest.fail("listen used"))
    monkeypatch.setattr(ds, "_hr_read", lambda s, b, c, timeout=5.0: [1] * c)
    assert ds._hr_read_live(0x11, 0, 2) == [1, 1]


# ── Partial listen-socket reads ───────────────────────────────────────────────

def _req(ranges, partial):
    return {"ranges": ranges, "done": None, "vals": {}, "error": None, "partial": partial}


def test_serve_partial_keeps_the_ranges_that_worked(ds, monkeypatch):
    def on_socket(sock, slave, base, count, timeout=5.0):
        if base == 55:
            raise TimeoutError("Gen1: not on the listen socket")
        return list(range(base, base + count))
    monkeypatch.setattr(ds, "_hr_read_on_socket", on_socket)
    part = _req([(35, 6), (55, 1)], True)
    whole = _req([(55, 1), (35, 6)], False)
    for r in (part, whole):
        r["done"] = ds.threading.Event()
    ds._sock_read_reqs[:] = [part, whole]
    ds._serve_sock_reads(object(), 0x11)
    assert part["error"] is None and sorted(part["vals"]) == list(range(35, 41))
    assert whole["error"] and "HR 55" in whole["error"] and whole["vals"] == {}
    assert part["done"].is_set() and whole["done"].is_set()


def test_serve_partial_errors_when_nothing_came_back(ds, monkeypatch):
    def on_socket(sock, slave, base, count, timeout=5.0):
        raise TimeoutError("down")
    monkeypatch.setattr(ds, "_hr_read_on_socket", on_socket)
    r = _req([(35, 6), (55, 1)], True)
    r["done"] = ds.threading.Event()
    ds._sock_read_reqs[:] = [r]
    ds._serve_sock_reads(object(), 0x11)
    assert r["error"] and "HR 35" in r["error"] and "HR 55" in r["error"]


# ── Inverter facts loop ──────────────────────────────────────────────────────

def test_facts_read_through_listen_socket(ds, monkeypatch):
    monkeypatch.setattr(ds, "_active_mode", "listen")
    monkeypatch.setattr(ds, "_hr_read", _no_direct)
    read, seen = _sock_from({55: 372})
    monkeypatch.setattr(ds, "_listen_socket_read", read)
    got = ds._read_inverter_facts(0x11)
    assert seen == [[(35, 6), (55, 1)]]
    assert got[55] == 372 and all(r in got for r in range(35, 41))


def test_facts_poll_mode_reads_one_block(ds, monkeypatch):
    monkeypatch.setattr(ds, "_active_mode", "poll")
    monkeypatch.setattr(ds, "_hr_read", lambda s, b, c, timeout=5.0: list(range(b, b + c)))
    got = ds._read_inverter_facts(0x11)
    assert got[35] == 35 and got[55] == 55


@pytest.mark.parametrize("failures, mins", [(0, 30), (1, 30), (2, 60), (3, 120),
                                            (4, 240), (5, 360), (12, 360)])
def test_facts_back_off_after_failures(ds, failures, mins):
    assert ds._facts_backoff(failures) == mins * 60


# ── Detection ────────────────────────────────────────────────────────────────

def _undetected(ds, monkeypatch):
    monkeypatch.setattr(ds, "_inverter_profile", None)
    monkeypatch.setattr(ds, "_inverter_model", None)
    monkeypatch.setattr(ds, "_inverter_slave", 0)      # skip the 4 s wait
    monkeypatch.setattr(ds, "_active_mode", "listen")


def test_background_detection_never_opens_a_connection(ds, monkeypatch):
    _undetected(ds, monkeypatch)
    monkeypatch.setattr(ds, "_hr_read", _no_direct)
    read, _ = _sock_from({}, fail=(0,))
    monkeypatch.setattr(ds, "_listen_socket_read", read)
    slave, profile, _ = ds._detect_inverter(fresh=False)
    assert profile == "unknown" and ds._inverter_profile is None


def test_detection_through_listen_socket_is_cached(ds, monkeypatch):
    _undetected(ds, monkeypatch)
    monkeypatch.setattr(ds, "_hr_read", _no_direct)
    read, seen = _sock_from({0: 0x3001, 21: 100})
    monkeypatch.setattr(ds, "_listen_socket_read", read)
    _, profile, _ = ds._detect_inverter(fresh=False)
    assert profile == "single_phase_ac_coupled"
    assert ds._inverter_profile == profile and seen == [[(0, 22)]]


# ── Control page ─────────────────────────────────────────────────────────────

def test_control_page_reads_through_listen_socket(ds, monkeypatch):
    monkeypatch.setattr(ds, "_active_mode", "listen")
    monkeypatch.setattr(ds, "_inverter_model", "AC Coupled Inverter")
    monkeypatch.setattr(ds, "_detect_inverter",
                        lambda *a, **k: (0x11, "single_phase_ac_coupled", "AC Coupled Inverter"))
    monkeypatch.setattr(ds, "_hr_read", _no_direct)
    read, seen = _sock_from({313: 100, 314: 100, 317: 1})
    monkeypatch.setattr(ds, "_listen_socket_read", read)
    state = ds._read_control_state()
    assert state["eps_enabled"] is True
    assert [(0, 60)] in seen and [(60, 60)] in seen and [(313, 2)] in seen


# ── Listen loop closes a dropped socket ──────────────────────────────────────

class _Stop(Exception):
    pass


def test_listen_loop_closes_socket_when_stream_drops(ds, monkeypatch):
    class DeadSock:
        closed = False
        def settimeout(self, t): pass
        def recv(self, n): return b""          # EOF: the dongle dropped us
        def sendall(self, b): pass
        def close(self): DeadSock.closed = True
    monkeypatch.setattr(ds.socket, "create_connection", lambda *a, **k: DeadSock())
    monkeypatch.setattr(ds, "_send_pokes", lambda s: None)
    monkeypatch.setattr(ds, "_log_event", lambda *a, **k: None)
    def stop(_secs):
        raise _Stop()
    monkeypatch.setattr(ds.time, "sleep", stop)
    with pytest.raises(_Stop):
        ds._run_listen({"offline": False})
    assert DeadSock.closed


# ── Writes go over the live connection too ───────────────────────────────────

def _echo_frame(reg, val, func=0x06, code=0):
    f = bytearray(42)
    f[0:4] = b"\x59\x59\x00\x01"
    f[4:6] = (len(f) - 6).to_bytes(2, "big")
    f[7] = 0x02
    f[27] = func
    f[28] = code
    f[38:40] = reg.to_bytes(2, "big")
    f[40:42] = val.to_bytes(2, "big")
    return bytes(f)


def _no_connect(*a, **k):
    raise AssertionError("second connection opened in listen mode")


@pytest.fixture
def listen_writes(ds, monkeypatch):
    monkeypatch.setattr(ds, "_active_mode", "listen")
    monkeypatch.setattr(ds, "_sock_writes_ok", None)
    monkeypatch.setattr(ds, "_sock_write_misses", 0)
    monkeypatch.setattr(ds.time, "sleep", lambda s: None)
    return ds


def test_write_goes_over_listen_socket(listen_writes, monkeypatch):
    ds = listen_writes
    monkeypatch.setattr(ds.socket, "create_connection", _no_connect)
    sent = []
    def sock_write(frame, reg, value, timeout=5.0):
        sent.append((reg, value, frame))
        return "ok"
    monkeypatch.setattr(ds, "_listen_socket_write", sock_write)
    ds._hr_write(0x11, 318, 2)
    assert [(r, v) for r, v, _ in sent] == [(318, 2)]
    assert sent[0][2] == ds._hr_write_frame(0x11, 318, 2)
    assert ds._sock_writes_ok is True


def test_busy_on_listen_socket_is_retried(listen_writes, monkeypatch):
    ds = listen_writes
    monkeypatch.setattr(ds.socket, "create_connection", _no_connect)
    replies = ["busy", "busy", "ok"]
    monkeypatch.setattr(ds, "_listen_socket_write", lambda *a, **k: replies.pop(0))
    ds._hr_write(0x11, 27, 1)
    assert replies == []


def test_write_not_taken_uses_a_direct_connection(listen_writes, monkeypatch):
    ds = listen_writes
    def not_served(*a, **k):
        raise ds._NotServed("reconnecting")
    monkeypatch.setattr(ds, "_listen_socket_write", not_served)
    direct = []
    monkeypatch.setattr(ds, "_write_attempt_direct",
                        lambda frame, reg, val, t: direct.append(reg) or "ok")
    ds._hr_write(0x11, 59, 1)
    assert direct == [59] and ds._sock_writes_ok is None


def test_proven_live_socket_never_falls_back(listen_writes, monkeypatch):
    """Once an echo has come back on the live connection, a missed echo is
    retried there - not turned into a second connection (#63)."""
    ds = listen_writes
    monkeypatch.setattr(ds, "_sock_writes_ok", True)
    monkeypatch.setattr(ds.socket, "create_connection", _no_connect)
    calls = []
    monkeypatch.setattr(ds, "_listen_socket_write",
                        lambda *a, **k: calls.append(1) or "timeout")
    with pytest.raises(TimeoutError):
        ds._hr_write(0x11, 59, 1)
    assert len(calls) == 3          # first try + 2 timeout retries


def test_dongle_that_only_answers_fresh_connections_is_learned(listen_writes, monkeypatch):
    ds = listen_writes
    sock_calls, direct = [], []
    monkeypatch.setattr(ds, "_listen_socket_write",
                        lambda *a, **k: sock_calls.append(1) or "timeout")
    monkeypatch.setattr(ds, "_write_attempt_direct",
                        lambda frame, reg, val, t: direct.append(reg) or "ok")
    ds._hr_write(0x11, 27, 1)
    assert ds._sock_writes_ok is None            # one miss is not enough
    ds._hr_write(0x11, 27, 1)
    assert ds._sock_writes_ok is False
    ds._hr_write(0x11, 27, 1)                    # now straight to direct
    assert len(sock_calls) == 2 and direct == [27, 27, 27]


def test_listen_socket_write_not_taken_raises(ds, monkeypatch):
    monkeypatch.setattr(ds, "_SOCK_TAKE_SECS", 0.05)
    ds._sock_read_reqs[:] = []
    with pytest.raises(ds._NotServed):
        ds._listen_socket_write(b"x", 27, 1, timeout=0.05)
    assert ds._sock_read_reqs == []


def test_listen_loop_serves_writes_in_queue_order(ds, monkeypatch):
    done = []
    monkeypatch.setattr(ds, "_hr_write_on_socket",
                        lambda s, frame, reg, val, timeout=5.0: done.append(("w", reg)) or "ok")
    monkeypatch.setattr(ds, "_hr_read_on_socket",
                        lambda s, slave, base, count, timeout=5.0: done.append(("r", base)) or [0] * count)
    w = {"write": (b"f", 318, 2, 5.0), "taken": ds.threading.Event(),
         "done": ds.threading.Event(), "result": None, "error": None}
    r = {"ranges": [(318, 1)], "done": ds.threading.Event(), "vals": {}, "error": None}
    ds._sock_read_reqs[:] = [w, r]
    ds._serve_sock_reads(object(), 0x11)
    assert done == [("w", 318), ("r", 318)]
    assert w["taken"].is_set() and w["done"].is_set() and w["result"] == "ok"


class _FakeLiveSock:
    """A listen socket: live-data noise, a stale echo, then the reply."""
    def __init__(self, frames):
        self._data = list(frames)
        self.sent = []
        self._t = 3
    def gettimeout(self): return self._t
    def settimeout(self, t): self._t = t
    def sendall(self, b): self.sent.append(b)
    def recv(self, n):
        if not self._data:
            raise ds_socket_timeout()
        return self._data.pop(0)


def ds_socket_timeout():
    import socket
    return socket.timeout("no data")


def test_write_on_socket_skips_stale_echo_and_restores_timeout(ds):
    s = _FakeLiveSock([_echo_frame(27, 0), _echo_frame(318, 2)])
    assert ds._hr_write_on_socket(s, b"req", 318, 2, timeout=2.0) == "ok"
    assert s.sent == [b"req"] and s._t == 3


def test_write_on_socket_reports_busy(ds):
    s = _FakeLiveSock([_echo_frame(0, 0, func=0x86, code=ds._DONGLE_BUSY_CODE)])
    assert ds._hr_write_on_socket(s, b"req", 318, 2, timeout=2.0) == "busy"


# ── Quick-action slot scans read the right registers ─────────────────────────

def test_free_slot_scans_read_the_slot_registers(ds, monkeypatch):
    """The arguments were swapped (base/count), so the extended-profile scans
    asked for 276 registers from HR 23 and never found a free slot."""
    monkeypatch.setattr(ds, "_active_mode", "listen")
    monkeypatch.setattr(ds, "_hr_read", _no_direct)
    read, seen = _sock_from({44: 1, 45: 2})      # slot 2 in use
    monkeypatch.setattr(ds, "_listen_socket_read", read)
    s_hr, e_hr, free = ds._qa_find_free_discharge_slot(0x11, "single_phase_extended", None)
    assert seen[:2] == [[(44, 2)], [(276, 23)]]
    assert free and (s_hr, e_hr) == ds._DISCHARGE_SLOT_HR[2]
    ds._qa_find_free_charge_slot(0x11, "single_phase_extended")
    assert seen[2] == [(243, 26)]


# ── Watchdog and reconnects with a slow poll (Hybrid Gen 3, Dec 2026) ────────
# A 60 s poll with a fixed 30 s watchdog dropped the connection after every
# reading: ~36 s per cycle, ~3,400 reconnects in 42 h, then the dongle stopped
# taking connections at all.

class _Halt(BaseException):
    """Not an Exception, so _run_listen's handler can't swallow it."""


def _fake_dongle(ds, monkeypatch, poll, answer_after_first=True, stop_at=400.0):
    """Drive _run_listen on a fake clock. The fake socket answers each poke one
    second later (or only the first, if answer_after_first is False)."""
    import types
    clock = {"t": 1000.0}
    conns, pokes, sleeps = [], [], []

    class Sock:
        def __init__(self):
            self.pending = 0
            self.answered = 0
        def settimeout(self, t): pass
        def sendall(self, b): pass
        def close(self): pass
        def recv(self, n):
            clock["t"] += 1.0
            if clock["t"] - 1000.0 > stop_at:
                raise _Halt()
            if self.pending and (answer_after_first or self.answered == 0):
                self.pending -= 1
                self.answered += 1
                return b"F"
            raise ds.socket.timeout()

    def connect(*a, **k):
        s = Sock()
        conns.append(clock["t"])
        return s

    def poke(s):
        s.pending += 1
        pokes.append(clock["t"])

    def sleep(secs):
        sleeps.append(secs)
        clock["t"] += secs

    def frames(buf):
        out = [bytes(buf)] if buf else []
        buf.clear()
        return out

    fake_time = types.SimpleNamespace(time=lambda: clock["t"], sleep=sleep,
                                      localtime=ds.time.localtime, strftime=ds.time.strftime,
                                      monotonic=ds.time.monotonic)
    monkeypatch.setattr(ds, "time", fake_time)
    monkeypatch.setattr(ds, "POLL_INTERVAL", poll)
    monkeypatch.setattr(ds.socket, "create_connection", connect)
    monkeypatch.setattr(ds, "_send_pokes", poke)
    monkeypatch.setattr(ds, "_pop_data_frames", frames)
    monkeypatch.setattr(ds, "_is_heartbeat_frame", lambda f: False)
    monkeypatch.setattr(ds, "_decode_listen_frame", lambda f: {"solar_w": 0, "soc": 50})
    monkeypatch.setattr(ds, "_handle_reading", lambda d, st: st.update(offline=False))
    for name in ("_maybe_weather", "_maybe_solar_forecast", "_maybe_check_update",
                 "_maybe_quick_action_tick"):
        monkeypatch.setattr(ds, name, lambda: None)
    monkeypatch.setattr(ds, "_log_event", lambda *a, **k: None)
    monkeypatch.setattr(ds, "_inverter_slave", 0x11)
    st = {"offline": False}
    with pytest.raises(_Halt):
        ds._run_listen(st)
    return conns, pokes, sleeps, st


def test_slow_poll_keeps_one_connection(ds, monkeypatch):
    conns, pokes, _, _ = _fake_dongle(ds, monkeypatch, poll=60)
    assert len(conns) == 1                      # was a reconnect every ~36 s
    assert len(pokes) >= 6                      # asked every 60 s for 400 s


def test_stale_limit_follows_the_poll_interval(ds, monkeypatch):
    for poll, limit in ((5, 30), (10, 30), (20, 40), (60, 80), (300, 320)):
        monkeypatch.setattr(ds, "POLL_INTERVAL", poll)
        assert ds._listen_stale_after() == limit


def test_silent_dongle_still_dropped_after_one_interval(ds, monkeypatch):
    conns, _, _, _ = _fake_dongle(ds, monkeypatch, poll=60, answer_after_first=False,
                                  stop_at=200)
    gaps = [b - a for a, b in zip(conns, conns[1:])]
    assert gaps and all(80 <= g <= 90 for g in gaps)   # 80 s stale + 5 s wait


def test_repeated_quick_drops_back_off(ds, monkeypatch):
    st = {}
    delays = [ds._listen_retry_delay(st, lived=40) for _ in range(9)]
    assert delays == [5, 5, 5, 10, 20, 40, 80, 160, 300]
    assert ds._listen_retry_delay(st, lived=600) == 5    # a good connection resets it
