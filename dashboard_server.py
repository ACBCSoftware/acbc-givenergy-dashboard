"""
GivEnergy Local Dashboard — Flask backend
Polls inverter via Modbus TCP (port 8899) and serves live JSON + the dashboard HTML.
Run:  python dashboard_server.py
Open: http://localhost:7890  (or http://<your-PC-IP>:7890 from your phone)
"""
import asyncio
import base64
import configparser
import gzip
import hashlib
import hmac
import io
import json
import math
import logging
import logging.handlers
import os
import re
import secrets
import shutil
import socket
import sqlite3
import ssl
import struct
import threading
import time
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Flask, jsonify, make_response, request, send_file, send_from_directory

# ── givenergy-modbus library shim ──────────────────────────────────────────────
# Poll mode uses the library: v2.x (Python ≥3.14) is async; v0.10.x is sync.
# Gen3 "listen" mode needs NEITHER — it parses raw broadcast frames with the
# stdlib socket module — so library import failures are non-fatal: the app can
# still run in listen mode. _LIB is 'v2', 'v0', or None (poll unavailable).
_LIB = None
_API_V2 = False
_IR_BY_INDEX = {}
try:
    from givenergy_modbus.client.client import Client as _GivClient   # type: ignore
    _LIB, _API_V2 = "v2", True
except Exception:
    try:
        # 0.10.x — bypass the Pydantic model and read registers directly
        from givenergy_modbus.modbus import GivEnergyModbusTcpClient as _GivModbus  # type: ignore
        from givenergy_modbus.model.register import InputRegister as _IR             # type: ignore
        from givenergy_modbus.model.register_cache import RegisterCache as _RC       # type: ignore
        _LIB = "v0"
        # Map integer register index -> enum member, so the active-poll path can
        # use the same index-based field mapping as the Gen3 listen path.
        def _ir_index(m):
            v = m.value
            return v[0] if isinstance(v, tuple) else v
        _IR_BY_INDEX = {_ir_index(m): m for m in _IR}
    except Exception:
        _LIB = None   # no usable poll library — only listen mode will work

APP_VERSION = (Path(__file__).parent / "VERSION").read_text().strip()

# ── Data directory ─────────────────────────────────────────────────────────────
# Writable state (config, history DB, logs, backups, quick-action state) lives in
# ACBC_DATA_DIR when set, so a Docker container can persist everything on a single
# mounted volume while the code/static files stay read-only in the image. Unset
# (native installs) keeps it all beside the script, exactly as before.
_CODE_DIR = Path(__file__).parent
_DATA_DIR = Path(os.environ.get("ACBC_DATA_DIR", "").strip() or _CODE_DIR)
try:
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    _DATA_DIR = _CODE_DIR   # target not writable — fall back to the code dir
_CONFIG_PATH = _DATA_DIR / "config.ini"

# ── Config ─────────────────────────────────────────────────────────────────────
_cfg = configparser.ConfigParser(inline_comment_prefixes=(";", "#"))
_cfg.read(_CONFIG_PATH)

INVERTER_IP   = _cfg.get("inverter", "ip",            fallback="192.168.68.65")
INVERTER_PORT = _cfg.getint("inverter", "port",        fallback=8899)
NUM_BATTERIES = _cfg.getint("inverter", "num_batteries", fallback=1)
# Connection mode: auto | poll | listen
#   poll   = actively read registers (Gen2 and most inverters)
#   listen = passively decode the broadcast stream (Gen3 / HV hybrid)
#   auto   = try poll first; if the inverter won't answer but is broadcasting,
#            switch to listen automatically.
INVERTER_MODE = _cfg.get("inverter", "mode", fallback="auto").strip().lower()
_active_mode  = ""   # resolved at runtime ('poll' or 'listen'), shown in settings
# Control-page power display: show charge/discharge limits in watts instead of %.
# The register tops out at 50 ("full power"), so watts = (limit/50) × max_power.
# The battery's true max power isn't in a single clean register, so these are
# user settings (sensible default; the user matches them to their GivEnergy app).
POWER_UNITS     = _cfg.get("inverter",    "power_units",   fallback="percent").strip().lower()
MAX_CHARGE_W    = _cfg.getint("inverter", "max_charge_w",    fallback=2600)
MAX_DISCHARGE_W = _cfg.getint("inverter", "max_discharge_w", fallback=2600)
POLL_INTERVAL      = _cfg.getint("server", "poll_interval",      fallback=10)
WEB_PORT           = _cfg.getint("server", "web_port",           fallback=7890)
DATA_RETENTION_DAYS = _cfg.getint("server", "data_retention_days", fallback=365)

MET_API_KEY       = _cfg.get("weather",    "met_api_key",       fallback="")
MET_GEOHASH       = _cfg.get("weather",    "geohash",           fallback="")
WEATHER_POSTCODE  = _cfg.get("weather",    "postcode",          fallback="")
WEATHER_POLL_MINS = _cfg.getint("weather", "poll_interval_mins", fallback=30)

SF_LAT     = _cfg.get("solar_forecast", "latitude",      fallback="").strip()
SF_LON     = _cfg.get("solar_forecast", "longitude",     fallback="").strip()
SF_POSTCODE = _cfg.get("solar_forecast", "postcode",     fallback="").strip()
SF_TILT    = _cfg.get("solar_forecast", "panel_tilt",    fallback="").strip()
SF_AZ      = _cfg.get("solar_forecast", "panel_azimuth", fallback="").strip()
SF_KWP     = _cfg.get("solar_forecast", "panel_kwp",     fallback="").strip()
SF_API_KEY = _cfg.get("solar_forecast", "api_key",       fallback="").strip()

PRED_BATTERY_KWH     = _cfg.getfloat("predictive_charge", "battery_kwh",        fallback=0.0)
PRED_PESSIMISM       = _cfg.getfloat("predictive_charge", "pessimism_factor",    fallback=0.85)
PRED_EVENING_RESERVE = _cfg.getfloat("predictive_charge", "evening_reserve_kwh", fallback=3.0)
PRED_MIN_SOC         = _cfg.getint(  "predictive_charge", "minimum_soc",         fallback=20)

YR_CONSUMPTION_OVERRIDE_KWH = _cfg.getfloat("year_projection", "consumption_kwh_override", fallback=0.0)
YR_SOLAR_OVERRIDE_KWH       = _cfg.getfloat("year_projection", "solar_kwh_override",       fallback=0.0)

# Plug-in ("balcony") solar detection. UK legalised plug-in solar on 27 Aug 2026:
# an <=800VA micro-inverter plugged straight into a socket circuit, with no CT
# clamp and no metering. It sits downstream of the inverter's grid CT, so the
# inverter cannot see it at all -- its generation simply shows up as the house
# drawing less from the grid. Every figure derived from house load therefore
# reads low. Costs stay correct (grid import/export are still measured), but
# consumption, solar totals and self-sufficiency do not.
# notified = user has been told / has dismissed the hint; declared = user has
# confirmed they really do have one, which suppresses the hint permanently.
PLUGIN_SOLAR_NOTIFIED = _cfg.getboolean("plugin_solar", "notified", fallback=False)
PLUGIN_SOLAR_DECLARED = _cfg.getboolean("plugin_solar", "declared", fallback=False)

# EcoFlow STREAM integration -- MEASURED plug-in solar, as opposed to the
# heuristic detection above. When enabled, the AC watts the STREAM feeds into
# the house are read from EcoFlow's cloud and added back on to house load and
# solar for display. This is CLOUD-BACKED: it needs an outbound connection to
# EcoFlow, exactly like the Octopus / Met Office / Forecast.Solar calls the app
# already makes. It is unrelated to the "no GivEnergy cloud account" claim.
# Credentials come from developer-eu.ecoflow.com. `serial` is discovered on
# first connect if left blank.
# Inverter clock. The scheduler writes charge/discharge SLOT registers (HR 94/95,
# HR 56/57) as wall-clock HH:MM windows, and the INVERTER decides whether "now"
# falls inside one using its own RTC. So a drifting inverter clock silently stops
# scheduled rules firing: the dashboard writes a perfectly good 14:30-15:00 slot
# and the inverter simply does not believe it is 14:30 yet. Nothing in the app
# corrected this before - sync_time only ever ran from the manual button, so the
# clock was free to drift indefinitely between presses. Reported on #53.
AUTO_CLOCK_SYNC    = _cfg.getboolean("inverter", "auto_clock_sync", fallback=True)

ECOFLOW_ENABLED    = _cfg.getboolean("ecoflow", "enabled",    fallback=False)
ECOFLOW_ACCESS_KEY = _cfg.get(       "ecoflow", "access_key", fallback="").strip()
ECOFLOW_SECRET_KEY = _cfg.get(       "ecoflow", "secret_key", fallback="").strip()
ECOFLOW_SERIAL     = _cfg.get(       "ecoflow", "serial",     fallback="").strip()

# EV charger and heat pump (#62). Both loads are already inside the inverter's
# Home figure, so they are read separately and shown as a split of Home: never
# added on top. EV: a myenergi Zappi, via myenergi's cloud (hub serial + API key).
# Heat pump: an emonPi / EmonCMS input on the LAN (base URL + read API key +
# the input, as "node/name" or its numeric id).
EV_ENABLED       = _cfg.getboolean("ev", "enabled",    fallback=False)
EV_HUB_SERIAL    = _cfg.get(       "ev", "hub_serial", fallback="").strip()
EV_API_KEY       = _cfg.get(       "ev", "api_key",    fallback="").strip()
HP_ENABLED       = _cfg.getboolean("heat_pump", "enabled",     fallback=False)
HP_EMONCMS_URL   = _cfg.get(       "heat_pump", "emoncms_url", fallback="").strip()
HP_API_KEY       = _cfg.get(       "heat_pump", "api_key",     fallback="").strip()
HP_INPUT         = _cfg.get(       "heat_pump", "input",       fallback="").strip()
# Display only: show Home with the EV and heat pump taken off. Stored data,
# costs and the AI tools keep the full Home figure either way.
HOME_EXCLUDES_LOADS = _cfg.getboolean("home", "exclude_ev_heat_pump", fallback=False)

# Alexa custom skill (Echo Show). Blank skill_id = /alexa is not served at all.
ALEXA_SKILL_ID      = _cfg.get(       "alexa", "skill_id",      fallback="").strip()
ALEXA_ALLOW_CONTROL = _cfg.getboolean("alexa", "allow_control", fallback=False)


def _sf_configured() -> bool:
    return all([SF_LAT, SF_LON, SF_TILT, SF_AZ, SF_KWP])

# When False, control/action endpoints are open (local-only convenience mode).
# Settings always stays behind the strict password check regardless.
REQUIRE_AUTH = _cfg.getboolean("server", "require_auth", fallback=True)
# Origins allowed to embed the dashboard in an iframe (#61) - validated into
# FRAME_ANCESTORS once logging exists, next to add_security_headers().
FRAME_ANCESTORS_RAW = _cfg.get("server", "frame_ancestors", fallback="")

BACKUP_ENABLED   = _cfg.getboolean("backup", "enabled",   fallback=True)
BACKUP_KEEP_DAYS = _cfg.getint("backup",     "keep_days", fallback=7)
# Where the daily backups go. Blank = the "backups" folder beside the database.
# Point it at a mounted network share or USB disk so the backups don't wear the
# same SD card as the database, and survive it if it fails.
BACKUP_PATH      = _cfg.get("backup", "path", fallback="").strip()

CHECK_UPDATES = _cfg.getboolean("server", "check_for_updates", fallback=True)

# ── Scheduler (app-held, 48 half-hour block engine — see BACKLOG.md) ──────────
# Master on/off + the baseline mode asserted in every unscheduled block.
# Per-rule schedule rows live in the `schedules` DB table, not in config.
SCHEDULER_ENABLED  = _cfg.getboolean("scheduler", "enabled", fallback=False)
SCHEDULER_BASELINE = _cfg.get("scheduler", "baseline", fallback="eco").strip().lower()
SCHEDULER_BASELINE_SOC_RESERVE = max(4, min(100, _cfg.getint("scheduler", "baseline_soc_reserve", fallback=4)))

# ── Database schema version ────────────────────────────────────────────────────
# Increment when a new migration step is added to init_db().
# PRAGMA user_version tracks which version the installed DB is on.
# Migration steps follow the pattern: if version < N: …; conn.execute("PRAGMA user_version = N")
_SCHEMA_VERSION = 1
# NOTE: the scheduler requires exclusive inverter control.  If a cloud integration
# (Octopus Intelligent Flux, Predbat, etc.) is active, its register locks will cause
# scheduler writes to be silently rejected by the firmware — behaviour is undefined.
# Disconnect any cloud integration before enabling the scheduler.
_SCHED_BASELINES   = ("eco", "storage")   # eco = discharge-on/grid-charge-off
if SCHEDULER_BASELINE not in _SCHED_BASELINES:
    SCHEDULER_BASELINE = "eco"

# ── Axle Energy (VPP grid events, Self-Dispatch mode) ─────────────────────────
# Axle pays per kWh exported during its grid events. In Self-Dispatch mode it
# sends the inverter nothing: the scheduler does the export. The token is the
# one from Axle > Account > Settings > Home Assistant (a secret - config only).
def _parse_window(raw: str) -> "tuple[str, str] | None":
    """'HH:MM-HH:MM' -> ('HH:MM', 'HH:MM'), zero-padded; None if invalid or empty."""
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*", str(raw or ""))
    if not m:
        return None
    h1, m1, h2, m2 = (int(x) for x in m.groups())
    if h1 > 23 or h2 > 23 or m1 > 59 or m2 > 59 or (h1, m1) == (h2, m2):
        return None
    return f"{h1:02d}:{m1:02d}", f"{h2:02d}:{m2:02d}"

def _axle_window(key: str, fallback: str) -> "tuple[str, str]":
    return _parse_window(_cfg.get("axle", key, fallback=fallback)) or _parse_window(fallback)

AXLE_ENABLED   = _cfg.getboolean("axle", "enabled", fallback=False)
AXLE_TOKEN     = _cfg.get("axle", "token", fallback="").strip()
AXLE_URL       = _cfg.get("axle", "url",
                          fallback="https://api.axle.energy/vpp/home-assistant/event").strip()
# Lowest SOC an event may export down to when it falls between the peak and the
# next overnight charge (the battery is refilled within hours). Other events
# stop at the normal scheduler reserve.
AXLE_MIN_SOC   = max(4, min(100, _cfg.getint("axle", "min_soc", fallback=20)))
# Highest SOC a pre-event charge may aim for (above the usual 95% ceiling).
AXLE_MAX_SOC   = max(4, min(100, _cfg.getint("axle", "max_soc", fallback=100)))
AXLE_DEEP_FLOOR_WINDOW = _axle_window("deep_floor_window", "19:00-02:00")
AXLE_NO_CHARGE_WINDOW  = _axle_window("no_charge_window",  "16:00-19:00")

# AI assistants (MCP). Off until switched on in Settings; the token is stored
# only as a SHA-256 hash.
MCP_ENABLED    = _cfg.getboolean("mcp", "enabled", fallback=False)
MCP_TOKEN_HASH = _cfg.get("mcp", "token_hash", fallback="").strip()
# Control tools (quick actions, hold, schedule rule changes) - off by default.
MCP_ALLOW_CONTROL = _cfg.getboolean("mcp", "allow_control", fallback=False)

# ── Quick Actions (1-hour manual charge / discharge buttons) ─────────────────
# Buttons shown on the home page when enabled; each runs for up to 1 hour then
# auto-reverts to the same baseline the scheduler uses.
QUICK_ACTIONS_ENABLED      = _cfg.getboolean("quick_actions", "enabled",            fallback=False)
QUICK_CHARGE_POWER_PCT     = max(1, min(100, _cfg.getint("quick_actions", "charge_power_pct",    fallback=100)))
QUICK_DISCHARGE_POWER_PCT  = max(1, min(100, _cfg.getint("quick_actions", "discharge_power_pct", fallback=100)))
QUICK_CHARGE_TARGET_SOC    = max(4, min(100, _cfg.getint("quick_actions", "charge_target_soc",   fallback=100)))

_DEFAULT_HASH = hashlib.sha256(b"password").hexdigest()
ADMIN_HASH   = _cfg.get("admin", "password_hash", fallback=_DEFAULT_HASH)

LOG_LEVEL          = _cfg.get("logging", "log_level",           fallback="warning").strip().lower()
LOG_RETENTION_DAYS = _cfg.getint("logging", "log_retention_days", fallback=7)

# Syslog forwarding (#58). Two distinct streams, sent under different idents so
# they can be filtered apart at the collector:
#   app    -> everything that goes to dashboard.log. Chatty.
#   events -> the short list shown on the Activity screen: lost/restored
#             connection, status changes, scheduler actions.
# Requested with both, because having the noisy stream alongside the summary one
# is what makes an incident possible to pin down after the fact.
SYSLOG_ENABLED  = _cfg.getboolean("logging", "syslog_enabled",  fallback=False)
SYSLOG_HOST     = _cfg.get(       "logging", "syslog_host",     fallback="").strip()
SYSLOG_PORT     = _cfg.getint(    "logging", "syslog_port",     fallback=514)
SYSLOG_PROTOCOL = _cfg.get(       "logging", "syslog_protocol", fallback="udp").strip().lower()
SYSLOG_STREAMS  = _cfg.get(       "logging", "syslog_streams",  fallback="both").strip().lower()

_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 16384, 8, 1

def _hash_password(pw: str) -> str:
    """Hash a plaintext password with scrypt + random salt.
    Returns a self-describing string: scrypt:N:r:p:<salt_hex>:<hash_hex>
    """
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=32)
    return f"scrypt:{_SCRYPT_N}:{_SCRYPT_R}:{_SCRYPT_P}:{salt.hex()}:{h.hex()}"

def _verify_password(pw: str, stored: str) -> bool:
    """Verify a plaintext password against a stored hash.
    Supports both legacy SHA-256 (no prefix) and scrypt (scrypt: prefix).
    """
    if stored.startswith("scrypt:"):
        try:
            _, n, r, p, salt_hex, hash_hex = stored.split(":")
            h = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt_hex),
                               n=int(n), r=int(r), p=int(p), dklen=32)
            return h.hex() == hash_hex
        except Exception:
            return False
    return hashlib.sha256(pw.encode()).hexdigest() == stored

_COLOUR_DEFAULTS: dict[str, str] = {
    "solar":    "#f59e0b",
    "home":     "#38bdf8",
    "grid_in":  "#f87171",
    "grid_out": "#4ade80",
    "bat_chg":  "#818cf8",
    "bat_dis":  "#c084fc",
    "soc":      "#fbbf24",
    # Power graph (separate from the bar chart above)
    "graph_solar":   "#f59e0b",
    "graph_home":    "#38bdf8",
    "graph_bat_chg": "#818cf8",
    "graph_bat_dis": "#c084fc",
    "graph_grid":    "#f87171",
    "graph_soc":     "#fbbf24",
}
CHART_COLORS: dict[str, str] = {
    k: _cfg.get("colours", k, fallback=v)
    for k, v in _COLOUR_DEFAULTS.items()
}

def _valid_hex(v: str) -> bool:
    return (isinstance(v, str) and len(v) == 7 and v[0] == "#"
            and all(c in "0123456789abcdefABCDEF" for c in v[1:]))

def _authorised():
    """Check X-Admin-Password header against stored hash.
    Used for Settings and other config endpoints, which ALWAYS require the
    password regardless of REQUIRE_AUTH.
    On successful login against a legacy SHA-256 hash, silently upgrades
    to scrypt in config.ini.
    """
    global ADMIN_HASH
    pw = request.headers.get("X-Admin-Password", "")
    if not _verify_password(pw, ADMIN_HASH):
        return False
    if not ADMIN_HASH.startswith("scrypt:"):
        try:
            ADMIN_HASH = _hash_password(pw)
            cfg = configparser.ConfigParser(inline_comment_prefixes=(";", "#"))
            _config_path = _CONFIG_PATH
            cfg.read(_config_path)
            if not cfg.has_section("admin"):
                cfg.add_section("admin")
            cfg.set("admin", "password_hash", ADMIN_HASH)
            with open(_config_path, "w") as f:
                cfg.write(f)
            log.info("Password hash upgraded from SHA-256 to scrypt")
        except Exception as exc:
            log.warning("Could not upgrade password hash: %s", exc)
    return True

def _action_authorised():
    """Auth gate for control/action endpoints (control, scheduler, quick
    actions, logs).  Open when REQUIRE_AUTH is off (local-only convenience
    mode); otherwise falls back to the strict password check."""
    return (not REQUIRE_AUTH) or _authorised()

# ── Tariff / cost estimation ──────────────────────────────────────────────────
# Max stored/derived TOU windows. Raised from 3 to 8 in v3.0 (#55): the "base +
# deviations" model can need up to ~5 windows for tariffs like Cosy, whose cheap
# rate runs in three disjoint stretches plus a separate peak.
_MAX_TOU_WINDOWS  = 8
TARIFF_CURRENCY   = _cfg.get("tariff",    "currency_symbol",   fallback="£")
TARIFF_STANDING_P = _cfg.getfloat("tariff", "standing_charge_p", fallback=0.0)
TARIFF_EXPORT_P   = _cfg.getfloat("tariff", "export_rate_p",     fallback=0.0)
TARIFF_IMPORT_P   = _cfg.getfloat("tariff", "import_rate_p",     fallback=0.0)
TARIFF_TOU: list[dict] = []
for _i in range(1, _MAX_TOU_WINDOWS + 1):
    _tn  = _cfg.get("tariff", f"tou_{_i}_name",          fallback="")
    _ts  = _cfg.get("tariff", f"tou_{_i}_start",         fallback="")
    _te  = _cfg.get("tariff", f"tou_{_i}_end",           fallback="")
    _tr  = _cfg.getfloat("tariff", f"tou_{_i}_rate_p",          fallback=0.0)
    _ter = _cfg.getfloat("tariff", f"tou_{_i}_export_rate_p",   fallback=0.0)
    if _tn and _ts and _te:
        TARIFF_TOU.append({"name": _tn, "start": _ts, "end": _te,
                           "rate_p": _tr, "export_rate_p": _ter})
# EV off-peak pricing (#62): on tariffs like Intelligent Octopus Go, power drawn
# while the car charges is billed at the off-peak rate even outside the normal
# window. Rate 0 means "use the cheapest time-of-use rate".
TARIFF_EV_OFFPEAK   = _cfg.getboolean("tariff", "ev_offpeak",        fallback=False)
TARIFF_EV_OFFPEAK_P = _cfg.getfloat("tariff",   "ev_offpeak_rate_p", fallback=0.0)
_EV_CHARGING_W      = 500   # below this the charger is idle or topping off

# ── Auto-tariff source ────────────────────────────────────────────────────────
TARIFF_SOURCE     = _cfg.get("tariff", "tariff_source",      fallback="manual")
OCTOPUS_REGION    = _cfg.get("tariff", "octopus_region",     fallback="").upper().strip()
OCTOPUS_POSTCODE  = _cfg.get("tariff", "octopus_postcode",   fallback="").strip()
_RATES_LAST_FETCHED = _cfg.get("tariff", "rates_last_fetched", fallback="")
_PRODUCT_OVERRIDE = {
    "octopus_agile":            _cfg.get("tariff", "product_agile",            fallback=""),
    "octopus_tracker":          _cfg.get("tariff", "product_tracker",          fallback=""),
    "octopus_cosy":             _cfg.get("tariff", "product_cosy",             fallback=""),
    "octopus_go":               _cfg.get("tariff", "product_go",               fallback=""),
    "octopus_flux":             _cfg.get("tariff", "product_flux",             fallback=""),
    "octopus_intelligent_flux": _cfg.get("tariff", "product_intelligent_flux", fallback=""),
    "octopus_flexible":         _cfg.get("tariff", "product_flexible",         fallback=""),
    "edf_freephase":            _cfg.get("tariff", "product_edf",              fallback=""),
}

_PRODUCT_DEFAULTS = {
    "octopus_agile":             "AGILE-24-10-01",
    "octopus_tracker":           "SILVER-25-04-15",
    "octopus_cosy":              "COSY-22-12-08",
    "octopus_go":                "GO-VAR-22-10-14",
    "octopus_flux":              "FLUX-IMPORT-23-02-14",
    "octopus_intelligent_flux":  "INTELLI-FLUX-IMPORT-23-07-14",
    "octopus_flexible":          "VAR-22-11-01",
    "edf_freephase":             "EDF_FREEPHASE_DYNAMIC_12M_HH",
}
_AGILE_EXPORT_PRODUCT  = "AGILE-OUTGOING-19-05-13"
_EXPORT_PRODUCT_DEFAULTS = {
    # Separate export product with distinct rates
    "octopus_flux": "FLUX-EXPORT-23-02-14",
}
# Sources where export rates mirror import rates (no separate export product)
_MIRROR_EXPORT_SOURCES = frozenset({"octopus_intelligent_flux"})
_OCTOPUS_BASE          = "https://api.octopus.energy/v1"
_EDF_BASE              = "https://api.edfgb-kraken.energy/v1"
_VARIABLE_RATE_SOURCES = frozenset({"octopus_agile", "edf_freephase"})
_TARIFF_SOURCES = frozenset({
    "manual", "octopus_agile", "octopus_tracker", "octopus_cosy",
    "octopus_go", "octopus_flux", "octopus_intelligent_flux",
    "octopus_flexible", "edf_freephase",
})
_fetch_lock            = threading.Lock()
_fetch_status: dict    = {"ok": None, "msg": "Never fetched", "fetched_at": "",
                           "slots_today": 0, "slots_tomorrow": 0}

_today_import_cost_p   = 0.0
_today_export_income_p = 0.0
_today_cost_date       = ""    # YYYY-MM-DD; empty forces recompute on first poll
_tariff_dirty          = False  # set True when config saved; poll thread recomputes
_last_cost_poll_ts     = 0.0   # Unix ts of last TOU accumulation (0 = use POLL_INTERVAL)
_today_register_date   = ""    # YYYY-MM-DD; updated every poll for end-of-day capture
_prev_grid_in_today    = 0.0   # register kWh from previous poll (for day-end flat save)
_prev_grid_out_today   = 0.0


def _tariff_configured() -> bool:
    if TARIFF_SOURCE not in ("manual", ""):
        return True   # API-managed source is always "configured"
    return TARIFF_IMPORT_P > 0 or bool(TARIFF_TOU)


def _tariff_import_rate(ts: float) -> float:
    """Return import tariff rate (p/kWh) for a Unix timestamp."""
    if TARIFF_SOURCE in _VARIABLE_RATE_SOURCES:
        return _agile_rate_at(ts, "import")
    if not TARIFF_TOU:
        return TARIFF_IMPORT_P
    dt = datetime.fromtimestamp(ts)
    tod = dt.hour * 60 + dt.minute
    for w in TARIFF_TOU:
        s = int(w["start"][:2]) * 60 + int(w["start"][3:5])
        e = int(w["end"][:2])   * 60 + int(w["end"][3:5])
        if s == e:
            continue
        active = (s <= tod < e) if s < e else (tod >= s or tod < e)
        if active:
            return w["rate_p"]
    return TARIFF_IMPORT_P


def _tariff_export_rate(ts: float) -> float:
    """Return export tariff rate (p/kWh) for a Unix timestamp.
    Checks per-window export_rate_p; falls back to flat TARIFF_EXPORT_P."""
    if TARIFF_SOURCE in _VARIABLE_RATE_SOURCES:
        return _agile_rate_at(ts, "export")
    if not TARIFF_TOU:
        return TARIFF_EXPORT_P
    dt = datetime.fromtimestamp(ts)
    tod = dt.hour * 60 + dt.minute
    for w in TARIFF_TOU:
        s = int(w["start"][:2]) * 60 + int(w["start"][3:5])
        e = int(w["end"][:2])   * 60 + int(w["end"][3:5])
        if s == e:
            continue
        active = (s <= tod < e) if s < e else (tod >= s or tod < e)
        if active:
            return w.get("export_rate_p", TARIFF_EXPORT_P)
    return TARIFF_EXPORT_P


def _in_tou_window(ts: float) -> bool:
    """Return True if ts falls within any defined TOU window.
    For variable-rate sources (Agile/FreePhase) always True — every slot is variable."""
    if TARIFF_SOURCE in _VARIABLE_RATE_SOURCES:
        return True
    if not TARIFF_TOU:
        return False
    dt = datetime.fromtimestamp(ts)
    tod = dt.hour * 60 + dt.minute
    for w in TARIFF_TOU:
        s = int(w["start"][:2]) * 60 + int(w["start"][3:5])
        e = int(w["end"][:2])   * 60 + int(w["end"][3:5])
        if s == e:
            continue
        active = (s <= tod < e) if s < e else (tod >= s or tod < e)
        if active:
            return True
    return False


def _ev_offpeak_rate():
    """The rate for import while the EV charges, or None when not in use: off,
    or no rate given and no time-of-use rate to take the cheapest from."""
    if not TARIFF_EV_OFFPEAK:
        return None
    if TARIFF_EV_OFFPEAK_P > 0:
        return TARIFF_EV_OFFPEAK_P
    rates = [w["rate_p"] for w in TARIFF_TOU if (w.get("rate_p") or 0) > 0]
    return min(rates) if rates else None


def _ev_import_rate(ts: float, ev_w):
    """Import rate at ts if the EV was charging (ev_w at or above the charging
    threshold) and EV off-peak pricing is on, else None. Never dearer than the
    normal rate at that time."""
    if ev_w is None or ev_w < _EV_CHARGING_W:
        return None
    r = _ev_offpeak_rate()
    if r is None:
        return None
    return min(r, _tariff_import_rate(ts))


# ── Auto-tariff fetch infrastructure ─────────────────────────────────────────

def _agile_slot_start(ts: float) -> str:
    """Return the UTC ISO8601 30-min slot-start string for a Unix timestamp."""
    dt  = datetime.utcfromtimestamp(ts)
    m30 = 0 if dt.minute < 30 else 30
    return dt.replace(minute=m30, second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _agile_rate_at(ts: float, direction: str = "import") -> float:
    """Return the inc-VAT Agile/FreePhase rate (p/kWh) for the slot at ts.
    Falls back to the flat TARIFF_IMPORT_P / TARIFF_EXPORT_P if no DB row found."""
    slot = _agile_slot_start(ts)
    col  = "import_p" if direction == "import" else "export_p"
    try:
        with _db() as conn:
            row = conn.execute(
                f"SELECT {col} FROM agile_rates WHERE slot_start = ?", (slot,)
            ).fetchone()
        if row and row[0] is not None:
            return max(0.0, float(row[0]))
    except Exception:
        pass
    return TARIFF_IMPORT_P if direction == "import" else TARIFF_EXPORT_P


def _http_get_json(url: str, timeout: int = 15) -> dict:
    """GET a URL and return parsed JSON. Raises on HTTP error or timeout."""
    req = urllib.request.Request(
        url, headers={"User-Agent": "ACBC-GivEnergy-Dashboard/2.3"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _get_product_code(source: str) -> str:
    return _PRODUCT_OVERRIDE.get(source) or _PRODUCT_DEFAULTS.get(source, "")


def _octopus_tariff_code(product: str, region: str) -> str:
    return f"E-1R-{product}-{region}"


def _tariff_api_base(product: str) -> str:
    return _EDF_BASE if product.upper().startswith("EDF_") else _OCTOPUS_BASE


def _fetch_octopus_unit_rates(product: str, tariff_code: str,
                               period_from: str = "", period_to: str = "") -> list:
    """Fetch standard unit rates. Returns list of result dicts."""
    base = _tariff_api_base(product)
    url  = (f"{base}/products/{product}/electricity-tariffs/{tariff_code}"
            f"/standard-unit-rates/?page_size=100")
    if period_from:
        url += f"&period_from={urllib.parse.quote(period_from)}"
    if period_to:
        url += f"&period_to={urllib.parse.quote(period_to)}"
    return _http_get_json(url).get("results", [])


def _fetch_standing_charge(product: str, tariff_code: str) -> float:
    """Return current standing charge (p/day inc VAT), or 0 on failure."""
    base = _tariff_api_base(product)
    url  = (f"{base}/products/{product}/electricity-tariffs/{tariff_code}"
            f"/standing-charges/?page_size=1")
    try:
        results = _http_get_json(url).get("results", [])
        return float(results[0]["value_inc_vat"]) if results else 0.0
    except Exception:
        return 0.0


def _lookup_region(postcode: str) -> str:
    """Look up DNO region code (A-P) from a UK postcode via Octopus API."""
    pc  = urllib.parse.quote_plus(postcode.replace(" ", ""))
    url = f"{_OCTOPUS_BASE}/industry/grid-supply-points/?postcode={pc}"
    results = _http_get_json(url).get("results", [])
    return results[0].get("group_id", "").lstrip("_").upper() if results else ""


def _is_bst(dt: datetime) -> bool:
    """Approximate UK BST detection for a naive UTC datetime."""
    m, d = dt.month, dt.day
    return (4 <= m <= 9) or (m == 3 and d >= 25) or (m == 10 and d < 25)


def _dominant_rate(slots: list) -> float:
    """Return the rate that covers the greatest total duration in a slot list.

    Used for export products where the cheapest rate is an anomalous overnight
    window — the dominant rate gives a more representative base flat rate.
    """
    rate_dur: dict = {}
    for r in slots:
        vf = r.get("valid_from", "");  vt = r.get("valid_to", "")
        if not vf or not vt:
            continue
        try:
            secs = (datetime.strptime(vt[:16], "%Y-%m-%dT%H:%M") -
                    datetime.strptime(vf[:16], "%Y-%m-%dT%H:%M")).total_seconds()
        except ValueError:
            secs = 0
        key = round(float(r.get("value_inc_vat", 0)), 2)
        rate_dur[key] = rate_dur.get(key, 0.0) + secs
    return float(max(rate_dur, key=rate_dur.get)) if rate_dur else 0.0


def _extract_tou_windows(slots: list, label: str = "") -> tuple:
    """
    Derive a base flat rate and TOU windows from unit-rate records.
    `label` (e.g. "import"/"export") only tags the DEBUG lines.

    Handles both wide-window tariffs (e.g. Cosy/Flux: a few multi-hour records)
    and half-hourly slot tariffs (e.g. IntelligentFlux: ~48 records/day with
    2–3 distinct rate values).

    Algorithm:
    1. Sort by start time and merge consecutive same-rate runs into contiguous bands.
    2. Base flat rate = the rate covering the greatest total duration (dominant).
    3. Every band whose rate *differs* from base — cheaper OR pricier — becomes a
       named window, each disjoint stretch kept separately.

    Taking the cheapest band as base (pre-v3.0) mis-set Flux's base to its
    off-peak rate and left standard-rate stretches costed at off-peak (#55).
    Because standard is the fragmented, dominant rate, making it the base means
    its scattered stretches simply fall through to the flat rate and need no
    window at all — only the (typically contiguous) off-peak/peak deviations do.

    Returns (base_rate, [{name, start, end, rate_p, export_rate_p}, ...]).
    """
    if not slots:
        return 0.0, []

    # Parse to (local_start_dt, local_end_dt, rate)
    parsed = []
    for r in slots:
        vf = r.get("valid_from", "");  vt = r.get("valid_to", "")
        if not vf or not vt:
            continue
        try:
            dt_f = datetime.strptime(vf[:16], "%Y-%m-%dT%H:%M")
            dt_t = datetime.strptime(vt[:16], "%Y-%m-%dT%H:%M")
        except ValueError:
            continue
        off  = timedelta(hours=1 if _is_bst(dt_f) else 0)
        rate = round(float(r.get("value_inc_vat", 0)), 4)
        parsed.append((dt_f + off, dt_t + off, rate))

    if not parsed:
        return 0.0, []
    parsed.sort(key=lambda x: x[0])

    # Merge contiguous same-rate runs (handles half-hourly slot tariffs).
    # Keep the datetimes so we can measure each band's duration.
    merged = []   # list of (start_dt, end_dt, rate)
    rs, re, rr = parsed[0]
    for s, e, r in parsed[1:]:
        if r == rr and s <= re:     # same rate, adjacent or overlapping
            re = max(re, e)
        else:
            merged.append((rs, re, rr))
            rs, re, rr = s, e, r
    merged.append((rs, re, rr))

    # Base rate = the rate covering the greatest total duration (the flat rate).
    dur_by_rate: dict = {}
    for s, e, r in merged:
        dur_by_rate[r] = dur_by_rate.get(r, 0.0) + (e - s).total_seconds()
    base_rate = max(dur_by_rate, key=dur_by_rate.get)

    _tag = f"[{label}] " if label else ""
    if log.isEnabledFor(logging.DEBUG):
        hours = {round(r, 4): round(sec / 3600, 2) for r, sec in dur_by_rate.items()}
        log.debug("%sTOU extract: %d band(s), base=%.4fp (dominant by duration); "
                  "rate->hours=%s", _tag, len(merged), base_rate, hours)

    # Name each distinct deviation rate by its relation to base. In practice the
    # big tariffs have one cheaper rate and/or one pricier rate; extra levels get
    # "Super off-peak"/"Super peak" so names stay unique and intuitive.
    cheaper = sorted(r for r in dur_by_rate if r < base_rate)   # ascending (cheapest first)
    pricier = sorted(r for r in dur_by_rate if r > base_rate)   # ascending
    name_of: dict = {}
    for i, r in enumerate(cheaper):
        name_of[r] = "Super off-peak" if (len(cheaper) > 1 and i == 0) else "Off-peak"
    for i, r in enumerate(pricier):
        name_of[r] = "Super peak" if (len(pricier) > 1 and i == len(pricier) - 1) else "Peak"

    # Emit one window per deviating band, in chronological order. Bands equal to
    # base are omitted — they are covered by the flat rate. A fetch can span more
    # than one day, so the same daily window (e.g. Go's 00:30-05:30 off-peak)
    # recurs; dedupe by clock time + rate so it is stored once. Cap defensively.
    windows = []
    seen = set()
    for s, e, r in merged:
        if r == base_rate:
            continue
        start, end = s.strftime("%H:%M"), e.strftime("%H:%M")
        key = (start, end, round(r, 4))
        if key in seen:
            continue
        seen.add(key)
        windows.append({"name": name_of[r], "start": start, "end": end,
                        "rate_p": r, "export_rate_p": 0.0})
    windows = windows[:_MAX_TOU_WINDOWS]
    if log.isEnabledFor(logging.DEBUG):
        for w in windows:
            log.debug("%sTOU window: %-14s %s-%s  %.4fp",
                      _tag, w["name"], w["start"], w["end"], w["rate_p"])
    return base_rate, windows


def _save_fetched_rates(import_p=None, export_p=None, standing_p=None,
                         tou_windows=None) -> None:
    """Write fetched rates to config.ini, update in-memory globals, mark dirty.

    Safety rule: a fetched value only overwrites an existing value when it is
    valid (> 0).  This prevents a bad API response or a missing rate from
    silently zeroing out a rate the user entered manually.
    Standing charge is exempt — 0 is a legitimate value for that field.
    """
    global TARIFF_IMPORT_P, TARIFF_EXPORT_P, TARIFF_STANDING_P
    global TARIFF_TOU, _RATES_LAST_FETCHED, _tariff_dirty
    cfg = configparser.ConfigParser(inline_comment_prefixes=(";", "#"))
    cfg.read(_CONFIG_PATH)
    if not cfg.has_section("tariff"):
        cfg.add_section("tariff")
    if import_p is not None and float(import_p) > 0:
        TARIFF_IMPORT_P = float(import_p)
        cfg.set("tariff", "import_rate_p", str(round(float(import_p), 4)))
    if export_p is not None and float(export_p) > 0:
        TARIFF_EXPORT_P = float(export_p)
        cfg.set("tariff", "export_rate_p", str(round(float(export_p), 4)))
    if standing_p is not None:                          # 0 is a valid standing charge
        TARIFF_STANDING_P = float(standing_p)
        cfg.set("tariff", "standing_charge_p", str(round(float(standing_p), 4)))
    if tou_windows is not None:
        # Strip any window whose import rate is 0 — these are bad API data
        valid_windows = [w for w in tou_windows if float(w.get("rate_p", 0)) > 0]
        TARIFF_TOU = valid_windows
        for i in range(1, _MAX_TOU_WINDOWS + 1):
            for k in (f"tou_{i}_name", f"tou_{i}_start", f"tou_{i}_end",
                      f"tou_{i}_rate_p", f"tou_{i}_export_rate_p"):
                cfg.remove_option("tariff", k)
        for i, w in enumerate(valid_windows[:_MAX_TOU_WINDOWS], 1):
            if w.get("name"):
                cfg.set("tariff", f"tou_{i}_name",          str(w["name"]))
                cfg.set("tariff", f"tou_{i}_start",         str(w["start"]))
                cfg.set("tariff", f"tou_{i}_end",           str(w["end"]))
                cfg.set("tariff", f"tou_{i}_rate_p",        str(round(float(w.get("rate_p", 0)), 4)))
                cfg.set("tariff", f"tou_{i}_export_rate_p", str(round(float(w.get("export_rate_p", 0)), 4)))
    ts_now = datetime.now().isoformat(timespec="seconds")
    _RATES_LAST_FETCHED = ts_now
    cfg.set("tariff", "rates_last_fetched", ts_now)
    with open(_CONFIG_PATH, "w") as f:
        cfg.write(f)
    _tariff_dirty = True


def _fetch_agile_rates() -> dict:
    """Fetch Agile / EDF FreePhase half-hourly import+export slots (today + tomorrow)."""
    global _RATES_LAST_FETCHED
    region  = OCTOPUS_REGION
    product = _get_product_code("edf_freephase" if TARIFF_SOURCE == "edf_freephase"
                                else "octopus_agile")
    tariff  = _octopus_tariff_code(product, region)
    now_utc = datetime.utcnow()
    from_s  = now_utc.strftime("%Y-%m-%dT00:00Z")
    to_s    = (now_utc + timedelta(days=2)).strftime("%Y-%m-%dT00:00Z")

    try:
        import_slots = _fetch_octopus_unit_rates(product, tariff, from_s, to_s)
    except Exception as exc:
        msg = f"Agile import fetch failed: {exc}"
        log.warning(msg)
        _fetch_status.update({"ok": False, "msg": msg})
        return {"ok": False, "msg": msg}

    export_dict: dict = {}
    if TARIFF_SOURCE == "octopus_agile":
        try:
            et = _octopus_tariff_code(_AGILE_EXPORT_PRODUCT, region)
            export_dict = {
                s["valid_from"]: float(s["value_inc_vat"])
                for s in _fetch_octopus_unit_rates(_AGILE_EXPORT_PRODUCT, et, from_s, to_s)
            }
        except Exception as exc:
            log.warning("Agile export fetch failed (non-fatal): %s", exc)

    if not import_slots:
        msg = "No Agile slots returned from API"
        _fetch_status.update({"ok": False, "msg": msg})
        return {"ok": False, "msg": msg}

    # Validate each slot before writing.
    # Note: zero and negative import rates ARE valid for Agile (grid oversupply),
    # so we only reject slots that are structurally malformed.
    rows = []
    skipped = 0
    for s in import_slots:
        vf = s.get("valid_from", "")
        vt = s.get("valid_to", "")
        raw = s.get("value_inc_vat")
        if not vf or not vt or raw is None:
            skipped += 1
            continue
        try:
            imp_p = float(raw)
        except (TypeError, ValueError):
            skipped += 1
            continue
        exp_p = export_dict.get(vf)
        # Only use the fetched export rate if it looks valid; otherwise keep
        # whatever is already in the DB (by omitting this slot's export_p update
        # via the fallback to the existing stored value isn't possible with
        # INSERT OR REPLACE — so fall back to TARIFF_EXPORT_P as a safe default)
        if exp_p is None or not isinstance(exp_p, (int, float)):
            exp_p = TARIFF_EXPORT_P
        rows.append((vf, vt, imp_p, exp_p))

    if skipped:
        log.warning("Agile fetch: skipped %d malformed slot(s)", skipped)

    # Refuse to write if we got a suspiciously low number of valid slots —
    # a partial/corrupt API response should not overwrite good existing data
    if len(rows) < 24:
        msg = f"Agile fetch returned only {len(rows)} valid slot(s) — minimum 24 required; aborting write"
        log.warning(msg)
        _fetch_status.update({"ok": False, "msg": msg})
        return {"ok": False, "msg": msg}

    with _db() as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO agile_rates (slot_start, slot_end, import_p, export_p)"
            " VALUES (?,?,?,?)", rows
        )
        conn.execute(
            "DELETE FROM agile_rates"
            " WHERE slot_end < strftime('%Y-%m-%dT%H:%M:%SZ','now','-7 days')"
        )
        conn.commit()

    try:
        sc = _fetch_standing_charge(product, tariff)
        if sc > 0:
            _save_fetched_rates(standing_p=sc)
    except Exception as exc:
        log.warning("Agile standing charge fetch failed: %s", exc)

    today_s = now_utc.strftime("%Y-%m-%d")
    tom_s   = (now_utc + timedelta(days=1)).strftime("%Y-%m-%d")
    st      = sum(1 for r in rows if r[0].startswith(today_s))
    sm      = sum(1 for r in rows if r[0].startswith(tom_s))
    ts_now  = datetime.now().isoformat(timespec="seconds")
    _RATES_LAST_FETCHED = ts_now
    _fetch_status.update({
        "ok": True, "fetched_at": ts_now, "slots_today": st, "slots_tomorrow": sm,
        "msg": f"{len(rows)} slots loaded ({sm} for tomorrow)",
    })
    return {"ok": True, "msg": _fetch_status["msg"]}


def _fetch_tracker_rates() -> dict:
    """Fetch today's single Octopus Tracker rate."""
    global _RATES_LAST_FETCHED
    region  = OCTOPUS_REGION
    product = _get_product_code("octopus_tracker")
    tariff  = _octopus_tariff_code(product, region)
    now_utc = datetime.utcnow()
    from_s  = now_utc.strftime("%Y-%m-%dT00:00Z")
    to_s    = (now_utc + timedelta(days=1)).strftime("%Y-%m-%dT00:00Z")
    try:
        slots = _fetch_octopus_unit_rates(product, tariff, from_s, to_s)
        if not slots:
            return {"ok": False, "msg": "No Tracker rate returned from API"}
        # API returns newest first; find the slot currently active (valid_from <= now)
        now_str = now_utc.strftime("%Y-%m-%dT%H:%M")
        active = sorted(
            [s for s in slots if s.get("valid_from", "") <= now_str],
            key=lambda s: s.get("valid_from", ""), reverse=True
        )
        rate = float((active[0] if active else slots[-1])["value_inc_vat"])
        sc   = _fetch_standing_charge(product, tariff)
        _save_fetched_rates(import_p=rate,
                            standing_p=sc if sc > 0 else None,
                            tou_windows=[])
        msg = f"Tracker: {rate:.2f}p/kWh"
        _fetch_status.update({"ok": True, "msg": msg, "fetched_at": _RATES_LAST_FETCHED,
                              "slots_today": 1, "slots_tomorrow": 0})
        return {"ok": True, "msg": msg}
    except Exception as exc:
        msg = f"Tracker fetch failed: {exc}"
        log.warning(msg)
        _fetch_status.update({"ok": False, "msg": msg})
        return {"ok": False, "msg": msg}


def _fetch_static_rates(source: str) -> dict:
    """Fetch rates for Cosy, Go, Flux, or Flexible Octopus."""
    global _RATES_LAST_FETCHED
    region  = OCTOPUS_REGION
    product = _get_product_code(source)
    tariff  = _octopus_tariff_code(product, region)
    now_utc = datetime.utcnow()
    from_s  = now_utc.strftime("%Y-%m-%dT00:00Z")
    to_s    = (now_utc + timedelta(days=1)).strftime("%Y-%m-%dT00:00Z")
    try:
        slots = _fetch_octopus_unit_rates(product, tariff, from_s, to_s)
        if not slots:
            slots = _fetch_octopus_unit_rates(product, tariff)   # no date filter fallback
        if not slots:
            return {"ok": False, "msg": f"No rates returned for {source}"}
        sc    = _fetch_standing_charge(product, tariff)
        rates = {round(float(r["value_inc_vat"]), 2) for r in slots}
        label = source.replace('octopus_', '').replace('_', ' ').title()
        log.debug("Fetch %s: %d unit-rate slot(s), %d distinct rate(s) %s, standing=%.2fp",
                  source, len(slots), len(rates), sorted(rates), sc)

        # Resolve export rates:
        #   a) Mirror sources — export rate == import rate per window (no separate product)
        #   b) Sources with a known export product — fetch and cross-reference by time
        exp_product   = _EXPORT_PRODUCT_DEFAULTS.get(source, "")
        exp_base_rate = None
        exp_window_rates: dict = {}   # window_start_hhmm → export_rate_p

        if source in _MIRROR_EXPORT_SOURCES:
            pass   # handled after windows are built (import rates copied to export)
        elif exp_product:
            try:
                exp_tariff  = _octopus_tariff_code(exp_product, region)
                exp_slots   = _fetch_octopus_unit_rates(exp_product, exp_tariff, from_s, to_s)
                if not exp_slots:
                    exp_slots = _fetch_octopus_unit_rates(exp_product, exp_tariff)
                if exp_slots:
                    exp_rates_set = {round(float(r["value_inc_vat"]), 2) for r in exp_slots}
                    # Dominant-by-duration gives the representative standard rate,
                    # not an anomalous overnight minimum
                    exp_base_rate = _dominant_rate(exp_slots)
                    if len(exp_rates_set) > 1:
                        _, exp_wins = _extract_tou_windows(exp_slots, label="export")
                        for w in exp_wins:
                            exp_window_rates[w["start"]] = round(w["rate_p"], 4)
            except Exception as exc:
                log.warning("Export rate fetch failed for %s: %s", source, exc)

        if len(rates) <= 1:
            rate = float(slots[0]["value_inc_vat"])
            _save_fetched_rates(import_p=rate,
                                export_p=exp_base_rate,
                                standing_p=sc if sc > 0 else None,
                                tou_windows=[])
            msg = f"{label}: {rate:.2f}p/kWh flat"
        else:
            base_rate, windows = _extract_tou_windows(slots, label="import")
            if not windows:
                # _extract_tou_windows() found nothing (e.g. all slots have
                # valid_to=None — open-ended flat tariff with a recent rate change).
                # Pick the most recently started currently-active rate instead.
                now_str = now_utc.strftime("%Y-%m-%dT%H:%M")
                active = sorted(
                    [s for s in slots if s.get("valid_from", "") <= now_str],
                    key=lambda s: s.get("valid_from", ""), reverse=True
                )
                if active:
                    base_rate = float(active[0]["value_inc_vat"])
                _save_fetched_rates(import_p=base_rate,
                                    export_p=exp_base_rate,
                                    standing_p=sc if sc > 0 else None,
                                    tou_windows=[])
                msg = f"{label}: {base_rate:.2f}p/kWh flat"
                _fetch_status.update({"ok": True, "msg": msg,
                                      "fetched_at": _RATES_LAST_FETCHED,
                                      "slots_today": 0, "slots_tomorrow": 0})
                return {"ok": True, "msg": msg}
            # Annotate each TOU window with its export rate
            if source in _MIRROR_EXPORT_SOURCES:
                # Export rate == import rate for this tariff
                for w in windows:
                    w["export_rate_p"] = w["rate_p"]
                exp_base_rate = base_rate
            else:
                for w in windows:
                    if w["start"] in exp_window_rates:
                        w["export_rate_p"] = exp_window_rates[w["start"]]
            _save_fetched_rates(import_p=base_rate,
                                export_p=exp_base_rate,
                                standing_p=sc if sc > 0 else None,
                                tou_windows=windows)
            if windows:
                peak_desc = ", ".join(
                    f"{w['name']} {w['start']}–{w['end']} "
                    f"{w['rate_p']:.2f}p in"
                    + (f"/{w['export_rate_p']:.2f}p out" if w.get('export_rate_p') else "")
                    for w in windows
                )
                msg = f"{label}: {base_rate:.2f}p base · {peak_desc}"
            else:
                msg = f"{label}: {base_rate:.2f}p/kWh"
        _fetch_status.update({"ok": True, "msg": msg, "fetched_at": _RATES_LAST_FETCHED,
                              "slots_today": 0, "slots_tomorrow": 0})
        return {"ok": True, "msg": msg}
    except Exception as exc:
        msg = f"{source} fetch failed: {exc}"
        log.warning(msg)
        _fetch_status.update({"ok": False, "msg": msg})
        return {"ok": False, "msg": msg}


def _do_rate_fetch() -> dict:
    """Thread-safe dispatcher: fetch rates from the configured tariff source."""
    if TARIFF_SOURCE in ("manual", ""):
        return {"ok": False, "msg": "Manual tariff — no fetch needed"}
    if not OCTOPUS_REGION:
        return {"ok": False, "msg": "Region code not configured — enter your region (A–P) or use postcode look-up"}
    if not _fetch_lock.acquire(blocking=False):
        return {"ok": True, "msg": "Fetch in progress — rates will update shortly"}
    try:
        src = TARIFF_SOURCE
        if src in _VARIABLE_RATE_SOURCES:
            result = _fetch_agile_rates()
        elif src == "octopus_tracker":
            result = _fetch_tracker_rates()
        elif src in ("octopus_cosy", "octopus_go", "octopus_flux",
                     "octopus_intelligent_flux", "octopus_flexible"):
            result = _fetch_static_rates(src)
        else:
            result = {"ok": False, "msg": f"Unknown source: {src}"}
        # One INFO line per fetch records the derived base rate + windows, so a
        # "rates look wrong after fetch" report (e.g. #55) is diagnosable from the
        # log alone. DEBUG detail lives in the fetch/extract helpers below.
        if result.get("ok"):
            log.info("Tariff fetch (%s): %s", src, result.get("msg", ""))
        else:
            log.warning("Tariff fetch (%s) failed: %s", src, result.get("msg", ""))
        return result
    except Exception as exc:
        msg = f"Rate fetch error: {exc}"
        log.error(msg)
        return {"ok": False, "msg": msg}
    finally:
        _fetch_lock.release()


def _startup_fetch() -> None:
    """Fetch rates at startup if data is missing or stale."""
    if TARIFF_SOURCE in ("manual", "") or not OCTOPUS_REGION:
        return
    should_fetch = not _RATES_LAST_FETCHED
    if not should_fetch and TARIFF_SOURCE in _VARIABLE_RATE_SOURCES:
        today = datetime.utcnow().strftime("%Y-%m-%d")
        try:
            with _db() as conn:
                cnt = conn.execute(
                    "SELECT COUNT(*) FROM agile_rates WHERE slot_start LIKE ?",
                    (today + "%",)
                ).fetchone()[0]
            should_fetch = cnt < 20
        except Exception:
            should_fetch = True
    elif not should_fetch:
        try:
            last = datetime.fromisoformat(_RATES_LAST_FETCHED)
            should_fetch = last.date() < datetime.now().date()
        except Exception:
            should_fetch = True
    if should_fetch:
        log.info("Auto-tariff: fetching rates at startup")
        _do_rate_fetch()


def _rate_fetch_loop() -> None:
    """Background thread: daily fetch at 16:30 + Agile retry at 20:00."""
    _startup_fetch()
    last_day_fetched = ""
    last_day_retried = ""
    while True:
        time.sleep(60)
        now  = datetime.now()
        date = now.strftime("%Y-%m-%d")
        if now.hour == 16 and now.minute == 30 and date != last_day_fetched:
            last_day_fetched = date
            _do_rate_fetch()
        if (TARIFF_SOURCE in _VARIABLE_RATE_SOURCES
                and now.hour == 20 and now.minute == 0
                and date != last_day_retried):
            last_day_retried = date
            tom = (now + timedelta(days=1)).strftime("%Y-%m-%d")
            try:
                with _db() as conn:
                    cnt = conn.execute(
                        "SELECT COUNT(*) FROM agile_rates WHERE slot_start LIKE ?",
                        (tom + "%",)
                    ).fetchone()[0]
            except Exception:
                cnt = 0
            if cnt < 45:
                log.info("Agile: only %d slots for tomorrow — retrying fetch", cnt)
                _do_rate_fetch()


DB_PATH           = _DATA_DIR / "history.db"
_QA_STATE_PATH    = _DATA_DIR / "quick_action_state.json"
BACKUPS_DIR       = _DATA_DIR / "backups"
PENDING_IMPORT        = Path(str(DB_PATH) + ".pending")       # history.db.pending
PENDING_CONFIG_IMPORT = Path(str(_CONFIG_PATH) + ".pending")  # config.ini.pending

# ── Backup / restore ─────────────────────────────────────────────────────────
_BACKUP_PATH_MAX = 255
_backup_last_error = None      # why the last daily backup failed, shown in Settings
_backup_failed_day = None      # don't retry a failed daily backup on every reading


def _backup_dir() -> Path:
    """The folder daily backups go to: the configured one, else the local default."""
    return Path(BACKUP_PATH) if BACKUP_PATH else BACKUPS_DIR


def _backup_path_problem(path: str) -> "str | None":
    """Why `path` can't take backups, or None if it can. The local default is
    created when needed. A custom folder never is: if a network share isn't
    mounted, creating its folder would quietly put the backups on the SD card."""
    if not path:
        return None
    d = Path(path)
    if not d.is_absolute():
        return "Give the full path of the backup folder, starting with /"
    if not d.is_dir():
        return f"The backup folder {path} doesn't exist (is the drive or share mounted?)"
    if not os.access(d, os.W_OK | os.X_OK):
        return f"The dashboard can't write to the backup folder {path}"
    return None


def _stream_db_gz(out: Path) -> bool:
    """Gzip the live database page by page straight into `out`, with no full-size
    copy written first. The single SELECT reads one consistent snapshot, while
    writers carry on. False if this SQLite lacks the sqlite_dbpage table."""
    src = sqlite3.connect(DB_PATH)
    try:
        try:
            cur = src.execute("SELECT data FROM sqlite_dbpage ORDER BY pgno")
        except sqlite3.OperationalError:
            return False
        with gzip.open(out, "wb", compresslevel=6) as g:
            for (page,) in cur:
                g.write(page)
        return True
    finally:
        src.close()


def _copy_db_gz(out: Path) -> None:
    """Fallback: SQLite's online backup API to a temporary copy beside `out`, then
    gzip it. The copy goes in the backup folder, so a backup to another drive
    still writes nothing extra to the database's own disk."""
    tmp = out.with_name(out.name + ".tmpdb")
    try:
        src = sqlite3.connect(DB_PATH)
        try:
            bk = sqlite3.connect(str(tmp))
            src.backup(bk)
            bk.close()
        finally:
            src.close()
        with open(tmp, "rb") as f, gzip.open(out, "wb") as g:
            shutil.copyfileobj(f, g)
    finally:
        tmp.unlink(missing_ok=True)


def _make_backup_gz(dest: Path):
    """Write a consistent, gzipped copy of the live database to `dest`. Safe while
    the database is being written. A half-written file never takes the real name,
    so a backup cut short by a power cut or a full disk can't pass as a good one."""
    dest = Path(dest)
    dest.parent.mkdir(exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    try:
        if not _stream_db_gz(part):
            _copy_db_gz(part)
        os.replace(part, dest)
    finally:
        part.unlink(missing_ok=True)

def _prune_backups(days: int):
    bdir = _backup_dir()
    if not bdir.exists():
        return
    cutoff = time.time() - days * 86400
    for p in bdir.glob("history-*.db.gz"):
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
        except OSError:
            pass

def _maybe_backup():
    """Create one auto-backup per calendar day (on the first reading after
    midnight), then prune old ones. Cheap no-op once today's exists."""
    global _backup_last_error, _backup_failed_day
    if not BACKUP_ENABLED:
        return
    today = datetime.now().strftime('%Y%m%d')
    dest = _backup_dir() / f"history-{today}.db.gz"
    if dest.exists() or _backup_failed_day == today:
        return
    try:
        problem = _backup_path_problem(BACKUP_PATH)
        if problem:
            raise OSError(problem)
        _make_backup_gz(dest)
        _prune_backups(BACKUP_KEEP_DAYS)
        _backup_last_error = None
        log.info("Daily backup written: %s", dest)
    except Exception as exc:
        _backup_failed_day, _backup_last_error = today, str(exc)
        log.error("Backup failed: %s", exc)
        _log_event("info", f"Daily backup failed: {exc}")

def _last_backup_info():
    """Return (filename, iso-date) of the most recent auto-backup, or (None,None)."""
    bdir = _backup_dir()
    try:
        if not bdir.is_dir():
            return None, None
        files = sorted(bdir.glob("history-*.db.gz"))
    except OSError:                          # a share that has gone away
        return None, None
    if not files:
        return None, None
    latest = files[-1]
    return latest.name, datetime.fromtimestamp(latest.stat().st_mtime).strftime("%Y-%m-%d %H:%M")

def _apply_pending_imports():
    """If a restore was staged (database and/or config.ini), swap it in on
    startup, after backing up whatever it's about to replace."""
    if PENDING_IMPORT.exists():
        try:
            if DB_PATH.exists():
                BACKUPS_DIR.mkdir(exist_ok=True)
                safe = BACKUPS_DIR / f"pre-import-{datetime.now().strftime('%Y%m%d-%H%M%S')}.db.gz"
                try:
                    _make_backup_gz(safe)
                except Exception as exc:
                    log.error("Could not back up current DB before import: %s", exc)
            # Clear stale WAL/SHM so the new file isn't mixed with old journal data
            for ext in ("-wal", "-shm"):
                p = Path(str(DB_PATH) + ext)
                if p.exists():
                    p.unlink(missing_ok=True)
            shutil.move(str(PENDING_IMPORT), str(DB_PATH))
            log.info("Imported database applied from staged restore.")
        except Exception as exc:
            log.error("Failed to apply pending database import: %s", exc)

    if PENDING_CONFIG_IMPORT.exists():
        try:
            if _CONFIG_PATH.exists():
                BACKUPS_DIR.mkdir(exist_ok=True)
                safe = BACKUPS_DIR / f"pre-import-config-{datetime.now().strftime('%Y%m%d-%H%M%S')}.ini"
                try:
                    shutil.copyfile(_CONFIG_PATH, safe)
                except Exception as exc:
                    log.error("Could not back up current config.ini before import: %s", exc)
            shutil.move(str(PENDING_CONFIG_IMPORT), str(_CONFIG_PATH))
            log.info("Imported config.ini applied from staged restore.")
        except Exception as exc:
            log.error("Failed to apply pending config.ini import: %s", exc)

_LOG_LEVELS    = {"debug": logging.DEBUG, "info": logging.INFO, "warning": logging.WARNING}
_log_level_int = _LOG_LEVELS.get(LOG_LEVEL, logging.WARNING)
logging.basicConfig(
    level=_log_level_int,
    format="%(asctime)s %(levelname)-8s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("dashboard")

_log_file_handler = None
_LOG_PATH = _DATA_DIR / "dashboard.log"
try:
    _log_file_handler = logging.handlers.TimedRotatingFileHandler(
        _LOG_PATH, when="midnight", backupCount=LOG_RETENTION_DAYS, encoding="utf-8"
    )
    _log_file_handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)-8s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    ))
    logging.getLogger().addHandler(_log_file_handler)
except Exception as _log_err:
    print(f"[WARNING] Could not open log file {_LOG_PATH}: {_log_err}")

# The givenergy-modbus library logs a multi-line traceback on every transient
# read failure (very common on Modbus TCP). These are harmless blips that we
# already handle ourselves, so silence the library's own noisy error logging.
logging.getLogger("givenergy_modbus").setLevel(logging.CRITICAL)
# pymodbus (the transport underneath) can be chatty too.
logging.getLogger("pymodbus").setLevel(logging.CRITICAL)


def _set_log_level(level_name: str) -> None:
    """Change log verbosity at runtime without restarting."""
    global LOG_LEVEL
    lvl = _LOG_LEVELS.get(level_name.lower(), logging.WARNING)
    logging.getLogger().setLevel(lvl)
    LOG_LEVEL = level_name.lower()


# ── Syslog forwarding (#58) ───────────────────────────────────────────────────
# The event stream gets its own logger rather than riding on `log`, so the two
# can carry different syslog idents and be filtered apart at the collector.
# It does not propagate: events already reach dashboard.log through _log_event's
# own log call, and propagating would duplicate every event in the app stream.
event_log = logging.getLogger("dashboard.events")
event_log.propagate = False
event_log.setLevel(logging.INFO)

_syslog_handlers: dict = {}     # "app" | "events" -> handler
_syslog_status  = "disabled"    # surfaced in Settings so failures are visible

# Activity-log kinds mapped onto syslog severities. 'fault' is a real problem
# worth alerting on; the rest are informational.
_EVENT_LEVELS = {"fault": logging.ERROR, "status": logging.INFO, "info": logging.INFO}


def _syslog_teardown() -> None:
    for name, handler in list(_syslog_handlers.items()):
        target = logging.getLogger() if name == "app" else event_log
        try:
            target.removeHandler(handler)
            handler.close()
        except Exception:
            pass
        _syslog_handlers.pop(name, None)


def _configure_syslog() -> str:
    """(Re)build syslog handlers from the current config. Returns a status string.

    Never raises: a syslog collector being down, renamed or misconfigured must
    never stop the dashboard running. A TCP handler fails loudly at construction
    if the host is unreachable, so that is caught here and reported in Settings
    rather than taking the process with it."""
    global _syslog_status
    _syslog_teardown()

    if not SYSLOG_ENABLED:
        _syslog_status = "disabled"
        return _syslog_status
    if not SYSLOG_HOST:
        _syslog_status = "error: no host set"
        log.warning("Syslog enabled but no host configured")
        return _syslog_status

    socktype = socket.SOCK_STREAM if SYSLOG_PROTOCOL == "tcp" else socket.SOCK_DGRAM
    wanted = {"app":    SYSLOG_STREAMS in ("app", "both"),
              "events": SYSLOG_STREAMS in ("events", "both")}
    made = []
    for name, enabled in wanted.items():
        if not enabled:
            continue
        try:
            h = logging.handlers.SysLogHandler(
                address=(SYSLOG_HOST, SYSLOG_PORT), socktype=socktype)
            h.ident = "givenergy-events: " if name == "events" else "givenergy: "
            h.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
            (logging.getLogger() if name == "app" else event_log).addHandler(h)
            _syslog_handlers[name] = h
            made.append(name)
        except Exception as exc:
            _syslog_status = f"error: {exc}"
            log.warning("Syslog %s stream could not be started: %s", name, exc)
            _syslog_teardown()
            return _syslog_status

    _syslog_status = (f"sending {'+'.join(made)} to {SYSLOG_HOST}:{SYSLOG_PORT}/{SYSLOG_PROTOCOL}"
                      if made else "enabled but no streams selected")
    log.info("Syslog: %s", _syslog_status)
    return _syslog_status

# ── Database ───────────────────────────────────────────────────────────────────
def _db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn

def init_db():
    # ── Schema migration policy ────────────────────────────────────────────────
    # This runs on every startup and upgrades an existing database IN PLACE
    # without ever dropping data.  PRAGMA user_version tracks which migrations
    # have been applied; increment _SCHEMA_VERSION and add a guarded block below
    # for each new change.  Existing tables use CREATE IF NOT EXISTS; new columns
    # use ALTER TABLE guarded by a PRAGMA table_info check.
    with _db() as conn:
        _db_version = conn.execute("PRAGMA user_version").fetchone()[0]
        conn.execute("""
            CREATE TABLE IF NOT EXISTS snapshots (
                ts                  INTEGER PRIMARY KEY,
                solar_w             INTEGER,
                home_w              INTEGER,
                battery_w           INTEGER,
                battery_charging    INTEGER,
                battery_discharging INTEGER,
                grid_w              INTEGER,
                grid_importing      INTEGER,
                grid_exporting      INTEGER,
                soc                 INTEGER,
                solar_today         REAL,
                grid_in_today       REAL,
                grid_out_today      REAL,
                bat_chg_today       REAL,
                bat_dis_today       REAL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ts ON snapshots(ts)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS control_log (
                id      INTEGER PRIMARY KEY AUTOINCREMENT,
                ts      INTEGER NOT NULL,
                command TEXT    NOT NULL,
                params  TEXT,
                success INTEGER NOT NULL DEFAULT 1,
                message TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS event_log (
                id      INTEGER PRIMARY KEY AUTOINCREMENT,
                ts      INTEGER NOT NULL,
                kind    TEXT    NOT NULL,   -- 'status' | 'fault' | 'info'
                message TEXT    NOT NULL
            )
        """)
        # Scheduler rules (app-held 48-block engine — see BACKLOG.md).
        # days_mask: 7-bit, bit0=Mon … bit6=Sun (127 = every day).
        # target_soc applies to 'charge' only (NULL otherwise).
        conn.execute("""
            CREATE TABLE IF NOT EXISTS schedules (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                enabled    INTEGER NOT NULL DEFAULT 1,
                action     TEXT    NOT NULL,           -- 'charge' | 'hold' | 'export'
                start_hhmm TEXT    NOT NULL,           -- 'HH:MM' (snaps to 30-min grid)
                end_hhmm   TEXT    NOT NULL,           -- 'HH:MM' (snaps to 30-min grid)
                days_mask  INTEGER NOT NULL DEFAULT 127,
                target_soc INTEGER,
                created    INTEGER NOT NULL
            )
        """)
        # Migration: add temperature columns if upgrading from an older version
        cols = [r[1] for r in conn.execute("PRAGMA table_info(snapshots)")]
        if "t_battery"  not in cols:
            conn.execute("ALTER TABLE snapshots ADD COLUMN t_battery  REAL")
        if "t_heatsink" not in cols:
            conn.execute("ALTER TABLE snapshots ADD COLUMN t_heatsink REAL")
        # Migration: plug-in (EcoFlow STREAM) AC watts into the house.
        # Stored RAW and SEPARATELY -- solar_w and home_w keep the inverter's own
        # figures untouched, and the correction is applied at display time. A
        # cloud outage then leaves visible NULLs instead of silently writing gaps
        # that would look like genuine low-consumption periods.
        if "plugin_w" not in cols:
            conn.execute("ALTER TABLE snapshots ADD COLUMN plugin_w REAL")
        # Migration: grid voltage and frequency (#59). NULL on rows recorded
        # before this shipped, and on gateway profiles whose page does not carry
        # them, so charts must tolerate gaps rather than assume a value.
        if "grid_v" not in cols:
            conn.execute("ALTER TABLE snapshots ADD COLUMN grid_v REAL")
        if "grid_hz" not in cols:
            conn.execute("ALTER TABLE snapshots ADD COLUMN grid_hz REAL")
        # Partial index on the plug-in rows. Must come AFTER the plugin_w
        # migration above: on a fresh database the column does not exist until
        # then, and creating the index first fails outright.
        # Plug-in solar exists only from the day the integration was switched on,
        # so these are a tiny fraction of the table. Without this, integrating
        # plug-in energy scans all 2.2M rows to find a few thousand (1.06s on
        # real data) because IS NOT NULL cannot use the plain ts index.
        conn.execute("CREATE INDEX IF NOT EXISTS idx_plugin_ts "
                     "ON snapshots(ts) WHERE plugin_w IS NOT NULL")
        # Migration (#62): EV charger and heat pump watts, each a part of home_w.
        # NULL when unknown (integration off, source offline), never 0, for the
        # same reason as plugin_w. Partial indexes for the same reason too.
        for col in ("ev_w", "hp_w"):
            if col not in cols:
                conn.execute(f"ALTER TABLE snapshots ADD COLUMN {col} REAL")
            conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{col}_ts "
                         f"ON snapshots(ts) WHERE {col} IS NOT NULL")
        sched_cols = [r[1] for r in conn.execute("PRAGMA table_info(schedules)")]
        if "power_pct" not in sched_cols:
            conn.execute("ALTER TABLE schedules ADD COLUMN power_pct INTEGER NOT NULL DEFAULT 50")
        if "predictive" not in sched_cols:
            conn.execute("ALTER TABLE schedules ADD COLUMN predictive INTEGER NOT NULL DEFAULT 0")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS daily_costs (
                date              TEXT PRIMARY KEY,   -- YYYY-MM-DD
                import_cost_p     REAL NOT NULL DEFAULT 0,
                export_income_p   REAL NOT NULL DEFAULT 0,
                standing_charge_p REAL NOT NULL DEFAULT 0
            )
        """)
        # Per-day rollup of the inverter's own daily counters, plus plug-in
        # energy. A CACHE, not a source of truth: every row can be recomputed
        # from snapshots, so it can never drift into being quietly wrong - a
        # missing or stale row is simply rebuilt. See _ensure_daily_totals.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS daily_totals (
                day        TEXT PRIMARY KEY,   -- YYYY-MM-DD, local
                last_ts    INTEGER NOT NULL,
                s          REAL NOT NULL DEFAULT 0,   -- solar_today
                gi         REAL NOT NULL DEFAULT 0,   -- grid_in_today
                go_        REAL NOT NULL DEFAULT 0,   -- grid_out_today
                bc         REAL NOT NULL DEFAULT 0,   -- bat_chg_today
                bd         REAL NOT NULL DEFAULT 0,   -- bat_dis_today
                p          REAL NOT NULL DEFAULT 0    -- plug-in kWh
            )
        """)
        dt_cols = [r[1] for r in conn.execute("PRAGMA table_info(daily_totals)")]
        for col in ("ev", "hp"):                  # EV / heat pump kWh (#62)
            if col not in dt_cols:
                conn.execute(f"ALTER TABLE daily_totals ADD COLUMN {col} REAL NOT NULL DEFAULT 0")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS agile_rates (
                slot_start TEXT PRIMARY KEY,   -- '2026-06-09T16:00:00Z' (UTC)
                slot_end   TEXT NOT NULL,
                import_p   REAL NOT NULL DEFAULT 0,
                export_p   REAL NOT NULL DEFAULT 0
            )
        """)
        # ── Mark schema version 1 (all tables above + additive column migrations)
        if _db_version < 1:
            conn.execute(f"PRAGMA user_version = 1")
        # Future migrations: add `if _db_version < N:` blocks here and
        # bump _SCHEMA_VERSION at the top of the file.
        conn.commit()

def _log_snapshot(data):
    with _db() as conn:
        conn.execute("""
            INSERT OR REPLACE INTO snapshots
            (ts, solar_w, home_w, battery_w, battery_charging, battery_discharging,
             grid_w, grid_importing, grid_exporting, soc,
             solar_today, grid_in_today, grid_out_today, bat_chg_today, bat_dis_today,
             t_battery, t_heatsink, plugin_w, grid_v, grid_hz, ev_w, hp_w)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            int(data["ts"]),
            data["solar_w"],   data["home_w"],
            data["battery_w"], int(data["battery_charging"]), int(data["battery_discharging"]),
            data["grid_w"],    int(data["grid_importing"]),   int(data["grid_exporting"]),
            data["soc"],
            data["solar_today"], data["grid_in_today"], data["grid_out_today"],
            data["bat_chg_today"], data["bat_dis_today"],
            data.get("t_battery"), data.get("t_heatsink"),
            # Read at write time so both the poll and listen paths capture it
            # without either needing to know the EcoFlow exists.
            _ef_power_w(),
            data.get("grid_v"), data.get("grid_hz"),
            _ev.power_w(), _hp.power_w(),
        ))
        conn.commit()

def _purge_old(days):
    cutoff = int(time.time()) - days * 86400
    with _db() as conn:
        conn.execute("DELETE FROM snapshots WHERE ts < ?", (cutoff,))
        # Keep event/control logs for the same retention window
        conn.execute("DELETE FROM event_log   WHERE ts < ?", (cutoff,))
        conn.execute("DELETE FROM control_log WHERE ts < ?", (cutoff,))
        conn.commit()

def _log_event(kind, message):
    with _db() as conn:
        conn.execute(
            "INSERT INTO event_log (ts, kind, message) VALUES (?,?,?)",
            (int(time.time()), kind, message))
        conn.commit()
    # Mirror onto the event stream for syslog (#58). Wrapped because a logging
    # handler must never be able to lose an event that is already safely in the
    # database -- the DB write above is what matters.
    try:
        event_log.log(_EVENT_LEVELS.get(kind, logging.INFO), "[%s] %s", kind, message)
    except Exception:
        pass


def _recompute_today_cost(grid_in_today: float = 0.0, grid_out_today: float = 0.0):
    """Recompute today's costs from snapshot history.  Call from poll thread only.

    Uses actual timestamp deltas between consecutive snapshots rather than
    POLL_INTERVAL to avoid the ~20% undercount caused by per-poll processing
    overhead (actual interval ≈ 12–13 s vs configured 10 s).

    Separates energy into TOU-window and flat-rate portions.  The flat-rate
    portion is back-filled from the inverter register totals (grid_in_today /
    grid_out_today) so that any service-stop gaps don't undercount costs.
    """
    global _today_import_cost_p, _today_export_income_p, _today_cost_date
    today_str = datetime.now().strftime("%Y-%m-%d")

    imp_tou  = 0.0   # pence: cost from snapshots within TOU windows
    exp_tou  = 0.0
    tou_imp_kwh = 0.0  # kWh inside TOU windows (to subtract from register)
    tou_exp_kwh = 0.0

    if _tariff_configured():
        try:
            with _db() as conn:
                snap_rows = list(conn.execute(
                    "SELECT ts, grid_w, grid_importing, grid_exporting, ev_w "
                    "FROM snapshots "
                    "WHERE date(ts,'unixepoch','localtime')=date('now','localtime') "
                    "ORDER BY ts"
                ))
            prev_ts = None
            for row in snap_rows:
                if prev_ts is None:
                    prev_ts = row["ts"]
                    continue
                delta = min(row["ts"] - prev_ts, 120.0)   # cap at 2 min (skip big service gaps)
                prev_ts = row["ts"]
                kwh = (row["grid_w"] or 0) / 1000.0 * delta / 3600.0
                ev_r = (_ev_import_rate(row["ts"], row["ev_w"])
                        if row["grid_importing"] else None)
                if ev_r is not None:
                    imp_tou     += kwh * ev_r
                    tou_imp_kwh += kwh
                elif _in_tou_window(row["ts"]):
                    if row["grid_importing"]:
                        imp_tou     += kwh * _tariff_import_rate(row["ts"])
                        tou_imp_kwh += kwh
                    elif row["grid_exporting"]:
                        exp_tou     += kwh * _tariff_export_rate(row["ts"])
                        tou_exp_kwh += kwh
        except Exception:
            pass

    # Flat-rate portion: prefer register total minus TOU kWh.  This automatically
    # fills any snapshot gap (service restarts, skipped polls, etc.) because the
    # inverter daily counter is always accurate.
    flat_imp = max(0.0, grid_in_today  - tou_imp_kwh) * TARIFF_IMPORT_P
    flat_exp = max(0.0, grid_out_today - tou_exp_kwh) * TARIFF_EXPORT_P

    _today_import_cost_p   = imp_tou  + flat_imp
    _today_export_income_p = exp_tou  + flat_exp
    _today_cost_date       = today_str


def _save_day_end_cost(date_str: str, import_cost_p: float, export_income_p: float):
    """Persist a day's final cost totals to daily_costs.  Overwrites if exists."""
    try:
        with _db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO daily_costs "
                "(date, import_cost_p, export_income_p, standing_charge_p) "
                "VALUES (?,?,?,?)",
                (date_str, import_cost_p, export_income_p, TARIFF_STANDING_P),
            )
            conn.commit()
    except Exception as exc:
        log.warning("Failed to save daily cost for %s: %s", date_str, exc)


def _dates_for_period(period_type: str, period_key: str) -> list:
    """Return list of YYYY-MM-DD strings for every day in the period up to today."""
    today = datetime.now().date()
    dates: list = []
    if period_type == "day":
        return [period_key]
    if period_type == "week":
        try:
            monday = datetime.strptime(period_key, "%Y-%m-%d").date()
        except ValueError:
            return []
        for i in range(7):
            d = monday + timedelta(days=i)
            if d <= today:
                dates.append(d.isoformat())
    elif period_type == "month":
        try:
            y, m = map(int, period_key.split("-"))
        except ValueError:
            return []
        d = datetime(y, m, 1).date()
        while d.month == m and d <= today:
            dates.append(d.isoformat())
            d += timedelta(days=1)
    elif period_type == "year":
        try:
            y = int(period_key)
        except ValueError:
            return []
        d = datetime(y, 1, 1).date()
        while d.year == y and d <= today:
            dates.append(d.isoformat())
            d += timedelta(days=1)
    return dates


def _batch_compute_and_store_costs(dates: list):
    """Compute costs for a list of past days in one DB scan and store in daily_costs.
    Handles both flat-rate (uses last-snapshot register) and TOU (uses actual ts deltas)."""
    if not dates:
        return
    ph = ",".join("?" * len(dates))
    imp_tou_by_day     = {d: 0.0 for d in dates}
    exp_tou_by_day     = {d: 0.0 for d in dates}
    tou_imp_kwh_by_day = {d: 0.0 for d in dates}
    tou_exp_kwh_by_day = {d: 0.0 for d in dates}
    grid_in_by_day     = {d: 0.0 for d in dates}
    grid_out_by_day    = {d: 0.0 for d in dates}
    try:
        # Bound by a ts RANGE rather than date(ts,'unixepoch','localtime') IN
        # (...): the function form cannot use the ts index and scans the whole
        # table. The range may cover days that were not asked for, so each row
        # is checked against `wanted` below.
        wanted = set(dates)
        t_lo = _local_day_bounds(min(dates))[0]
        t_hi = _local_day_bounds(max(dates))[1]
        with _db() as conn:
            # Last register reading per day (flat-rate back-fill basis)
            for row in conn.execute(
                "SELECT date(ts,'unixepoch','localtime') AS day, "
                "grid_in_today, grid_out_today FROM snapshots "
                "WHERE ts IN ("
                "  SELECT MAX(ts) FROM snapshots WHERE ts >= ? AND ts < ? "
                "  GROUP BY date(ts,'unixepoch','localtime'))",
                (t_lo, t_hi),
            ):
                if row["day"] not in wanted:
                    continue
                grid_in_by_day[row["day"]]  = row["grid_in_today"]  or 0.0
                grid_out_by_day[row["day"]] = row["grid_out_today"] or 0.0
            # All snapshots ordered by day then ts (for actual-delta computation)
            snap_rows = [r for r in conn.execute(
                "SELECT ts, grid_w, grid_importing, grid_exporting, ev_w, "
                "date(ts,'unixepoch','localtime') AS day "
                "FROM snapshots WHERE ts >= ? AND ts < ? "
                "ORDER BY ts",
                (t_lo, t_hi),
            ) if r["day"] in wanted]
    except Exception as exc:
        log.warning("_batch_compute_and_store_costs DB error: %s", exc)
        return
    prev_by_day: dict = {}
    for row in snap_rows:
        day = row["day"]
        if day not in prev_by_day:
            prev_by_day[day] = row["ts"]
            continue
        delta = min(row["ts"] - prev_by_day[day], 120.0)
        prev_by_day[day] = row["ts"]
        kwh = (row["grid_w"] or 0) / 1000.0 * delta / 3600.0
        ev_r = _ev_import_rate(row["ts"], row["ev_w"]) if row["grid_importing"] else None
        if ev_r is not None:
            imp_tou_by_day[day]     += kwh * ev_r
            tou_imp_kwh_by_day[day] += kwh
        elif _in_tou_window(row["ts"]):
            if row["grid_importing"]:
                imp_tou_by_day[day]     += kwh * _tariff_import_rate(row["ts"])
                tou_imp_kwh_by_day[day] += kwh
            elif row["grid_exporting"]:
                exp_tou_by_day[day]     += kwh * _tariff_export_rate(row["ts"])
                tou_exp_kwh_by_day[day] += kwh
    rows_to_insert = []
    for day in dates:
        flat_imp = max(0.0, grid_in_by_day[day]  - tou_imp_kwh_by_day[day]) * TARIFF_IMPORT_P
        flat_exp = max(0.0, grid_out_by_day[day] - tou_exp_kwh_by_day[day]) * TARIFF_EXPORT_P
        imp = imp_tou_by_day[day] + flat_imp
        exp = exp_tou_by_day[day] + flat_exp
        if imp > 0 or exp > 0 or grid_in_by_day[day] > 0:
            rows_to_insert.append((day, round(imp, 4), round(exp, 4), TARIFF_STANDING_P))
    if rows_to_insert:
        try:
            with _db() as conn:
                conn.executemany(
                    "INSERT OR REPLACE INTO daily_costs "
                    "(date, import_cost_p, export_income_p, standing_charge_p) VALUES (?,?,?,?)",
                    rows_to_insert,
                )
                conn.commit()
        except Exception as exc:
            log.warning("Failed to store batch daily costs: %s", exc)


# ── Cost back-fill worker ─────────────────────────────────────────────────────
# Computing a day's time-of-use costs needs every snapshot in that day, so a
# bulk back-fill of imported history is genuinely expensive - ~18s for a year on
# a 2.2M-row database. That cannot sit inside a page load, but it also must not
# silently hand back incomplete figures, which is how the "first view shows £0"
# bug behaved. So: small gaps are computed inline (normal running, unchanged),
# bulk gaps go to this worker, and callers can see that figures are still
# settling via _costs_pending().
_COST_INLINE_MAX_DAYS = 3      # above this, hand it to the worker
_COST_CHUNK_DAYS      = 14     # per batch, so the DB is released regularly
_cost_queue: set      = set()
_cost_queue_lock      = threading.Lock()
_cost_worker_started  = False


def _queue_cost_backfill(days) -> None:
    with _cost_queue_lock:
        _cost_queue.update(days)


def _costs_pending() -> int:
    """How many days are still waiting to be costed. 0 means the figures are
    complete, which is what the UI needs to know before presenting them."""
    with _cost_queue_lock:
        return len(_cost_queue)


def _cost_backfill_loop():
    """Drain the queue in chunks. Deliberately unhurried: this is catching up on
    history nobody is waiting on, and it must not compete with the live poll."""
    time.sleep(20)
    while True:
        with _cost_queue_lock:
            batch = sorted(_cost_queue)[:_COST_CHUNK_DAYS]
        if not batch:
            time.sleep(10)
            continue
        try:
            _batch_compute_and_store_costs(batch)
        except Exception as exc:
            log.warning("Cost back-fill failed for %s..%s: %s", batch[0], batch[-1], exc)
        # Drop them either way: a day that cannot be computed would otherwise
        # spin here for ever, which is the failure this whole area already had.
        with _cost_queue_lock:
            _cost_queue.difference_update(batch)
            left = len(_cost_queue)
        if left:
            log.info("Cost back-fill: %d day(s) remaining", left)
        else:
            log.info("Cost back-fill complete")
        time.sleep(1)


def _ensure_daily_costs(dates: list):
    """Check daily_costs for missing past dates and compute them in batch."""
    if not dates or not _tariff_configured():
        return
    ph = ",".join("?" * len(dates))
    try:
        with _db() as conn:
            cached = {r[0] for r in conn.execute(
                f"SELECT date FROM daily_costs WHERE date IN ({ph})", dates
            )}
    except Exception:
        cached = set()
    missing = [d for d in dates if d not in cached]
    if not missing:
        return
    # A day with no snapshots can never produce a daily_costs row, so it stays
    # "missing" for ever and re-triggers the backfill on EVERY request. That was
    # harmless while history only went back as far as the app had been running;
    # back-dating a year of data created 273 permanently-empty days in 2025 and
    # turned it into a guaranteed full-table rescan on every year view.
    # daily_totals knows exactly which days have data, and it is a 375-row table.
    try:
        with _db() as conn:
            ph2 = ",".join("?" * len(missing))
            have_data = {r[0] for r in conn.execute(
                f"SELECT day FROM daily_totals WHERE day IN ({ph2})", missing)}
    except Exception:
        have_data = set(missing)      # degrade to the old behaviour, not to silence
    missing = [d for d in missing if d in have_data]
    if not missing:
        return

    # A handful of days is fast and stays INLINE, so normal running is unchanged:
    # costs accrue a day at a time and the answer is always complete and correct.
    # A bulk back-fill is different - the time-of-use calculation needs every
    # snapshot in the range, so a year of imported history took ~18s. Blocking a
    # page load for that is not acceptable, so it is handed to the background
    # worker and the caller is told the figures are still incomplete.
    if len(missing) <= _COST_INLINE_MAX_DAYS:
        _batch_compute_and_store_costs(missing)
        return
    _queue_cost_backfill(missing)


def _get_costs_for_period(period_type: str, period_key: str) -> dict:
    """Aggregate cost totals for a history period using daily_costs cache.
    Returns dict with import/export/standing/total/net keys (all in pence)."""
    if not _tariff_configured():
        return {}
    dates = _dates_for_period(period_type, period_key)
    if not dates:
        return {}
    today = datetime.now().strftime("%Y-%m-%d")
    past_dates = [d for d in dates if d != today]
    _ensure_daily_costs(past_dates)
    imp = exp = sc = 0.0
    if past_dates:
        ph = ",".join("?" * len(past_dates))
        try:
            with _db() as conn:
                r = conn.execute(
                    f"SELECT COALESCE(SUM(import_cost_p),0), "
                    f"COALESCE(SUM(export_income_p),0), "
                    f"COALESCE(SUM(standing_charge_p),0) "
                    f"FROM daily_costs WHERE date IN ({ph})",
                    past_dates,
                ).fetchone()
            imp += r[0]; exp += r[1]; sc += r[2]
        except Exception:
            pass
    # Today: read from the live cache (thread-safe via _lock)
    if today in dates:
        with _lock:
            imp += _cached.get("import_cost_p",   0) or 0
            exp += _cached.get("export_income_p", 0) or 0
        sc += TARIFF_STANDING_P
    return {
        "import_cost_p":     round(imp, 2),
        "export_income_p":   round(exp, 2),
        "standing_charge_p": round(sc,  2),
        "total_cost_p":      round(imp + sc, 2),
        "net_cost_p":        round(imp + sc - exp, 2),
    }


# ── Shared state ───────────────────────────────────────────────────────────────
_lock        = threading.Lock()
_cached: dict = {}
_error: str   = ""

# Slave address of the inverter as seen in the most recent IR frame from the
# listen loop (frame[26]).  0 = not yet observed.  Read by the control engine
# as a hint; never used as the sole discriminator for generation.
_inverter_slave: int = 0

# Last SOC value seen from a Gateway AIO base=1780 broadcast (IR1801 = aio1_soc).
# Updated whenever a base=1780 frame arrives; merged into the base=1600 live dict.
_gateway_soc: int = 0

# ── Live-data smoothing ────────────────────────────────────────────────────────
# Fields that should almost never be zero in a real home.
# If a zero reading hasn't persisted for this many consecutive polls it is
# treated as a blip and the last known good value is shown instead.
_DEBOUNCE = {
    "home_w":    12,  # 12 × poll_interval = 120 s — home never truly reads 0
    "solar_w":   3,   #  3 × poll_interval =  30 s — night zeros last for hours so still stored
    "battery_w": 3,
}
_zero_streak: dict = {}
_last_good:   dict = {}

# SOC spike filter — maximum believable SOC change in one poll.
# At max charge rate ~2600 W on a 9.5 kWh battery, SOC can change at most
# ~0.08 % per 10 s poll.  A threshold of 5 % is ~60× the physical maximum,
# so this will never suppress real movement while catching corrupt IR59 reads.
_SOC_MAX_DELTA = 5
_last_soc:       int   | None = None

# BMS splice guard — track last good voltage and temperature so we can detect
# the sub-bus corruption signature documented in givenergy-modbus #256:
# the dongle re-frames corrupt RS485 data with a valid CRC, causing v_battery
# and t_battery to drop to 0 simultaneously while SOC also zeroes.
_last_v_battery: float | None = None
_last_t_battery: float | None = None

# Daily energy counters only ever rise during a day; the inverter resets them
# around midnight. A lower reading at any other time is a bad read: on a
# GIV-AC3.0 a lone 0 on the import counter appeared on 16 of 120 days, and each
# one wiped that day's off-peak import cost (the cost guard in _handle_reading
# took it as a reset) and dropped a spike into the history. So a drop is held
# at the day's highest value unless it is a genuine reset, which is either
#   - within _COUNTER_RESET_GRACE_MIN of midnight, or
#   - sustained for _COUNTER_DROP_CONFIRM consecutive readings - the inverter
#     can carry yesterday's totals a few minutes past midnight before resetting,
#     and a real reset persists where a bad read does not.
_DAILY_COUNTERS          = ("solar_today", "grid_in_today", "grid_out_today",
                            "bat_chg_today", "bat_dis_today")
_COUNTER_RESET_GRACE_MIN = 15
_COUNTER_DROP_CONFIRM    = 3
_counter_state = {"date": None, "best": {}, "drops": {}}


def _hold_daily_counters(out: dict, now: "datetime | None" = None) -> None:
    """Hold back mid-day drops in the daily energy counters (in place)."""
    now = now or datetime.now()
    today = now.date().isoformat()
    if _counter_state["date"] != today:
        _counter_state.update(date=today, best={}, drops={})
    in_grace = now.hour == 0 and now.minute < _COUNTER_RESET_GRACE_MIN
    best, drops = _counter_state["best"], _counter_state["drops"]
    for f in _DAILY_COUNTERS:
        v = out.get(f)
        if v is None:
            continue
        top = best.get(f)
        if top is None or v >= top:
            best[f], drops[f] = v, 0
            continue
        drops[f] = drops.get(f, 0) + 1
        if in_grace or drops[f] >= _COUNTER_DROP_CONFIRM:
            log.info("Daily counter %s reset %.1f -> %.1f (%s)", f, top, v,
                     "midnight" if in_grace else f"held {drops[f]} readings")
            best[f], drops[f] = v, 0
        else:
            log.warning("Daily counter %s dropped %.1f -> %.1f mid-day - "
                        "ignoring as a bad read", f, top, v)
            out[f] = top


def _smooth(data: dict) -> dict:
    """Return a copy of data with zero-blips, SOC spikes, BMS splice corruption
    and mid-day daily-counter drops suppressed."""
    global _last_soc, _last_v_battery, _last_t_battery
    out = dict(data)
    _hold_daily_counters(out)

    # Zero-blip debounce for power fields
    for field, needed in _DEBOUNCE.items():
        v = out.get(field) or 0
        if v == 0:
            streak = _zero_streak.get(field, 0) + 1
            _zero_streak[field] = streak
            if streak < needed and field in _last_good:
                out[field] = _last_good[field]   # hold last good value
        else:
            _zero_streak[field] = 0
            _last_good[field]   = v

    # SOC spike filter — reject single-poll jumps that exceed the physical maximum
    soc = out.get("soc")
    if soc is not None:
        if _last_soc is not None and _last_soc > 0 and abs(soc - _last_soc) > _SOC_MAX_DELTA:
            log.warning("SOC spike suppressed: %d%% → %d%% (held at %d%%)",
                        _last_soc, soc, _last_soc)
            out["soc"] = _last_soc
        elif soc == 0 and not _last_soc:
            # IR59 stuck at 0 with no good prior value: estimate from the BMS
            # capacity registers (rate-limited). _last_soc stays unseeded so a
            # real IR59 value is accepted the moment one appears.
            est = _bms_soc_fallback_value()
            if est:
                out["soc"] = est
                out["soc_source"] = "bms"
        else:
            _last_soc = soc

    # BMS splice guard — simultaneous zero of v_battery + t_battery is the
    # sub-bus splice corruption signature (givenergy-modbus #256). Genuine
    # readings cannot both be zero at the same time: no battery reads 0 V while
    # also at exactly 0 °C. Hold last-good for the whole cohort and also hold
    # SOC if it zeroed in the same poll.
    v_bat = out.get("v_battery")
    t_bat = out.get("t_battery")
    if (v_bat is not None and v_bat <= 0 and _last_v_battery
            and t_bat is not None and t_bat <= 0 and _last_t_battery is not None):
        log.warning("BMS splice suspected: v_battery=%.2f t_battery=%.1f "
                    "-- holding last-good (%.2f V / %.1f C)",
                    v_bat, t_bat, _last_v_battery, _last_t_battery)
        out["v_battery"] = _last_v_battery
        out["t_battery"] = _last_t_battery
        if out.get("soc") == 0 and _last_soc:
            out["soc"] = _last_soc
    else:
        if v_bat and v_bat > 0:
            _last_v_battery = v_bat
        if t_bat is not None and t_bat != 0:
            _last_t_battery = t_bat

    return out

# ── Weather ────────────────────────────────────────────────────────────────────
_weather_cached: dict = {}
_last_weather_ts: float = 0.0

# ── Solar forecast ─────────────────────────────────────────────────────────────
_sf_cached: dict = {}
_last_sf_ts: float = 0.0
_sf_fetch_active = False

def _weather_interval():
    return max(5, WEATHER_POLL_MINS) * 60

def _fetch_weather() -> dict:
    """Fetch latest land observation from Met Office DataHub."""
    url = f"https://data.hub.api.metoffice.gov.uk/observation-land/1/{MET_GEOHASH}"
    log.debug("Weather fetch: GET %s", url)
    req = urllib.request.Request(
        url, headers={"apikey": MET_API_KEY, "accept": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        obs = json.loads(r.read())
    latest = next(
        (o for o in reversed(obs) if "temperature" in o and "weather_code" in o), None)
    if not latest:
        raise ValueError("No complete observation in response")
    log.debug("Weather fetch: %d observation(s), using %s",
              len(obs) if isinstance(obs, list) else 0, latest.get("datetime", ""))
    return {
        "ok":           True,
        "temp":         round(latest["temperature"], 1),
        "weather_code": latest["weather_code"],
        "wind_dir":     latest.get("wind_direction", ""),
        "wind_mph":     round((latest.get("wind_speed") or 0) * 2.237),
        "humidity":     latest.get("humidity"),
        "updated":      latest.get("datetime", ""),
    }


def _met_nearest_station(lat: float, lng: float) -> dict:
    """Call the Met Office /nearest endpoint to find the closest observation station.
    Returns the first result dict, e.g. {"geohash": "gcj8ds", "area": "Devon", ...}.
    Raises on any network or API error."""
    # Met Office /nearest requires at most 2 decimal places on lat/lon
    url = (f"https://data.hub.api.metoffice.gov.uk/observation-land/1/nearest"
           f"?lat={lat:.2f}&lon={lng:.2f}")
    log.debug("Met Office /nearest: GET %s", url)
    req = urllib.request.Request(
        url, headers={"apikey": MET_API_KEY, "accept": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        results = json.loads(r.read())
    if not results:
        raise ValueError("No station found near that location")
    log.debug("Met Office /nearest: %d result(s), nearest geohash=%s",
              len(results), results[0].get("geohash", ""))
    return results[0]

# ── Inverter data: shared field mapping ─────────────────────────────────────────
# Grid AC scaling (#59). GivEnergy reports these as scaled integers, and the
# register map gives only the real-world range (v_ac1 0-500 V, f_ac1 40-70 Hz)
# rather than the divisor. Rather than trusting a guess, _scaled() applies the
# divisor and then SANITY-CHECKS the result against the physically possible
# range: a UK supply is ~230-250 V at ~50 Hz, and nothing outside the band below
# is a real reading. Out-of-range returns None, so a wrong scale shows up as a
# missing value rather than a plausible-looking lie on a chart.
_V_AC_DIVISOR = 10.0     # 2403 -> 240.3 V
_F_AC_DIVISOR = 100.0    # 5001 -> 50.01 Hz


def _scaled(raw, divisor, lo, hi):
    """Scale a raw register and return it only if physically plausible."""
    try:
        val = int(raw) / divisor
    except (TypeError, ValueError):
        return None
    return round(val, 2) if lo <= val <= hi else None


def _apply_gen1_battery_energy(d: dict) -> dict:
    """Swap in IR 182/183 for today's battery energy on a Hybrid Gen1, when a
    fresh reading is cached. Anything else keeps IR 36/37 unchanged."""
    c = _gen1_batt_today
    if (_inverter_model == "Hybrid Inverter Gen 1" and c["chg"] is not None
            and time.time() - c["ts"] <= _GEN1_BATT_FRESH_SECS):
        d["bat_chg_today"], d["bat_dis_today"] = c["chg"], c["dis"]
    return d


def _build_from_input_page(g) -> dict:
    """Build the live data dict from input registers 0–59, where `g(n)` returns
    the raw value of register n. This same mapping serves BOTH the active-poll
    path (Gen2) and the Gen3 broadcast-listen path, since both deliver the
    identical register page with identical scaling."""
    def signed(v): return v - 65536 if v >= 32768 else v
    battery_w_raw = signed(g(52))    # P_BATTERY   (-=charge +=discharge)
    grid_w_raw    = signed(g(30))    # P_GRID_OUT  (-=import +=export)
    return _apply_gen1_battery_energy({
        "ok":  True,
        "ts":  time.time(),
        "solar_w":             g(18) + g(20),         # P_PV1 + P_PV2
        "home_w":              g(42),                 # P_LOAD_DEMAND
        "battery_w":           abs(battery_w_raw),
        "battery_charging":    battery_w_raw < 0,
        "battery_discharging": battery_w_raw > 0,
        "battery_idle":        battery_w_raw == 0,
        "grid_w":              abs(grid_w_raw),
        "grid_importing":      grid_w_raw < 0,
        "grid_exporting":      grid_w_raw > 0,
        "soc":           max(0, min(100, g(59))),         # BATTERY_PERCENT — clamp uint16 to valid %
        "charge_status": g(14),                        # CHARGE_STATUS (0=idle 2=charging 3=finishing 5=discharging)
        "v_battery":  g(50) / 100,                    # V_BATTERY
        # Temperatures are SIGNED (givenergy-modbus: int16 deci). Read unsigned,
        # -1.0 C came out as 6552.6 C - on screen and stored in history.
        "t_battery":  signed(g(56)) / 10,             # TEMP_BATTERY
        "t_heatsink": signed(g(41)) / 10,             # TEMP_INVERTER_HEATSINK
        "solar_today":    g(17) / 10 + g(19) / 10,    # E_PV1_DAY + E_PV2_DAY
        "grid_in_today":  g(26) / 10,                 # E_GRID_IN_DAY
        "grid_out_today": g(25) / 10,                 # E_GRID_OUT_DAY
        "bat_chg_today":  g(36) / 10,                 # E_BATTERY_CHARGE_DAY
        "bat_dis_today":  g(37) / 10,                 # E_BATTERY_DISCHARGE_DAY
        # Grid voltage and frequency (#59). These arrive in the same page as
        # everything else and were simply being discarded. Worth more than
        # curiosity value: an inverter must derate and eventually stop exporting
        # when terminal voltage climbs too high, so a voltage trace is what
        # explains an export that quietly tailed off on a sunny afternoon.
        # Scales confirmed against real hardware - see _grid_ac_scale notes.
        "grid_v":     _scaled(g(5),  _V_AC_DIVISOR,  10.0, 400.0),   # IR5  V_AC1
        "grid_hz":    _scaled(g(13), _F_AC_DIVISOR,  40.0,  70.0),   # IR13 F_AC1
        "status":     str(g(0)),                      # INVERTER_STATUS
    })

# ── Gateway AIO live data (IR base=1600, GivTCP gateway.py confirmed) ────────────
def _build_from_gateway_page(g) -> dict:
    """Decode a GivEnergy Gateway AIO base=1600 input-register frame.

    Register offsets (0-based from base=1600):
      r16 p_ac1     grid W signed int16  (neg=import, pos=export — same as gen2)
      r17 p_pv      solar W uint16
      r18 p_load    home load W uint16
      r19 p_liberty battery W signed int16 (pos=charge, neg=discharge — inverted vs gen2)
    SOC comes from a separate base=1780 frame (IR1801); cached in _gateway_soc.
    """
    def s16(v): return v - 65536 if v >= 32768 else v
    grid_raw    = s16(g(16))   # p_ac1:     neg=import, pos=export
    bat_raw     = -s16(g(19))  # p_liberty: flip sign → neg=charge, pos=discharge (gen2 convention)
    return {
        "ok":  True,
        "ts":  time.time(),
        "solar_w":             g(17),
        "home_w":              g(18),
        "battery_w":           abs(bat_raw),
        "battery_charging":    bat_raw < 0,
        "battery_discharging": bat_raw > 0,
        "battery_idle":        bat_raw == 0,
        "grid_w":              abs(grid_raw),
        "grid_importing":      grid_raw < 0,
        "grid_exporting":      grid_raw > 0,
        "soc":           _gateway_soc,
        "charge_status": None,
        "v_battery":  0,
        "t_battery":  0,
        "t_heatsink": 0,
        "solar_today":    g(43) / 10,   # e_pv_today      IR1643
        "grid_in_today":  g(40) / 10,   # e_grid_import_today IR1640
        "grid_out_today": g(46) / 10,   # e_grid_export_today IR1646
        "bat_chg_today":  g(49) / 10,   # e_aio_charge_today  IR1649
        "bat_dis_today":  g(52) / 10,   # e_aio_discharge_today IR1652
        "status":     "1",              # Gateway broadcasts as normal
    }

# ── Active poll (Gen2 / library) ─────────────────────────────────────────────────
def _build_data(iv, *, soc, t_battery, t_heatsink, status) -> dict:
    """Build the common data dict from an inverter model object (v2 API)."""
    solar_w       = (iv.p_pv1 or 0) + (iv.p_pv2 or 0)
    home_w        = iv.p_load_demand or 0
    battery_w_raw = iv.p_battery or 0   # negative = charging, positive = discharging
    grid_w_raw    = iv.p_grid_out or 0  # negative = importing, positive = exporting
    return {
        "ok":  True,
        "ts":  time.time(),
        "solar_w":             solar_w,
        "home_w":              home_w,
        "battery_w":           abs(battery_w_raw),
        "battery_charging":    battery_w_raw < 0,
        "battery_discharging": battery_w_raw > 0,
        "battery_idle":        battery_w_raw == 0,
        "grid_w":              abs(grid_w_raw),
        "grid_importing":      grid_w_raw < 0,
        "grid_exporting":      grid_w_raw > 0,
        "soc":           soc,
        "charge_status": int(iv.charge_status or 0) if iv.charge_status is not None else None,
        "v_battery":  iv.v_battery,
        "t_battery":  t_battery,
        "t_heatsink": t_heatsink,
        "solar_today":    (iv.e_pv1_day or 0) + (getattr(iv, "e_pv2_day", 0) or 0),
        "grid_in_today":  iv.e_grid_in_day or 0,
        "grid_out_today": iv.e_grid_out_day or 0,
        "bat_chg_today":  iv.e_battery_charge_day or 0,
        "bat_dis_today":  iv.e_battery_discharge_day or 0,
        "status":     status,
    }

async def _fetch_v2() -> dict:
    """givenergy-modbus ≥2 async API (Python ≥3.14)."""
    client = _GivClient(INVERTER_IP, port=INVERTER_PORT)
    await client.connect()
    try:
        plant = await client.refresh_plant(
            full_refresh=False, max_batteries=NUM_BATTERIES, timeout=6.0, retries=2)
    finally:
        await client.close()
    iv = plant.inverter
    return _build_data(iv,
        soc       = iv.battery_soc or 0,
        t_battery = iv.t_battery,
        t_heatsink= iv.t_inverter_heatsink,
        status    = str(iv.status).replace("Status.", ""))

def _fetch_v0() -> dict:
    """givenergy-modbus 0.10.x — actively read input registers 0–59 (Gen2)."""
    mc = _GivModbus(host=INVERTER_IP, port=INVERTER_PORT)
    rc = _RC()
    rc.set_registers(_IR, mc.read_registers(_IR, 0, 60, slave_address=0x32))
    return _build_from_input_page(lambda n: rc[_IR_BY_INDEX[n]])

# Inverter status code → human label (and whether it's a fault-class event)
_STATUS_LABELS = {
    "0": "Waiting", "1": "Normal", "2": "Warning",
    "3": "Fault",   "4": "Firmware update",
    # v2 API already returns text labels — pass those through unchanged
}

def _status_label(raw):
    return _STATUS_LABELS.get(str(raw), str(raw).title())

# ── Listen / poke-and-listen (works for Gen2 + Gen3) ────────────────────────────
# Static "read input registers 0–59" request frames, exactly as the library
# sends them (fixed placeholder serial + CRC). Sending these to the inverter
# makes it emit the 164-byte input-register response, which we decode ourselves —
# robust to the library quirks that cause IR:052, and needs no library at all.
#
# The only byte that differs is the Modbus slave address: Gen2 inverters answer
# on 0x32 (50), Gen3 / HV hybrid units answer on 0x11 (17). We send BOTH each
# cycle; the inverter ignores the one that isn't addressed to it. (The CRC is the
# same for both because GivEnergy computes it over the function + base + count,
# not the slave byte.)
def _crc16(data: bytes) -> bytes:
    """CRC16-Modbus, LSB first."""
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return bytes([crc & 0xFF, (crc >> 8) & 0xFF])

def _bms_crc16(func: int, base: int, count: int) -> bytes:
    """CRC16-Modbus, MSB-first, over func+base+count only (no slave byte).
    This is the Gen2/LV-battery convention — verified against the known Gen2
    poke CRC (d1d5 for IR(0,60)@0x32)."""
    crc = 0xFFFF
    for b in bytes([func]) + base.to_bytes(2, "big") + count.to_bytes(2, "big"):
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return bytes([(crc >> 8) & 0xFF, crc & 0xFF])   # MSB-first

def _make_poke(slave: int, func: int = 0x04, base: int = 0, count: int = 60) -> bytes:
    """Build a GivEnergy transparent request frame.
    Uses LSB-first CRC over slave+func+base+count (Gen3/AIO convention).
    For the listen-mode IR pokes use _POKE_REQUESTS below (hardcoded proven values).
    """
    serial  = b"AB1234G567"
    padding = b"\x00" * 7 + b"\x08"
    inner   = bytes([slave, func]) + base.to_bytes(2, "big") + count.to_bytes(2, "big")
    crc     = _crc16(inner)   # LSB-first, with slave byte
    payload = serial + padding + inner + crc
    length  = len(payload) + 2
    return b"\x59\x59\x00\x01" + length.to_bytes(2, "big") + b"\x01\x02" + payload

# Hardcoded proven poke frames — each uses the CRC convention verified on real hardware:
#   Gen2 (0x32): CRC d1d5  = MSB-first CRC over func+base+count only (original library format,
#                             17.5h clean run confirmed). Slave-inclusive CRC (f5d8) causes drops.
#   Gen3/AIO (0x11): CRC f28b = LSB-first CRC over slave+func+base+count (GivTCP format,
#                               confirmed with 25/25 fast responses in wire capture).
#   Gateway AIO (DTC 0x70xx): live data at IR base=1600, SOC at IR base=1780 (confirmed from
#                               David's wire capture + GivTCP gateway.py register map).
#                               Both use the same slave-inclusive LSB-first CRC as Gen3/AIO.
_POKE_REQUESTS = [
    bytes.fromhex("59590001001c010241423132333447353637000000000000000832040000003cd1d5"),
    bytes.fromhex("59590001001c010241423132333447353637000000000000000811040000003cf28b"),
]
# Slave byte is at frame offset 26 — build a direct lookup for adaptive poking.
_POKE_BY_SLAVE: dict[int, bytes] = {poke[26]: poke for poke in _POKE_REQUESTS}

# Gateway AIO (DTC 0x70xx) active pokes (slave 0x11, Gen3/AIO LSB-first CRC).
# David's --aio wire capture (05 Jun 2026) proved that actively polling IR(1600,60)
# every 10s and IR(1780,60) every ~60s returns FRESH data on every poke (battery
# charge taper + solar decline tracked in real time) — overturning the earlier
# "active polling returns stale data" assumption. So the gateway is now polled like
# any other inverter, gated on the detected gateway_aio profile in _send_pokes().
#   base 1600 → live power page (decoded by _build_from_gateway_page)
#   base 1780 → per-unit SOC (IR1801, cached in _gateway_soc)
_GATEWAY_POKE_1600 = _make_poke(0x11, 0x04, 1600, 60)
_GATEWAY_POKE_1780 = _make_poke(0x11, 0x04, 1780, 60)
_GATEWAY_SOC_POKE_SECS = 55          # how often to poke base=1780 for SOC
_last_soc_poke = 0.0

# Hybrid Gen1: battery charged/discharged TODAY live at IR 182/183, not IR 36/37
# (givenergy-modbus manifest, from Gen1 wire captures: "GEN1 populates the alt2
# daily registers as authoritative"; IR 36/37 are right on Gen2, AC and AIO).
# They sit on the IR 180 page, which the live feed never asks for, so it is
# requested sparingly - extra requests are what upset the Gen2 listen stream.
_GEN1_BATT_POKE_SECS = 300
_GEN1_BATT_FRESH_SECS = 900
_last_gen1_poke = 0.0
_gen1_batt_today = {"ts": 0.0, "chg": None, "dis": None}

def _pop_data_frames(buf: bytearray):
    """Pull complete GivEnergy frames out of `buf` (each starts 0x59 0x59, total
    length = 6 + the MBAP length field). Returns a list of frames and resyncs
    past any garbage. Leftover partial data stays in the buffer."""
    frames = []
    while True:
        start = buf.find(b"\x59\x59")
        if start < 0:
            if len(buf) > 1:
                del buf[:-1]            # keep a trailing byte (0x59 may be split)
            return frames
        if start > 0:
            del buf[:start]             # drop junk before the marker
        if len(buf) < 6:
            return frames               # need the header to read the length
        length = (buf[4] << 8) | buf[5]
        total  = 6 + length
        if length <= 0 or length > 4096:
            del buf[:2]                 # bad length — skip marker, resync
            continue
        if len(buf) < total:
            return frames               # wait for the rest of the frame
        frames.append(bytes(buf[:total]))
        del buf[:total]

def _decode_listen_frame(frame: bytes):
    """Decode a broadcast input-register response into the live data dict.
    Handles three frame types:
      base=0    — Gen2/Gen3 standard IR page (IR 0-59)
      base=1600 — Gateway AIO live power data (GivTCP confirmed)
      base=1780 — Gateway AIO per-unit SOC (updates _gateway_soc cache only)
    Returns a data dict on success, None if the frame is unrecognised or
    if only the SOC cache was updated (base=1780)."""
    global _gateway_soc
    if len(frame) < 44 or frame[7] != 0x02:
        return None
    inner_func = frame[27]
    base  = (frame[38] << 8) | frame[39]
    count = (frame[40] << 8) | frame[41]
    if inner_func != 0x04:
        return None
    regs_off = 42
    def g(n):
        o = regs_off + n * 2
        if o + 1 < len(frame):
            return (frame[o] << 8) | frame[o + 1]
        return 0

    if base == 0 and count >= 60:
        if len(frame) < regs_off + 60 * 2:
            return None
        # Gateway AIO returns all-zero base=0 pages (real data lives at base=1600).
        # Detect this by checking the inverter serial registers (r13-r17): on a real
        # Gen2/Gen3 inverter these always contain ASCII bytes; on a gateway they are
        # zero.  Also guard against accepting zero-only night/idle readings as real
        # gateway noise by additionally checking that key power registers are zero.
        serial_zero = all(g(n) == 0 for n in range(13, 18))
        power_zero  = g(18) == 0 and g(20) == 0 and g(42) == 0 and g(52) == 0
        if serial_zero and power_zero:
            return None   # gateway zero-response — discard, real data is at base=1600
        return _build_from_input_page(g)

    if base == 1600 and count >= 60:
        if len(frame) < regs_off + 60 * 2:
            return None
        return _build_from_gateway_page(g)

    if base == 180 and count >= 4:
        # Gen1 battery energy today: IR 182 = discharge, IR 183 = charge (deci kWh).
        if len(frame) >= regs_off + 4 * 2:
            dis, chg = g(2) / 10, g(3) / 10
            if 0 <= dis <= 200 and 0 <= chg <= 200:
                _gen1_batt_today.update(ts=time.time(), chg=chg, dis=dis)
        return None

    if base == 1780 and count >= 22:
        # IR1801 = aio1_soc is at offset 21 from base 1780.
        if len(frame) >= regs_off + 22 * 2:
            soc = g(21)
            if 0 <= soc <= 100:
                _gateway_soc = soc
        return None   # SOC cache updated; no full reading to publish yet

    return None

def _is_heartbeat_frame(frame: bytes) -> bool:
    """True if this is a 1/Heartbeat frame from the dongle (outer function 0x01)."""
    return len(frame) >= 8 and frame[7] == 0x01

# Pre-built heartbeat response: header + dummy serial 'AB1234G567' (what the
# givenergy-modbus library sends). The type byte (last byte) is patched per-frame.
# Must NOT echo the dongle's real serial back — that causes the dongle to treat the
# session as looped and reset, producing far more 75s drops than no response at all.
_HB_RESPONSE_PREFIX = bytes.fromhex("59590001000d010141423132333447353637")

def _note_heartbeat() -> float:
    """Gen2 does NOT need a heartbeat response — it ran 17.5h without one (2 drops).
    Sending any response (even dummy serial) disturbs the Gen2 broadcast enough
    to cause frequent 75s timeouts. Gen3/AIO use GivTCP-style polling and manage
    heartbeats themselves. For the listen loop: just reset the watchdog timer."""
    return time.time()

# ── Shared loop housekeeping ─────────────────────────────────────────────────────
_zero_reads = {"in": 0, "out": 0}   # consecutive zero reads of the daily grid counters


def _handle_reading(data: dict, st: dict):
    """Process one fresh reading (from either mode): log to DB, smooth, publish
    to the cache, log recovery, and track inverter status changes + purging."""
    global _cached, _error, _today_import_cost_p, _today_export_income_p
    global _tariff_dirty, _last_cost_poll_ts
    global _today_register_date, _prev_grid_in_today, _prev_grid_out_today
    data = _smooth(data)             # suppress zero-blips before DB write and display
    _log_snapshot(data)              # smoothed values to DB

    # ── Cost estimation ─────────────────────────────────────────────────────────
    # Flat rate: inverter register × rate (authoritative, unaffected by restarts).
    # TOU: snapshot accumulator with register correction for accuracy.
    _today_date = datetime.now().strftime("%Y-%m-%d")

    # End-of-day capture: when the date rolls over, persist yesterday's final cost
    _use_accumulator = (bool(TARIFF_TOU) or TARIFF_SOURCE in _VARIABLE_RATE_SOURCES
                        or (EV_ENABLED and _ev_offpeak_rate() is not None))
    if _tariff_configured() and _today_register_date and _today_date != _today_register_date:
        if _use_accumulator:
            _save_day_end_cost(_today_register_date,
                               _today_import_cost_p, _today_export_income_p)
        else:
            _save_day_end_cost(
                _today_register_date,
                _prev_grid_in_today  * TARIFF_IMPORT_P,
                _prev_grid_out_today * TARIFF_EXPORT_P,
            )
    _today_register_date = _today_date

    if _tariff_configured():
        if not _use_accumulator:
            # Flat rate: inverter register × rate — always accurate
            data["import_cost_p"]   = data.get("grid_in_today",  0) * TARIFF_IMPORT_P
            data["export_income_p"] = data.get("grid_out_today", 0) * TARIFF_EXPORT_P
        else:
            # TOU / Agile accumulator with register-corrected recompute.
            # On a true day rollover (not a config change or first-run), don't
            # pass the inverter register to the recompute — the inverter may not
            # have reset its daily counter yet (midnight carryover bug).
            if _tariff_dirty or _today_date != _today_cost_date:
                _trust_reg = _tariff_dirty or (_today_cost_date == "")
                _recompute_today_cost(
                    grid_in_today  = float(data.get("grid_in_today",  0) or 0) if _trust_reg else 0.0,
                    grid_out_today = float(data.get("grid_out_today", 0) or 0) if _trust_reg else 0.0,
                )
                _tariff_dirty      = False
                _last_cost_poll_ts = 0.0
            else:
                now   = time.time()
                delta = (min(now - _last_cost_poll_ts, 120.0)
                         if _last_cost_poll_ts > 0 else float(POLL_INTERVAL))
                kwh   = data.get("grid_w", 0) / 1000.0 * delta / 3600.0
                if data.get("grid_importing"):
                    ev_r = _ev_import_rate(now, _ev.power_w()) if EV_ENABLED else None
                    _today_import_cost_p   += kwh * (ev_r if ev_r is not None
                                                     else _tariff_import_rate(now))
                elif data.get("grid_exporting"):
                    _today_export_income_p += kwh * _tariff_export_rate(now)
                _last_cost_poll_ts = now

            # Register-consistency guard — catches any carryover that still
            # slipped through (e.g. service was already running when this fix
            # was deployed).  Runs every poll so it self-heals within one cycle.
            _gin      = float(data.get("grid_in_today",  0) or 0)
            _gout     = float(data.get("grid_out_today", 0) or 0)
            # For Agile the cap is 100p/kWh; for TOU use the highest window rate
            _max_rate = (100.0 if TARIFF_SOURCE in _VARIABLE_RATE_SOURCES
                         else (max([TARIFF_IMPORT_P] + [w["rate_p"] for w in TARIFF_TOU]) or 100.0))
            # A zero register only means "nothing today" if it stays zero:
            # one bad read used to wipe the day's import cost (16 of 120 days on
            # a GIV-AC3.0). _smooth() now holds mid-day drops; this is the
            # second line of defence.
            _zero_reads["in"]  = _zero_reads["in"]  + 1 if _gin  < 0.01 else 0
            _zero_reads["out"] = _zero_reads["out"] + 1 if _gout < 0.01 else 0
            if _zero_reads["out"] >= _COUNTER_DROP_CONFIRM and _today_export_income_p > 1.0:
                # Register shows no export today → income must be zero
                _today_export_income_p = 0.0
            if (_zero_reads["in"] >= _COUNTER_DROP_CONFIRM and _today_import_cost_p > 1.0) or \
               (_gin > 0  and _today_import_cost_p > _gin * _max_rate * 1.1):
                # Cost implies more energy than the register recorded → recompute
                _recompute_today_cost(_gin, _gout)

            data["import_cost_p"]   = _today_import_cost_p
            data["export_income_p"] = _today_export_income_p
        data["currency_symbol"]   = TARIFF_CURRENCY
        data["standing_charge_p"] = TARIFF_STANDING_P

    # Track previous-poll register values for flat-rate end-of-day capture
    _prev_grid_in_today  = float(data.get("grid_in_today",  0) or 0)
    _prev_grid_out_today = float(data.get("grid_out_today", 0) or 0)

    with _lock:
        _cached = data
        _error  = ""
    if st.get("offline"):
        log.warning("Connection to inverter restored")
        _log_event("info", "Connection to inverter restored")
        st["offline"] = False
    label = _status_label(data.get("status"))
    if st.get("status") is None:
        st["status"] = label                          # first reading, no event
    elif label != st["status"]:
        kind = "fault" if label in ("Fault", "Warning") else "status"
        _log_event(kind, f"Inverter status: {st['status']} → {label}")
        st["status"] = label
    if time.time() - st.get("purge", 0.0) > 86400:
        _purge_old(DATA_RETENTION_DAYS)
        st["purge"] = time.time()
    _maybe_backup()   # one auto-backup per calendar day (cheap no-op otherwise)

_weather_fetch_active = False   # guard: only one background fetch at a time

def _maybe_weather():
    """Schedule a background weather fetch if the interval has elapsed.
    Non-blocking: the HTTP call runs in a daemon thread so the listen loop
    is never stalled waiting for a network response."""
    global _weather_cached, _last_weather_ts, _weather_fetch_active
    if not (MET_API_KEY and MET_GEOHASH):
        return
    if time.time() - _last_weather_ts <= _weather_interval():
        return
    if _weather_fetch_active:
        return
    _weather_fetch_active = True
    _last_weather_ts = time.time()  # pre-mark so the interval doesn't re-fire immediately

    def _fetch_bg():
        global _weather_cached, _weather_fetch_active
        try:
            wx = _fetch_weather()
            with _lock:
                _weather_cached = wx
            log.info("Weather: %s°C code=%s", wx["temp"], wx["weather_code"])
        except Exception as exc:
            log.warning("Weather fetch failed: %s", exc)
        finally:
            _weather_fetch_active = False

    threading.Thread(target=_fetch_bg, daemon=True).start()

def _fetch_solar_forecast() -> dict:
    """Fetch 2-day forecast from Forecast.Solar and return a normalised result.

    The live API returns each series as a dict keyed by date/timestamp, e.g.
    ``"watt_hours_day": {"2026-06-13": 24989, ...}`` and
    ``"watt_hours_period": {"2026-06-13 06:00:00": 73, ...}`` — NOT the
    list-of-objects shape shown in the docs.  We normalise the time-keyed series
    into sorted lists so the frontend has a stable contract:
      watt_hours_day    -> [{"date": "...",      "value": N}, ...]
      watt_hours_period -> [{"timestamp": "...", "value": N}, ...]
    """
    if SF_API_KEY:
        url = (f"https://api.forecast.solar/{SF_API_KEY}/estimate"
               f"/{SF_LAT}/{SF_LON}/{SF_TILT}/{SF_AZ}/{SF_KWP}")
    else:
        url = (f"https://api.forecast.solar/estimate"
               f"/{SF_LAT}/{SF_LON}/{SF_TILT}/{SF_AZ}/{SF_KWP}")
    log.debug("Solar forecast fetch: GET %s",
              url.replace(SF_API_KEY, "<key>") if SF_API_KEY else url)
    data = _http_get_json(url, timeout=15)
    if data.get("message", {}).get("code", -1) != 0:
        raise ValueError(f"Forecast.Solar error: {data.get('message')}")
    rl = data.get("ratelimit", {})
    if rl.get("remaining", 1) == 0:
        raise ValueError("Forecast.Solar rate limit reached")
    raw = data.get("result", {})
    log.debug("Solar forecast fetch: ratelimit remaining=%s, %d result series",
              rl.get("remaining"), len(raw) if isinstance(raw, dict) else 0)

    def _to_list(series, key):
        """Convert a {key_str: value} dict to a sorted [{key: ..., value: ...}]."""
        if isinstance(series, dict):
            return [{key: k, "value": v} for k, v in sorted(series.items())]
        if isinstance(series, list):
            return series   # already in list form (defensive)
        return []

    return {
        "watt_hours_day":    _to_list(raw.get("watt_hours_day"),    "date"),
        "watt_hours_period": _to_list(raw.get("watt_hours_period"), "timestamp"),
        "watts":             _to_list(raw.get("watts"),             "timestamp"),
        "watt_hours":        _to_list(raw.get("watt_hours"),        "timestamp"),
    }


_SF_OK_INTERVAL   = 3600   # re-fetch hourly after a success
_SF_FAIL_INTERVAL = 300    # retry after 5 min on failure (rate limit is 12/hour)

def _maybe_solar_forecast():
    """Schedule a background solar forecast fetch if the interval has elapsed.
    Non-blocking: HTTP call runs in a daemon thread.  Re-fetches hourly on
    success; retries after 5 min on failure (well within the 12/hour limit)."""
    global _sf_cached, _last_sf_ts, _sf_fetch_active
    if not _sf_configured():
        return
    interval = _SF_OK_INTERVAL if _sf_cached else _SF_FAIL_INTERVAL
    if time.time() - _last_sf_ts <= interval:
        return
    if _sf_fetch_active:
        return
    _sf_fetch_active = True
    _last_sf_ts = time.time()   # pre-mark so the interval doesn't re-fire immediately

    def _fetch_bg():
        global _sf_cached, _sf_fetch_active
        try:
            result = _fetch_solar_forecast()
            with _lock:
                _sf_cached = result
            days = result.get("watt_hours_day", [])
            log.info("Solar forecast updated: %d day(s), %d period(s)",
                     len(days), len(result.get("watt_hours_period", [])))
        except Exception as exc:
            log.warning("Solar forecast fetch failed: %s", exc)
        finally:
            _sf_fetch_active = False

    threading.Thread(target=_fetch_bg, daemon=True).start()


# ── Predictive charge target ──────────────────────────────────────────────────

def _get_tomorrow_forecast_kwh() -> "float | None":
    """Return tomorrow's total solar forecast in kWh from the cache, or None."""
    if not _sf_cached:
        return None
    days  = _sf_cached.get("watt_hours_day", [])
    today = datetime.now().date().isoformat()
    entry = next((d for d in days if d["date"] > today), None)
    return round(entry["value"] / 1000.0, 2) if entry else None


_MORNING_START = 6    # 06:00 -- typical end of overnight charge slot
_MORNING_END   = 13   # 13:00 -- solar usually exceeds load by this point
_DEMAND_DAYS   = 60   # rolling window for historical demand
_DEMAND_TOP_PC = 0.25 # fraction of highest-demand days to average


def _compute_morning_demand_kwh() -> "float | None":
    """Return expected morning demand (kWh) from historical snapshots.

    Sums home_w over the morning window (_MORNING_START to _MORNING_END) for
    each of the last _DEMAND_DAYS days, then averages the top _DEMAND_TOP_PC
    fraction (highest-demand days) to give a conservatively high estimate.
    Returns None if fewer than 3 days of data are available."""
    try:
        with _db() as conn:
            rows = list(conn.execute(
                "SELECT date(ts,'unixepoch','localtime') AS day, ts, home_w "
                "FROM snapshots "
                "WHERE ts >= unixepoch('now','localtime',? || ' days') "
                "  AND CAST(strftime('%H',ts,'unixepoch','localtime') AS INTEGER) "
                "      BETWEEN ? AND ? "
                "ORDER BY ts",
                (f"-{_DEMAND_DAYS}", _MORNING_START, _MORNING_END - 1)
            ))
    except Exception:
        return None

    # Accumulate kWh per day using trapezoidal-style gap-capped integration
    days: "dict[str, list]" = {}
    for row in rows:
        days.setdefault(row["day"], []).append(row)

    daily_kwh = []
    for day_rows in days.values():
        kwh = 0.0
        prev_ts = None
        for row in sorted(day_rows, key=lambda r: r["ts"]):
            if prev_ts is not None:
                delta = min(row["ts"] - prev_ts, 120.0)
                kwh  += (row["home_w"] or 0) / 1000.0 * delta / 3600.0
            prev_ts = row["ts"]
        if kwh > 0.01:
            daily_kwh.append(kwh)

    if len(daily_kwh) < 3:
        return None

    daily_kwh.sort(reverse=True)
    n = max(1, round(len(daily_kwh) * _DEMAND_TOP_PC))
    return round(sum(daily_kwh[:n]) / n, 2)


def _compute_predictive_target() -> "int | None":
    """Compute the overnight charge SOC target from tomorrow's solar forecast
    and historical morning demand.  Returns None if forecast or battery capacity
    is not configured, so callers fall back to the rule's fixed target_soc."""
    capacity = _effective_battery_kwh()
    if capacity <= 0:
        return None
    kwh = _get_tomorrow_forecast_kwh()
    if kwh is None:
        return None
    morning_demand = _compute_morning_demand_kwh()
    if morning_demand is None:
        morning_demand = PRED_EVENING_RESERVE   # fallback until enough history
    usable = kwh * PRED_PESSIMISM - morning_demand
    raw    = 100.0 * (1.0 - usable / capacity)
    return int(max(PRED_MIN_SOC, min(100, round(raw))))


# ── Update check ──────────────────────────────────────────────────────────────
_update_info: dict = {}
_last_update_check: float = 0.0
_UPDATE_INTERVAL = 86400   # 24 hours
_GH_API = "https://api.github.com/repos/ACBCSoftware/acbc-givenergy-dashboard/releases/latest"

def _parse_version(tag: str) -> tuple:
    """'v1.7' or '1.7' → (1, 7). Returns (0,) on parse failure."""
    try:
        return tuple(int(x) for x in tag.lstrip("v").split("."))
    except Exception:
        return (0,)

def _check_for_update():
    """Fetch the latest GitHub release and update _update_info. Silent on error."""
    global _update_info, _last_update_check
    if not CHECK_UPDATES:
        return
    try:
        req = urllib.request.Request(
            _GH_API,
            headers={"User-Agent": f"acbc-givenergy-dashboard/{APP_VERSION}",
                     "Accept": "application/vnd.github+json"})
        log.debug("Update check: GET %s", _GH_API)
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read().decode())
        latest_tag  = data.get("tag_name", "")
        latest_name = data.get("name", latest_tag)[:80]   # release title, capped
        available   = _parse_version(latest_tag) > _parse_version(APP_VERSION)
        log.debug("Update check: latest_tag=%s name=%s available=%s",
                  latest_tag, latest_name, available)
        _update_info = {
            "available":    available,
            "current":      APP_VERSION,
            "latest":       latest_tag.lstrip("v"),
            "release_name": latest_name,
            "url":          "https://software.andrewcampbell.co.uk/release-notes.html",
            "checked_at":   int(time.time()),
        }
        log.info("Update check: current v%s, latest %s (%s)",
                 APP_VERSION, latest_tag or "?",
                 "update available" if available else "up to date")
    except Exception as exc:
        log.warning("Update check failed: %s", exc)
    finally:
        _last_update_check = time.time()

def _maybe_check_update():
    """Call at most once per day from the data loop."""
    if CHECK_UPDATES and time.time() - _last_update_check > _UPDATE_INTERVAL:
        _check_for_update()

def _run_poll(st: dict):
    """Active-poll loop (Gen2). One reading per POLL_INTERVAL."""
    global _cached, _error
    if _LIB is None:
        # _data_loop falls back to listen mode before calling us, so this only
        # fires if that guard is ever lost — fail with a clear message rather
        # than a NameError from the missing library shims (issue #2).
        raise RuntimeError(
            "Poll mode requires the givenergy-modbus library, which is not "
            "installed. Set mode=listen in config.ini or install the library.")
    fail = 0
    FAIL_THRESHOLD = 3   # tolerate brief Modbus blips before flagging offline
    if _API_V2:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    while True:
        try:
            data = loop.run_until_complete(_fetch_v2()) if _API_V2 else _fetch_v0()
            _handle_reading(data, st)
            log.debug("Polled: solar=%dW soc=%d%%", data["solar_w"], data["soc"])
            fail = 0
        except Exception as exc:
            msg = str(exc)
            fail += 1
            with _lock:
                _error = msg
                if _cached and fail >= FAIL_THRESHOLD:
                    _cached["ok"] = False
            if fail >= FAIL_THRESHOLD and not st.get("offline"):
                log.warning("Lost connection to inverter after %d failed polls: %s", fail, msg)
                _log_event("fault", f"Lost connection to inverter: {msg}")
                st["offline"] = True
        _maybe_weather()
        _maybe_solar_forecast()
        _maybe_check_update()
        time.sleep(POLL_INTERVAL)

def _send_pokes(s):
    """Send IR read-request frame(s) to trigger an inverter response.
    Adaptive: once the responding slave is known (_inverter_slave set from the
    first decoded frame), only that slave's poke is sent.  This stops the Gen2
    dongle receiving unexpected slave-address frames every 10 s, which is one of
    the triggers for the occasional 75 s broadcast drop.
    Discovery mode (slave not yet seen): send all frames until one responds.
    Gateway AIO (once detected): poke its base=1600 live page every interval and
    base=1780 SOC every ~60s, instead of the base=0 page (which it answers with
    all-zeros)."""
    global _last_soc_poke
    if _inverter_profile == "gateway_aio":
        s.sendall(_GATEWAY_POKE_1600)
        now = time.time()
        if now - _last_soc_poke >= _GATEWAY_SOC_POKE_SECS:
            s.sendall(_GATEWAY_POKE_1780)
            _last_soc_poke = now
        return
    global _last_gen1_poke
    if _inverter_slave in _POKE_BY_SLAVE:
        s.sendall(_POKE_BY_SLAVE[_inverter_slave])
        if (_inverter_model == "Hybrid Inverter Gen 1"
                and time.time() - _last_gen1_poke >= _GEN1_BATT_POKE_SECS):
            s.sendall(_make_poke(_inverter_slave, 0x04, 180, 60))
            _last_gen1_poke = time.time()
    else:
        for poke in _POKE_REQUESTS:
            s.sendall(poke)

def _detect_on_socket(s, slave: int) -> None:
    """Read HR[0]+HR[21] on an already-open listen socket to detect the inverter
    model.  Populates _inverter_profile/_inverter_model so that later calls to
    _detect_inverter() hit the cache and never open a second TCP connection."""
    global _inverter_profile, _inverter_model
    if _inverter_profile and _inverter_profile != "unknown":
        return   # already successfully detected
    try:
        serial  = b"AB1234G567"
        padding = b"\x00" * 7 + b"\x08"
        inner   = bytes([slave, 0x03]) + (0).to_bytes(2, "big") + (22).to_bytes(2, "big")
        crc     = _crc16(inner)
        payload = serial + padding + inner + crc
        length  = len(payload) + 2
        req     = b"\x59\x59\x00\x01" + length.to_bytes(2, "big") + b"\x01\x02" + payload
        s.sendall(req)
        # Read response — allow up to 3 seconds; other frames may arrive first
        buf   = bytearray()
        t0    = time.time()
        while time.time() - t0 < 3.0:
            try:
                chunk = s.recv(4096)
            except socket.timeout:
                break
            if not chunk:
                break
            buf.extend(chunk)
            for frame in _pop_data_frames(buf):
                if len(frame) < 44 or frame[7] != 0x02 or frame[27] != 0x03:
                    continue
                rx_base  = (frame[38] << 8) | frame[39]
                rx_count = (frame[40] << 8) | frame[41]
                if rx_base != 0 or rx_count < 22:
                    continue
                if len(frame) < 42 + 22 * 2:
                    continue
                def g(n): return (frame[42 + n*2] << 8) | frame[43 + n*2]
                raw_dtc = g(0)
                arm_fw  = g(21)
                with _detect_lock:
                    if not _inverter_profile:
                        profile, model = _classify_model(raw_dtc, arm_fw)
                        _inverter_profile = profile
                        _inverter_model   = model
                        log.warning(
                            "Inverter detected on listen socket: "
                            "slave=0x%02x DTC=0x%04x ARM_fw=%d → %s (%s)",
                            slave, raw_dtc, arm_fw, model, profile)
                return
    except Exception as exc:
        log.warning("In-socket detection failed: %s", exc)


def _listen_stale_after() -> float:
    """Seconds without a decodable frame before the listen loop gives up on the
    connection. The inverter is only asked every POLL_INTERVAL, so the limit must
    outlast one interval: a fixed 30 s with a 60 s poll dropped the connection
    after every single reading - ~2,000 reconnects a day, until the dongle stopped
    taking connections at all (Hybrid Gen 3, Dec 2026)."""
    return max(30.0, POLL_INTERVAL + 20.0)


def _listen_retry_delay(st: dict, lived: float) -> float:
    """Wait before reconnecting. A connection that lasted 5 min resets the count;
    short-lived ones back off (5 s three times, then 10, 20 ... up to 5 min), so
    a dongle that keeps dropping us is never hammered with reconnects."""
    if lived >= 300:
        st["quick_drops"] = 0
    st["quick_drops"] = st.get("quick_drops", 0) + 1
    return float(min(300, 5 * 2 ** max(0, st["quick_drops"] - 3)))


def _run_listen(st: dict):
    """Poke-and-listen loop (Gen2 + Gen3). Sends the static read request to
    trigger the inverter, then decodes the input-register frames it emits.
    Publishes one reading per POLL_INTERVAL so the database grows at the normal
    rate. Needs no Modbus library and never hits the IR:052 parse problem."""
    global _cached, _error, _inverter_slave
    while True:
        buf = bytearray()
        latest = None
        last_poke = 0.0
        last_proc = 0.0
        last_frame = time.time()
        s = None
        conn_t0 = time.time()
        try:
            s = socket.create_connection((INVERTER_IP, INVERTER_PORT), timeout=15)
            # 1 s, not 3: reads and writes queued for this socket (#63) are
            # served between recv calls, so this is how long they can wait.
            s.settimeout(1)
            while True:
                now = time.time()
                # Trigger a fresh response every POLL_INTERVAL (and once at start)
                if now - last_poke >= POLL_INTERVAL:
                    _send_pokes(s)
                    last_poke = now
                # Read whatever has arrived
                try:
                    chunk = s.recv(8192)
                    if not chunk:  # EOF -- dongle closed the connection
                        raise ConnectionError("inverter connection closed")
                except socket.timeout:
                    chunk = b""
                if chunk:
                    buf.extend(chunk)
                    for frame in _pop_data_frames(buf):
                        if _is_heartbeat_frame(frame):
                            last_frame = _note_heartbeat()  # reset watchdog, send nothing
                            if not st.get("hb_seen"):
                                log.debug("Heartbeat received — connection alive")
                                st["hb_seen"] = True
                            continue
                        d = _decode_listen_frame(frame)
                        # Record the responding slave and detect the model from the
                        # first input-register response, on this socket (so later
                        # _detect_inverter() hits cache and never opens a 2nd TCP conn).
                        # Triggered on ANY IR response — including a gateway's all-zero
                        # base=0 page — so gateway_aio is detected promptly and its
                        # base=1600 pokes can start, rather than waiting ~5 min for the
                        # first unsolicited cloud-sync frame. Guarded to real inverter
                        # slaves (0x11 inverter, 0x32 Gen2) so a stray meter/BMS frame
                        # in a cloud-sync burst can't mis-set the slave.
                        if (_inverter_slave == 0 and frame[7] == 0x02
                                and len(frame) > 27 and frame[27] == 0x04
                                and frame[26] in (0x11, 0x32)):
                            _inverter_slave = frame[26]
                            if not _inverter_profile:
                                _detect_on_socket(s, _inverter_slave)
                        if d:
                            latest = d
                            last_frame = now
                # Publish at most once per interval
                if latest and now - last_proc >= POLL_INTERVAL:
                    _handle_reading(latest, st)
                    log.debug("Listen: solar=%dW soc=%d%%", latest["solar_w"], latest["soc"])
                    last_proc = now
                _maybe_weather()
                _maybe_solar_forecast()
                _maybe_check_update()
                _maybe_quick_action_tick()
                # Service any pending snapshot request from the QA thread.
                # Must run on this thread (socket owner) to avoid concurrent access.
                if _snap_req.is_set() and _inverter_slave:
                    global _snap_hr_data, _snap_poll_reconnect
                    _snap_req.clear()
                    try:
                        _snap_hr_data = _hr_read_on_socket(s, _inverter_slave, 20, 97, timeout=7.5)
                        _snap_done.set()
                    except Exception as exc:
                        log.warning("Listen-socket snapshot failed: %s -- trying poll fallback", exc)
                        # Gen1 firmware only exposes HR 0-43 on the listen socket.
                        # Close it, read via a fresh connection, then let the loop reconnect.
                        _snap_hr_data = None
                        try:
                            s.close()
                        except Exception:
                            pass
                        try:
                            time.sleep(0.5)
                            # Gen1 only responds to standard Modbus reads at base=0 and
                            # base=60 (page-aligned).  Read both pages -- same calls the
                            # control page makes -- then slice out HR 20-116.
                            _r0  = _hr_read(_inverter_slave,  0, 60, timeout=5.0)
                            _r60 = _hr_read(_inverter_slave, 60, 60, timeout=5.0)
                            _snap_hr_data = (_r0 + _r60)[20:117]
                            log.debug("Snapshot poll fallback: read %d regs", len(_snap_hr_data))
                        except Exception as exc2:
                            log.warning("Snapshot poll fallback failed: %s", exc2)
                        _snap_done.set()
                        _snap_poll_reconnect = True
                        raise ConnectionError("reconnect after snapshot poll")
                if _sock_read_reqs and _inverter_slave:
                    _serve_sock_reads(s, _inverter_slave)
                # Offline watchdog: no decodable frame for 30 s, or for one poll
                # interval plus 20 s when polling is slower (_listen_stale_after).
                stale = _listen_stale_after()
                if now - last_frame > stale:
                    raise ConnectionError(f"no inverter data for {stale:.0f}s")
        except Exception as exc:
            # Close the dead socket before reconnecting (#63). Left open, the
            # dongle may still count it as its one client while we dial again.
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass
            msg = str(exc)
            with _lock:
                _error = msg
                if _cached:
                    _cached["ok"] = False
            if _snap_poll_reconnect:
                # Intentional disconnect for snapshot poll read -- reconnect quickly,
                # no fault event (the listen loop will be back within a couple of seconds).
                _snap_poll_reconnect = False
                time.sleep(1)
                continue
            delay = _listen_retry_delay(st, time.time() - conn_t0)
            if not st.get("offline"):
                log.warning("Lost inverter data stream: %s", msg)
                _log_event("fault", f"Lost connection to inverter: {msg}")
                st["offline"] = True
                st["offline_since"] = st["offline_note"] = time.time()
            elif time.time() - st.get("offline_note", 0) >= 1800:
                # Still down: say so every 30 min, so a dongle that has stopped
                # taking connections doesn't leave hours of silence in the log.
                st["offline_note"] = time.time()
                log.warning("Still no inverter data after %d min (last error: %s)",
                            (time.time() - st.get("offline_since", time.time())) // 60, msg)
            if delay > 5:
                log.info("Inverter connection keeps dropping - waiting %ds before reconnecting", delay)
            time.sleep(delay)

def _probe_listen() -> bool:
    """Send a poke and see if the inverter emits a decodable input-register
    frame within ~12s. Works for both Gen2 and Gen3."""
    try:
        s = socket.create_connection((INVERTER_IP, INVERTER_PORT), timeout=10)
        s.settimeout(3)
        _send_pokes(s)
        buf = bytearray()
        t0 = time.time()
        while time.time() - t0 < 12:
            try:
                chunk = s.recv(8192)
            except socket.timeout:
                _send_pokes(s)   # nudge again
                continue
            if not chunk:
                break
            buf.extend(chunk)
            for frame in _pop_data_frames(buf):
                if _is_heartbeat_frame(frame):
                    continue  # no ACK needed for probe
                if _decode_listen_frame(frame) is not None:
                    s.close()
                    return True
        s.close()
    except Exception as exc:
        log.warning("Auto-detect: listen probe failed (%s)", exc)
    return False

def _autodetect_mode() -> str:
    """Pick the data mode. Poke-and-listen works for both Gen2 and Gen3 and is
    library-free, so try it first; only fall back to the library poll path if it
    yields nothing."""
    if _probe_listen():
        return "listen"
    log.warning("Auto-detect: no data from poke-and-listen — trying library poll…")
    if _LIB is not None:
        for attempt in range(3):
            try:
                if _API_V2:
                    loop = asyncio.new_event_loop()
                    asyncio.set_event_loop(loop)
                    loop.run_until_complete(_fetch_v2())
                    loop.close()
                else:
                    _fetch_v0()
                return "poll"
            except Exception as exc:
                log.warning("Auto-detect: library poll attempt %d/3 failed (%s)", attempt + 1, exc)
                time.sleep(2)
    # Default to poke-and-listen — it keeps retrying until the inverter is reachable
    return "listen"

def _data_loop():
    """Thread entry point: pick the mode, then run the matching loop forever."""
    global _active_mode
    st = {"status": None, "purge": 0.0, "offline": False}
    mode = INVERTER_MODE if INVERTER_MODE in ("poll", "listen") else _autodetect_mode()
    if mode == "poll" and _LIB is None:
        log.warning("Poll mode requested but no Modbus library is available — using listen mode.")
        mode = "listen"
    _active_mode = mode
    log.warning("Inverter data mode: %s", mode)
    _log_event("info", f"Inverter data mode: {mode}")
    if mode == "listen":
        _run_listen(st)
    else:
        _run_poll(st)


# ── Inverter control — library-free raw-socket engine ─────────────────────────
#
# In poll mode HR reads and writes use a fresh short-lived TCP connection. In
# listen mode they go through the listen loop's own socket (_hr_read_live,
# _write_attempt), because the dongle is effectively single-client (#63).  CRC is slave-inclusive LSB-first (the
# Gen3/AIO convention, and correct for slave 0x11 per the official spec).
# The library (givenergy-modbus) is no longer used for control at all.

def _bcd_to_hhmm(v: int) -> str:
    """BCD-encoded inverter time (e.g. 430) → 'HH:MM'."""
    s = f"{v:04d}"
    return f"{s[:2]}:{s[2:]}"

def _hhmm_to_bcd(hhmm: str) -> int:
    """'HH:MM' → BCD int (e.g. '04:30' → 430)."""
    h, m = hhmm.split(":")
    return int(h) * 100 + int(m)


# ── Raw HR read / write ───────────────────────────────────────────────────────

def _hr_read(slave: int, base: int, count: int, timeout: float = 5.0) -> list:
    """Read `count` holding registers starting at `base` from `slave`.
    Returns a list of raw uint16 values.  Raises on timeout or bad response."""
    serial  = b"AB1234G567"
    padding = b"\x00" * 7 + b"\x08"
    inner   = bytes([slave, 0x03]) + base.to_bytes(2, "big") + count.to_bytes(2, "big")
    crc     = _crc16(inner)
    payload = serial + padding + inner + crc
    length  = len(payload) + 2
    frame   = b"\x59\x59\x00\x01" + length.to_bytes(2, "big") + b"\x01\x02" + payload

    t0 = time.time()
    log.debug("HR read: slave=0x%02x base=%d count=%d", slave, base, count)
    s = socket.create_connection((INVERTER_IP, INVERTER_PORT), timeout=timeout)
    s.settimeout(timeout)
    try:
        s.sendall(frame)
        buf = bytearray()
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                chunk = s.recv(4096)
            except socket.timeout:
                break
            if not chunk:
                break
            buf.extend(chunk)
            for f in _pop_data_frames(buf):
                if len(f) < 44 or f[7] != 0x02:
                    continue
                if f[27] != 0x03:          # must be HR read response
                    continue
                rx_base  = (f[38] << 8) | f[39]
                rx_count = (f[40] << 8) | f[41]
                if rx_base != base or rx_count != count:
                    continue
                if len(f) < 42 + count * 2:
                    continue
                log.debug("HR read: OK base=%d count=%d (%.0fms)",
                          base, count, (time.time() - t0) * 1000)
                return [(f[42 + i*2] << 8) | f[43 + i*2] for i in range(count)]
    finally:
        s.close()
    raise TimeoutError(f"HR read timeout: slave=0x{slave:02x} base={base} count={count}")


def _hr_read_live(slave: int, base: int, count: int, timeout: float = 5.0,
                  fallback: bool = True) -> list:
    """HR read that doesn't open a second connection while the listen loop
    holds the dongle (#63). In listen mode the read goes through the listen
    loop's own socket. If that fails and `fallback` is set, it tries a fresh
    connection, the old behaviour, which Gen1 needs because its listen socket
    only answers HR 0-43. Background work passes fallback=False: a failed read
    is reported and retried later, never turned into a second connection."""
    if _active_mode == "listen":
        try:
            got = _listen_socket_read([(base, count)], timeout=max(timeout, 15.0))
            return [got[base + i] for i in range(count)]
        except Exception as exc:
            if not fallback:
                raise
            log.info("HR %d-%d: listen-socket read failed (%s) - trying a direct read",
                     base, base + count - 1, exc)
    return _hr_read(slave, base, count, timeout=timeout)


_HR_ON_SOCKET_CHUNK = 24   # Gen1 firmware rejects HR reads larger than ~22 registers on the
                           # listen socket (the in-socket detect reads exactly 22 and works;
                           # 60 times out).  24 is just above the proven-safe value, giving
                           # a useful error message if the limit turns out to be exactly 22.

def _hr_read_on_socket(s, slave: int, base: int, count: int, timeout: float = 5.0) -> list:
    """Like _hr_read but uses an already-open socket rather than creating a new
    connection.  Called by the listen loop to service snapshot requests from the
    QA thread -- Gen2 dongles are single-client and ignore reads on a 2nd conn.
    Automatically splits large reads into _HR_ON_SOCKET_CHUNK-register chunks so
    Gen1 firmware limits do not cause silent timeouts."""
    if count > _HR_ON_SOCKET_CHUNK:
        n_chunks = (count + _HR_ON_SOCKET_CHUNK - 1) // _HR_ON_SOCKET_CHUNK
        chunk_timeout = timeout / n_chunks
        result = []
        off = 0
        while off < count:
            n = min(_HR_ON_SOCKET_CHUNK, count - off)
            result.extend(_hr_read_on_socket(s, slave, base + off, n, chunk_timeout))
            off += n
        return result

    serial  = b"AB1234G567"
    padding = b"\x00" * 7 + b"\x08"
    inner   = bytes([slave, 0x03]) + base.to_bytes(2, "big") + count.to_bytes(2, "big")
    crc     = _crc16(inner)
    payload = serial + padding + inner + crc
    length  = len(payload) + 2
    frame   = b"\x59\x59\x00\x01" + length.to_bytes(2, "big") + b"\x01\x02" + payload
    orig_timeout = s.gettimeout()
    s.settimeout(1.0)
    try:
        s.sendall(frame)
        buf = bytearray()
        t0  = time.time()
        while time.time() - t0 < timeout:
            try:
                chunk = s.recv(4096)
            except socket.timeout:
                continue
            if not chunk:
                break
            buf.extend(chunk)
            for f in _pop_data_frames(buf):
                if len(f) < 44 or f[7] != 0x02 or f[27] != 0x03:
                    continue
                rx_base  = (f[38] << 8) | f[39]
                rx_count = (f[40] << 8) | f[41]
                if rx_base != base or rx_count != count:
                    continue
                if len(f) < 42 + count * 2:
                    continue
                return [(f[42 + i*2] << 8) | f[43 + i*2] for i in range(count)]
    finally:
        s.settimeout(orig_timeout)
    raise TimeoutError(f"HR read timeout (on-socket): slave=0x{slave:02x} base={base} count={count}")


_DONGLE_BUSY_CODE  = 0x43  # GivEnergy Modbus exception: dongle handling another request
_WRITE_MAX_ATTEMPTS = 7    # 1 initial attempt + 6 retries (matches psylsph behaviour)


def _hr_write_frame(slave: int, reg: int, value: int) -> bytes:
    """The request frame for a single-register write (function 0x06)."""
    serial  = b"AB1234G567"
    padding = b"\x00" * 7 + b"\x08"
    inner   = bytes([slave, 0x06]) + reg.to_bytes(2, "big") + value.to_bytes(2, "big")
    crc     = _crc16(inner)
    payload = serial + padding + inner + crc
    length  = len(payload) + 2
    return b"\x59\x59\x00\x01" + length.to_bytes(2, "big") + b"\x01\x02" + payload


def _scan_write_reply(buf: bytearray, reg: int, value: int):
    """Pop frames from `buf`: 'ok' for the echo of this reg/value, 'busy' for
    the dongle-busy exception, None if neither has arrived yet.
    Stale echoes (a previous write's confirmation re-emitted by the dongle,
    notably the AIO) are skipped, not taken as a failure."""
    for f in _pop_data_frames(buf):
        if len(f) < 29 or f[7] != 0x02:
            continue
        # Exception response: inner_func = request func | 0x80
        if f[27] == 0x86 and f[28] == _DONGLE_BUSY_CODE:
            return "busy"
        if len(f) < 42 or f[27] != 0x06:
            continue
        echo_reg = (f[38] << 8) | f[39]
        echo_val = (f[40] << 8) | f[41]
        if echo_reg == reg and echo_val == value:
            log.debug("HR write: reg=%d val=%d OK", reg, value)
            return "ok"
        log.debug("HR write: ignoring stale echo reg=%d val=%d "
                  "(awaiting reg=%d val=%d)", echo_reg, echo_val, reg, value)
    return None


def _write_attempt_direct(frame: bytes, reg: int, value: int, timeout: float) -> str:
    """One write on a fresh connection: 'ok', 'busy' or 'timeout'. A connection
    that cannot be opened counts as a timeout: nothing has been sent."""
    try:
        s = socket.create_connection((INVERTER_IP, INVERTER_PORT), timeout=timeout)
    except (socket.timeout, TimeoutError, ConnectionError) as exc:
        # Used to escape the retry logic entirely, failing a manual control
        # on its first attempt ("Control failed set_discharge_limit: timed out").
        log.warning("HR write: could not connect to the inverter (%s)", exc)
        return "timeout"
    s.settimeout(timeout)
    try:
        s.sendall(frame)
        buf = bytearray()
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                chunk = s.recv(4096)
            except socket.timeout:
                break
            if not chunk:
                break
            buf.extend(chunk)
            got = _scan_write_reply(buf, reg, value)
            if got:
                return got
    finally:
        s.close()
    return "timeout"


def _hr_write_on_socket(s, frame: bytes, reg: int, value: int, timeout: float = 5.0) -> str:
    """One write on the listen loop's own socket: 'ok', 'busy' or 'timeout'.
    Runs on the listen thread (the socket owner); live-data frames that arrive
    meanwhile are skipped, as in _hr_read_on_socket."""
    orig_timeout = s.gettimeout()
    s.settimeout(1.0)
    try:
        s.sendall(frame)
        buf = bytearray()
        t0  = time.time()
        while time.time() - t0 < timeout:
            try:
                chunk = s.recv(4096)
            except socket.timeout:
                continue
            if not chunk:
                raise ConnectionError("inverter connection closed")
            buf.extend(chunk)
            got = _scan_write_reply(buf, reg, value)
            if got:
                return got
    finally:
        s.settimeout(orig_timeout)
    return "timeout"


_SOCK_TAKE_SECS = 10.0   # how long a write waits for the listen loop to take it


class _NotServed(Exception):
    """The listen loop didn't pick the request up (reconnecting, or not running)."""


def _listen_socket_write(frame: bytes, reg: int, value: int, timeout: float = 5.0) -> str:
    """Post one write to the listen loop. Returns 'ok', 'busy' or 'timeout';
    raises _NotServed if the loop never took it, so nothing was sent."""
    req = {"write": (frame, reg, value, timeout), "taken": threading.Event(),
           "done": threading.Event(), "result": None, "error": None}
    with _sock_read_lock:
        _sock_read_reqs.append(req)
    if not req["taken"].wait(_SOCK_TAKE_SECS):
        with _sock_read_lock:
            if req in _sock_read_reqs:
                _sock_read_reqs.remove(req)
                raise _NotServed("listen loop did not take the write")
        # Taken just as the wait ran out: it is being sent, so wait for it.
    if not req["done"].wait(timeout + 5.0):
        return "timeout"
    if req["error"]:
        log.info("HR write: listen-socket write reg=%d failed (%s)", reg, req["error"])
        return "timeout"
    return req["result"]


# Writes on the live connection (#63). None = not known yet for this dongle,
# True = an echo has come back on it, False = it only confirms writes on a
# fresh connection (checked per run, after _SOCK_WRITE_MISS_LIMIT cases where
# the live socket got no echo and a fresh connection did).
_sock_writes_ok = None
_sock_write_misses = 0
_SOCK_WRITE_MISS_LIMIT = 2


def _write_attempt(slave: int, frame: bytes, reg: int, value: int, timeout: float) -> str:
    """One write attempt: on the listen loop's socket in listen mode, otherwise
    (or where this dongle has shown it needs it) on a fresh connection."""
    global _sock_writes_ok, _sock_write_misses
    if _active_mode != "listen" or _sock_writes_ok is False:
        return _write_attempt_direct(frame, reg, value, timeout)
    try:
        got = _listen_socket_write(frame, reg, value, timeout)
    except _NotServed as exc:
        log.info("HR write reg=%d: %s - using a direct connection", reg, exc)
        return _write_attempt_direct(frame, reg, value, timeout)
    if got == "ok":
        _sock_writes_ok, _sock_write_misses = True, 0
        return got
    if got == "busy" or _sock_writes_ok:
        return got
    # No echo, and no write has been confirmed on the live connection yet.
    # Some firmware may only answer writes on a fresh connection (Gen1 only
    # answers HR 0-43 reads there), so try one before giving up on this try.
    direct = _write_attempt_direct(frame, reg, value, timeout)
    if direct == "ok":
        _sock_write_misses += 1
        if _sock_write_misses >= _SOCK_WRITE_MISS_LIMIT:
            _sock_writes_ok = False
            log.warning("HR writes get no reply on the live connection - "
                        "using a separate connection for writes on this inverter")
    return direct


def _hr_write(slave: int, reg: int, value: int, timeout: float = 5.0,
              attempts: int = _WRITE_MAX_ATTEMPTS,
              timeout_retries: int = 2) -> None:
    """Write a single holding register.  Verifies the echo response.
    In listen mode the write goes over the listen loop's own connection (#63):
    the dongle is effectively single-client, and a second connection beside
    the live feed is what stops Gen 3 live data.
    Retries on exception code 67 (dongle busy) up to `attempts` times (default 7,
    as the manual controls use). The scheduler passes attempts=1 to FAIL FAST: the
    sustained busy-retry hammering is what disrupted the Gen2 listen stream, so it
    aborts on busy and lets the 15s re-queue try again instead.
    Retries on timeout up to `timeout_retries` times (default 2, 1.5 s wait) --
    the first write in a sequence can catch the inverter in broadcast/listen mode,
    and the dongle sometimes does not accept a new connection in time.
    Rewriting the same value is harmless.
    Raises on timeout (no matching echo), dongle-busy exhaustion, or exhausted
    retries."""
    frame = _hr_write_frame(slave, reg, value)
    for t_try in range(timeout_retries + 1):
        if t_try:
            log.warning("HR write: timeout, retrying after 1.5 s "
                        "(slave=0x%02x reg=%d val=%d) ...", slave, reg, value)
            time.sleep(1.5)
        for attempt in range(attempts):
            if attempt:
                log.warning("HR write: dongle busy, retrying in 2s (attempt %d/%d) …",
                            attempt + 1, attempts)
                time.sleep(2)
            got = _write_attempt(slave, frame, reg, value, timeout)
            if got == "ok":
                return
            if got != "busy":
                break   # timeout: to the timeout retry
        else:
            raise OSError(f"HR write: dongle still busy after {attempts} attempt(s) "
                          f"(reg={reg} val={value})")
    raise TimeoutError(f"HR write timeout: slave=0x{slave:02x} reg={reg} val={value}")


# ── Generation / profile detection ────────────────────────────────────────────
#
# Profile drives which register map and slot count to use.  Detection reads
# HR[0] (device_type_code) and HR[21] (arm_firmware_version) from the inverter
# and classifies using the same logic as the givenergy-modbus library.
#
# Profiles:
#   single_phase_2slot     – Hybrid Gen 1/Gen 2, Gen 3 with ARM fw ≤302
#   single_phase_extended  – Gen 3 (ARM fw >302), HV Gen 3 (0x81xx), All in One (0x8xxx), 0x83xx
#   three_phase_aio        – true three-phase inverters only (0x4xxx / 0x6xxx)
#   unknown                – detection failed, unrecognised DTC, or no-battery device (String Inverter)

_inverter_profile: str = ""     # "" = not yet detected
_inverter_model:   str = ""     # human-readable model name
_detect_lock = threading.Lock()

# DTC first-byte → profile (before firmware disambiguation)
_DTC_PREFIX_PROFILE = {
    "2": "single_phase_2slot",       # HYBRID family — fw disambiguates Gen2/Gen3
    "3": "single_phase_ac_coupled",  # AC single-phase (GIV-AC3.0 etc.) — 1 charge slot only
    "4": "three_phase_aio",          # three-phase hybrid
    "5": "single_phase_2slot",       # EMS
    "6": "three_phase_aio",          # three-phase AC
    "7": "single_phase_2slot",       # GATEWAY
    "8": "single_phase_extended",    # ALL_IN_ONE family (0x8xxx): single-phase, 10-slot
                                     # extended. Confirmed on AIO 0x8001 (Gen1), 11 Jun 2026.
}

# Specific two-digit DTC prefixes that override the coarse map
_DTC_TWO_PREFIX_PROFILE = {
    "21": "single_phase_2slot",    # Polar
    "23": "unknown",               # String Inverter Gen 3 — no battery, cannot use battery controls
    "41": "three_phase_aio",       # AIO Commercial
    "51": "single_phase_2slot",    # EMS Commercial
    "70": "gateway_aio",           # Gateway / Giv-Gateway (DTC 0x70xx) — live data at IR base=1600
    "81": "single_phase_extended", # Hybrid Inverter Gen 3 HV (single-phase, 8/10 kW)
    "82": "single_phase_extended", # All in One 2 (AIO2 + MPPT): single-phase 10-slot, as 0x80xx
    "83": "single_phase_extended", # DTC 0x83xx -- identity unconfirmed; no GivEnergy "Gen 4" product exists
}

# ARM firmware century → generation for DTC prefix "20" (HYBRID family)
# Century 3xx → Gen3, 8xx/9xx → Gen2, else → Gen1 (2-slot)
_FW_CENTURY_GEN = {3: "gen3", 8: "gen2", 9: "gen2"}


_DTC_TWO_MODEL_NAME = {
    "21": "Polar",
    "23": "String Inverter Gen 3",
    "41": "AIO Commercial",
    "51": "EMS Commercial",
    "70": "Gateway",
    "81": "Hybrid Inverter Gen 3 HV",
    "82": "All in One 2",
    "83": "Unknown (0x83)",
}
_DTC_ONE_MODEL_NAME = {
    "3": "AC Coupled Inverter",
    "4": "Three-Phase Hybrid Inverter",
    "5": "Energy Management System",
    "6": "Three-Phase AC Inverter",
    "7": "Gateway",
    "8": "All in One",
}

# Backup power (EPS) enable, HR 317 (1 = on). It sits in the HR 300-359
# "AC config" block, which only AC-coupled inverters and the All-in-One have -
# DC hybrids time out on it (givenergy-modbus #162) - so it is offered on those
# two models only. Confirmed writable on AC via the GivEnergy portal (hass#52)
# and read on a GIV-AC3.0 (29 Oct 2026: HR 317 = 1, and HR 307, the EPS nominal
# voltage, = 2300 = 230.0 V, confirming the block layout on that hardware).
_EPS_MODELS    = ("AC Coupled Inverter", "All in One")
_HR_ENABLE_EPS = 317

# Battery pause (HR 318): 0 = off, 1 = pause charge, 2 = pause discharge, 3 = both.
# This is the "Pause Battery" setting under Remote Control on givenergy.cloud, and
# the only real hold on a GIV-AC3.0. Live test 3 Dec 2026: in Eco the battery was
# covering the house at ~980 W; HR 318 = 2 dropped it to ~58 W standby within a
# minute with the grid taking the house, and HR 318 = 0 brought ~950 W straight
# back. HR 59 = 0 and HR 59 = 1-with-no-slot both failed to hold on that unit.
# The pause window (HR 319/320) is refused there (exception 0x43 on every write)
# and 00:00-00:00 already means "always", so the window is never written: the
# scheduler switches HR 318 itself at block edges. Only confirmed on AC-coupled.
_HR_BATTERY_PAUSE      = 318
_PAUSE_OFF, _PAUSE_DISCHARGE = 0, 2
_PAUSE_PROFILES        = ("single_phase_ac_coupled",)


# Models we must not write to. An EMS plant controller (DTC 0x5x) keeps its
# schedule in a separate plant register block (HR 2040+, givenergy-modbus
# model/ems.py); the inverter-level registers our controls use are accepted at
# the modbus layer and then silently ignored or overridden (givenergy-modbus
# #304), so every control would "succeed" and do nothing. Read-only until the
# EMS block is implemented and tested on hardware.
_WRITE_BLOCKED_MODELS = {
    "Energy Management System": "GivEnergy EMS controller",
    "EMS Commercial":           "GivEnergy EMS Commercial controller",
}


def _writes_blocked_reason(model: str) -> "str | None":
    label = _WRITE_BLOCKED_MODELS.get(model or "")
    if not label:
        return None
    return (f"Control is not supported on a {label} yet - it schedules the "
            "batteries through its own plant registers, and inverter-level "
            "changes would be silently ignored.")


def _classify_model(raw_dtc: int, arm_fw: int):
    """Return (profile, model_name) from raw HR[0] and HR[21] values."""
    dtc_hex = f"{raw_dtc:04x}"
    two     = dtc_hex[:2]
    one     = dtc_hex[:1]

    if two in _DTC_TWO_PREFIX_PROFILE:
        profile = _DTC_TWO_PREFIX_PROFILE[two]
        model   = _DTC_TWO_MODEL_NAME.get(two, f"DTC-{two.upper()}")
    elif one == "2":
        # HYBRID family: firmware century determines Gen1/Gen2/Gen3
        gen = _FW_CENTURY_GEN.get(arm_fw // 100, "gen1")
        if gen == "gen3":
            profile = "single_phase_extended" if arm_fw > 302 else "single_phase_2slot"
            model   = "Hybrid Inverter Gen 3"
        elif gen == "gen2":
            profile = "single_phase_2slot"
            model   = "Hybrid Inverter Gen 2"
        else:
            profile = "single_phase_2slot"
            model   = "Hybrid Inverter Gen 1"
    elif one in _DTC_PREFIX_PROFILE:
        profile = _DTC_PREFIX_PROFILE[one]
        model   = _DTC_ONE_MODEL_NAME.get(one, f"DTC-{one.upper()}")
    else:
        profile = "unknown"
        model   = f"Unknown (DTC 0x{raw_dtc:04x})"

    return profile, model


def _detect_inverter(fresh: bool = True) -> tuple:
    """Return (slave, profile, model_name), detecting and caching on first call.

    Uses the listener's observed slave as a hint for which address to poll.
    Falls back to an active IR probe on 0x11 if the listener hasn't seen a
    frame yet, so the control page is immediately usable at startup.
    Failed detections ("unknown") are NOT cached — every call retries until
    a real model is identified, so the refresh button is always useful.

    While the listen loop is running, the detection read goes through its
    socket (#63). `fresh=False` (background callers) never falls back to a
    second connection; a user action may, as it always could.
    """
    global _inverter_profile, _inverter_model

    with _detect_lock:
        if _inverter_profile and _inverter_profile != "unknown":
            # Successfully detected — return cached values.
            slave = _inverter_slave if _inverter_slave else 0x11
            return slave, _inverter_profile, _inverter_model

    # Choose slave: prefer the one the listener has already seen;
    # fall back to 0x11 (the official inverter address for all generations).
    slave = _inverter_slave if _inverter_slave else 0x11

    # If the listen loop is active (_inverter_slave known), it will have
    # already triggered _detect_on_socket() on its own socket. Wait up to
    # 4 seconds for that to complete. The lock is not held while waiting:
    # _detect_on_socket takes it on the listen thread.
    if _inverter_slave:
        for _ in range(8):
            if _inverter_profile:
                break
            time.sleep(0.5)

    if _inverter_profile:
        # In-socket detection already populated cache — use it.
        return slave, _inverter_profile, _inverter_model

    try:
        if _active_mode == "listen":
            regs = _hr_read_live(slave, 0, 22, timeout=5.0, fallback=fresh)
            how  = "listen socket"
        else:
            # Poll mode, or the listen loop isn't running yet: a fresh
            # short-lived connection is safe here.
            with _detect_lock:
                regs = _hr_read(slave, 0, 22, timeout=5.0)
            how  = "fresh connection"
        raw_dtc = regs[0]
        arm_fw  = regs[21]
        profile, model = _classify_model(raw_dtc, arm_fw)
        log.warning(
            "Inverter detected (%s): "
            "slave=0x%02x DTC=0x%04x ARM_fw=%d → %s (%s)",
            how, slave, raw_dtc, arm_fw, model, profile)
    except Exception as exc:
        log.warning("Inverter detection failed: %s", exc)
        profile, model = "unknown", "Detection failed"

    # Only cache successful detections — failed ones stay empty so the
    # next call (or refresh button press) retries automatically.
    if profile != "unknown":
        with _detect_lock:
            if not _inverter_profile or _inverter_profile == "unknown":
                _inverter_profile = profile
                _inverter_model   = model
    return slave, profile, model


# ── Register maps ─────────────────────────────────────────────────────────────
#
# All register numbers are raw HR indices as per the GivEnergy Modbus spec.
# Slot tuples are (start_hr, end_hr).  SOC target lists are indexed by slot
# number (0-based internally, displayed as 1-based).

# Registers common to all single-phase profiles
_HR = {
    "ENABLE_CHARGE":         96,
    "ENABLE_DISCHARGE":      59,
    "BATTERY_POWER_MODE":    27,
    "ENABLE_CHARGE_TARGET":  20,    # must be 1 for CHARGE_TARGET_SOC to take effect
    "CHARGE_TARGET_SOC":    116,   # global target; Gen3 also has per-slot at HR 242+
    "BATTERY_SOC_RESERVE":  110,
    "BATTERY_CHARGE_LIMIT": 111,
    "BATTERY_DISCHARGE_LIMIT": 112,
    "BATTERY_POWER_RESERVE": 114,
}

# ── Battery power limits ──────────────────────────────────────────────────────
# Everything above this layer - the API, the control page, scheduler rules and
# quick actions - speaks one unit: percent of the maximum battery power set in
# [inverter] max_charge_w / max_discharge_w. Only these helpers know what the
# registers actually hold (checked against givenergy-modbus and GivTCP, Oct 2026):
#
#   HR 111/112  a battery C-rate cap in C/100 of the pack's capacity (50 = 0.5C).
#               NOT a percentage of inverter power, which is what this code used
#               to assume: on a 19 kWh bank "1 kW" was written as 16 (= 0.16C,
#               about 3 kW) and "3 kW" as 50 (about 9.5 kW), so the limit never bit.
#   HR 313/314  a percentage (1-100) of inverter power on Gen3/AIO. Writing 0
#               ERRORS on AC hardware (givenergy-modbus #306), so the floor is 1.
#
# The effective rate is min(C-rate cap, inverter %, BMS). Confirmed on a
# GIV-AC3.0 (29 Oct 2026, forced charge and discharge at ~2.9 kW):
#   HR 111 = 5  -> charge 2892 -> 921 W    HR 313 = 33 -> charge 2896 -> 960 W
#   HR 112 = 5  -> discharge 2912 -> 961 W HR 314 = 33 -> discharge 2915 -> 1121 W
# so on AC models BOTH pairs bite and the lower wins. The limits only apply to
# timed (forced) charge/discharge: in Eco self-consumption the battery follows
# the house load and ignores them. The GivEnergy/Octopus side itself wrote
# HR 111/112 = 16 for 3 kW on that 19 kWh bank - the C-rate formula below.
# AC-coupled therefore stays on HR 111/112 (the pair the official system uses),
# and the control page also shows HR 313/314 when they would cap it lower.
_LIMIT_REGS = {"charge": (111, 313), "discharge": (112, 314)}


def _limit_uses_ac_pair(profile: str) -> bool:
    return profile == "single_phase_extended"


def _limit_capacity_wh() -> "float | None":
    """Pack capacity for the C-rate conversion: detected from the hardware, else
    the predictive-charge override, else None (unknown)."""
    kwh = _battery_capacity_kwh() or (PRED_BATTERY_KWH if PRED_BATTERY_KWH > 0 else None)
    return kwh * 1000.0 if kwh else None


def _limit_max_w(kind: str) -> int:
    return MAX_CHARGE_W if kind == "charge" else MAX_DISCHARGE_W


def _limit_pct_to_reg(kind: str, pct: float, profile: str) -> "tuple[int, int]":
    """(register, raw value) for a limit of `pct` percent of max battery power."""
    pct = max(0, min(100, int(round(pct))))
    dc_reg, ac_reg = _LIMIT_REGS[kind]
    if _limit_uses_ac_pair(profile):
        return ac_reg, max(1, pct)
    cap_wh = _limit_capacity_wh()
    if not cap_wh:
        log.warning("Battery capacity unknown - %s limit written on the old 0-50 scale, "
                    "which overstates the limit on large battery banks", kind)
        return dc_reg, pct // 2
    max_w = _limit_max_w(kind)
    if pct >= 100:
        # Full rate rounds UP: rounding down can never reach the maximum, and
        # jumping straight to 50 would be far above it on a big bank (GivTCP #562).
        val = math.ceil(max_w / cap_wh * 100)
    else:
        val = round(pct / 100 * max_w / cap_wh * 100)
        if pct > 0:
            val = max(1, val)   # a small but non-zero request must not become "off"
    return dc_reg, max(0, min(50, val))


def _limit_reg_to_pct(kind: str, raw: int, profile: str) -> int:
    """Percent of max battery power for a raw register value (read-back)."""
    if _limit_uses_ac_pair(profile):
        return max(0, min(100, int(raw)))
    cap_wh = _limit_capacity_wh()
    if not cap_wh:
        return max(0, min(100, int(raw) * 2))
    watts = int(raw) / 100 * cap_wh
    return max(0, min(100, round(watts / _limit_max_w(kind) * 100)))

# Slot time-pair registers: (start_hr, end_hr).
# Slot 1 (94/95) is shared across all profiles. Charge slot 2 differs: the extended
# profile uses the contiguous block at 243/244 (confirmed on AIO 0x8001 hardware,
# 11 Jun 2026); 2-slot/gateway use 31/32 (see _CHARGE_SLOT_HR_2SLOT). Slots 3-10 are
# the extended-only contiguous block, matching the givenergy-modbus EXTENDED_SLOTS map.
_CHARGE_SLOT_HR = [          # single_phase_extended layout (Gen3/HV-Gen3/AIO 0x8xxx/0x83xx)
    (94, 95),    # slot 1
    (243, 244),  # slot 2  (contiguous extended block; confirmed on AIO 0x8001, 11 Jun 2026).
                 #          2-slot and gateway profiles use HR 31/32 instead, via the helper
                 #          below (they don't read the 240-299 block).
    (246, 247),  # slot 3  } extended (Gen3/HV-Gen3/AIO/0x83xx) only
    (249, 250),  # slot 4  }
    (252, 253),  # slot 5  }
    (255, 256),  # slot 6  }
    (258, 259),  # slot 7  }
    (261, 262),  # slot 8  }
    (264, 265),  # slot 9  }
    (267, 268),  # slot 10 }
]
_DISCHARGE_SLOT_HR = [
    (56, 57),    # slot 1
    (44, 45),    # slot 2
    (276, 277),  # slot 3  } extended only
    (279, 280),  # slot 4  }
    (282, 283),  # slot 5  }
    (285, 286),  # slot 6  }
    (288, 289),  # slot 7  }
    (291, 292),  # slot 8  }
    (294, 295),  # slot 9  }
    (297, 298),  # slot 10 }
]

# Charge slot start/end for 2-slot and gateway profiles: charge slot 2 stays at the
# legacy HR 31/32 (these profiles only read HR 0-119, not the 240-299 extended block).
# NOTE: GIV-AC3.0 (Gen2 AC) cannot write HR 31/32 (firmware silently times out the write,
# confirmed live 07 Jun 2026); it uses single_phase_ac_coupled with only 1 charge slot.
_CHARGE_SLOT_HR_2SLOT = [
    (94, 95),    # slot 1
    (31, 32),    # slot 2  (legacy address)
]

def _charge_slot_hrs(profile: str):
    """Charge slot start/end HR pairs for this profile.
    Only single_phase_extended (Gen3/HV/AIO 0x8xxx) keeps charge slot 2 in the
    contiguous block at HR 243/244 and reads the 240-299 range. Every other profile
    uses the legacy HR 31/32 map (and never reads beyond HR 119)."""
    return _CHARGE_SLOT_HR if profile == "single_phase_extended" else _CHARGE_SLOT_HR_2SLOT

# Per-slot charge/discharge target SOC registers (extended profile only).
# Pattern: slot N → base + (N-1)*3  where base=242/272.
# Explicitly listed to be auditable rather than computed.
_CHARGE_SOC_HR    = [242, 245, 248, 251, 254, 257, 260, 263, 266, 269]
_DISCHARGE_SOC_HR = [272, 275, 278, 281, 284, 287, 290, 293, 296, 299]

# Three-phase / AIO slot registers (shadow the single-phase addresses).
# Only 2 slots confirmed for three-phase — no extended map exists yet.
_CHARGE_SLOT_HR_3PH    = [(1113, 1114), (1115, 1116)]
_DISCHARGE_SLOT_HR_3PH = [(1118, 1119), (1120, 1121)]
_HR_3PH_CHARGE_TARGET  = 1111   # shadows HR 116

# Charge and discharge slot counts per profile (may differ — e.g. AC-coupled
# inverters have only 1 usable charge slot but 2 discharge slots).
# Confirmed on GIV-AC3.0 D0.212, 07 Jun 2026: HR 31/32 (charge slot 2) is
# not writable; HR 56/57 and HR 44/45 (discharge slots 1 & 2) both work.
_CHARGE_SLOT_COUNT = {
    "single_phase_ac_coupled": 1,    # GIV-AC3.0: HR 94/95 only; HR 31/32 not writable
    "single_phase_2slot":      2,
    "single_phase_extended":  10,
    "three_phase_aio":         2,
    "gateway_aio":             2,
}
_DISCHARGE_SLOT_COUNT = {
    "single_phase_ac_coupled": 2,    # GIV-AC3.0: HR 56/57 and HR 44/45 both work
    "single_phase_2slot":      2,
    "single_phase_extended":  10,
    "three_phase_aio":         2,
    "gateway_aio":             2,
}

# Profiles that support app-held scheduling (three_phase_aio is read-only for
# writes, so it is excluded; unknown means detection hasn't run yet).
_SCHED_PROFILES = {"single_phase_ac_coupled", "single_phase_2slot",
                   "single_phase_extended", "gateway_aio"}


# ── State reader ──────────────────────────────────────────────────────────────

def _read_control_state() -> dict:
    """Read current inverter control settings.  Returns a structured dict
    including profile and slot arrays so the frontend can render correctly."""
    slave, profile, model = _detect_inverter()

    if profile == "unknown":
        return {"ok": False,
                "error": f"Inverter model not recognised — cannot read settings ({model}). "
                          "Please send a capture log.",
                "profile": profile, "model": model}
    # gateway_aio uses the same HR 0-119 register layout as single_phase_2slot
    # (confirmed from wire capture). Treat as 2-slot for HR reads.

    # ── Read holding registers ────────────────────────────────────────────────
    # In listen mode these go through the listen loop's socket (#63), with a
    # direct read only if that fails. Retry up to 2 times with 2s backoff:
    # a direct read can still race the listen loop on a single-client dongle.
    _HR_CTRL_RETRIES = 2
    _HR_CTRL_BACKOFF = 2.0
    for _attempt in range(_HR_CTRL_RETRIES + 1):
        try:
            regs_0  = _hr_read_live(slave, 0,  60)   # HR  0-59
            regs_60 = _hr_read_live(slave, 60, 60)   # HR 60-119
            # HR 55 is battery_capacity_ah and HR 35-40 are the inverter clock;
            # both are already in this block, so cache them here rather than
            # making either feature open its own socket.
            _cache_battery_capacity_ah(regs_0[55])
            _cache_clock_drift(regs_0[35:41])
            break
        except TimeoutError:
            if _attempt < _HR_CTRL_RETRIES:
                log.warning("Control: HR read attempt %d/%d timed out -- retrying in %.0fs",
                            _attempt + 1, _HR_CTRL_RETRIES + 1, _HR_CTRL_BACKOFF)
                time.sleep(_HR_CTRL_BACKOFF)
            else:
                raise

    def hr(n):
        if n < 60:   return regs_0[n]
        if n < 120:  return regs_60[n - 60]
        raise IndexError(f"HR {n} not in base read range")

    ac_limits = None   # HR 313/314 on AC-coupled: a second, inverter-side cap
    if profile == "single_phase_extended":
        regs_240 = _hr_read_live(slave, 240, 60)   # HR 240-299
        regs_313 = _hr_read_live(slave, 313, 2)    # HR 313-314: AIO charge/discharge power limits (0-100%)
        def hr_ext(n):
            if 240 <= n < 300: return regs_240[n - 240]
            return hr(n)
    else:
        regs_313 = None
        def hr_ext(n):
            return hr(n)
        if profile == "single_phase_ac_coupled":
            # Both pairs apply on AC models and the lower wins, so a low HR 313/314
            # set elsewhere (GE app, Octopus) would make our limit look ignored.
            # Informational only: a failed read must not break the control page.
            try:
                ac_limits = _hr_read_live(slave, 313, 2)
            except Exception as exc:
                log.debug("Control: HR 313-314 read failed (%s) - inverter limits not shown", exc)

    eps_enabled = None   # None = not supported here, or the read failed
    if model in _EPS_MODELS:
        try:
            eps_enabled = bool(_hr_read_live(slave, _HR_ENABLE_EPS, 1)[0])
        except Exception as exc:
            log.debug("Control: HR 317 (EPS) read failed (%s) - shown as unknown", exc)

    _aio_slots_ok = True
    if profile == "three_phase_aio":
        # Three-phase slot registers live in the 1100 range.
        # Some AIO models/firmware revisions do not respond to this range.
        # Retry up to 3 times (the inverter may be momentarily busy) before
        # giving up and falling back to empty slots, so the control page still
        # loads (read-only) rather than returning a hard error to the frontend.
        _AIO_READ_ATTEMPTS = 3
        regs_1100 = None
        for _attempt in range(_AIO_READ_ATTEMPTS):
            try:
                regs_1100 = _hr_read_live(slave, 1100, 22, timeout=3.0)   # HR 1100-1121
                break
            except Exception as exc:
                if _attempt < _AIO_READ_ATTEMPTS - 1:
                    log.warning("AIO: HR 1100-1121 read attempt %d/%d failed (%s) — retrying",
                                _attempt + 1, _AIO_READ_ATTEMPTS, exc)
                    time.sleep(0.5)
                else:
                    log.warning("AIO: HR 1100-1121 read failed after %d attempts (%s) "
                                "— slot registers unavailable on this model/firmware",
                                _AIO_READ_ATTEMPTS, exc)
                    _aio_slots_ok = False
        if regs_1100 is not None:
            def hr_3ph(n):
                if 1100 <= n < 1122: return regs_1100[n - 1100]
                return hr(n)
        else:
            def hr_3ph(n): return 0   # return 0 for all 3-phase slot registers

    # ── Build slot arrays ─────────────────────────────────────────────────────
    num_charge_slots    = _CHARGE_SLOT_COUNT[profile]
    num_discharge_slots = _DISCHARGE_SLOT_COUNT[profile]

    def read_slot(slot_hrs, soc_hrs, idx):
        start_hr, end_hr = slot_hrs[idx]
        if profile == "three_phase_aio":
            start = hr_3ph(start_hr)
            end   = hr_3ph(end_hr)
        else:
            start = hr_ext(start_hr)
            end   = hr_ext(end_hr)
        slot = {"start": _bcd_to_hhmm(start), "end": _bcd_to_hhmm(end)}
        if soc_hrs and profile == "single_phase_extended":
            slot["target_soc"] = hr_ext(soc_hrs[idx])
        return slot

    charge_slots = [
        read_slot(_charge_slot_hrs(profile), _CHARGE_SOC_HR, i)
        for i in range(num_charge_slots)
    ]
    discharge_slots = [
        read_slot(_DISCHARGE_SLOT_HR, _DISCHARGE_SOC_HR, i)
        for i in range(num_discharge_slots)
    ]

    if profile == "three_phase_aio":
        charge_slots    = [read_slot(_CHARGE_SLOT_HR_3PH,    None, i) for i in range(2)]
        discharge_slots = [read_slot(_DISCHARGE_SLOT_HR_3PH, None, i) for i in range(2)]
        charge_target   = hr_3ph(_HR_3PH_CHARGE_TARGET)
    else:
        charge_target = hr(_HR["CHARGE_TARGET_SOC"])

    # Serial number: HR[13-17], each register = 2 ASCII chars (big-endian)
    serial = "".join(
        chr((regs_0[i] >> 8) & 0xFF) + chr(regs_0[i] & 0xFF)
        for i in range(13, 18)
    ).strip("\x00").strip()

    result = {
        "ok":               True,
        "profile":          profile,
        "model":            model,
        "serial":           serial,
        "writable":         (profile not in ("three_phase_aio",)  # gateway_aio writes now confirmed
                             and not _writes_blocked_reason(model)),
        "enable_charge":    bool(hr(_HR["ENABLE_CHARGE"])),
        "enable_discharge": bool(hr(_HR["ENABLE_DISCHARGE"])),
        "battery_power_mode":   hr(_HR["BATTERY_POWER_MODE"]),
        "charge_target_soc":    charge_target,
        "soc_reserve":          hr(_HR["BATTERY_SOC_RESERVE"]),
        # Clock drift comes free from regs_0 above. Surfaced so a user seeing a
        # rule not fire can spot the cause in seconds rather than by accident.
        "clock_drift_secs":     _clock_cache["drift"],
        "inverter_clock":       _clock_cache["inverter_time"],
        "auto_clock_sync":      AUTO_CLOCK_SYNC,
        "charge_limit":    _limit_reg_to_pct("charge",
                                regs_313[0] if regs_313 else hr(_HR["BATTERY_CHARGE_LIMIT"]), profile),
        "discharge_limit": _limit_reg_to_pct("discharge",
                                regs_313[1] if regs_313 else hr(_HR["BATTERY_DISCHARGE_LIMIT"]), profile),
        "inverter_charge_limit_pct":    ac_limits[0] if ac_limits else None,
        "inverter_discharge_limit_pct": ac_limits[1] if ac_limits else None,
        "eps_supported":        model in _EPS_MODELS,
        "eps_enabled":          eps_enabled,
        "power_reserve":        hr(_HR["BATTERY_POWER_RESERVE"]),
        "charge_slots":         charge_slots,
        "discharge_slots":      discharge_slots,
        # Power-display config (for the UI to convert % limits to watts)
        "power_units":     POWER_UNITS,
        "max_charge_w":    MAX_CHARGE_W,
        "max_discharge_w": MAX_DISCHARGE_W,
    }
    if not _aio_slots_ok:
        result["slot_read_warning"] = (
            "Slot registers (HR 1100+) did not respond on this inverter — "
            "charge and discharge slots cannot be read. This may indicate the "
            "registers are not supported on this firmware version."
        )
    return result


# ── Control log ───────────────────────────────────────────────────────────────

def _log_control(command, params, success, message=""):
    with _db() as conn:
        conn.execute(
            "INSERT INTO control_log (ts,command,params,success,message) VALUES (?,?,?,?,?)",
            (int(time.time()), command, json.dumps(params) if params else None,
             int(success), message))
        conn.commit()


# ── Control writer ────────────────────────────────────────────────────────────

def _execute_control(command: str, params: dict) -> dict:
    """Write a control command to the inverter via library-free HR writes.
    Returns {ok, message}."""

    blocked = _writes_blocked_reason(_inverter_model)
    if blocked:
        return {"ok": False, "message": blocked}

    # sync_time works on any profile — handle before detection
    if command == "sync_time":
        try:
            slave = _inverter_slave or 0x11
            now = datetime.now()
            # HR 35–40 = year (2-digit offset from 2000), month, day, hour, minute, second.
            # Confirmed: givenergy-local-modbus.json 'system_time' RW, reg 35-40;
            # givenergy-modbus library decodes as year+2000, so we write year-2000.
            _hr_write(slave, 35, now.year - 2000)
            _hr_write(slave, 36, now.month)
            _hr_write(slave, 37, now.day)
            _hr_write(slave, 38, now.hour)
            _hr_write(slave, 39, now.minute)
            _hr_write(slave, 40, now.second)
            synced = now.strftime("%H:%M:%S %d/%m/%Y")
            msg = f"Inverter clock set to {synced}"
            _log_control(command, params, True, msg)
            log.info("Control: %s", msg)
            return {"ok": True, "message": msg, "synced_to": synced}
        except Exception as exc:
            err = str(exc)
            _log_control(command, params, False, f"Control failed {command}: {err}")
            log.error("Control failed sync_time: %s", err)
            return {"ok": False, "message": err}

    slave, profile, model = _detect_inverter()

    blocked = _writes_blocked_reason(model)   # model may only be known now
    if blocked:
        return {"ok": False, "message": blocked}

    if profile == "unknown":
        return {"ok": False, "message": f"Inverter not recognised ({model}) — writes disabled."}

    if profile == "three_phase_aio":
        return {"ok": False,
                "message": "Write control is not yet confirmed for three-phase/AIO inverters. "
                           "Please send a capture log so register maps can be verified."}
    # gateway_aio: HR register layout confirmed identical to single_phase_2slot
    # from David's wire capture (HR[27]=battery_power_mode, HR[26]=6000W, HR[30]=0x11 etc.)
    # Fall through to _do_control with profile treated as 2-slot.

    try:
        msg = _do_control(slave, profile, command, params)
        _log_control(command, params, True, msg)
        log.info("Control: %s", msg)
        return {"ok": True, "message": msg}
    except Exception as exc:
        err = str(exc)
        _log_control(command, params, False, f"Control failed {command}: {err}")
        log.error("Control failed %s: %s", command, err)
        if isinstance(exc, (TimeoutError, socket.timeout)):
            # Commands that write several registers can time out part-way, so
            # do not promise that nothing changed.
            err = ("Couldn't reach the inverter in time - the change may not have "
                   "been applied. Check the value shown and try again.")
        return {"ok": False, "message": err}


def _do_control(slave: int, profile: str, command: str, params: dict) -> str:
    """Dispatch control command to raw HR writes.  Raises on failure."""

    def wr(reg, val):
        _hr_write(slave, reg, val)

    # ── Simple enable/disable toggles ─────────────────────────────────────────
    if command == "enable_charge":
        wr(_HR["ENABLE_CHARGE"], 1);    return "Charge enabled"
    if command == "disable_charge":
        wr(_HR["ENABLE_CHARGE"], 0);    return "Charge disabled"
    if command == "enable_discharge":
        wr(_HR["ENABLE_DISCHARGE"], 1); return "Discharge enabled"
    if command == "disable_discharge":
        wr(_HR["ENABLE_DISCHARGE"], 0); return "Discharge disabled"

    # ── Mode presets ──────────────────────────────────────────────────────────
    if command == "set_mode_dynamic":
        wr(_HR["BATTERY_POWER_MODE"],   1)
        wr(_HR["BATTERY_SOC_RESERVE"],  4)
        wr(_HR["ENABLE_DISCHARGE"],     0)
        return "Mode set to Dynamic (Eco)"

    if command == "set_mode_storage":
        wr(_HR["ENABLE_DISCHARGE"],     1)
        wr(_HR["BATTERY_POWER_MODE"],   1)
        return "Mode set to Storage"

    # ── Charge slot ───────────────────────────────────────────────────────────
    if command == "set_charge_slot":
        slot = int(params.get("slot", 1))
        max_slots = _CHARGE_SLOT_COUNT[profile]
        if not 1 <= slot <= max_slots:
            raise ValueError(f"Charge slot {slot} out of range for this inverter (max {max_slots})")
        start_hr, end_hr = _charge_slot_hrs(profile)[slot - 1]
        wr(start_hr, _hhmm_to_bcd(params["start"]))
        wr(end_hr,   _hhmm_to_bcd(params["end"]))
        return f"Charge slot {slot} set to {params['start']}–{params['end']}"

    # ── Discharge slot ────────────────────────────────────────────────────────
    if command == "set_discharge_slot":
        slot = int(params.get("slot", 1))
        max_slots = _DISCHARGE_SLOT_COUNT[profile]
        if not 1 <= slot <= max_slots:
            raise ValueError(f"Discharge slot {slot} out of range for this inverter (max {max_slots})")
        start_hr, end_hr = _DISCHARGE_SLOT_HR[slot - 1]
        wr(start_hr, _hhmm_to_bcd(params["start"]))
        wr(end_hr,   _hhmm_to_bcd(params["end"]))
        return f"Discharge slot {slot} set to {params['start']}–{params['end']}"

    # ── Per-slot SOC target (extended profile only) ───────────────────────────
    if command == "set_charge_slot_soc":
        if profile != "single_phase_extended":
            raise ValueError("Per-slot charge SOC target is only available on Gen3 / HV Gen3 inverters")
        slot = int(params.get("slot", 1))
        if not 1 <= slot <= 10:
            raise ValueError(f"Slot {slot} out of range (max 10)")
        val = max(4, min(100, int(params["value"])))
        wr(_CHARGE_SOC_HR[slot - 1], val)
        return f"Charge slot {slot} target SOC set to {val}%"

    if command == "set_discharge_slot_soc":
        if profile != "single_phase_extended":
            raise ValueError("Per-slot discharge SOC target is only available on Gen3 / HV Gen3 inverters")
        slot = int(params.get("slot", 1))
        if not 1 <= slot <= 10:
            raise ValueError(f"Slot {slot} out of range (max 10)")
        val = max(4, min(100, int(params["value"])))
        wr(_DISCHARGE_SOC_HR[slot - 1], val)
        return f"Discharge slot {slot} target SOC set to {val}%"

    # ── Scalar settings ───────────────────────────────────────────────────────
    if command == "set_charge_target_soc":
        val = max(4, min(100, int(params["value"])))
        wr(_HR["ENABLE_CHARGE_TARGET"], 0 if val == 100 else 1)
        wr(_HR["CHARGE_TARGET_SOC"], val)
        return f"Charge target SOC set to {val}%"

    if command == "set_soc_reserve":
        val = max(4, min(100, int(params["value"])))
        wr(_HR["BATTERY_SOC_RESERVE"], val)
        return f"SOC reserve set to {val}%"

    if command in ("set_charge_limit", "set_discharge_limit"):
        kind = "charge" if command == "set_charge_limit" else "discharge"
        val = max(0, min(100, int(params["value"])))
        reg, raw = _limit_pct_to_reg(kind, val, profile)
        wr(reg, raw)
        return f"{kind.capitalize()} power limit set to {val}% (HR {reg} = {raw})"

    if command == "set_discharge_mode":
        val = max(0, min(1, int(params["value"])))
        wr(_HR["BATTERY_POWER_MODE"], val)
        label = "Max Power / Export" if val == 0 else "Demand only"
        return f"Discharge mode set to {label}"

    if command in ("enable_eps", "disable_eps"):
        if _inverter_model not in _EPS_MODELS:
            raise RuntimeError("Backup power (EPS) control is only available on "
                               "AC-coupled and All-in-One inverters.")
        on = command == "enable_eps"
        wr(_HR_ENABLE_EPS, 1 if on else 0)
        return f"Backup power (EPS) {'enabled' if on else 'disabled'}"

    raise ValueError(f"Unknown command: {command}")


# ── Scheduler engine (app-held 48 half-hour block reconciler) ─────────────────
# The scheduler issues the same register writes as the manual control buttons —
# no inverter slot registers are touched. Rules define charge/export/hold windows;
# unscheduled blocks restore the baseline mode (eco or storage) including the
# configured baseline SOC reserve. The thread evaluates the block every 15s and
# applies changes via _hr_write to the detected slave, with the listen loop left
# open (the combination confirmed to work on Gen2). DELTA writes (only changed
# registers) keep a typical apply to 1–4 writes. Failures retry on the next 15s cycle.

# Action precedence when several rules cover the same block.
_SCHED_PRECEDENCE = {"export": 3, "charge": 2, "hold": 1}

def _hhmm_to_min(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)

def _block_contains(start: str, end: str, t_min: int) -> bool:
    """Does the [start, end) window contain minute-of-day t_min?
    Supports windows that wrap past midnight (start > end)."""
    s, e = _hhmm_to_min(start), _hhmm_to_min(end)
    if s == e:
        return False
    if s < e:
        return s <= t_min < e
    return t_min >= s or t_min < e          # wraps midnight

def _mins_to_hhmm(mins: int) -> int:
    """Convert minutes-from-midnight to the HHMM integer format used by slot registers.
    Clamps 0 (== 00:00 == 'disabled' on the inverter) to 1 (00:01) so the slot stays
    active.  Values 1–1439 pass through unchanged after mod-1440 normalisation."""
    h, m = divmod(int(mins) % 1440, 60)
    val = h * 100 + m
    return val if val != 0 else 1    # 00:00 means "disabled" — use 00:01 instead


def _sched_desired_state(rules: list, weekday: int, t_min: int) -> dict:
    """Pure: pick the winning action for this moment, else baseline.
    `rules` are /api/schedules-shaped dicts; weekday Mon=0 … Sun=6 (matches days_mask).
    Slot start/end (minutes from midnight) are passed through so _sched_compute_writes
    can write the required charge/discharge slot registers."""
    winner = None
    for r in rules:
        if not r.get("enabled", True):
            continue
        if not (r["days_mask"] & (1 << weekday)):
            continue
        if not _block_contains(r["start"], r["end"], t_min):
            continue
        if winner is None or _SCHED_PRECEDENCE[r["action"]] > _SCHED_PRECEDENCE[winner["action"]]:
            winner = r
    if winner is None:
        return {"mode": "baseline"}
    if winner["action"] == "charge":
        tgt = winner["target_soc"]
        pred_used = False
        if winner.get("predictive"):
            pred_tgt = _compute_predictive_target()
            if pred_tgt is not None:
                tgt       = pred_tgt
                pred_used = True
        return {"mode": "charge",
                "target_soc": tgt,
                "power_pct":  winner.get("power_pct", 50),
                "slot_start": winner["start"],
                "slot_end":   winner["end"],
                "predictive": pred_used}
    if winner["action"] == "export":
        return {"mode": "export",
                "stop_soc":  winner.get("target_soc") or 4,
                "power_pct": winner.get("power_pct", 50),
                "slot_start": winner["start"],   # minutes from midnight
                "slot_end":   winner["end"]}
    return {"mode": "hold"}

def _sched_load_rules() -> list:
    with _db() as conn:
        rows = conn.execute(
            "SELECT action, start_hhmm, end_hhmm, days_mask, target_soc, power_pct, predictive "
            "FROM schedules WHERE enabled=1").fetchall()
    return [{"enabled": True, "action": r["action"], "start": r["start_hhmm"],
             "end": r["end_hhmm"], "days_mask": r["days_mask"],
             "target_soc": r["target_soc"], "power_pct": r["power_pct"],
             "predictive": bool(r["predictive"])} for r in rows]

# ── Axle event feed and planner ───────────────────────────────────────────────
_axle_event: "dict | None" = None   # next/current event: start/end epoch, type, opted_out
_axle_finished: list = []           # ended events waiting for their result line
_axle_status   = "off"              # off | ok | error: ...
_axle_last_ok  = 0.0
_axle_last_result = ""              # last "Axle event finished ..." line, for Settings
_axle_wake = threading.Event()      # set by Settings to poll straight away
_AXLE_POLL_S, _AXLE_POLL_NEAR_S = 600, 60   # Axle's documented 10 min; 1 min near an event


def _axle_parse(d: dict) -> "dict | None":
    """Axle's Home Assistant feed: {start_time, end_time, import_export, opted_out,
    updated_at}, all null when nothing is scheduled (seen 4 Dec 2026)."""
    st, en = d.get("start_time"), d.get("end_time")
    if not st or not en:
        return None
    def _ts(v):
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    start, end = _ts(st), _ts(en)
    if end <= start:
        return None
    return {"start": start, "end": end,
            "type": str(d.get("import_export") or "export").lower(),
            "opted_out": bool(d.get("opted_out")),
            "updated_at": d.get("updated_at")}


def _axle_desc(ev: dict) -> str:
    s, e = time.localtime(ev["start"]), time.localtime(ev["end"])
    return f"{ev['type']} {time.strftime('%a %d %b %H:%M', s)}-{time.strftime('%H:%M', e)}"


def _axle_update(new: "dict | None", now: float) -> None:
    """Fold a successful feed read into _axle_event, logging changes."""
    global _axle_event
    old = _axle_event
    if old and now >= old["end"]:
        _axle_finished.append(old)          # ended: report its export later
        old = _axle_event = None
    if new is None:
        if old and old["start"] <= now:
            return                          # in progress: the feed may already move on
        if old:
            _log_event("info", f"Axle event cancelled: {_axle_desc(old)}")
        _axle_event = None
        return
    key = ("start", "end", "type", "opted_out")
    if old is None or any(old[k] != new[k] for k in key):
        word = "announced" if old is None else "changed"
        extra = " (opted out)" if new["opted_out"] else ""
        _log_event("info", f"Axle event {word}: {_axle_desc(new)}{extra}")
    _axle_event = new


def _axle_fetch() -> dict:
    req = urllib.request.Request(AXLE_URL, headers={
        "Authorization": f"Bearer {AXLE_TOKEN}",
        "Accept": "application/json",
        "User-Agent": f"acbc-givenergy-dashboard/{APP_VERSION}"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def _axle_export_kwh(start: float, end: float) -> "float | None":
    """Grid export in [start, end) from the stored samples (held up to 120 s)."""
    with _db() as conn:
        rows = conn.execute(
            "SELECT ts, grid_w, grid_exporting FROM snapshots WHERE ts>=? AND ts<? ORDER BY ts",
            (int(start) - 120, int(end))).fetchall()
    if not rows:
        return None
    kwh, prev = 0.0, None
    for r in rows:
        ts, gw, ge = r[0], r[1], r[2]
        if prev is not None:
            t0, t1 = max(prev[0], start), min(ts, end)
            if t1 > t0 and ts - prev[0] <= 120 and prev[2]:
                kwh += abs(prev[1] or 0) * (t1 - t0) / 3600.0 / 1000.0
        prev = (ts, gw, ge)
    return kwh


def _axle_report_finished(now: float) -> None:
    for ev in list(_axle_finished):
        if now < ev["end"] + 300:            # let the last samples land
            continue
        _axle_finished.remove(ev)
        if ev["type"] != "export" or ev["opted_out"]:
            continue
        try:
            kwh = _axle_export_kwh(ev["start"], ev["end"])
        except Exception as exc:
            log.warning("Axle: export total failed: %s", exc)
            kwh = None
        global _axle_last_result
        if kwh is None:
            _axle_last_result = f"Axle event finished: {_axle_desc(ev)} - no data to total"
        else:
            _axle_last_result = (f"Axle event finished: {_axle_desc(ev)} - exported "
                                 f"{kwh:.2f} kWh (about £{kwh:.2f} from Axle)")
        _log_event("info", _axle_last_result)


def _axle_loop():
    """Poll Axle's event feed: every 10 minutes, every minute from 2 hours before
    an event until it ends. A failed read keeps the last known event, so a feed
    outage just before an event never cancels it."""
    global _axle_status, _axle_last_ok
    while True:
        interval = _AXLE_POLL_S
        try:
            if AXLE_ENABLED and AXLE_TOKEN:
                now = time.time()
                try:
                    _axle_update(_axle_parse(_axle_fetch()), now)
                    _axle_status, _axle_last_ok = "ok", now
                except urllib.error.HTTPError as exc:
                    _axle_status = ("error: token rejected (HTTP 401)" if exc.code in (401, 403)
                                    else f"error: HTTP {exc.code}")
                    log.warning("Axle feed: %s", _axle_status)
                except Exception as exc:
                    _axle_status = f"error: {exc}"
                    log.warning("Axle feed read failed: %s", exc)
                _axle_report_finished(now)
                ev = _axle_event
                if ev and ev["start"] - 7200 <= now < ev["end"]:
                    interval = _AXLE_POLL_NEAR_S
            else:
                _axle_status = "off" if not AXLE_ENABLED else "no token"
        except Exception as exc:
            log.error("Axle loop: %s", exc)
        _axle_wake.wait(interval)      # Settings sets this to poll straight away
        _axle_wake.clear()


def _local_min(ts: float) -> int:
    t = time.localtime(ts)
    return t.tm_hour * 60 + t.tm_min


def _next_window_start(window: "tuple[str, str]", now: float) -> float:
    """Epoch of the next time the daily [start, end) window opens at or after now
    (now itself if already inside)."""
    a, b = window
    if _block_contains(a, b, _local_min(now)):
        return now
    h, m = divmod(_hhmm_to_min(a), 60)
    midnight = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0)
    for day in range(3):
        cand = (midnight + timedelta(days=day)).replace(hour=h, minute=m).timestamp()
        if cand > now:
            return cand
    return now + 3 * 86400


def _charge_rule_starts_between(rules: list, now: float, until: float) -> bool:
    """Does an enabled scheduler charge rule open between now and `until`?"""
    t = now - now % 1800 + 1800
    while t < until:
        lt = time.localtime(t)
        m = lt.tm_hour * 60 + lt.tm_min
        for r in rules:
            if (r.get("enabled", True) and r["action"] == "charge"
                    and r["days_mask"] & (1 << lt.tm_wday)
                    and _hhmm_to_min(r["start"]) == m):
                return True
        t += 1800
    return False


def _axle_plan(base: dict, ev: "dict | None", now: float, soc: "float | None",
               rules: list, cap_kwh: "float | None") -> "dict | None":
    """Pure: an override of the scheduler's desired state for an Axle export
    event, or None to leave the normal schedule alone.

    - During the event: export at full power down to the event floor. The floor is
      AXLE_MIN_SOC when the event starts in the deep-floor window (after the peak,
      before the overnight charge refills it), else the normal reserve.
    - Before it (up to 24 h): make sure the battery holds `need` = floor + the
      event's full-power energy. Raise an overnight charge's target; keep a peak
      export from dipping below `need`; hold instead of Eco in the 6 h before;
      and if still short, top up from the grid as late as possible - never inside
      the no-charge window (the peak) and never when a scheduled charge comes
      first. A scheduled charge before the event refills the battery anyway, so
      until then exports and Eco are left alone (14 Dec 2026: a 16:00 export was
      held at 56% for the next day's event, with the 01:00 charge in between)."""
    if not ev or ev["type"] != "export" or ev["opted_out"] or now >= ev["end"]:
        return None
    start, end = ev["start"], ev["end"]
    deep = _block_contains(*AXLE_DEEP_FLOOR_WINDOW, _local_min(start))
    floor = AXLE_MIN_SOC if deep else SCHEDULER_BASELINE_SOC_RESERVE
    s_hhmm = time.strftime("%H:%M", time.localtime(start))
    e_hhmm = time.strftime("%H:%M", time.localtime(end))
    if start <= now:
        return {"mode": "export", "stop_soc": floor, "power_pct": 50,
                "slot_start": s_hhmm, "slot_end": e_hhmm, "axle": True}
    until = start - now
    if until > 24 * 3600 or not cap_kwh:
        return None
    dur_h = (end - start) / 3600.0
    need = floor + dur_h * (MAX_DISCHARGE_W / 1000.0) / cap_kwh * 100.0
    need = int(min(AXLE_MAX_SOC, math.ceil(need)))
    mode = base.get("mode")
    soon = until <= 6 * 3600
    # Before the event the "axle" flag carries a label, so the log doesn't read as
    # if the event were running now (14 Dec 2026: a change made at 16:00 for the
    # next day's 16:00 event was logged as "Axle event: ...").
    prep = "Getting ready for the Axle event " + time.strftime("%a %H:%M", time.localtime(start))
    hold = {"mode": "hold", "axle": prep}
    charge_first = _charge_rule_starts_between(rules, now, start)

    if mode == "export":
        if charge_first:
            return None                          # the scheduled charge refills it
        stop = base.get("stop_soc") or 4
        return {**base, "stop_soc": need, "axle": prep} if stop < need else None
    if mode == "charge":
        tgt = base.get("target_soc") or 100
        return {**base, "target_soc": need, "axle": prep} if tgt < need else None

    # hold / baseline
    keep = hold if (mode == "baseline" and soon and not charge_first) else None
    if soc is None or soc >= need:
        return keep
    # Charging must finish before the event or the no-charge window, whichever is first.
    deadline = min(start, _next_window_start(AXLE_NO_CHARGE_WINDOW, now))
    if deadline <= now:
        return keep                          # inside the no-charge window
    if _charge_rule_starts_between(rules, now, deadline):
        return keep                          # the scheduled charge comes first
    kw = max(0.5, MAX_CHARGE_W / 1000.0 * 0.95)
    hours = (need - soc) / 100.0 * cap_kwh / kw
    if now < deadline - hours * 3600 - 1800:
        return keep                          # not yet: charge as late as possible
    blk = now - now % 1800
    return {"mode": "charge", "target_soc": need, "power_pct": 50,
            "slot_start": time.strftime("%H:%M", time.localtime(blk)),
            "slot_end": time.strftime("%H:%M", time.localtime(deadline)),
            "axle": prep}


def _sched_floor(floor: int) -> int:
    """A reserve / stop level no higher than the battery's SOC right now. A reserve
    above the SOC makes the inverter trickle-charge from the grid towards it (~290 W
    on a GIV-AC3.0, 3 Dec 2026) - day-rate import nobody asked for. Capped, the
    battery just holds where it is. Read when a block is applied (block edges and
    drift re-applies), so a block entered above the floor keeps the full floor."""
    floor = max(4, min(100, int(floor)))
    if _last_soc is not None:
        floor = max(4, min(floor, int(_last_soc)))
    return floor


def _sched_compute_writes(desired: dict):
    """Translate a desired-state dict into (slave, [(reg,val),...], summary).
    Writes charge/discharge slot registers so the firmware will actually allow
    forced grid charge/export — the scheduler therefore requires EXCLUSIVE
    inverter control (not compatible with cloud integrations like Octopus
    Intelligent Flux or Predbat, which own the slot registers).
    The register writes are absolute sets, so re-applying the full list is idempotent
    (a partial apply self-heals on the next retry). Raises on unsupported hardware."""
    slave, profile, model = _detect_inverter()
    if profile not in _SCHED_PROFILES or _writes_blocked_reason(model):
        raise RuntimeError(f"Scheduler is not supported on this inverter ({model})")

    mode = desired["mode"]
    # Rules store power_pct as 0-50 (half-percent of max battery power) - the
    # schedule editor and existing databases depend on that - so double it into
    # the percent the limit helpers take.
    pct  = max(0, min(50, int(desired.get("power_pct", 50))))
    _chrg_limit_reg, _chrg_limit_val = _limit_pct_to_reg("charge",    pct * 2, profile)
    _dchg_limit_reg, _dchg_limit_val = _limit_pct_to_reg("discharge", pct * 2, profile)
    # Where the battery pause exists, every mode but a hold clears it FIRST: a pause
    # left over from a hold block would otherwise block the export or the Eco
    # discharge that follows. Empty on hardware without it (old behaviour).
    has_pause = profile in _PAUSE_PROFILES
    pause_off = [(_HR_BATTERY_PAUSE, _PAUSE_OFF)] if has_pause else []

    if mode == "charge":
        target = max(4, min(100, int(desired.get("target_soc", 100))))
        # Slot writes FIRST so the inverter sees a valid active slot before
        # ENABLE_CHARGE=1 — the inverter rejects the enable if no slot exists.
        # (Live-tested on GIV-AC3.0 D0.212 — test C2 proved this, 07 Jun 2026.)
        # slot_start / slot_end are "HH:MM" strings from the rule row;
        # convert via minutes so _mins_to_hhmm can apply the 00:00→00:01 clamp.
        cs = _mins_to_hhmm(_hhmm_to_min(desired.get("slot_start", "00:01")))
        ce = _mins_to_hhmm(_hhmm_to_min(desired.get("slot_end",   "00:01")))
        w  = pause_off + [
              (_CHARGE_SLOT_HR[0][0], cs),   # HR 94  charge slot 1 start
              (_CHARGE_SLOT_HR[0][1], ce),   # HR 95  charge slot 1 end
              (_HR["ENABLE_DISCHARGE"],                          0),
              (_HR["BATTERY_POWER_MODE"],                        1),   # demand / eco
              (_HR["ENABLE_CHARGE_TARGET"], 0 if target == 100 else 1),
              (_HR["CHARGE_TARGET_SOC"],                    target),
              (_chrg_limit_reg,                       _chrg_limit_val),
              (_HR["ENABLE_CHARGE"],                             1)]
        if desired.get("predictive"):
            kwh = _get_tomorrow_forecast_kwh()
            kwh_str = f"{kwh:.1f} kWh" if kwh is not None else "forecast"
            demand = _compute_morning_demand_kwh()
            demand_src = f"{demand:.1f} kWh historical demand" if demand is not None else f"{PRED_EVENING_RESERVE:.1f} kWh fallback reserve"
            summary = f"Predictive charge: {kwh_str} tomorrow -- {demand_src} → target {target}% at {pct * 2}% power"
        else:
            summary = f"Charge to {target}% at {pct * 2}% power"

    elif mode == "export":
        stop = _sched_floor(desired.get("stop_soc", 4))
        # Discharge slot FIRST — firmware requires an active discharge slot for
        # forced grid export (eco OFF + HR59=1 without a slot = idle, not export).
        dstart = _mins_to_hhmm(_hhmm_to_min(desired.get("slot_start", "00:01")))
        dend   = _mins_to_hhmm(_hhmm_to_min(desired.get("slot_end",   "00:01")))
        w  = pause_off + [
              (_DISCHARGE_SLOT_HR[0][0], dstart),   # HR 56  discharge slot 1 start
              (_DISCHARGE_SLOT_HR[0][1], dend),      # HR 57  discharge slot 1 end
              (_HR["ENABLE_CHARGE"],               0),
              (_HR["BATTERY_POWER_MODE"],           0),   # 0 = export / max-power
              (_HR["BATTERY_SOC_RESERVE"],       stop),
              (_dchg_limit_reg,           _dchg_limit_val),
              (_HR["ENABLE_DISCHARGE"],             1)]
        summary = f"Export at {pct * 2}% power, stop at {stop}% SOC"

    elif mode == "hold" and has_pause:
        # A real hold: Eco settings (so solar surplus still charges the battery)
        # with discharge paused, and the reserve capped at the SOC (_sched_floor).
        reserve = _sched_floor(SCHEDULER_BASELINE_SOC_RESERVE)
        w = [(_CHARGE_SLOT_HR[0][0],    0),   # HR 94  charge slot 1 start → disabled
             (_CHARGE_SLOT_HR[0][1],    0),   # HR 95  charge slot 1 end   → disabled
             (_DISCHARGE_SLOT_HR[0][0], 0),   # HR 56  discharge slot 1 start → disabled
             (_DISCHARGE_SLOT_HR[0][1], 0),   # HR 57  discharge slot 1 end   → disabled
             (_HR["ENABLE_CHARGE"],        0),
             (_HR["ENABLE_CHARGE_TARGET"], 0),
             (_HR["BATTERY_POWER_MODE"],   1),   # demand / eco, never export
             (_HR["BATTERY_SOC_RESERVE"], reserve),
             (_HR["ENABLE_DISCHARGE"],     1),
             (_HR_BATTERY_PAUSE, _PAUSE_DISCHARGE)]   # last: Eco is set up, then paused
        summary = "Hold charge (battery paused)"

    elif mode == "hold":
        w = [(_HR["ENABLE_CHARGE"],        0),
             (_HR["ENABLE_CHARGE_TARGET"], 0),
             (_HR["ENABLE_DISCHARGE"],     0),
             (_CHARGE_SLOT_HR[0][0],    0),   # HR 94  charge slot 1 start → disabled
             (_CHARGE_SLOT_HR[0][1],    0),   # HR 95  charge slot 1 end   → disabled
             (_DISCHARGE_SLOT_HR[0][0], 0),   # HR 56  discharge slot 1 start → disabled
             (_DISCHARGE_SLOT_HR[0][1], 0)]   # HR 57  discharge slot 1 end   → disabled
        summary = "Hold charge"

    else:   # baseline (also used for cleanup when master is switched off)
        reserve = _sched_floor(SCHEDULER_BASELINE_SOC_RESERVE)
        slot_clears = [
            (_CHARGE_SLOT_HR[0][0],    0),   # HR 94  charge slot 1 start → disabled
            (_CHARGE_SLOT_HR[0][1],    0),   # HR 95  charge slot 1 end   → disabled
            (_DISCHARGE_SLOT_HR[0][0], 0),   # HR 56  discharge slot 1 start → disabled
            (_DISCHARGE_SLOT_HR[0][1], 0),   # HR 57  discharge slot 1 end   → disabled
        ]
        if SCHEDULER_BASELINE == "storage" and has_pause:
            w = slot_clears + [
                (_HR["ENABLE_CHARGE"],        0),
                (_HR["ENABLE_CHARGE_TARGET"], 0),
                (_HR["BATTERY_POWER_MODE"],   1),
                (_HR["BATTERY_SOC_RESERVE"], reserve),
                (_HR["ENABLE_DISCHARGE"],     1),
                (_HR_BATTERY_PAUSE, _PAUSE_DISCHARGE)]
            summary = "Baseline: Storage (battery paused)"
        elif SCHEDULER_BASELINE == "storage":
            w = slot_clears + [
                (_HR["ENABLE_CHARGE"],        0),
                (_HR["ENABLE_CHARGE_TARGET"], 0),
                (_HR["ENABLE_DISCHARGE"],     0),
                (_HR["BATTERY_SOC_RESERVE"], reserve)]
            summary = "Baseline: Storage (hold charge)"
        else:   # eco
            w = pause_off + slot_clears + [
                (_HR["ENABLE_CHARGE"],        0),
                (_HR["ENABLE_CHARGE_TARGET"], 0),
                (_HR["BATTERY_POWER_MODE"],   1),   # demand / eco
                (_HR["BATTERY_SOC_RESERVE"], reserve),
                (_HR["ENABLE_DISCHARGE"],     1)]
            summary = "Baseline: Eco"

    return slave, w, summary


_SCHED_WRITE_GAP   = 0.5     # small gap between writes (manual control works back-to-back;
                            # a little spacing is just belt-and-braces).
_sched_applied_sig  = None        # signature of the last successfully-applied desired
_sched_applied_regs: dict = {}    # reg → last value we wrote, for delta writes
_sched_expected_regs: dict = {}   # reg → value the CURRENT block wants (drift check)
_sched_limit_provisional = False  # last apply wrote a power limit before the capacity was known
_sched_was_enabled  = False
_sched_last_status  = "idle"      # surfaced on /api/data: idle | applying | summary | error
_sched_hold_until   = 0.0         # epoch: a one-off "hold the charge until" (Alexa), not persisted
_CLEANUP_DESIRED    = {"mode": "baseline"}
_CLEANUP_SIG        = json.dumps(_CLEANUP_DESIRED, sort_keys=True)

# Quick-action runtime state (epoch timestamps; 0 = inactive)
_quick_charge_until    = 0.0
_quick_discharge_until = 0.0
# Snapshot of register values captured just before a quick action starts.
# Used by _quick_action_revert() to restore the user's pre-action state.
_quick_action_snapshot: dict = {}   # {HR_number: value, ...}

# Inter-thread snapshot request: QA flask thread posts the request;
# _run_listen() services it on the existing socket (avoids opening a 2nd
# connection which Gen2 dongles -- single-client -- ignore).
_snap_req            = threading.Event()   # QA thread sets to request a read
_snap_done           = threading.Event()   # listen loop sets when complete
_snap_hr_data        = None               # list of raw HR values, written by listen loop
_snap_poll_reconnect = False              # True when listen socket was closed for a poll snapshot

# General read requests served on the listen socket (the drift check uses it).
# Each is {"ranges": [(base, count), ...], "done": Event, "vals": {}, "error": str|None}.
# Unlike the QA snapshot there is no poll fallback: a failure just reports back,
# so a background check can never close and disturb the live stream.
_sock_read_reqs: list = []
_sock_read_lock = threading.Lock()


def _listen_socket_read(ranges, timeout: float = 20.0, partial: bool = False) -> dict:
    """Read HR ranges through the listen loop's own connection. Returns
    {reg: value}. Raises TimeoutError / RuntimeError when it can't be served.
    With `partial`, a range that fails is left out of the result and the rest
    still count; it only raises when every range failed."""
    req = {"ranges": list(ranges), "done": threading.Event(), "vals": {}, "error": None,
           "partial": partial}
    with _sock_read_lock:
        _sock_read_reqs.append(req)
    if not req["done"].wait(timeout):
        with _sock_read_lock:
            if req in _sock_read_reqs:
                _sock_read_reqs.remove(req)
        raise TimeoutError("listen loop did not serve the read")
    if req["error"]:
        raise RuntimeError(req["error"])
    return req["vals"]


def _serve_sock_reads(s, slave) -> None:
    """Called from the listen loop (the socket owner) to answer pending reads
    and writes, in the order they were queued."""
    while True:
        with _sock_read_lock:
            if not _sock_read_reqs:
                return
            req = _sock_read_reqs.pop(0)
            if req.get("taken"):
                req["taken"].set()
        if "write" in req:
            try:
                req["result"] = _hr_write_on_socket(s, *req["write"])
            except Exception as exc:
                req["error"] = f"listen-socket write failed: {exc}"
            req["done"].set()
            continue
        failed = []
        for base, count in req["ranges"]:
            try:
                vals = _hr_read_on_socket(s, slave, base, count, timeout=5.0)
            except Exception as exc:
                failed.append(f"HR {base}+{count}: {exc}")
                if not req.get("partial"):
                    break
                continue
            for i, v in enumerate(vals):
                req["vals"][base + i] = v
        if failed and (not req.get("partial") or not req["vals"]):
            req["error"] = "listen-socket read failed: " + "; ".join(failed)
        req["done"].set()


def _sched_task_active() -> bool:
    """True when the scheduler has a live charge or export task applied."""
    if not SCHEDULER_ENABLED or _sched_applied_sig is None:
        return False
    try:
        return json.loads(_sched_applied_sig).get("mode") in ("charge", "export")
    except Exception:
        return False


# ── Quick-action disk persistence ────────────────────────────────────────────

def _qa_save_state(state: dict) -> None:
    try:
        _QA_STATE_PATH.write_text(json.dumps(state), encoding="utf-8")
    except Exception as exc:
        log.warning("Quick action: failed to save state: %s", exc)

def _qa_clear_state() -> None:
    try:
        _QA_STATE_PATH.unlink(missing_ok=True)
    except Exception as exc:
        log.warning("Quick action: failed to clear state file: %s", exc)

def _qa_load_state() -> dict:
    try:
        return json.loads(_QA_STATE_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except Exception as exc:
        log.warning("Quick action: failed to read state file: %s", exc)
        return None


# ── Free-slot selection (task #12) ────────────────────────────────────────────
# On extended profiles (10 slots) write to a free slot so the user's schedule
# is never touched. On 2-slot/gateway profiles fall back to slot 1 with
# snapshot-restore (the only slot available).

def _qa_find_free_discharge_slot(slave: int, profile: str, snap_raw) -> tuple:
    """Return (start_hr, end_hr, is_free) for the discharge quick action.
    is_free=True means we picked an unused slot; False means slot 1 with snapshot restore."""
    if profile != "single_phase_extended":
        return _DISCHARGE_SLOT_HR[0][0], _DISCHARGE_SLOT_HR[0][1], False

    # Discharge slot 2 (44/45) is in the snapshot range (HR 20-116).
    s2_hr, e2_hr = _DISCHARGE_SLOT_HR[1]
    snap_base = 20
    if snap_raw is not None:
        s2_free = (snap_raw[s2_hr - snap_base] == 0 and snap_raw[e2_hr - snap_base] == 0)
    else:
        try:
            r = _hr_read_live(slave, s2_hr, 2, timeout=3.0)   # HR 44-45
            s2_free = len(r) >= 2 and r[0] == 0 and r[1] == 0
        except Exception:
            s2_free = False
    if s2_free:
        return s2_hr, e2_hr, True

    # Check slots 3-10 (HR 276-298) in one read.
    try:
        ext = _hr_read_live(slave, 276, 23, timeout=3.0)   # HR 276-298
        for idx in range(2, len(_DISCHARGE_SLOT_HR)):
            s_hr, e_hr = _DISCHARGE_SLOT_HR[idx]
            if ext[s_hr - 276] == 0 and ext[e_hr - 276] == 0:
                return s_hr, e_hr, True
    except Exception as exc:
        log.warning("Quick action: discharge slot scan failed (%s) - using slot 1", exc)

    log.warning("Quick action: no free discharge slot on extended profile - using slot 1")
    return _DISCHARGE_SLOT_HR[0][0], _DISCHARGE_SLOT_HR[0][1], False


def _qa_find_free_charge_slot(slave: int, profile: str) -> tuple:
    """Return (start_hr, end_hr, is_free) for the charge quick action."""
    slot_hrs = _charge_slot_hrs(profile)
    if profile != "single_phase_extended":
        return slot_hrs[0][0], slot_hrs[0][1], False

    # Read extended charge slots 2-10 (HR 243-268) in one read.
    try:
        ext = _hr_read_live(slave, 243, 26, timeout=3.0)   # HR 243-268
        for idx in range(1, len(slot_hrs)):
            s_hr, e_hr = slot_hrs[idx]
            if ext[s_hr - 243] == 0 and ext[e_hr - 243] == 0:
                return s_hr, e_hr, True
    except Exception as exc:
        log.warning("Quick action: charge slot scan failed (%s) - using slot 1", exc)

    log.warning("Quick action: no free charge slot on extended profile - using slot 1")
    return slot_hrs[0][0], slot_hrs[0][1], False


def _quick_action_do(action: str):
    """Write the registers for a quick charge or discharge.
    Returns (slot_start_hhmm, slot_end_hhmm, end_epoch) on success; raises on error."""
    global _quick_action_snapshot
    from datetime import datetime
    slave, profile, model = _detect_inverter()
    if profile not in _SCHED_PROFILES or _writes_blocked_reason(model):
        raise RuntimeError(f"Quick actions are not supported on this inverter ({model})")

    # Snapshot current register state so we can restore it exactly after the action.
    # Abort if the read fails -- proceeding with fallback values would silently restore
    # wrong defaults (e.g. ENABLE_CHARGE=0, BATTERY_SOC_RESERVE=4) instead of the
    # user's actual pre-action settings.
    #
    # Gen2 dongles are single-client: opening a second TCP connection to read the
    # snapshot causes timeouts. In listen mode we post the request to the listen
    # loop thread which services it on the existing socket (_snap_req / _snap_done).
    snap_raw = None
    if _active_mode == "listen":
        _snap_done.clear()
        _snap_hr_data_local = None
        _snap_req.set()
        if _snap_done.wait(timeout=25.0):
            snap_raw = _snap_hr_data   # written by listen loop before setting _snap_done
        if snap_raw is None:
            log.warning("Quick action: listen-socket snapshot failed - aborting")
    else:
        _SNAP_ATTEMPTS = 3
        for _attempt in range(_SNAP_ATTEMPTS):
            try:
                snap_raw = _hr_read(slave, 20, 97, timeout=3.0)   # HR 20-116
                break
            except Exception as exc:
                if _attempt < _SNAP_ATTEMPTS - 1:
                    log.warning("Quick action: snapshot attempt %d/%d failed (%s) - retrying",
                                _attempt + 1, _SNAP_ATTEMPTS, exc)
                    time.sleep(0.5)
                else:
                    log.warning("Quick action: snapshot failed after %d attempts (%s) - aborting",
                                _SNAP_ATTEMPTS, exc)

    if snap_raw is None:
        raise RuntimeError("Could not read inverter state -- please try again in a moment")

    def _snap(n, fallback=0):   # fallback param kept for call-site compat; snap_raw guaranteed non-None
        return snap_raw[n - 20]

    # AIO power-limit registers (HR 313-314) are outside the HR 20-116 snap range.
    aio_limits = None
    if profile == "single_phase_extended":
        try:
            aio_limits = _hr_read_live(slave, 313, 2)
        except Exception as exc:
            log.warning("Quick action: HR 313-314 read failed (%s) -- will restore to 100%%", exc)
            aio_limits = [100, 100]

    _quick_action_snapshot = {
        _HR["ENABLE_CHARGE_TARGET"]:    _snap(_HR["ENABLE_CHARGE_TARGET"]),
        _HR["BATTERY_POWER_MODE"]:      _snap(_HR["BATTERY_POWER_MODE"]),
        _DISCHARGE_SLOT_HR[0][0]:       _snap(_DISCHARGE_SLOT_HR[0][0]),
        _DISCHARGE_SLOT_HR[0][1]:       _snap(_DISCHARGE_SLOT_HR[0][1]),
        _HR["ENABLE_DISCHARGE"]:        _snap(_HR["ENABLE_DISCHARGE"]),
        _CHARGE_SLOT_HR[0][0]:          _snap(_CHARGE_SLOT_HR[0][0]),
        _CHARGE_SLOT_HR[0][1]:          _snap(_CHARGE_SLOT_HR[0][1]),
        _HR["ENABLE_CHARGE"]:           _snap(_HR["ENABLE_CHARGE"]),
        _HR["BATTERY_SOC_RESERVE"]:     _snap(_HR["BATTERY_SOC_RESERVE"]),
        _HR["BATTERY_CHARGE_LIMIT"]:    _snap(_HR["BATTERY_CHARGE_LIMIT"]),
        _HR["BATTERY_DISCHARGE_LIMIT"]: _snap(_HR["BATTERY_DISCHARGE_LIMIT"]),
        _HR["CHARGE_TARGET_SOC"]:       _snap(_HR["CHARGE_TARGET_SOC"]),
    }
    log.info("Quick action: snapshot saved (%d registers)", len(_quick_action_snapshot))

    now_dt     = datetime.now()
    start_mins = now_dt.hour * 60 + now_dt.minute
    end_mins   = min(start_mins + 60, 23 * 60 + 59)
    cs         = _mins_to_hhmm(start_mins)
    ce         = _mins_to_hhmm(end_mins)

    if action == "charge":
        s_hr, e_hr, free_slot = _qa_find_free_charge_slot(slave, profile)
        chrg_limit_reg, pct = _limit_pct_to_reg("charge", QUICK_CHARGE_POWER_PCT, profile)
        if chrg_limit_reg == 313:
            chrg_limit_restore = aio_limits[0] if aio_limits else 100
        else:
            chrg_limit_restore = _snap(chrg_limit_reg, 50)   # 50 = 0.5C, full rate
        target = QUICK_CHARGE_TARGET_SOC
        writes = [
            (s_hr,                                                   cs),
            (e_hr,                                                   ce),
            (_HR["ENABLE_DISCHARGE"],                                 0),
            (_HR["BATTERY_POWER_MODE"],                               1),
            (_HR["ENABLE_CHARGE_TARGET"],   0 if target == 100 else 1),
            (_HR["CHARGE_TARGET_SOC"],                           target),
            (chrg_limit_reg,                                        pct),
            (_HR["ENABLE_CHARGE"],                                    1),
        ]
        restore_regs = [
            [s_hr,                              0 if free_slot else _snap(s_hr)],
            [e_hr,                              0 if free_slot else _snap(e_hr)],
            [_HR["ENABLE_DISCHARGE"],           _snap(_HR["ENABLE_DISCHARGE"],          1)],
            [_HR["BATTERY_POWER_MODE"],         _snap(_HR["BATTERY_POWER_MODE"],        1)],
            [_HR["ENABLE_CHARGE_TARGET"],       _snap(_HR["ENABLE_CHARGE_TARGET"],      0)],
            [_HR["CHARGE_TARGET_SOC"],          _snap(_HR["CHARGE_TARGET_SOC"],       100)],
            [chrg_limit_reg,                    chrg_limit_restore],
            [_HR["ENABLE_CHARGE"],              _snap(_HR["ENABLE_CHARGE"],             0)],
        ]
        label = (f"Quick charge started: slot {cs:04d}-{ce:04d}, target {target}%, "
                 f"power {QUICK_CHARGE_POWER_PCT}% (HR {chrg_limit_reg} = {pct})")
    else:
        s_hr, e_hr, free_slot = _qa_find_free_discharge_slot(slave, profile, snap_raw)
        dchg_limit_reg, pct = _limit_pct_to_reg("discharge", QUICK_DISCHARGE_POWER_PCT, profile)
        if dchg_limit_reg == 314:
            dchg_limit_restore = aio_limits[1] if aio_limits else 100
        else:
            dchg_limit_restore = _snap(dchg_limit_reg, 50)   # 50 = 0.5C, full rate
        stop  = max(4, SCHEDULER_BASELINE_SOC_RESERVE)
        # A battery pause (a scheduler hold, or the cloud's Pause Battery) would
        # block the discharge, so clear it first and put it back afterwards.
        # In listen mode the read goes through the listen loop's own socket: a
        # second connection to the single-client dongle timed out on the live
        # test (6 Dec 2026) and the hold was lost until the drift check. If it
        # still can't be read, fall back to what the scheduler's block wants,
        # then to 0 (a running scheduler re-pauses within one drift check).
        pause_writes, pause_restore = [], []
        if profile in _PAUSE_PROFILES:
            try:
                if _active_mode == "listen":
                    pause_was = _listen_socket_read([(_HR_BATTERY_PAUSE, 1)])[_HR_BATTERY_PAUSE]
                else:
                    pause_was = _hr_read(slave, _HR_BATTERY_PAUSE, 1)[0]
            except Exception as exc:
                pause_was = _sched_expected_regs.get(_HR_BATTERY_PAUSE, _PAUSE_OFF)
                log.warning("Quick action: HR 318 read failed (%s) -- will restore %d "
                            "(the schedule's value)", exc, pause_was)
            pause_writes  = [(_HR_BATTERY_PAUSE, _PAUSE_OFF)]
            pause_restore = [[_HR_BATTERY_PAUSE, pause_was]]
        writes = pause_writes + [
            (s_hr,                                                   cs),
            (e_hr,                                                   ce),
            (_HR["ENABLE_CHARGE"],                                    0),
            (_HR["BATTERY_POWER_MODE"],                               0),
            (_HR["BATTERY_SOC_RESERVE"],                           stop),
            (dchg_limit_reg,                                        pct),
            (_HR["ENABLE_DISCHARGE"],                                 1),
        ]
        restore_regs = [
            [s_hr,                              0 if free_slot else _snap(s_hr)],
            [e_hr,                              0 if free_slot else _snap(e_hr)],
            [_HR["ENABLE_CHARGE"],              _snap(_HR["ENABLE_CHARGE"],              0)],
            [_HR["BATTERY_POWER_MODE"],         _snap(_HR["BATTERY_POWER_MODE"],         1)],
            [_HR["BATTERY_SOC_RESERVE"],        _snap(_HR["BATTERY_SOC_RESERVE"],        4)],
            [dchg_limit_reg,                    dchg_limit_restore],
            [_HR["ENABLE_DISCHARGE"],           _snap(_HR["ENABLE_DISCHARGE"],           1)],
        ] + pause_restore
        label = (f"Quick discharge started: slot {cs:04d}-{ce:04d}, stop {stop}% SOC, "
                 f"power {QUICK_DISCHARGE_POWER_PCT}% (HR {dchg_limit_reg} = {pct})")

    for reg, val in writes:
        _hr_write(slave, reg, val)
        time.sleep(_SCHED_WRITE_GAP)
    _log_control("quick_action", {"action": action, "slot_start": cs, "slot_end": ce}, True, label)
    log.warning(label)

    end_epoch = time.time() + 3600
    _qa_save_state({
        "action":       action,
        "slot_pair":    [s_hr, e_hr],
        "free_slot":    free_slot,
        "slot_start":   cs,
        "end_epoch":    end_epoch,
        "restore_regs": restore_regs,
    })
    return cs, ce, end_epoch


def _quick_action_revert(state: dict = None, trigger: str = "auto"):
    """Restore inverter to pre-action state. Best-effort: each write is individually
    retried via _hr_write, and a write failure is logged but does not abort the rest.

    state:   dict from _qa_load_state() with a 'restore_regs' list, or None.
    trigger: 'auto' (timer expiry), 'manual' (user pressed stop), 'startup' (boot recovery).
    """
    try:
        slave, profile, _model = _detect_inverter()
        if profile not in _SCHED_PROFILES:
            _qa_clear_state()
            return

        if state is not None and "restore_regs" in state:
            restore_list = [(int(r), v) for r, v in state["restore_regs"]]
            src = "state-file"
        elif _quick_action_snapshot:
            def _sv(reg, fallback=0):
                return _quick_action_snapshot.get(reg, fallback)
            restore_list = [
                (_CHARGE_SLOT_HR[0][0],        _sv(_CHARGE_SLOT_HR[0][0])),
                (_CHARGE_SLOT_HR[0][1],        _sv(_CHARGE_SLOT_HR[0][1])),
                (_DISCHARGE_SLOT_HR[0][0],     _sv(_DISCHARGE_SLOT_HR[0][0])),
                (_DISCHARGE_SLOT_HR[0][1],     _sv(_DISCHARGE_SLOT_HR[0][1])),
                (_HR["ENABLE_CHARGE"],         _sv(_HR["ENABLE_CHARGE"])),
                (_HR["ENABLE_CHARGE_TARGET"],  _sv(_HR["ENABLE_CHARGE_TARGET"])),
                (_HR["BATTERY_POWER_MODE"],    _sv(_HR["BATTERY_POWER_MODE"], 1)),
                (_HR["BATTERY_SOC_RESERVE"],   _sv(_HR["BATTERY_SOC_RESERVE"], 4)),
                (_HR["ENABLE_DISCHARGE"],      _sv(_HR["ENABLE_DISCHARGE"], 1)),
            ]
            src = "in-memory"
        else:
            reserve = max(4, min(100, SCHEDULER_BASELINE_SOC_RESERVE))
            restore_list = [
                (_CHARGE_SLOT_HR[0][0],       0),
                (_CHARGE_SLOT_HR[0][1],       0),
                (_DISCHARGE_SLOT_HR[0][0],    0),
                (_DISCHARGE_SLOT_HR[0][1],    0),
                (_HR["ENABLE_CHARGE"],         0),
                (_HR["ENABLE_CHARGE_TARGET"],  0),
                (_HR["BATTERY_POWER_MODE"],    1),
                (_HR["BATTERY_SOC_RESERVE"], reserve),
                (_HR["ENABLE_DISCHARGE"],      1),
            ]
            src = "safe-baseline"

        ok_count = fail_count = verify_fail_count = 0
        for reg, val in restore_list:
            try:
                _hr_write(slave, reg, val)
                time.sleep(_SCHED_WRITE_GAP)
                ok_count += 1
                # Read back to confirm the value actually landed (catches silent cloud overrides)
                try:
                    readback = _hr_read_live(slave, reg, 1, timeout=3.0)
                    if readback[0] != val:
                        verify_fail_count += 1
                        log.warning("Quick action revert: HR%d verify failed "
                                    "(wrote %d, read back %d -- possible cloud sync conflict)",
                                    reg, val, readback[0])
                except Exception as vexc:
                    log.warning("Quick action revert: HR%d verify read failed (%s)", reg, vexc)
            except Exception as exc:
                fail_count += 1
                log.warning("Quick action revert: HR%d write failed (%s)", reg, exc)

        if fail_count == 0 and verify_fail_count == 0:
            msg = (f"Quick action reverted and verified "
                   f"({ok_count} regs, src={src}, trigger={trigger})")
        elif fail_count == 0:
            msg = (f"Quick action revert: writes ok but {verify_fail_count} register(s) did not hold "
                   f"-- check GivEnergy app is not overriding local control "
                   f"({ok_count} written, src={src}, trigger={trigger})")
        else:
            msg = (f"Quick action revert partial "
                   f"({ok_count} ok, {fail_count} failed, {verify_fail_count} verify-fail, "
                   f"src={src}, trigger={trigger})")
        log.warning(msg)
        _log_control("quick_action",
                     {"action": "revert", "trigger": trigger, "src": src},
                     fail_count == 0 and verify_fail_count == 0, msg)
    except Exception as exc:
        msg = f"Quick action revert failed (trigger={trigger}): {exc}"
        log.warning(msg)
        _log_control("quick_action", {"action": "revert", "trigger": trigger}, False, msg)
    finally:
        _qa_clear_state()


def _maybe_quick_action_tick():
    """Called every poll cycle. Reverts any quick action whose 1-hour window has expired."""
    global _quick_charge_until, _quick_discharge_until
    now = time.time()
    if _quick_charge_until > 0 and now >= _quick_charge_until:
        log.warning("Quick charge: 1-hour window expired - reverting")
        _quick_charge_until = 0.0
        state = _qa_load_state()
        threading.Thread(target=_quick_action_revert,
                         args=(state, "auto"), daemon=True).start()
    elif _quick_discharge_until > 0 and now >= _quick_discharge_until:
        log.warning("Quick discharge: 1-hour window expired - reverting")
        _quick_discharge_until = 0.0
        state = _qa_load_state()
        threading.Thread(target=_quick_action_revert,
                         args=(state, "auto"), daemon=True).start()


def _qa_startup_recovery():
    """Check for a persisted quick-action state left over from a previous process.
    Called as a background thread at startup. Waits for inverter detection first so
    the recovery write doesn't race with the listen socket opening."""
    global _quick_charge_until, _quick_discharge_until
    state = _qa_load_state()
    if state is None:
        return
    # Wait up to 30 s for the inverter to be detected on the listen socket.
    for _ in range(60):
        if _inverter_profile and _inverter_profile != "unknown":
            break
        time.sleep(0.5)
    else:
        log.warning("Quick action startup recovery: inverter not detected in 30 s - skipped")
        return

    now        = time.time()
    end_epoch  = state.get("end_epoch", 0)
    action     = state.get("action", "unknown")
    if now >= end_epoch:
        log.warning("Quick action startup recovery: window expired (action=%s) - running housekeeping", action)
        _quick_action_revert(state, trigger="startup")
    else:
        remaining = int(end_epoch - now)
        log.warning("Quick action startup recovery: re-arming %s timer (%d s remaining)", action, remaining)
        if action == "charge":
            _quick_charge_until    = end_epoch
            _quick_discharge_until = 0.0
        elif action == "discharge":
            _quick_discharge_until = end_epoch
            _quick_charge_until    = 0.0


def _sched_apply(desired: dict) -> None:
    """Apply a desired state EXACTLY like a manual control button — _hr_write to the
    detected slave (0x32 on this Gen2) with the listen loop left OPEN, from this (scheduler)
    thread, concurrently with the listen loop. Confirmed on the Pi: that combination writes
    reliably; writing to 0x11 or with the listen socket closed returns 'dongle busy'.
    Only registers whose value differs from what we last wrote are sent (DELTA) — usually
    1–4 writes per block change. On failure _sched_applied_sig is left unchanged so the 15s
    loop retries (writes are idempotent absolute sets, and the delta means a retry only
    re-sends what hasn't landed yet)."""
    global _sched_applied_sig, _sched_last_status, _sched_limit_provisional
    try:
        # Straight after a restart the battery capacity isn't read yet, so a C-rate
        # limit falls back to the old 0-50 scale - a "17% power" charge ran at the
        # full 2.9 kW on a 19 kWh bank (3 Dec 2026). Note it; the loop re-applies
        # once the capacity is known and the delta re-sends just the limit.
        _sched_limit_provisional = (desired.get("mode") in ("charge", "export")
                                    and not _limit_uses_ac_pair(_inverter_profile)
                                    and _limit_capacity_wh() is None)
        slave, writes, summary = _sched_compute_writes(desired)
        axle = desired.get("axle")
        if axle:      # True while the event runs, a "Getting ready ..." label before it
            summary = (axle if isinstance(axle, str) else "Axle event") + ": " + summary
    except Exception as exc:
        _sched_last_status = f"error: {exc}"
        log.warning("Scheduler apply failed (will retry): %s", exc)
        return
    pending = [(r, v) for r, v in writes if _sched_applied_regs.get(r) != v]   # delta
    if not pending:
        _sched_expected_regs.clear()
        _sched_expected_regs.update(writes)
        _sched_applied_sig = json.dumps(desired, sort_keys=True)
        return                                        # already in the wanted state

    _sched_last_status = "applying"
    ok = True
    try:
        for i, (reg, val) in enumerate(pending):
            if i:
                time.sleep(_SCHED_WRITE_GAP)
            _hr_write(slave, reg, val)                # default 7 attempts — IDENTICAL to the
                                                      # manual controls, which write reliably;
                                                      # the dongle-busy is intermittent so the
                                                      # wider retry window catches a free moment
            _sched_applied_regs[reg] = val            # remember what we wrote (delta state)
    except Exception as exc:
        ok = False
        _sched_last_status = "busy — will retry"
        log.warning("Scheduler apply failed (will retry): %s", exc)

    if ok:
        _sched_expected_regs.clear()
        _sched_expected_regs.update(writes)
        _sched_applied_sig = json.dumps(desired, sort_keys=True)
        _sched_last_status = summary
        _log_control("scheduler", desired, True, "Scheduler: " + summary)
        log.info("Scheduler applied: %s", summary)

def _group_regs(reg_keys, gap=5):
    """Group register numbers into contiguous read ranges, merging gaps <= gap registers.
    Returns [(base, count), ...] — minimises the number of _hr_read calls."""
    if not reg_keys:
        return []
    keys = sorted(reg_keys)
    ranges, start, end = [], keys[0], keys[0]
    for k in keys[1:]:
        if k <= end + gap:
            end = k
        else:
            ranges.append((start, end - start + 1))
            start = end = k
    ranges.append((start, end - start + 1))
    return ranges


def _sched_drift_check():
    """Read back registers the scheduler last wrote and re-apply if any have drifted.
    Runs every 5 minutes so external changes (GE app, HA, cloud portal, inverter reset)
    are corrected within that window rather than waiting for the next block boundary."""
    global _sched_applied_sig
    if not SCHEDULER_ENABLED or not _sched_expected_regs or _sched_applied_sig is None:
        return
    # Only the current block's registers: checking everything ever written flagged
    # registers this block doesn't set (HR 116 during an export, which the AC3.0
    # changes itself) and "re-applied" every 5 minutes without fixing anything.
    snap = dict(_sched_expected_regs)   # thread-safe snapshot
    slave = _inverter_slave if _inverter_slave else 0x11
    drifted = []
    try:
        ranges = _group_regs(snap.keys())
        if _active_mode == "listen":
            # The dongle is effectively single-client: a second connection opened
            # while the live feed holds it timed out on about half the checks
            # (3-4 Dec 2026). Ask the listen loop to read on its own socket.
            got = _listen_socket_read(ranges)
        else:
            got = {}
            for base, count in ranges:
                for i, v in enumerate(_hr_read(slave, base, count, timeout=3.0)):
                    got[base + i] = v
        for reg, want in snap.items():
            if reg in got and got[reg] != want:
                drifted.append((reg, want, got[reg]))
    except Exception as exc:
        log.warning("Scheduler drift check read failed: %s", exc)
        return
    if drifted:
        detail = ", ".join(f"HR{r}={a}(exp {e})" for r, e, a in drifted)
        log.warning("Scheduler: state drift detected — re-applying (%s)", detail)
        _log_event("info", "Scheduler: state drift detected — re-applying")
        # Record what the inverter really holds, or the delta write would think
        # these were already written and skip them (the drift was never fixed).
        for reg, _exp, actual in drifted:
            _sched_applied_regs[reg] = actual
        _sched_applied_sig = None   # force re-apply on next 15 s tick
    else:
        log.debug("Scheduler drift check: %d register(s) match", len(snap))


def _sched_drift_loop():
    """Every 5 minutes verify the scheduler's last-written registers still match the inverter."""
    time.sleep(60)   # let startup and first apply settle
    while True:
        try:
            _sched_drift_check()
        except Exception as exc:
            log.error("Scheduler drift loop: %s", exc)
        time.sleep(300)


def _scheduler_loop():
    """Evaluate the active block every 15s and, on a change (or at startup so a reboot
    self-corrects within one block), apply it via _sched_apply — in THIS thread, so the
    writes run concurrently with the listen loop (the pattern that works on the Gen2).
    Master-off triggers a one-shot cleanup, then hands the inverter back."""
    global _sched_was_enabled, _sched_applied_sig
    while True:
        try:
            want = None
            if SCHEDULER_ENABLED:
                now = time.localtime()
                block_min = ((now.tm_hour * 60 + now.tm_min) // 30) * 30
                rules = _sched_load_rules()
                want = _sched_desired_state(rules, now.tm_wday, block_min)
                if AXLE_ENABLED:
                    try:
                        cap = _limit_capacity_wh()
                        over = _axle_plan(want, _axle_event, time.time(), _last_soc,
                                          rules, cap / 1000.0 if cap else None)
                        if over:
                            want = over
                    except Exception as exc:
                        log.error("Axle planner: %s", exc)
                if time.time() < _sched_hold_until:
                    want = {"mode": "hold"}           # a timed hold asked for by voice
                if _sched_limit_provisional and _limit_capacity_wh() is not None:
                    log.info("Scheduler: battery capacity now known - re-applying the power limit")
                    _sched_applied_sig = None
                _sched_was_enabled = True
            elif _sched_was_enabled:
                # Master just switched off: apply cleanup once, then hand off (want=None).
                if _sched_applied_sig == _CLEANUP_SIG:
                    _sched_was_enabled = False
                    _sched_applied_sig = None         # re-enabling later re-applies fresh
                else:
                    want = _CLEANUP_DESIRED
            # Only apply once the inverter is detected ON THE LISTEN SOCKET. Calling into
            # _detect_inverter before that triggers a fresh-socket probe that collides with
            # the live listen stream, fails, and caches an 'unknown' result permanently.
            if (want is not None
                    and json.dumps(want, sort_keys=True) != _sched_applied_sig
                    and _inverter_profile in _SCHED_PROFILES):
                _sched_apply(want)
        except Exception as exc:
            log.error("Scheduler loop: %s", exc)
        time.sleep(15)


# ── Flask app ──────────────────────────────────────────────────────────────────
# Passing instance_path explicitly stops Flask from calling its auto-discovery
# (auto_find_instance_path → pkgutil.get_loader), which an older Flask removed-
# API path would crash on under Python 3.14. Belt-and-braces alongside the
# flask>=3.1.3 pin in the installers.
app = Flask(__name__,
            static_folder=str(Path(__file__).parent),
            instance_path=str(Path(__file__).parent))

@app.route("/api/data")
def api_data():
    with _lock:
        if not _cached:
            return jsonify({"ok": False, "error": _error or "Starting up..."}), 503
        data = dict(_cached)
    # Scheduler on/off is a status flag (not a control), so it rides on the
    # unauthenticated live feed to drive the header indicator.
    data["scheduler_active"]      = SCHEDULER_ENABLED
    data["scheduler_status"]      = _sched_last_status
    data["scheduler_task_active"] = _sched_task_active()
    if AXLE_ENABLED:
        # Not "_ev": assigning that name here would make the EV charger's
        # _ev local to this whole function and break the EV block below.
        _axle_ev = _axle_event
        data["axle"] = {"status": _axle_status,
                        "event": None if not _axle_ev else {
                            "start": int(_axle_ev["start"]), "end": int(_axle_ev["end"]),
                            "type": _axle_ev["type"], "opted_out": _axle_ev["opted_out"]}}
    # Quick-action state (unauthenticated — just display flags and countdown)
    _now = time.time()
    _qc  = _quick_charge_until    > _now
    _qd  = _quick_discharge_until > _now
    data["quick_actions_enabled"]      = QUICK_ACTIONS_ENABLED
    data["quick_charge_active"]        = _qc
    data["quick_discharge_active"]     = _qd
    data["quick_charge_remaining"]     = max(0, int(_quick_charge_until    - _now)) if _qc else 0
    data["quick_discharge_remaining"]  = max(0, int(_quick_discharge_until - _now)) if _qd else 0
    # Inverter profile — needed by the frontend to hide quick-action bar on unsupported profiles
    data["inverter_profile"] = _inverter_profile or ""
    # Running backend version — drives the footer so it can never lag the deployed code.
    data["app_version"] = APP_VERSION
    data["solar_forecast_configured"] = _sf_configured()
    # EcoFlow plug-in solar. solar_w / home_w stay RAW (the inverter's own
    # figures); the frontend adds plugin_w on for display so the two can also be
    # shown broken out. One source of truth, corrected in one place.
    if ECOFLOW_ENABLED:
        data["ecoflow"]        = _ef_snapshot()
        data["plugin_w"]       = data["ecoflow"]["power_w"]
        data["plugin_today"]   = round(_plugin_kwh_today(), 2)
    data["ecoflow_enabled"] = ECOFLOW_ENABLED
    # EV charger and heat pump (#62): parts of home_w, never added to it.
    data["ev_enabled"], data["heat_pump_enabled"] = EV_ENABLED, HP_ENABLED
    data["home_excludes_loads"] = HOME_EXCLUDES_LOADS
    if EV_ENABLED:
        data["ev"] = _ev.snapshot(True, _load_kwh_for_day("ev_w", _today_str()))
        data["ev_w"] = data["ev"]["power_w"]
    if HP_ENABLED:
        data["heat_pump"] = _hp.snapshot(True, _load_kwh_for_day("hp_w", _today_str()))
        data["hp_w"] = data["heat_pump"]["power_w"]
    # Battery bank capacity for the home-screen battery line. Cached, so this
    # costs nothing per request.
    data["battery_capacity_kwh"] = _battery_capacity_kwh()
    data["battery_capacity_ah"]  = _battery_capacity_ah()
    # Lets the frontend skip the password modal for control panels when the
    # local-only convenience mode is on.
    data["require_auth"] = REQUIRE_AUTH
    return jsonify(data)

@app.route("/api/control", methods=["GET"])
def get_control():
    if not _action_authorised():
        return jsonify({"ok": False, "error": "Unauthorised"}), 401
    try:
        state = _read_control_state()
        log.info("Control: GET completed, profile=%s model=%s",
                 state.get("profile", "?"), state.get("model", "?"))
        resp = make_response(jsonify(state))
        resp.headers["Cache-Control"] = "no-store"
        return resp
    except Exception as exc:
        log.warning("Control state read failed: %s", exc)
        return jsonify({"ok": False, "error": str(exc)}), 500

@app.route("/api/control", methods=["POST"])
def post_control():
    if not _action_authorised():
        return jsonify({"ok": False, "error": "Unauthorised"}), 401
    data    = (request.get_json(silent=True) or {})
    command = data.get("command", "")
    params  = data.get("params", {})
    if not isinstance(params, dict):
        return jsonify({"ok": False, "error": "params must be an object"}), 400
    return jsonify(_execute_control(command, params))

# ── Scheduler API (app-held 48-block engine — see BACKLOG.md) ─────────────────
# Step 1: storage + CRUD only. The block-execution thread arrives in step 2.

_SCHED_ACTIONS = ("charge", "hold", "export")

def _snap_hhmm(s: str) -> str:
    """Validate 'HH:MM' and snap to the 30-minute grid (00 or 30)."""
    h, m = str(s).split(":")
    h, m = int(h), int(m)
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError(f"Invalid time: {s}")
    m = 0 if m < 30 else 30
    return f"{h:02d}:{m:02d}"

def _rule_row(r) -> dict:
    return {
        "id":         r["id"],
        "enabled":    bool(r["enabled"]),
        "action":     r["action"],
        "start":      r["start_hhmm"],
        "end":        r["end_hhmm"],
        "days_mask":  r["days_mask"],
        "target_soc": r["target_soc"],
        "power_pct":  r["power_pct"],
        "predictive": bool(r["predictive"]),
    }

def _validate_rule(data: dict) -> dict:
    """Validate/normalise an incoming rule. Returns clean field dict or raises."""
    action = str(data.get("action", "")).lower()
    if action not in _SCHED_ACTIONS:
        raise ValueError(f"Unknown action '{action}' (charge|hold|export)")
    start = _snap_hhmm(data.get("start", ""))
    end   = _snap_hhmm(data.get("end", ""))
    if start == end:
        raise ValueError("The schedule runs in 30-minute blocks — the end must be at "
                         "least one block after the start (e.g. 12:30–13:00).")
    days_mask = int(data.get("days_mask", 127))
    if not 1 <= days_mask <= 127:
        raise ValueError("days_mask must select at least one day (1–127)")
    target_soc = None
    if action == "charge":
        target_soc = max(4, min(100, int(data.get("target_soc", 100))))
    elif action == "export":
        target_soc = max(4, min(100, int(data.get("target_soc", 4))))
    power_pct  = max(0, min(50, int(data.get("power_pct", 50))))
    predictive = bool(data.get("predictive", False)) and action == "charge"
    return {"action": action, "start": start, "end": end,
            "days_mask": days_mask, "target_soc": target_soc,
            "power_pct": power_pct, "predictive": predictive}

@app.route("/api/schedules", methods=["GET"])
def get_schedules():
    if not _action_authorised():
        return jsonify({"ok": False, "error": "Unauthorised"}), 401
    with _db() as conn:
        rows = [_rule_row(r) for r in conn.execute(
            "SELECT * FROM schedules ORDER BY start_hhmm, id")]
    return jsonify({
        "ok":                     True,
        "master_enabled":         SCHEDULER_ENABLED,
        "baseline":               SCHEDULER_BASELINE,
        "baseline_soc_reserve":   SCHEDULER_BASELINE_SOC_RESERVE,
        "power_units":            POWER_UNITS,
        "max_charge_w":           MAX_CHARGE_W,
        "max_discharge_w":        MAX_DISCHARGE_W,
        "rules":                  rows,
    })

@app.route("/api/schedules", methods=["POST"])
def save_schedule():
    """Create (no id) or update (id present) a single rule."""
    if not _action_authorised():
        return jsonify({"ok": False, "error": "Unauthorised"}), 401
    data = (request.get_json(silent=True) or {})
    try:
        clean = _validate_rule(data)
    except (ValueError, KeyError, TypeError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    enabled = 1 if data.get("enabled", True) else 0
    rid = data.get("id")
    with _db() as conn:
        if rid:
            conn.execute(
                "UPDATE schedules SET enabled=?, action=?, start_hhmm=?, end_hhmm=?, "
                "days_mask=?, target_soc=?, power_pct=?, predictive=? WHERE id=?",
                (enabled, clean["action"], clean["start"], clean["end"],
                 clean["days_mask"], clean["target_soc"], clean["power_pct"],
                 int(clean["predictive"]), int(rid)))
        else:
            cur = conn.execute(
                "INSERT INTO schedules (enabled, action, start_hhmm, end_hhmm, "
                "days_mask, target_soc, power_pct, predictive, created) VALUES (?,?,?,?,?,?,?,?,?)",
                (enabled, clean["action"], clean["start"], clean["end"],
                 clean["days_mask"], clean["target_soc"], clean["power_pct"],
                 int(clean["predictive"]), int(time.time())))
            rid = cur.lastrowid
        conn.commit()
    return jsonify({"ok": True, "id": rid})

@app.route("/api/schedules/<int:rid>", methods=["DELETE"])
def delete_schedule(rid):
    if not _action_authorised():
        return jsonify({"ok": False, "error": "Unauthorised"}), 401
    with _db() as conn:
        conn.execute("DELETE FROM schedules WHERE id=?", (rid,))
        conn.commit()
    return jsonify({"ok": True})

# -- Schedule profiles (v3.6) ------------------------------------------------------
# A profile is a named copy of the whole schedule: every rule plus the baseline mode
# and reserve. The master on/off switch is not part of a profile, so switching never
# turns the scheduler on or off. Profiles live in a JSON file beside the database.
_PROFILES_PATH = _DATA_DIR / "schedule_profiles.json"
_PROFILE_UNDO_PATH = _DATA_DIR / "schedule_profile_undo.json"
_PROFILE_MAX = 8
_PROFILE_NAME_MAX = 30
_profile_lock = threading.Lock()
_PROFILE_RULE_KEYS = ("enabled", "action", "start", "end", "days_mask",
                      "target_soc", "power_pct", "predictive")


class _ProfileError(Exception):
    pass


def _profiles_load() -> dict:
    try:
        d = json.loads(_PROFILES_PATH.read_text(encoding="utf-8"))
        if isinstance(d, dict) and isinstance(d.get("profiles"), dict):
            return d
    except (OSError, ValueError):
        pass
    return {"profiles": {}, "last_applied": None}


def _profiles_save(d: dict) -> None:
    tmp = _PROFILES_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1), encoding="utf-8")
    os.replace(tmp, _PROFILES_PATH)


def _profile_clean_name(name) -> str:
    name = " ".join(str(name or "").split())
    if not name:
        raise _ProfileError("Give the profile a name")
    if len(name) > _PROFILE_NAME_MAX:
        raise _ProfileError(f"Keep the name to {_PROFILE_NAME_MAX} characters")
    return name


def _profile_find(profiles: dict, name: str):
    """The stored key for `name`, matched without regard to case."""
    low = name.lower()
    return next((k for k in profiles if k.lower() == low), None)


def _profile_current() -> dict:
    """The live schedule in profile form."""
    rules = [{k: r[k] for k in _PROFILE_RULE_KEYS} for r in _mcp_all_rules()]
    return {"rules": rules,
            "settings": {"baseline": SCHEDULER_BASELINE,
                         "baseline_soc_reserve": SCHEDULER_BASELINE_SOC_RESERVE}}


def _profile_sig(prof: dict) -> tuple:
    rules = sorted(tuple(r.get(k) for k in _PROFILE_RULE_KEYS) for r in prof.get("rules", []))
    s = prof.get("settings", {})
    return (tuple(rules), s.get("baseline"), s.get("baseline_soc_reserve"))


def _profile_matching(profiles: dict, current: dict):
    sig = _profile_sig(current)
    return next((k for k, v in profiles.items() if _profile_sig(v) == sig), None)


def _profile_summary(name: str, prof: dict) -> dict:
    s = prof.get("settings", {})
    return {"name": name, "saved": prof.get("saved"), "rules": len(prof.get("rules", [])),
            "baseline": s.get("baseline"), "baseline_soc_reserve": s.get("baseline_soc_reserve"),
            "rule_list": prof.get("rules", [])}


def _profiles_state() -> dict:
    d = _profiles_load()
    profs = d["profiles"]
    try:
        undo = json.loads(_PROFILE_UNDO_PATH.read_text(encoding="utf-8"))
        undo = {"saved": undo.get("saved"), "to": undo.get("to")}
    except (OSError, ValueError):
        undo = None
    return {"profiles": [_profile_summary(k, v) for k, v in profs.items()],
            "current": _profile_matching(profs, _profile_current()),
            "last_applied": d.get("last_applied") if d.get("last_applied") in profs else None,
            "undo": undo}


def _profile_save_current(name, overwrite: bool = False) -> str:
    name = _profile_clean_name(name)
    with _profile_lock:
        d = _profiles_load()
        key = _profile_find(d["profiles"], name)
        if key and not overwrite:
            raise _ProfileError(f"There is already a profile called '{key}'")
        if not key and len(d["profiles"]) >= _PROFILE_MAX:
            raise _ProfileError(f"There can be at most {_PROFILE_MAX} profiles")
        if key:
            del d["profiles"][key]
        d["profiles"][name] = dict(_profile_current(), saved=time.time())
        d["last_applied"] = name
        _profiles_save(d)
    _log_event("info", f"Schedule profile '{name}' saved from the current schedule")
    return name


def _profile_write_schedule(rules: list, settings: dict) -> None:
    """Replace every rule and the baseline settings in one go."""
    with _db() as conn:                      # one transaction: never half a schedule
        conn.execute("DELETE FROM schedules")
        for r in rules:
            _mcp_insert(conn, r)
        conn.commit()
    _sched_set_config({k: settings[k] for k in ("baseline", "baseline_soc_reserve")
                       if k in settings})


def _profile_apply(name) -> str:
    with _profile_lock:
        d = _profiles_load()
        key = _profile_find(d["profiles"], _profile_clean_name(name))
        if not key:
            raise _ProfileError(f"There is no profile called '{name}'")
        prof = d["profiles"][key]
        before = _profile_current()
        undo = dict(before, saved=time.time(), to=key,
                    was=_profile_matching(d["profiles"], before))
        _PROFILE_UNDO_PATH.write_text(json.dumps(undo), encoding="utf-8")
        _profile_write_schedule(prof.get("rules", []), prof.get("settings", {}))
        d["last_applied"] = key
        _profiles_save(d)
    n = len(prof.get("rules", []))
    _log_event("info", f"Schedule switched to profile '{key}' ({n} rule{'s' if n != 1 else ''})")
    return key


def _profile_undo() -> str:
    with _profile_lock:
        try:
            snap = json.loads(_PROFILE_UNDO_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise _ProfileError("There is no profile switch to undo")
        _profile_write_schedule(snap.get("rules", []), snap.get("settings", {}))
        d = _profiles_load()
        d["last_applied"] = snap.get("was")
        _profiles_save(d)
        _PROFILE_UNDO_PATH.unlink(missing_ok=True)
    back = f"profile '{snap['was']}'" if snap.get("was") else "the previous schedule"
    _log_event("info", f"Undid the switch to profile '{snap.get('to')}', back to {back}")
    return back


def _profile_delete(name) -> str:
    with _profile_lock:
        d = _profiles_load()
        key = _profile_find(d["profiles"], _profile_clean_name(name))
        if not key:
            raise _ProfileError(f"There is no profile called '{name}'")
        del d["profiles"][key]
        if d.get("last_applied") == key:
            d["last_applied"] = None
        _profiles_save(d)
    _log_event("info", f"Schedule profile '{key}' deleted")
    return key


def _profile_route(fn):
    if not _action_authorised():
        return jsonify({"ok": False, "error": "Unauthorised"}), 401
    try:
        msg = fn(request.get_json(silent=True) or {})
    except _ProfileError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify(dict(_profiles_state(), ok=True, message=msg))


@app.route("/api/schedules/profiles", methods=["GET"])
def get_schedule_profiles():
    if not _action_authorised():
        return jsonify({"ok": False, "error": "Unauthorised"}), 401
    return jsonify(dict(_profiles_state(), ok=True))


@app.route("/api/schedules/profiles", methods=["POST"])
def save_schedule_profile():
    return _profile_route(lambda b: _profile_save_current(b.get("name"), bool(b.get("overwrite"))))


@app.route("/api/schedules/profiles/apply", methods=["POST"])
def apply_schedule_profile():
    return _profile_route(lambda b: _profile_apply(b.get("name")))


@app.route("/api/schedules/profiles/undo", methods=["POST"])
def undo_schedule_profile():
    return _profile_route(lambda b: _profile_undo())


@app.route("/api/schedules/profiles/delete", methods=["POST"])
def delete_schedule_profile():
    return _profile_route(lambda b: _profile_delete(b.get("name")))


@app.route("/api/schedules/config", methods=["POST"])
def save_schedule_config():
    """Set the master on/off switch, baseline mode, and baseline SOC reserve."""
    if not _action_authorised():
        return jsonify({"ok": False, "error": "Unauthorised"}), 401
    _sched_set_config(request.get_json(silent=True) or {})
    return jsonify({"ok":                   True,
                    "master_enabled":        SCHEDULER_ENABLED,
                    "baseline":              SCHEDULER_BASELINE,
                    "baseline_soc_reserve":  SCHEDULER_BASELINE_SOC_RESERVE})


def _sched_set_config(data: dict) -> None:
    """Apply and persist scheduler settings. Shared by the page and Alexa."""
    global SCHEDULER_ENABLED, SCHEDULER_BASELINE, SCHEDULER_BASELINE_SOC_RESERVE
    cfg  = configparser.ConfigParser(inline_comment_prefixes=(";", "#"))
    cfg.read(_CONFIG_PATH)
    if not cfg.has_section("scheduler"):
        cfg.add_section("scheduler")
    if "master_enabled" in data:
        SCHEDULER_ENABLED = bool(data["master_enabled"])
        cfg.set("scheduler", "enabled", "yes" if SCHEDULER_ENABLED else "no")
    if "baseline" in data:
        base = str(data["baseline"]).lower()
        if base in _SCHED_BASELINES:
            SCHEDULER_BASELINE = base
            cfg.set("scheduler", "baseline", base)
    if "baseline_soc_reserve" in data:
        val = max(4, min(100, int(data["baseline_soc_reserve"])))
        SCHEDULER_BASELINE_SOC_RESERVE = val
        cfg.set("scheduler", "baseline_soc_reserve", str(val))
    with open(_CONFIG_PATH, "w") as f:
        cfg.write(f)


@app.route("/api/quick_action", methods=["POST"])
def quick_action_endpoint():
    """Start or cancel a 1-hour quick charge / discharge action."""
    if not _action_authorised():
        return jsonify({"ok": False, "error": "Unauthorised"}), 401
    if not QUICK_ACTIONS_ENABLED:
        return jsonify({"ok": False, "error": "Quick actions are not enabled in settings"})

    data   = (request.get_json(silent=True) or {})
    action = data.get("action", "")          # "charge" or "discharge"
    start  = bool(data.get("start", True))

    if action not in ("charge", "discharge"):
        return jsonify({"ok": False, "error": "action must be 'charge' or 'discharge'"})
    return jsonify(_quick_action_apply(action, start))


def _quick_action_apply(action: str, start: bool) -> dict:
    """Start or cancel a quick action. Shared by the button and Alexa."""
    global _quick_charge_until, _quick_discharge_until
    if not start:
        # Manual cancel: load persisted state so revert only touches registers
        # the action set. Slot time regs are cleared first so the firmware stops
        # the export/charge immediately (firmware will not stop early on its own).
        state = _qa_load_state()
        if action == "charge":
            _quick_charge_until = 0.0
        else:
            _quick_discharge_until = 0.0
        threading.Thread(target=_quick_action_revert,
                         args=(state, "manual"), daemon=True).start()
        return {"ok": True, "message": f"Quick {action} cancelled"}

    # Start
    try:
        cs, ce, end_epoch = _quick_action_do(action)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}

    if action == "charge":
        _quick_charge_until    = end_epoch
        _quick_discharge_until = 0.0
    else:
        _quick_discharge_until = end_epoch
        _quick_charge_until    = 0.0

    return {"ok": True, "message": f"Quick {action} started (slot {cs:04d}-{ce:04d})"}


@app.route("/api/logs")
def get_logs():
    if not _action_authorised():
        return jsonify({"ok": False, "error": "Unauthorised"}), 401
    limit = min(500, max(1, int(request.args.get("limit", 100))))
    return jsonify(_log_rows(limit))


def _log_rows(limit: int) -> list:
    """Newest-first control commands and events, merged (Logs view and MCP)."""
    out = []
    with _db() as conn:
        for r in conn.execute(
                "SELECT ts, command, params, success, message FROM control_log "
                "ORDER BY ts DESC LIMIT ?", (limit,)):
            out.append({
                "ts":      r["ts"],
                "type":    "command",
                "kind":    "command" if r["success"] else "error",
                "message": r["message"] or r["command"],
            })
        for r in conn.execute(
                "SELECT ts, kind, message FROM event_log "
                "ORDER BY ts DESC LIMIT ?", (limit,)):
            out.append({
                "ts":      r["ts"],
                "type":    "event",
                "kind":    r["kind"],
                "message": r["message"],
            })
    out.sort(key=lambda x: x["ts"], reverse=True)
    return out[:limit]

@app.route("/api/colours")
def get_colours():
    return jsonify(CHART_COLORS)


# ── Battery BMS detail (on-demand, not polled or stored) ──────────────────────

def _signed10(raw: int):
    """Decode a raw uint16 BMS temperature register (0.1 °C, signed).
    Returns None for the empty-slot sentinel (≤ −270 °C)."""
    val = (raw - 65536) if raw > 32767 else raw
    t   = val / 10.0
    return None if t <= -270 else round(t, 1)

def _read_battery_module(s: socket.socket, slave: int) -> "dict | None":
    """Request IR(60, 60) from one LV battery module and decode the response.
    CRC handling (the fix for Gen3 — confirmed against givenergy_modbus v2.0.4, which
    reads every device with one slave-inclusive CRC): try the **slave-inclusive LSB-first**
    CRC first — Gen3 strictly validates CRC and silently drops wrong-CRC frames, and Gen2
    accepts it too — then fall back to the legacy **MSB-first, no-slave** BMS CRC (the Gen2
    listen-poke convention) in case a module only answers that. Returns a decoded dict or
    None if the module responds to neither."""
    base, count = 60, 60
    serial  = b"AB1234G567"
    padding = b"\x00" * 7 + b"\x08"
    inner   = bytes([slave, 0x04]) + base.to_bytes(2, "big") + count.to_bytes(2, "big")
    crc_variants = (
        _crc16(inner),                  # slave-inclusive LSB-first (Gen3 + Gen2)
        _bms_crc16(0x04, base, count),  # legacy MSB-first, no slave (Gen2-only)
    )

    for crc in crc_variants:
        payload = serial + padding + inner + crc
        length  = len(payload) + 2
        frame   = b"\x59\x59\x00\x01" + length.to_bytes(2, "big") + b"\x01\x02" + payload
        s.sendall(frame)
        buf      = bytearray()
        deadline = time.time() + 3.0
        while time.time() < deadline:
            try:
                chunk = s.recv(4096)
            except socket.timeout:
                break
            if not chunk:
                break
            buf.extend(chunk)
            for f in _pop_data_frames(buf):
                if len(f) < 44 or f[7] != 0x02:
                    continue
                if f[26] != slave or f[27] != 0x04:
                    continue
                rx_base  = (f[38] << 8) | f[39]
                rx_count = (f[40] << 8) | f[41]
                if rx_base != base or rx_count != count:
                    continue
                if len(f) < 42 + count * 2:
                    continue

                def g(n: int) -> int:
                    o = 42 + n * 2
                    return (f[o] << 8) | f[o + 1]

                num_cells = g(37)                       # IR97
                if not 1 <= num_cells <= 24:
                    num_cells = 16
                cells_mv = [g(i) for i in range(num_cells)]

                # Temperatures: IR76-79 = offsets 16-19 (4 group readings)
                t_groups = [_signed10(g(16 + i)) for i in range(4)]
                t_groups = [t for t in t_groups if t is not None]

                soc = g(40)                             # IR100
                return {
                    "slave":       f"0x{slave:02X}",
                    "soc":         soc if 0 <= soc <= 100 else None,
                    "cells_mv":    cells_mv,
                    "t_groups":    t_groups,
                    "t_mosfet":    _signed10(g(21)),    # IR81 BMS PCB temp
                    "t_max":       _signed10(g(43)),    # IR103
                    "t_min":       _signed10(g(44)),    # IR104
                    "cycles":      g(36),               # IR96
                    "num_cells":   num_cells,
                    "bms_fw":      g(38),               # IR98
                    "warning":     g(34),               # IR94 warning bytes (0 = healthy)
                    "status_ok":   g(34) == 0,
                    # Capacity registers (uint32 pairs, high word first — only the
                    # remaining/design RATIO is consumed, so word order cannot skew it)
                    "cap_design":    (g(26) << 16) | g(27),   # IR86-87
                    "cap_remaining": (g(28) << 16) | g(29),   # IR88-89
                }
        # no decodable response with this CRC — try the next variant
    return None


# ── Capacity-weighted SOC fallback ─────────────────────────────────────────────
# When IR59 reads 0 with no good prior value (corrupt/blank reads from startup),
# estimate SOC from the LV battery modules' capacity registers instead:
# sum(cap_remaining) / sum(cap_design) × 100.  Only profiles with LV modules.
_BMS_SOC_PROFILES   = ("single_phase_2slot", "single_phase_ac_coupled",
                       "single_phase_extended")
_BMS_SOC_RETRY_SECS = 300.0   # opens a second socket (kicks the listen loop) — be sparing
_bms_soc_cache = {"ts": 0.0, "soc": None}


def _capacity_weighted_soc(modules) -> "int | None":
    """Capacity-weighted SOC % across decoded battery module dicts.
    Pure ratio math — modules with a missing or zero design capacity are skipped."""
    total_rem = total_des = 0
    for m in modules:
        rem, des = m.get("cap_remaining"), m.get("cap_design")
        if rem is None or not des:
            continue
        total_rem += rem
        total_des += des
    if total_des <= 0:
        return None
    return max(0, min(100, round(total_rem * 100 / total_des)))


def _bms_soc_fallback_value() -> "int | None":
    """Rate-limited capacity-weighted SOC estimate from the battery BMS.
    Returns the cached estimate between reads; None when unavailable.
    The BMS read opens a fresh socket, which briefly kicks the listen loop
    (recovers in ~5 s) — hence the long retry interval."""
    if _inverter_profile not in _BMS_SOC_PROFILES:
        return None
    now = time.time()
    if now - _bms_soc_cache["ts"] < _BMS_SOC_RETRY_SECS:
        return _bms_soc_cache["soc"]
    _bms_soc_cache["ts"] = now          # failures also wait out the full interval
    modules = []
    try:
        s = socket.create_connection((INVERTER_IP, INVERTER_PORT), timeout=5)
        s.settimeout(3)
        try:
            for i in range(max(1, NUM_BATTERIES)):
                m = _read_battery_module(s, 0x32 + i)
                if not m:
                    break
                modules.append(m)
        finally:
            s.close()
    except OSError as exc:
        log.warning("BMS SOC fallback read failed: %s", exc)
    est = _capacity_weighted_soc(modules)
    _bms_soc_cache["soc"] = est
    if est is not None:
        log.warning("SOC fallback: IR59 reads 0 — using BMS capacity estimate %d%%", est)
    return est


# ── Battery capacity detection ────────────────────────────────────────────────
# HR 55 (battery_capacity_ah) is the inverter's own figure for the whole bank.
# Confirmed on real hardware 21 Sep 2026 against a completely independent source:
# a 2-module bank reported HR55 = 372, and the two BMS modules reported
# cap_design = 18600 each. 18600 x 2 = 37200 = 372 x 100, which also pins
# cap_design's previously-unvalidated unit at 0.01 Ah.
#
# Why this is detected rather than typed in: capacity is a fact about the
# hardware, not a preference. Andi added a second battery and the hand-entered
# predictive-charge figure silently stayed at one module's worth, which makes
# _compute_predictive_target divide by half the real bank and set the overnight
# target too low. Exactly the kind of quiet under-charge that never gets noticed.
_BATT_NOMINAL_V = 51.2   # 16S LiFePO4 (16 x 3.2 V). All GivEnergy LV modules
                         # (2.6 / 5.2 / 8.2 / 9.5 kWh) use this pack layout.
_batt_cap_cache = {"ts": 0.0, "ah": None}
_BATT_CAP_TTL   = 86400  # capacity only changes when hardware does


def _cache_battery_capacity_ah(ah) -> None:
    """Record a capacity reading. Called from the inverter-facts loop and
    opportunistically from the control-state read, which already fetches
    HR 0-59 so that path costs no extra inverter traffic.

    The profile guard lives HERE rather than in the accessor so it is enforced
    once for every caller. AIO and three-phase units have a different battery
    architecture and HR 55 does not carry the same meaning there, so a value read
    from one must never reach the cache in the first place. Both callers run
    straight after _detect_inverter(), so the profile is known at this point."""
    if _inverter_profile not in _BMS_SOC_PROFILES:
        return
    try:
        ah = int(ah)
    except (TypeError, ValueError):
        return
    if 0 < ah <= 10000:          # sanity band; 0 or absurd means "not configured"
        _batt_cap_cache.update({"ts": time.time(), "ah": ah})


def _battery_capacity_ah() -> "int | None":
    """Cached bank capacity in Ah, or None if not yet known.

    Pure cache read -- deliberately does no I/O, because /api/data calls this on
    every poll. _inverter_facts_loop owns refreshing it.

    Stays None on three-phase units (not in _BMS_SOC_PROFILES), whose battery
    architecture differs. The All-in-One IS included (it shares the extended
    profile) and its HR 55 is a real capacity, but against a ~307 V HV stack
    rather than 51.2 V LV modules - see _battery_nominal_v().
    """
    return _batt_cap_cache["ah"]


def _battery_nominal_v() -> float:
    """Nominal battery voltage for the detected model (givenergy-modbus
    Model.system_battery_voltage). The All-in-One (DTC 0x80xx) runs a ~307 V HV
    stack; at 51.2 V its capacity read 6x too small, skewing the battery line,
    predictive charge targets and the power-limit conversion."""
    return 307.0 if _inverter_model == "All in One" else _BATT_NOMINAL_V


def _battery_capacity_kwh() -> "float | None":
    """Bank capacity in kWh, or None when it cannot be determined."""
    ah = _battery_capacity_ah()
    if not ah:
        return None
    return round(ah * _battery_nominal_v() / 1000.0, 1)


def _effective_battery_kwh() -> float:
    """Capacity used by predictive charge.

    The configured value is an OVERRIDE: 0 (the default) means 'follow the
    hardware'. A user who deliberately wants a conservative usable figure can
    still set one, but nobody has to remember to update it after adding a
    battery."""
    if PRED_BATTERY_KWH > 0:
        return PRED_BATTERY_KWH
    return _battery_capacity_kwh() or 0.0


def _report_capacity_mismatch(detected: float) -> None:
    """Say something when a hand-entered override disagrees with the hardware.

    Deliberately does NOT overwrite the user's setting -- it may be intentional.
    It just refuses to let a stale one stay invisible, because a figure left over
    from before a battery was added makes _compute_predictive_target divide by
    half the real bank and set the overnight target too low."""
    if PRED_BATTERY_KWH > 0 and abs(PRED_BATTERY_KWH - detected) / detected > 0.1:
        msg = (f"Battery capacity setting ({PRED_BATTERY_KWH:g} kWh) does not match the "
               f"detected {detected:g} kWh - predictive charge is using your setting. "
               f"Clear it in Settings to follow the hardware.")
        log.warning(msg)
        _log_event("info", msg)


# ── Inverter clock drift ──────────────────────────────────────────────────────
# HR 35-40 = year (offset from 2000), month, day, hour, minute, second. Same
# registers sync_time writes. Confirmed by reading real hardware 22 Sep 2026:
# [26, 9, 22, 11, 50, 26] decoded to 2026-09-22 11:50:26, 51 seconds behind the
# dashboard on a system that had been manually synced within the last few weeks.
#
# Correct above 30s: the scheduler works on a 30-minute grid, so a minute of
# drift delays a slot noticeably and several minutes can miss it entirely.
_CLOCK_CORRECT_SECS  = 30
_CLOCK_CHECK_SECS    = 6 * 3600   # a second socket in poll mode, so be sparing
_clock_cache = {"ts": 0.0, "drift": None, "inverter_time": None}


def _decode_inverter_clock(regs) -> "datetime | None":
    """Decode HR 35-40 into a datetime. Pure, so it is testable without hardware.

    Returns None rather than raising on nonsense: these registers read as zeros
    or garbage on some firmware before the clock has ever been set, and a wild
    value must never be mistaken for a real drift and 'corrected' against."""
    try:
        y, mo, d, h, mi, s = (int(v) for v in regs[:6])
    except (TypeError, ValueError, IndexError):
        return None
    if not (0 <= y <= 99):
        return None
    try:
        return datetime(2000 + y, mo, d, h, mi, s)
    except ValueError:          # month 0, day 31 in a 30-day month, etc.
        return None


def _clock_drift_from(regs) -> "float | None":
    """Seconds the inverter is ahead (+) or behind (-) the dashboard."""
    inv = _decode_inverter_clock(regs)
    if inv is None:
        return None
    return (inv - datetime.now()).total_seconds()


def _cache_clock_drift(regs) -> None:
    """Record a drift reading. Called from the control-state read, which already
    fetches HR 0-59, so that path costs no extra inverter traffic."""
    inv = _decode_inverter_clock(regs)
    if inv is None:
        return
    _clock_cache.update({"ts": time.time(),
                         "drift": (inv - datetime.now()).total_seconds(),
                         "inverter_time": inv.strftime("%Y-%m-%d %H:%M:%S")})


def _sync_inverter_clock(slave) -> None:
    """Write the dashboard's time into HR 35-40. Raises on failure."""
    now = datetime.now()
    for offset, value in enumerate((now.year - 2000, now.month, now.day,
                                    now.hour, now.minute, now.second)):
        _hr_write(slave, 35 + offset, value)


_FACTS_RETRY_SECS = 1800   # first retry after a failure; doubles up to _CLOCK_CHECK_SECS


def _facts_backoff(failures: int) -> int:
    """Wait after `failures` failed facts checks in a row: 30 min, 1 h, 2 h,
    4 h, then the normal 6 h. A failing read must not come round faster (#63)."""
    return min(_FACTS_RETRY_SECS * 2 ** max(failures - 1, 0), _CLOCK_CHECK_SECS)


def _read_inverter_facts(slave: int) -> dict:
    """HR 35-40 (clock) and HR 55 (battery capacity) as {reg: value}.
    In listen mode through the listen loop's socket, never a second connection
    (#63); the two ranges are read separately because Gen1 only answers HR 0-43
    there, so the clock still comes back without the capacity."""
    if _active_mode == "listen":
        return _listen_socket_read([(35, 6), (55, 1)], partial=True)
    # HR 35-55 in one read: 21 registers, under the 22 proven safe on Gen1.
    regs = _hr_read(slave, 35, 21)
    return {35 + i: v for i, v in enumerate(regs)}


def _inverter_facts_loop():
    """Periodic read of the two slow-moving facts the inverter holds: its clock
    (HR 35-40) and the battery bank capacity (HR 55). One read covers both.

    Uses _detect_inverter() rather than reading the _inverter_profile global.
    That global is only set opportunistically in listen mode -- when a frame
    with base=0 and count>=22 happens to pass on the wire -- so gating
    background work on it means the work may simply never run. It cost both of
    these features a silent no-op on one restart, which is exactly the failure
    mode worth designing out: every branch below logs why it did nothing.

    The clock correction is additionally guarded on the dashboard's OWN clock
    being plausible. It writes our time INTO the hardware, where the GivEnergy
    app and any cloud scheduling also see it, so on a Pi with no RTC that has
    booted to 1970 before NTP settles, doing nothing is far better.
    """
    time.sleep(120)         # let startup, detection and the first poll settle
    announced_capacity = False
    failures = 0
    while True:
        wait = _CLOCK_CHECK_SECS
        try:
            slave, profile, model = _detect_inverter(fresh=False)
            if profile == "unknown":
                failures += 1
                wait = _facts_backoff(failures)
                log.info("Inverter facts: model not identified yet - retrying in %dm",
                         wait // 60)
            else:
                got = _read_inverter_facts(slave)
                failures = 0

                # ── Battery capacity ──────────────────────────────────────
                if profile not in _BMS_SOC_PROFILES:
                    log.debug("Battery capacity not read on profile %s", profile)
                elif 55 not in got:
                    log.info("Battery capacity: HR55 not readable on the live connection")
                else:
                    _cache_battery_capacity_ah(got[55])
                    kwh = _battery_capacity_kwh()
                    if kwh and not announced_capacity:
                        log.info("Battery capacity detected: %.1f kWh (%d Ah)",
                                 kwh, _battery_capacity_ah())
                        _report_capacity_mismatch(kwh)
                        announced_capacity = True
                    elif not kwh:
                        log.info("Battery capacity: HR55 reads %s - not usable", got[55])

                # ── Clock ─────────────────────────────────────────────────
                clock = [got[r] for r in range(35, 41)] if all(r in got for r in range(35, 41)) else None
                drift = None
                if clock is not None:
                    _cache_clock_drift(clock)
                    drift = _clock_cache["drift"]
                if drift is None:
                    log.info("Inverter clock unreadable (HR35-40 = %s)", clock)
                elif not AUTO_CLOCK_SYNC:
                    log.info("Inverter clock drift %.0fs - auto-sync is off", drift)
                elif datetime.now().year < 2026:
                    log.warning("Clock sync skipped: dashboard clock looks wrong (%s)",
                                datetime.now().isoformat(timespec="seconds"))
                elif abs(drift) >= _CLOCK_CORRECT_SECS:
                    _sync_inverter_clock(slave)
                    msg = (f"Inverter clock was {abs(drift):.0f}s "
                           f"{'ahead' if drift > 0 else 'behind'} - corrected automatically")
                    log.warning(msg)
                    _log_event("info", msg)
                    _log_control("sync_time", {"auto": True}, True, msg)
                    _clock_cache.update({"ts": time.time(), "drift": 0.0})
                else:
                    log.info("Inverter clock drift %.0fs - within tolerance", drift)
        except Exception as exc:
            failures += 1
            wait = _facts_backoff(failures)
            log.warning("Inverter facts check failed: %s - next try in %dm", exc, wait // 60)
        time.sleep(wait)


@app.route("/api/battery")
def api_battery():
    """On-demand BMS read from battery module(s).  Not polled or stored.
    Opens a fresh socket (the listen loop reconnects within a few seconds).
    Returns per-module cell voltages, temps, SOC, cycles and health flags."""
    return jsonify(_battery_modules())


def _battery_modules() -> dict:
    """The BMS read behind /api/battery, shared with Alexa."""
    if _inverter_profile in ("three_phase_aio", "gateway_aio"):
        return {
            "ok": False, "unsupported": True,
            "error": "Battery cell detail is not available on AIO/gateway inverters.",
        }
    num     = max(1, NUM_BATTERIES)
    modules = []
    try:
        s = socket.create_connection((INVERTER_IP, INVERTER_PORT), timeout=10)
        s.settimeout(5)
        try:
            for i in range(num):
                slave = 0x32 + i
                m = _read_battery_module(s, slave)
                if m:
                    m["module"] = i + 1
                    modules.append(m)
                else:
                    log.warning("BMS: no response from slave 0x%02x (module %d)", slave, i + 1)
                    break   # further modules are also absent
        finally:
            s.close()
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    if not modules:
        return {"ok": False,
                "error": "No battery modules responded — check num_batteries in settings."}
    return {"ok": True, "modules": modules}

@app.route("/api/settings", methods=["GET"])
def get_settings():
    if not _authorised():
        return jsonify({"ok": False, "error": "Unauthorised"}), 401
    return jsonify({
        "inverter_ip":         INVERTER_IP,
        "inverter_port":       INVERTER_PORT,
        "num_batteries":       NUM_BATTERIES,
        "inverter_mode":       INVERTER_MODE,           # configured: auto|poll|listen
        "active_mode":         _active_mode or "starting…",  # resolved at runtime
        "power_units":         POWER_UNITS,             # percent | watts
        "max_charge_w":        MAX_CHARGE_W,
        "max_discharge_w":     MAX_DISCHARGE_W,
        "poll_interval":       POLL_INTERVAL,
        "data_retention_days": DATA_RETENTION_DAYS,
        "weather_configured":  bool(MET_API_KEY and MET_GEOHASH),
        "weather_postcode":    WEATHER_POSTCODE,
        "weather_geohash":     MET_GEOHASH,
        "weather_poll_mins":   WEATHER_POLL_MINS,
        "backup_enabled":      BACKUP_ENABLED,
        "backup_keep_days":    BACKUP_KEEP_DAYS,
        "backup_path":         BACKUP_PATH,
        "backup_path_default": str(BACKUPS_DIR),
        "backup_error":        _backup_last_error,
        "last_backup":         _last_backup_info()[1] or "none yet",
        "check_for_updates":        CHECK_UPDATES,
        "require_auth":             REQUIRE_AUTH,
        "app_version":              APP_VERSION,
        "chart_colors":             CHART_COLORS,
        "quick_actions_enabled":     QUICK_ACTIONS_ENABLED,
        "quick_charge_power_pct":    QUICK_CHARGE_POWER_PCT,
        "quick_discharge_power_pct": QUICK_DISCHARGE_POWER_PCT,
        "quick_charge_target_soc":   QUICK_CHARGE_TARGET_SOC,
        "sf_postcode":               SF_POSTCODE,
        "sf_latitude":               SF_LAT,
        "sf_longitude":              SF_LON,
        "sf_panel_tilt":             SF_TILT,
        "sf_panel_azimuth":          SF_AZ,
        "sf_panel_kwp":              SF_KWP,
        "solar_forecast_configured": _sf_configured(),
        "pred_battery_kwh":          PRED_BATTERY_KWH,
        "pred_battery_kwh_detected": _battery_capacity_kwh(),
        "pred_battery_kwh_effective": _effective_battery_kwh(),
        "battery_capacity_ah":       _battery_capacity_ah(),
        "pred_pessimism_factor":     PRED_PESSIMISM,
        "pred_evening_reserve":      PRED_EVENING_RESERVE,
        "pred_minimum_soc":          PRED_MIN_SOC,
        "pred_current_target":       _compute_predictive_target(),
        "pred_tomorrow_kwh":         _get_tomorrow_forecast_kwh(),
        "pred_morning_demand_kwh":   _compute_morning_demand_kwh(),
        "pred_demand_days":          _DEMAND_DAYS,
        "yr_consumption_override_kwh": YR_CONSUMPTION_OVERRIDE_KWH,
        "yr_solar_override_kwh":       YR_SOLAR_OVERRIDE_KWH,
        "log_level":          LOG_LEVEL,
        "log_retention_days": LOG_RETENTION_DAYS,
        "syslog_enabled":     SYSLOG_ENABLED,
        "syslog_host":        SYSLOG_HOST,
        "syslog_port":        SYSLOG_PORT,
        "syslog_protocol":    SYSLOG_PROTOCOL,
        "syslog_streams":     SYSLOG_STREAMS,
        "syslog_status":      _syslog_status,
        "auto_clock_sync":    AUTO_CLOCK_SYNC,
        "clock_drift_secs":   _clock_cache["drift"],
        "inverter_clock":     _clock_cache["inverter_time"],
        "ecoflow_enabled":    ECOFLOW_ENABLED,
        "ecoflow_serial":     ECOFLOW_SERIAL,
        "ecoflow_configured": bool(ECOFLOW_ACCESS_KEY and ECOFLOW_SECRET_KEY),
        "ecoflow_status":     _ef_status,
        "ev_enabled":         EV_ENABLED,
        "ev_hub_serial":      EV_HUB_SERIAL,
        "ev_configured":      bool(EV_API_KEY),
        "ev_status":          _ev.status,
        "hp_enabled":         HP_ENABLED,
        "hp_emoncms_url":     HP_EMONCMS_URL,
        "hp_input":           HP_INPUT,
        "hp_configured":      bool(HP_API_KEY),
        "hp_status":          _hp.status,
        "home_excludes_loads": HOME_EXCLUDES_LOADS,
        "axle_enabled":       AXLE_ENABLED,
        "axle_configured":    bool(AXLE_TOKEN),
        "axle_min_soc":       AXLE_MIN_SOC,
        "axle_max_soc":       AXLE_MAX_SOC,
        "axle_deep_floor_window": "-".join(AXLE_DEEP_FLOOR_WINDOW),
        "axle_no_charge_window":  "-".join(AXLE_NO_CHARGE_WINDOW),
        "axle_status":        _axle_status,
        "axle_event":         _axle_desc(_axle_event) if _axle_event else None,
        "axle_event_opted_out": bool(_axle_event and _axle_event["opted_out"]),
        "axle_last_result":   _axle_last_result,
        "mcp_enabled":        MCP_ENABLED,
        "mcp_configured":     bool(MCP_TOKEN_HASH),
        "mcp_allow_control":  MCP_ALLOW_CONTROL,
        # API keys and tokens are intentionally never returned to the browser
    })

@app.route("/api/settings", methods=["POST"])
def save_settings():
    global INVERTER_IP, INVERTER_PORT, NUM_BATTERIES, POLL_INTERVAL
    global DATA_RETENTION_DAYS, MET_API_KEY, MET_GEOHASH, WEATHER_POSTCODE, _last_weather_ts
    global ADMIN_HASH, WEATHER_POLL_MINS
    global POWER_UNITS, MAX_CHARGE_W, MAX_DISCHARGE_W
    global BACKUP_ENABLED, BACKUP_KEEP_DAYS, BACKUP_PATH, CHECK_UPDATES, CHART_COLORS
    global _backup_failed_day, _backup_last_error
    global QUICK_ACTIONS_ENABLED, QUICK_CHARGE_POWER_PCT, QUICK_DISCHARGE_POWER_PCT, QUICK_CHARGE_TARGET_SOC
    global SF_LAT, SF_LON, SF_TILT, SF_AZ, SF_KWP, SF_API_KEY, SF_POSTCODE, _last_sf_ts
    global REQUIRE_AUTH
    global LOG_LEVEL, LOG_RETENTION_DAYS
    global ECOFLOW_ENABLED, ECOFLOW_ACCESS_KEY, ECOFLOW_SECRET_KEY, ECOFLOW_SERIAL
    global AUTO_CLOCK_SYNC
    global SYSLOG_ENABLED, SYSLOG_HOST, SYSLOG_PORT, SYSLOG_PROTOCOL, SYSLOG_STREAMS

    if not _authorised():
        return jsonify({"ok": False, "error": "Unauthorised"}), 401

    data = (request.get_json(silent=True) or {})

    # -- input validation --
    if "inverter_ip" in data:
        ip = str(data["inverter_ip"]).strip()
        if not ip or len(ip) > 253 or not re.match(r'^[a-zA-Z0-9._:\[\]-]+$', ip):
            return jsonify({"ok": False, "error": "Invalid inverter IP/hostname"}), 400
    if "new_password" in data and len(str(data["new_password"])) > 128:
        return jsonify({"ok": False, "error": "Password too long (max 128 characters)"}), 400
    # Met Office DataHub now issues JWT-format keys (~1600-1800+ chars), not short strings
    if "weather_api_key" in data and len(str(data["weather_api_key"])) > 4096:
        return jsonify({"ok": False, "error": "API key too long"}), 400
    if "weather_postcode" in data and len(str(data["weather_postcode"])) > 10:
        return jsonify({"ok": False, "error": "Postcode too long"}), 400
    if "sf_postcode" in data and len(str(data["sf_postcode"])) > 10:
        return jsonify({"ok": False, "error": "Postcode too long"}), 400
    if "sf_api_key" in data and len(str(data["sf_api_key"])) > 256:
        return jsonify({"ok": False, "error": "API key too long"}), 400
    if "backup_path" in data:
        bpath = str(data["backup_path"] or "").strip()
        if len(bpath) > _BACKUP_PATH_MAX or any(c in bpath for c in "\r\n\0"):
            return jsonify({"ok": False, "error": "Backup folder path too long or invalid"}), 400
        problem = _backup_path_problem(bpath)
        if problem:
            return jsonify({"ok": False, "error": problem}), 400
    _load_err = _load_settings_problem(data)
    if _load_err:
        return jsonify({"ok": False, "error": _load_err}), 400

    cfg  = configparser.ConfigParser(inline_comment_prefixes=(";", "#"))
    cfg.read(_CONFIG_PATH)

    def _set(section, key, val):
        if not cfg.has_section(section): cfg.add_section(section)
        cfg.set(section, key, str(val))

    if "inverter_ip"   in data:
        INVERTER_IP   = data["inverter_ip"].strip();           _set("inverter","ip",           INVERTER_IP)
    if "inverter_port" in data:
        INVERTER_PORT = max(1,min(65535,int(data["inverter_port"]))); _set("inverter","port",     INVERTER_PORT)
    if "num_batteries" in data:
        NUM_BATTERIES = max(0,min(10,  int(data["num_batteries"])));  _set("inverter","num_batteries", NUM_BATTERIES)
    if "poll_interval" in data:
        POLL_INTERVAL = max(5,min(300, int(data["poll_interval"])));  _set("server",  "poll_interval", POLL_INTERVAL)
    if "data_retention_days" in data:
        DATA_RETENTION_DAYS = max(30, int(data["data_retention_days"])); _set("server","data_retention_days", DATA_RETENTION_DAYS)
    if "power_units" in data:
        POWER_UNITS = "watts" if str(data["power_units"]).lower() == "watts" else "percent"
        _set("inverter", "power_units", POWER_UNITS)
    if "max_charge_w" in data:
        MAX_CHARGE_W = max(100, min(20000, int(data["max_charge_w"])));    _set("inverter", "max_charge_w", MAX_CHARGE_W)
    if "max_discharge_w" in data:
        MAX_DISCHARGE_W = max(100, min(20000, int(data["max_discharge_w"]))); _set("inverter", "max_discharge_w", MAX_DISCHARGE_W)
    if "backup_enabled" in data:
        BACKUP_ENABLED = bool(data["backup_enabled"]); _set("backup", "enabled", "yes" if BACKUP_ENABLED else "no")
    if "backup_keep_days" in data:
        BACKUP_KEEP_DAYS = max(1, min(60, int(data["backup_keep_days"]))); _set("backup", "keep_days", BACKUP_KEEP_DAYS)
    if "backup_path" in data:
        new_path = str(data["backup_path"] or "").strip()
        if new_path != BACKUP_PATH:
            BACKUP_PATH = new_path
            _backup_failed_day = _backup_last_error = None   # try again with the new folder
        _set("backup", "path", BACKUP_PATH)
    if "check_for_updates" in data:
        CHECK_UPDATES = bool(data["check_for_updates"]); _set("server", "check_for_updates", "yes" if CHECK_UPDATES else "no")
    if "require_auth" in data:
        REQUIRE_AUTH = bool(data["require_auth"]); _set("server", "require_auth", "yes" if REQUIRE_AUTH else "no")

    if not cfg.has_section("weather"): cfg.add_section("weather")
    if "weather_poll_mins" in data:
        WEATHER_POLL_MINS = max(5, int(data["weather_poll_mins"]))
        cfg.set("weather", "poll_interval_mins", str(WEATHER_POLL_MINS))
    new_key = (data.get("weather_api_key") or "").strip()
    if new_key:
        MET_API_KEY = new_key;  cfg.set("weather", "met_api_key", MET_API_KEY); _last_weather_ts = 0
    if "weather_postcode" in data:
        WEATHER_POSTCODE = (data["weather_postcode"] or "").strip().upper()
        cfg.set("weather", "postcode", WEATHER_POSTCODE)
    if "weather_geohash" in data:
        gh = data["weather_geohash"].strip()
        if gh and len(gh) != 6:
            return jsonify({"ok": False, "error": f"Geohash must be exactly 6 characters (got {len(gh)})"}), 400
        MET_GEOHASH = gh; cfg.set("weather", "geohash", MET_GEOHASH); _last_weather_ts = 0

    if isinstance(data.get("chart_colors"), dict):
        if not cfg.has_section("colours"): cfg.add_section("colours")
        for k, default_v in _COLOUR_DEFAULTS.items():
            v = str(data["chart_colors"].get(k, "")).strip()
            if _valid_hex(v):
                CHART_COLORS[k] = v
                cfg.set("colours", k, v)

    if "quick_actions_enabled" in data:
        QUICK_ACTIONS_ENABLED = bool(data["quick_actions_enabled"])
        _set("quick_actions", "enabled", "yes" if QUICK_ACTIONS_ENABLED else "no")
    if "quick_charge_power_pct" in data:
        QUICK_CHARGE_POWER_PCT = max(1, min(100, int(data["quick_charge_power_pct"])))
        _set("quick_actions", "charge_power_pct", QUICK_CHARGE_POWER_PCT)
    if "quick_discharge_power_pct" in data:
        QUICK_DISCHARGE_POWER_PCT = max(1, min(100, int(data["quick_discharge_power_pct"])))
        _set("quick_actions", "discharge_power_pct", QUICK_DISCHARGE_POWER_PCT)
    if "quick_charge_target_soc" in data:
        QUICK_CHARGE_TARGET_SOC = max(4, min(100, int(data["quick_charge_target_soc"])))
        _set("quick_actions", "charge_target_soc", QUICK_CHARGE_TARGET_SOC)

    # ── Solar forecast settings ────────────────────────────────────────────────
    _sf_section = "solar_forecast"
    _sf_dirty = False
    if "sf_postcode" in data:
        SF_POSTCODE = (data["sf_postcode"] or "").strip().upper()
        if not cfg.has_section(_sf_section):
            cfg.add_section(_sf_section)
        cfg.set(_sf_section, "postcode", SF_POSTCODE)
    for _sfkey, _sfattr, _sfcfg in (
            ("sf_latitude",     "SF_LAT",  "latitude"),
            ("sf_longitude",    "SF_LON",  "longitude"),
            ("sf_panel_tilt",   "SF_TILT", "panel_tilt"),
            ("sf_panel_azimuth","SF_AZ",   "panel_azimuth"),
            ("sf_panel_kwp",    "SF_KWP",  "panel_kwp"),
    ):
        if _sfkey in data:
            val = str(data[_sfkey]).strip()
            if val:
                try:
                    float(val)
                except ValueError:
                    return jsonify({"ok": False, "error": f"{_sfkey} must be a number"}), 400
            if not cfg.has_section(_sf_section):
                cfg.add_section(_sf_section)
            cfg.set(_sf_section, _sfcfg, val)
            globals()[_sfattr] = val
            _sf_dirty = True
    new_sf_key = (data.get("sf_api_key") or "").strip()
    if new_sf_key:
        if not cfg.has_section(_sf_section):
            cfg.add_section(_sf_section)
        SF_API_KEY = new_sf_key
        cfg.set(_sf_section, "api_key", SF_API_KEY)
        _sf_dirty = True
    if _sf_dirty:
        _last_sf_ts = 0   # force a fetch on next poll cycle

    # ── Predictive charge settings ────────────────────────────────────────────
    global PRED_BATTERY_KWH, PRED_PESSIMISM, PRED_EVENING_RESERVE, PRED_MIN_SOC
    _pred_section = "predictive_charge"
    for _pk, _pattr, _pcfg, _pfn in (
            ("pred_battery_kwh",     "PRED_BATTERY_KWH",     "battery_kwh",        float),
            ("pred_pessimism_factor","PRED_PESSIMISM",        "pessimism_factor",   float),
            ("pred_evening_reserve", "PRED_EVENING_RESERVE", "evening_reserve_kwh",float),
            ("pred_minimum_soc",     "PRED_MIN_SOC",         "minimum_soc",        int),
    ):
        if _pk in data:
            try:
                _pv = _pfn(data[_pk])
            except (ValueError, TypeError):
                return jsonify({"ok": False, "error": f"{_pk} must be a number"}), 400
            globals()[_pattr] = _pv
            if not cfg.has_section(_pred_section):
                cfg.add_section(_pred_section)
            cfg.set(_pred_section, _pcfg, str(_pv))

    # ── Year in Review projection overrides ───────────────────────────────────
    global YR_CONSUMPTION_OVERRIDE_KWH, YR_SOLAR_OVERRIDE_KWH
    _yr_section = "year_projection"
    for _yk, _yattr, _ycfg in (
            ("yr_consumption_override_kwh", "YR_CONSUMPTION_OVERRIDE_KWH", "consumption_kwh_override"),
            ("yr_solar_override_kwh",       "YR_SOLAR_OVERRIDE_KWH",       "solar_kwh_override"),
    ):
        if _yk in data:
            try:
                _yv = max(0.0, float(data[_yk]))
            except (ValueError, TypeError):
                return jsonify({"ok": False, "error": f"{_yk} must be a number"}), 400
            globals()[_yattr] = _yv
            if not cfg.has_section(_yr_section):
                cfg.add_section(_yr_section)
            cfg.set(_yr_section, _ycfg, str(_yv))

    new_pw = (data.get("new_password") or "").strip()
    if new_pw:
        if not cfg.has_section("admin"): cfg.add_section("admin")
        ADMIN_HASH = _hash_password(new_pw)
        cfg.set("admin", "password_hash", ADMIN_HASH)

    if "log_level" in data:
        lvl = str(data["log_level"]).lower()
        if lvl in ("debug", "info", "warning"):
            _set_log_level(lvl)
            _set("logging", "log_level", lvl)
    if "log_retention_days" in data:
        LOG_RETENTION_DAYS = max(1, min(30, int(data["log_retention_days"])))
        if _log_file_handler:
            _log_file_handler.backupCount = LOG_RETENTION_DAYS
        _set("logging", "log_retention_days", LOG_RETENTION_DAYS)

    if "auto_clock_sync" in data:
        AUTO_CLOCK_SYNC = bool(data["auto_clock_sync"])
        _set("inverter", "auto_clock_sync", "yes" if AUTO_CLOCK_SYNC else "no")

    # ── Syslog (#58) ────────────────────────────────────────────────────────
    _syslog_touched = False
    if "syslog_host" in data:
        host = str(data["syslog_host"]).strip()
        if host and (len(host) > 253 or not re.match(r'^[a-zA-Z0-9._:\[\]-]+$', host)):
            return jsonify({"ok": False, "error": "Invalid syslog host"}), 400
        SYSLOG_HOST = host
        _set("logging", "syslog_host", SYSLOG_HOST); _syslog_touched = True
    if "syslog_port" in data:
        SYSLOG_PORT = max(1, min(65535, int(data["syslog_port"])))
        _set("logging", "syslog_port", SYSLOG_PORT); _syslog_touched = True
    if "syslog_protocol" in data:
        SYSLOG_PROTOCOL = "tcp" if str(data["syslog_protocol"]).lower() == "tcp" else "udp"
        _set("logging", "syslog_protocol", SYSLOG_PROTOCOL); _syslog_touched = True
    if "syslog_streams" in data:
        val = str(data["syslog_streams"]).lower()
        SYSLOG_STREAMS = val if val in ("app", "events", "both") else "both"
        _set("logging", "syslog_streams", SYSLOG_STREAMS); _syslog_touched = True
    if "syslog_enabled" in data:
        want = bool(data["syslog_enabled"])
        if want and not SYSLOG_HOST:
            return jsonify({"ok": False, "error": "Enter a syslog host first"}), 400
        SYSLOG_ENABLED = want
        _set("logging", "syslog_enabled", "yes" if want else "no"); _syslog_touched = True
    if _syslog_touched:
        _configure_syslog()

    # ── EcoFlow STREAM ──────────────────────────────────────────────────────
    # Keys are write-only from the browser's point of view, same as the Met
    # Office and Forecast.Solar keys: an empty string means "leave as-is", so a
    # user can toggle the integration without re-typing their credentials.
    if "ecoflow_access_key" in data:
        key = str(data["ecoflow_access_key"]).strip()
        if key:
            ECOFLOW_ACCESS_KEY = key
            _set("ecoflow", "access_key", key)
    if "ecoflow_secret_key" in data:
        key = str(data["ecoflow_secret_key"]).strip()
        if key:
            ECOFLOW_SECRET_KEY = key
            _set("ecoflow", "secret_key", key)
    if "ecoflow_serial" in data:
        ECOFLOW_SERIAL = str(data["ecoflow_serial"]).strip()[:64]
        _set("ecoflow", "serial", ECOFLOW_SERIAL)
    if "ecoflow_enabled" in data:
        want = bool(data["ecoflow_enabled"])
        if want and not (ECOFLOW_ACCESS_KEY and ECOFLOW_SECRET_KEY):
            return jsonify({"ok": False,
                            "error": "Enter your EcoFlow access key and secret key first"}), 400
        if want != ECOFLOW_ENABLED:
            _log_event("info", f"EcoFlow integration {'enabled' if want else 'disabled'}")
        ECOFLOW_ENABLED = want
        _set("ecoflow", "enabled", "yes" if want else "no")

    # ── EV charger and heat pump (#62) ───────────────────────────────────────
    # Keys are write-only, as for EcoFlow: blank means keep the saved one.
    global EV_ENABLED, EV_HUB_SERIAL, EV_API_KEY
    global HP_ENABLED, HP_EMONCMS_URL, HP_API_KEY, HP_INPUT
    if "ev_hub_serial" in data:
        EV_HUB_SERIAL = str(data["ev_hub_serial"]).strip()
        _set("ev", "hub_serial", EV_HUB_SERIAL)
    if str(data.get("ev_api_key") or "").strip():
        EV_API_KEY = str(data["ev_api_key"]).strip()
        _set("ev", "api_key", EV_API_KEY)
    if "ev_enabled" in data:
        want = bool(data["ev_enabled"])
        if want and not (EV_HUB_SERIAL and EV_API_KEY):
            return jsonify({"ok": False,
                            "error": "Enter your myenergi hub serial and API key first"}), 400
        if want != EV_ENABLED:
            _log_event("info", f"EV charger integration {'enabled' if want else 'disabled'}")
        EV_ENABLED = want
        _set("ev", "enabled", "yes" if want else "no")
    if "hp_emoncms_url" in data:
        HP_EMONCMS_URL = str(data["hp_emoncms_url"]).strip().rstrip("/")
        _set("heat_pump", "emoncms_url", HP_EMONCMS_URL)
    if str(data.get("hp_api_key") or "").strip():
        HP_API_KEY = str(data["hp_api_key"]).strip()
        _set("heat_pump", "api_key", HP_API_KEY)
    if "hp_input" in data:
        HP_INPUT = str(data["hp_input"]).strip()
        _set("heat_pump", "input", HP_INPUT)
    if "hp_enabled" in data:
        want = bool(data["hp_enabled"])
        if want and not (HP_EMONCMS_URL and HP_INPUT):
            return jsonify({"ok": False,
                            "error": "Enter the EmonCMS address and choose the heat pump input first"}), 400
        if want != HP_ENABLED:
            _log_event("info", f"Heat pump integration {'enabled' if want else 'disabled'}")
        HP_ENABLED = want
        _set("heat_pump", "enabled", "yes" if want else "no")
    global HOME_EXCLUDES_LOADS
    if "home_excludes_loads" in data:
        HOME_EXCLUDES_LOADS = bool(data["home_excludes_loads"])
        _set("home", "exclude_ev_heat_pump", "yes" if HOME_EXCLUDES_LOADS else "no")

    # ── Axle Energy ───────────────────────────────────────────────────────────
    global AXLE_ENABLED, AXLE_TOKEN, AXLE_MIN_SOC, AXLE_MAX_SOC
    global AXLE_DEEP_FLOOR_WINDOW, AXLE_NO_CHARGE_WINDOW, _axle_event, _axle_status
    _axle_touched = False
    if "axle_token" in data:
        tok = str(data["axle_token"]).strip()
        if tok.lower().startswith("bearer "):
            tok = tok[7:].strip()
        if len(tok) > 4096 or (tok and not re.fullmatch(r"[A-Za-z0-9._\-]+", tok)):
            return jsonify({"ok": False, "error": "That doesn't look like an Axle token"}), 400
        if tok:                                    # blank = keep the existing token
            AXLE_TOKEN = tok
            _set("axle", "token", tok)
            _axle_touched = True
    for _ak, _aattr, _acfg in (("axle_min_soc", "AXLE_MIN_SOC", "min_soc"),
                               ("axle_max_soc", "AXLE_MAX_SOC", "max_soc")):
        if _ak in data:
            try:
                _av = max(4, min(100, int(data[_ak])))
            except (ValueError, TypeError):
                return jsonify({"ok": False, "error": f"{_ak} must be a whole number"}), 400
            globals()[_aattr] = _av
            _set("axle", _acfg, _av)
    for _ak, _aattr, _acfg in (("axle_deep_floor_window", "AXLE_DEEP_FLOOR_WINDOW", "deep_floor_window"),
                               ("axle_no_charge_window",  "AXLE_NO_CHARGE_WINDOW",  "no_charge_window")):
        if _ak in data:
            _w = _parse_window(data[_ak])
            if not _w:
                return jsonify({"ok": False, "error": f"{_ak.replace('axle_', '').replace('_', ' ')} "
                                                     "must look like 19:00-02:00"}), 400
            globals()[_aattr] = _w
            _set("axle", _acfg, "-".join(_w))
    if "axle_enabled" in data:
        want = bool(data["axle_enabled"])
        if want and not AXLE_TOKEN:
            return jsonify({"ok": False, "error": "Paste your Axle token before turning Axle on"}), 400
        if want != AXLE_ENABLED:
            log.info("Axle %s from Settings", "enabled" if want else "disabled")
            _axle_touched = True
        AXLE_ENABLED = want
        _set("axle", "enabled", "yes" if want else "no")
        if not want:
            _axle_event, _axle_status = None, "off"
    if _axle_touched:
        _axle_wake.set()                           # poll now, not in up to 10 min

    # ── AI assistants (MCP) ───────────────────────────────────────────────────
    global MCP_ENABLED
    if "mcp_enabled" in data:
        want = bool(data["mcp_enabled"])
        if want and not MCP_TOKEN_HASH:
            return jsonify({"ok": False, "error": "Make an access token before turning AI access on"}), 400
        if want != MCP_ENABLED:
            _log_event("info", f"AI assistant access {'enabled' if want else 'disabled'}")
        MCP_ENABLED = want
        _set("mcp", "enabled", "yes" if want else "no")
    global MCP_ALLOW_CONTROL
    if "mcp_allow_control" in data:
        want = bool(data["mcp_allow_control"])
        if want != MCP_ALLOW_CONTROL:
            _log_event("info", f"AI assistant control {'allowed' if want else 'switched off'}")
        MCP_ALLOW_CONTROL = want
        _set("mcp", "allow_control", "yes" if want else "no")

    with open(_CONFIG_PATH, "w") as f:
        cfg.write(f)
    return jsonify({"ok": True,
                    "weather_configured": bool(MET_API_KEY and MET_GEOHASH),
                    "solar_forecast_configured": _sf_configured()})


@app.route("/api/syslog/test", methods=["POST"])
def api_syslog_test():
    """Send one line down each configured stream so the user can confirm the
    collector is actually receiving, rather than discovering weeks later that it
    never was. UDP syslog is fire-and-forget, so 'sent' is genuinely all we can
    promise -- the message says so rather than implying delivery."""
    if not _authorised():
        return jsonify({"ok": False, "error": "Unauthorised"}), 401
    if not SYSLOG_ENABLED or not _syslog_handlers:
        return jsonify({"ok": False, "error": f"Syslog is not active ({_syslog_status})"}), 400
    stamp = datetime.now().strftime("%H:%M:%S")
    sent = []
    if "app" in _syslog_handlers:
        log.warning("Syslog test message from the GivEnergy dashboard at %s", stamp)
        sent.append("app")
    if "events" in _syslog_handlers:
        _log_event("info", f"Syslog test message at {stamp}")
        sent.append("events")
    proto = SYSLOG_PROTOCOL.upper()
    note = (" UDP is fire-and-forget, so check your collector to confirm it arrived."
            if SYSLOG_PROTOCOL == "udp" else "")
    return jsonify({"ok": True,
                    "message": f"Sent on {' + '.join(sent)} via {proto}.{note}"})


def _load_settings_problem(data: dict) -> "str | None":
    """Validate the EV and heat pump settings before anything is written."""
    for k in ("ev_hub_serial", "ev_api_key", "hp_api_key", "hp_input", "hp_emoncms_url"):
        v = str(data.get(k) or "")
        if len(v) > 256 or any(c in v for c in "\r\n\0"):
            return "That setting is too long or has invalid characters"
    serial = str(data.get("ev_hub_serial") or "").strip()
    if serial and not serial.isdigit():
        return "The myenergi hub serial is the number on the hub, digits only"
    url = str(data.get("hp_emoncms_url") or "").strip()
    if url and not re.match(r"^https?://[^\s/]+", url):
        return "Give the EmonCMS address with http:// or https://, e.g. http://192.168.1.50"
    want = str(data.get("hp_input") or "").strip()
    if want and not (want.isdigit() or re.fullmatch(r"[^/\s]+/[^/]+", want)):
        return "Give the input as node/name (e.g. heatpump/electric_Power) or its number"
    return None


@app.route("/api/ev/test", methods=["POST"])
def api_ev_test():
    """Read the Zappi once with the saved hub serial and key. Read-only."""
    if not _authorised():
        return jsonify({"ok": False, "error": "Unauthorised"}), 401
    if not (EV_HUB_SERIAL and EV_API_KEY):
        return jsonify({"ok": False, "error": "Enter your myenergi hub serial and API key first"}), 400
    try:
        watts, detail = _ev_read()
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502
    return jsonify({"ok": True, "power_w": round(watts), **detail})


@app.route("/api/heatpump/test", methods=["POST"])
def api_heatpump_test():
    """Read EmonCMS once. Lists the inputs that look like power, so the right one
    can be picked, and reads the chosen input if there is one. Read-only."""
    if not _authorised():
        return jsonify({"ok": False, "error": "Unauthorised"}), 401
    if not HP_EMONCMS_URL:
        return jsonify({"ok": False, "error": "Enter the EmonCMS address first"}), 400
    try:
        inputs = _emoncms_inputs(HP_EMONCMS_URL, HP_API_KEY)
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502
    cands = [{"input": f"{i.get('nodeid')}/{i.get('name')}", "id": i.get("id"),
              "value": i.get("value")}
             for i in inputs if "power" in str(i.get("name", "")).lower()][:40]
    out = {"ok": True, "candidates": cands, "power_w": None}
    if HP_INPUT:
        inp = _emoncms_pick(inputs, HP_INPUT)
        if inp is None:
            out["error"] = f"No input {HP_INPUT} - pick one of the inputs below"
        else:
            out["power_w"] = inp.get("value")
            out["input"] = f"{inp.get('nodeid')}/{inp.get('name')}"
    return jsonify(out)


@app.route("/api/ecoflow/test", methods=["POST"])
def api_ecoflow_test():
    """Verify credentials and report what the account holds, without enabling
    anything. Read-only: device list only, never a write."""
    if not _authorised():
        return jsonify({"ok": False, "error": "Unauthorised"}), 401
    if not (ECOFLOW_ACCESS_KEY and ECOFLOW_SECRET_KEY):
        return jsonify({"ok": False, "error": "Access key and secret key are required"}), 400
    try:
        devices = _ef_get(_EF_LIST_PATH).get("data") or []
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502
    if not devices:
        return jsonify({"ok": False, "error": "No devices found on this EcoFlow account"}), 404
    return jsonify({"ok": True, "devices": [
        {"sn": d.get("sn"), "name": d.get("deviceName") or "(unnamed)",
         "online": d.get("online") in (1, True)} for d in devices]})


@app.route("/api/axle/test", methods=["POST"])
def api_axle_test():
    """Read Axle's event feed once with the saved token. Read-only: it changes
    nothing, and the token itself is never sent back."""
    if not _authorised():
        return jsonify({"ok": False, "error": "Unauthorised"}), 401
    if not AXLE_TOKEN:
        return jsonify({"ok": False, "error": "Paste your Axle token first"}), 400
    try:
        ev = _axle_parse(_axle_fetch())
    except urllib.error.HTTPError as exc:
        msg = ("Axle rejected the token - make a new one in Axle > Account > Settings > "
               "Home Assistant" if exc.code in (401, 403) else f"Axle replied HTTP {exc.code}")
        return jsonify({"ok": False, "error": msg}), 502
    except Exception as exc:
        return jsonify({"ok": False, "error": f"Could not reach Axle: {exc}"}), 502
    return jsonify({"ok": True,
                    "event": _axle_desc(ev) if ev else None,
                    "opted_out": bool(ev and ev["opted_out"])})


@app.route("/api/ecoflow")
def api_ecoflow():
    """Live EcoFlow state for the solar breakdown panel."""
    snap = _ef_snapshot()
    snap["today_kwh"] = round(_plugin_kwh_today(), 2)
    return jsonify(snap)


@app.route("/api/tariff", methods=["GET"])
def get_tariff():
    if not _authorised():
        return jsonify({"ok": False, "error": "Unauthorised"}), 401
    return jsonify({
        "ok":                True,
        "currency_symbol":   TARIFF_CURRENCY,
        "standing_charge_p": TARIFF_STANDING_P,
        "export_rate_p":     TARIFF_EXPORT_P,
        "import_rate_p":     TARIFF_IMPORT_P,
        "tou_windows":       TARIFF_TOU,
        "ev_offpeak":        TARIFF_EV_OFFPEAK,
        "ev_offpeak_rate_p": TARIFF_EV_OFFPEAK_P,
        "ev_offpeak_effective_p": _ev_offpeak_rate(),
        "ev_enabled":        EV_ENABLED,
        # Auto-tariff fields
        "tariff_source":     TARIFF_SOURCE,
        "octopus_region":    OCTOPUS_REGION,
        "octopus_postcode":  OCTOPUS_POSTCODE,
        "rates_last_fetched": _RATES_LAST_FETCHED,
        "fetch_status":      _fetch_status,
    })


@app.route("/api/tariff", methods=["POST"])
def save_tariff():
    global TARIFF_CURRENCY, TARIFF_STANDING_P, TARIFF_EXPORT_P, TARIFF_IMPORT_P
    global TARIFF_TOU, _tariff_dirty
    global TARIFF_SOURCE, OCTOPUS_REGION, OCTOPUS_POSTCODE
    global TARIFF_EV_OFFPEAK, TARIFF_EV_OFFPEAK_P
    if not _authorised():
        return jsonify({"ok": False, "error": "Unauthorised"}), 401
    data = (request.get_json(silent=True) or {})

    # -- input validation --
    if "tariff_source" in data and str(data["tariff_source"]) not in _TARIFF_SOURCES:
        return jsonify({"ok": False, "error": "Unknown tariff source"}), 400
    if "octopus_region" in data:
        rgn = str(data["octopus_region"]).upper().strip()
        if rgn and not re.match(r'^[A-P]$', rgn):
            return jsonify({"ok": False, "error": "Region must be a single letter A-P"}), 400
    if "octopus_postcode" in data and len(str(data["octopus_postcode"])) > 8:
        return jsonify({"ok": False, "error": "Postcode too long"}), 400
    if "ev_offpeak_rate_p" in data:
        try:
            _evp = float(data["ev_offpeak_rate_p"] or 0)
        except (TypeError, ValueError):
            _evp = -1
        if not (0 <= _evp <= 200):
            return jsonify({"ok": False, "error": "EV off-peak rate must be between 0 and 200 p/kWh"}), 400
    if isinstance(data.get("tou_windows"), list):
        for w in data["tou_windows"][:_MAX_TOU_WINDOWS]:
            if len(str(w.get("name", "")).strip()) > 40:
                return jsonify({"ok": False, "error": "TOU window name too long (max 40 characters)"}), 400

    cfg  = configparser.ConfigParser(inline_comment_prefixes=(";", "#"))
    cfg.read(_CONFIG_PATH)
    if not cfg.has_section("tariff"):
        cfg.add_section("tariff")

    source_changed = False
    if "tariff_source" in data:
        new_src = str(data["tariff_source"])
        if new_src != TARIFF_SOURCE:
            source_changed = True
        TARIFF_SOURCE = new_src
        cfg.set("tariff", "tariff_source", TARIFF_SOURCE)
    if "octopus_region" in data:
        OCTOPUS_REGION = str(data["octopus_region"]).upper().strip()
        cfg.set("tariff", "octopus_region", OCTOPUS_REGION)
    if "octopus_postcode" in data:
        OCTOPUS_POSTCODE = str(data["octopus_postcode"]).strip()
        cfg.set("tariff", "octopus_postcode", OCTOPUS_POSTCODE)

    if "currency_symbol" in data:
        TARIFF_CURRENCY = str(data["currency_symbol"])[:4] or "£"
        cfg.set("tariff", "currency_symbol", TARIFF_CURRENCY)
    if "standing_charge_p" in data:
        TARIFF_STANDING_P = max(0.0, float(data["standing_charge_p"]))
        cfg.set("tariff", "standing_charge_p", str(TARIFF_STANDING_P))
    if "export_rate_p" in data:
        TARIFF_EXPORT_P = max(0.0, float(data["export_rate_p"]))
        cfg.set("tariff", "export_rate_p", str(TARIFF_EXPORT_P))
    if "import_rate_p" in data:
        TARIFF_IMPORT_P = max(0.0, float(data["import_rate_p"]))
        cfg.set("tariff", "import_rate_p", str(TARIFF_IMPORT_P))
    if "ev_offpeak" in data:
        TARIFF_EV_OFFPEAK = bool(data["ev_offpeak"])
        cfg.set("tariff", "ev_offpeak", "yes" if TARIFF_EV_OFFPEAK else "no")
    if "ev_offpeak_rate_p" in data:
        TARIFF_EV_OFFPEAK_P = float(data["ev_offpeak_rate_p"] or 0)
        cfg.set("tariff", "ev_offpeak_rate_p", str(TARIFF_EV_OFFPEAK_P))

    windows = data.get("tou_windows")
    if isinstance(windows, list):
        TARIFF_TOU = []
        for i in range(1, _MAX_TOU_WINDOWS + 1):
            cfg.remove_option("tariff", f"tou_{i}_name")
            cfg.remove_option("tariff", f"tou_{i}_start")
            cfg.remove_option("tariff", f"tou_{i}_end")
            cfg.remove_option("tariff", f"tou_{i}_rate_p")
            cfg.remove_option("tariff", f"tou_{i}_export_rate_p")
        for i, w in enumerate(windows[:_MAX_TOU_WINDOWS], 1):
            name       = str(w.get("name",   "")).strip()
            start      = str(w.get("start",  "")).strip()
            end        = str(w.get("end",    "")).strip()
            rate       = max(0.0, float(w.get("rate_p",        0)))
            export_rt  = max(0.0, float(w.get("export_rate_p", 0)))
            if name and start and end:
                TARIFF_TOU.append({"name": name, "start": start, "end": end,
                                   "rate_p": rate, "export_rate_p": export_rt})
                cfg.set("tariff", f"tou_{i}_name",           name)
                cfg.set("tariff", f"tou_{i}_start",          start)
                cfg.set("tariff", f"tou_{i}_end",            end)
                cfg.set("tariff", f"tou_{i}_rate_p",         str(rate))
                cfg.set("tariff", f"tou_{i}_export_rate_p",  str(export_rt))

    with open(_CONFIG_PATH, "w") as f:
        cfg.write(f)

    _tariff_dirty = True   # signal poll thread to recompute today's cost totals
    # Clear cached daily costs so history is recomputed with the new rates
    try:
        with _db() as conn:
            conn.execute("DELETE FROM daily_costs")
            conn.commit()
    except Exception:
        pass
    # If the source or region changed, kick off a background fetch
    if source_changed and TARIFF_SOURCE not in ("manual", "") and OCTOPUS_REGION:
        threading.Thread(target=_do_rate_fetch, daemon=True).start()
    return jsonify({"ok": True})


@app.route("/api/tariff/octopus-status")
def tariff_octopus_status():
    if not _authorised():
        return jsonify({"ok": False, "error": "Unauthorised"}), 401
    now_ts = time.time()
    cur_rate = nxt_rate = cur_exp = nxt_exp = None
    if TARIFF_SOURCE in _VARIABLE_RATE_SOURCES:
        cur_rate = round(_agile_rate_at(now_ts,         "import"), 4)
        nxt_rate = round(_agile_rate_at(now_ts + 1800,  "import"), 4)
        cur_exp  = round(_agile_rate_at(now_ts,         "export"), 4)
    now_utc  = datetime.utcnow()
    today_s  = now_utc.strftime("%Y-%m-%d")
    tom_s    = (now_utc + timedelta(days=1)).strftime("%Y-%m-%d")
    st = sm  = 0
    try:
        with _db() as conn:
            st = conn.execute("SELECT COUNT(*) FROM agile_rates WHERE slot_start LIKE ?",
                              (today_s + "%",)).fetchone()[0]
            sm = conn.execute("SELECT COUNT(*) FROM agile_rates WHERE slot_start LIKE ?",
                              (tom_s + "%",)).fetchone()[0]
    except Exception:
        pass
    return jsonify({
        "ok": True, "source": TARIFF_SOURCE, "region": OCTOPUS_REGION,
        "current_rate_p": cur_rate, "next_rate_p": nxt_rate,
        "current_export_p": cur_exp,
        "slots_today": st, "slots_tomorrow": sm,
        "fetched_at": _RATES_LAST_FETCHED,
        "fetch_status": _fetch_status,
    })


@app.route("/api/tariff/fetch-now", methods=["POST"])
def tariff_fetch_now():
    if not _authorised():
        return jsonify({"ok": False, "error": "Unauthorised"}), 401
    result = _do_rate_fetch()
    return jsonify(result)


@app.route("/api/tariff/lookup-region", methods=["POST"])
def tariff_lookup_region():
    if not _authorised():
        return jsonify({"ok": False, "error": "Unauthorised"}), 401
    data     = (request.get_json(silent=True) or {})
    postcode = data.get("postcode", "").strip()
    if not postcode:
        return jsonify({"ok": False, "error": "Postcode required"}), 400
    if len(postcode) > 8:
        return jsonify({"ok": False, "error": "Invalid postcode"}), 400
    try:
        region = _lookup_region(postcode)
        if region:
            return jsonify({"ok": True, "region": region})
        return jsonify({"ok": False, "error": "Region not found for that postcode"})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)})


@app.route("/api/log")
def get_log():
    if not _authorised():
        return jsonify({"ok": False, "error": "Unauthorised"}), 401
    log_path = _LOG_PATH
    if not log_path.exists():
        return jsonify({"ok": False, "error": "No log file yet"}), 404
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return send_file(str(log_path), as_attachment=True,
                     download_name=f"dashboard_{stamp}.log", mimetype="text/plain")


_BACKUP_SCOPES = ("db", "ini", "both")

@app.route("/api/backup/export")
def backup_export():
    if not _authorised():
        return jsonify({"ok": False, "error": "Unauthorised"}), 401
    scope = request.args.get("scope", "db")
    if scope not in _BACKUP_SCOPES:
        return jsonify({"ok": False, "error": "Invalid scope"}), 400
    BACKUPS_DIR.mkdir(exist_ok=True)
    mem = io.BytesIO()
    with zipfile.ZipFile(mem, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps({
            "app_version": APP_VERSION,
            "exported":    datetime.now().isoformat(timespec="seconds"),
            "scope":       scope,
        }))
        if scope in ("db", "both"):
            # Consistent online backup via SQLite's backup API, then add to the zip
            tmp_path = BACKUPS_DIR / "_export.tmpdb"
            src = sqlite3.connect(DB_PATH)
            try:
                bk = sqlite3.connect(str(tmp_path))
                src.backup(bk)
                bk.close()
            finally:
                src.close()
            zf.write(tmp_path, "history.db")
            tmp_path.unlink(missing_ok=True)
        if scope in ("ini", "both"):
            zf.write(_CONFIG_PATH, "config.ini")
    mem.seek(0)
    name = f"givenergy-backup-{scope}-{datetime.now().strftime('%Y%m%d')}.zip"
    return send_file(mem, mimetype="application/zip",
                     as_attachment=True, download_name=name)

_BACKUP_IMPORT_RAW_MAX  = 20 * 1024 * 1024   # 20 MB upload limit
_BACKUP_IMPORT_GUNZ_MAX = 100 * 1024 * 1024  # 100 MB decompressed limit (gzip/zip-bomb guard)


def _stage_db_import(data: bytes):
    """Validate a candidate history.db and stage it for restore. Returns an
    error string, or None on success."""
    BACKUPS_DIR.mkdir(exist_ok=True)
    staging = BACKUPS_DIR / "_import_check.db"
    try:
        staging.write_bytes(data)
        chk = sqlite3.connect(str(staging))
        has = chk.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='snapshots'").fetchone()
        chk.close()
        if not has:
            return "Database has no 'snapshots' table — wrong file?"
        shutil.move(str(staging), str(PENDING_IMPORT))
        return None
    except Exception as exc:
        return str(exc)
    finally:
        staging.unlink(missing_ok=True)


def _stage_config_import(data: bytes):
    """Validate a candidate config.ini and stage it for restore. Returns an
    error string, or None on success."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return "Settings file is not valid text — wrong file?"
    cfg = configparser.ConfigParser(inline_comment_prefixes=(";", "#"))
    try:
        cfg.read_string(text)
    except configparser.Error as exc:
        return f"Settings file could not be parsed: {exc}"
    if not cfg.sections():
        return "Settings file has no recognisable sections — wrong file?"
    PENDING_CONFIG_IMPORT.write_text(text)
    return None


@app.route("/api/backup/import", methods=["POST"])
def backup_import():
    if not _authorised():
        return jsonify({"ok": False, "error": "Unauthorised"}), 401
    f = request.files.get("file")
    if not f:
        return jsonify({"ok": False, "error": "No file uploaded"}), 400
    data = f.read(_BACKUP_IMPORT_RAW_MAX + 1)
    if len(data) > _BACKUP_IMPORT_RAW_MAX:
        return jsonify({"ok": False, "error": "Upload too large (max 20 MB)"}), 413

    # New zip-archive format (db and/or config.ini, any combination)
    if data[:4] == b"PK\x03\x04":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                names = set(zf.namelist())
                has_db  = "history.db"  in names
                has_ini = "config.ini"  in names
                if not has_db and not has_ini:
                    return jsonify({"ok": False, "error": "Archive contains neither history.db nor config.ini"}), 400
                if has_db:
                    db_bytes = zf.read("history.db")
                if has_ini:
                    ini_bytes = zf.read("config.ini")
        except zipfile.BadZipFile:
            return jsonify({"ok": False, "error": "Could not read backup archive"}), 400
        if has_db:
            if len(db_bytes) > _BACKUP_IMPORT_GUNZ_MAX:
                return jsonify({"ok": False, "error": "Decompressed database too large (max 100 MB)"}), 413
            err = _stage_db_import(db_bytes)
            if err:
                return jsonify({"ok": False, "error": err}), 400
        if has_ini:
            err = _stage_config_import(ini_bytes)
            if err:
                PENDING_IMPORT.unlink(missing_ok=True)  # don't half-apply a rejected combined restore
                return jsonify({"ok": False, "error": err}), 400
        included = " + ".join(n for n, present in (("database", has_db), ("settings", has_ini)) if present)
        msg = f"Backup uploaded ({included}) — restart the dashboard to apply it."
        if has_ini:
            msg += " This will restore the admin password, inverter connection and API keys from the backup."
        return jsonify({"ok": True, "message": msg})

    # Legacy format: gzip or raw history.db only (backups taken before v3.2)
    if data[:2] == b"\x1f\x8b":
        try:
            data = gzip.decompress(data)
        except Exception:
            return jsonify({"ok": False, "error": "Could not decompress file"}), 400
        if len(data) > _BACKUP_IMPORT_GUNZ_MAX:
            return jsonify({"ok": False, "error": "Decompressed backup too large (max 100 MB)"}), 413
    if data[:16] != b"SQLite format 3\x00":
        return jsonify({"ok": False, "error": "Not a valid database file"}), 400
    err = _stage_db_import(data)
    if err:
        return jsonify({"ok": False, "error": err}), 400
    return jsonify({"ok": True, "message": "Backup uploaded — restart the dashboard to apply it."})

@app.route("/api/update")
def api_update():
    if not CHECK_UPDATES:
        return jsonify({"available": False, "current": APP_VERSION, "checking": False})
    if not _update_info:
        return jsonify({"available": False, "current": APP_VERSION, "checking": True})
    return jsonify(_update_info)

@app.route("/api/plugin_solar")
def api_plugin_solar():
    """Whether to show the one-time 'unmetered generation detected' hint."""
    return jsonify(_plugin_solar_hint())


@app.route("/api/plugin_solar/ack", methods=["POST"])
def api_plugin_solar_ack():
    """Dismiss the hint. `declared: true` means the user confirmed they do have
    plug-in solar, which is worth persisting separately from a plain dismissal:
    it tells us (and any future feature) that this system's house-load figures
    are known to exclude some generation."""
    global PLUGIN_SOLAR_NOTIFIED, PLUGIN_SOLAR_DECLARED
    data = request.get_json(silent=True) or {}
    PLUGIN_SOLAR_NOTIFIED = True
    if data.get("declared"):
        PLUGIN_SOLAR_DECLARED = True
    try:
        cfg = configparser.ConfigParser(inline_comment_prefixes=(";", "#"))
        cfg.read(_CONFIG_PATH)
        if not cfg.has_section("plugin_solar"):
            cfg.add_section("plugin_solar")
        cfg.set("plugin_solar", "notified", "yes")
        cfg.set("plugin_solar", "declared", "yes" if PLUGIN_SOLAR_DECLARED else "no")
        with open(_CONFIG_PATH, "w") as f:
            cfg.write(f)
    except Exception as exc:
        log.warning("Could not persist plug-in solar acknowledgement: %s", exc)
        return jsonify({"ok": False, "error": str(exc)}), 500
    _log_event("info", "Plug-in solar hint acknowledged"
                       + (" (user confirmed they have one)" if PLUGIN_SOLAR_DECLARED else ""))
    return jsonify({"ok": True, "declared": PLUGIN_SOLAR_DECLARED})


@app.route("/api/weather")
def api_weather():
    with _lock:
        if not _weather_cached:
            return jsonify({"ok": False, "error": "Not yet fetched"}), 503
        return jsonify(_weather_cached)

@app.route("/api/solar_forecast")
def api_solar_forecast():
    if not _sf_configured():
        return jsonify({"ok": False, "error": "not configured"})
    with _lock:
        cached = dict(_sf_cached)
    if not cached:
        return jsonify({"ok": False, "error": "not yet fetched"}), 503
    return jsonify({"ok": True, "result": cached,
                    "solar_forecast_configured": True})


@app.route("/api/weather/lookup_postcode", methods=["POST"])
def weather_lookup_postcode():
    """Resolve a UK postcode to a Met Office observation station geohash.
    Step 1: postcodes.io → lat/lng.  Step 2: Met Office /nearest → station geohash.
    Requires admin auth and a saved Met Office API key.
    Returns {ok, geohash, area, lat, lng} or {ok:False, error}."""
    if not _authorised():
        return jsonify({"ok": False, "error": "Unauthorised"}), 401
    if not MET_API_KEY:
        return jsonify({"ok": False,
                        "error": "Met Office API key not configured — "
                                 "enter and save your API key first, then retry Lookup"}), 400
    data = (request.get_json(silent=True) or {})
    raw = (data.get("postcode") or "").strip().upper().replace(" ", "")
    if not raw:
        return jsonify({"ok": False, "error": "No postcode provided"}), 400
    if len(raw) > 8:
        return jsonify({"ok": False, "error": "Invalid postcode"}), 400
    # Step 1: postcode → lat/lng via postcodes.io (free, no auth)
    try:
        url = "https://api.postcodes.io/postcodes/" + urllib.parse.quote(raw)
        log.debug("Postcode lookup: GET %s", url)
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            body = json.loads(r.read())
        res = body.get("result") or {}
        lat = res.get("latitude")
        lng = res.get("longitude")
        if lat is None or lng is None:
            return jsonify({"ok": False, "error": "Postcode lookup returned no coordinates"}), 400
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return jsonify({"ok": False, "error": "Postcode not found — check and try again"}), 404
        return jsonify({"ok": False, "error": f"Postcode service error ({exc.code})"}), 502
    except Exception as exc:
        log.warning("Postcode lookup failed: %s", exc)
        return jsonify({"ok": False, "error": "Could not reach postcode service — enter geohash manually"}), 502
    # Step 2: lat/lng → nearest Met Office station via /nearest
    try:
        station = _met_nearest_station(float(lat), float(lng))
        geohash = station["geohash"]
        area    = station.get("area", "")
        log.info("Postcode %s → %.4f, %.4f → station %s (%s)", raw, lat, lng, geohash, area)
        return jsonify({"ok": True, "geohash": geohash, "area": area, "lat": lat, "lng": lng})
    except Exception as exc:
        log.warning("Met Office /nearest failed: %s", exc)
        return jsonify({"ok": False, "error": "Could not find nearest Met Office station — enter geohash manually"}), 502

@app.route("/api/solar_forecast/lookup_postcode", methods=["POST"])
def sf_lookup_postcode():
    """Resolve a UK postcode to lat/lng via postcodes.io (free, no API key).
    Independent of the Met Office weather lookup so the solar forecast can be
    configured without any weather setup.  Returns {ok, lat, lng, area}."""
    if not _authorised():
        return jsonify({"ok": False, "error": "Unauthorised"}), 401
    data = (request.get_json(silent=True) or {})
    raw = (data.get("postcode") or "").strip().upper().replace(" ", "")
    if not raw:
        return jsonify({"ok": False, "error": "No postcode provided"}), 400
    if len(raw) > 8:
        return jsonify({"ok": False, "error": "Invalid postcode"}), 400
    try:
        url = "https://api.postcodes.io/postcodes/" + urllib.parse.quote(raw)
        log.debug("Postcode lookup: GET %s", url)
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            body = json.loads(r.read())
        res = body.get("result") or {}
        lat = res.get("latitude")
        lng = res.get("longitude")
        if lat is None or lng is None:
            return jsonify({"ok": False, "error": "Postcode lookup returned no coordinates"}), 400
        area = res.get("admin_ward") or res.get("admin_district") or ""
        return jsonify({"ok": True, "lat": lat, "lng": lng, "area": area})
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return jsonify({"ok": False, "error": "Postcode not found — check and try again"}), 404
        return jsonify({"ok": False, "error": f"Postcode service error ({exc.code})"}), 502
    except Exception as exc:
        log.warning("SF postcode lookup failed: %s", exc)
        return jsonify({"ok": False, "error": "Could not reach postcode service"}), 502

@app.route("/api/history")
def api_history():
    period = request.args.get("period", "day")
    offset = max(0, int(request.args.get("offset", 0)))
    # date=YYYY-MM-DD (Day view only) opens that day, e.g. from a Year in Review
    # tile. Offsets count days that have data, so the server works it out and
    # hands it back for the Prev/Next buttons to carry on from.
    jump = request.args.get("date", "")
    if period == "day" and re.fullmatch(r"\d{4}-\d{2}-\d{2}", jump):
        _ensure_daily_totals()
        with _db() as conn:
            offset = conn.execute("SELECT COUNT(*) FROM daily_totals WHERE day > ?",
                                  (jump,)).fetchone()[0]
        rows = _history_rows(period, offset)
        for r in rows:
            r["offset"] = offset
        return jsonify(rows)
    return jsonify(_history_rows(period, offset))


def _history_rows(period: str, offset: int, days: tuple = None) -> list:
    """One period's energy totals (and costs, when a tariff is set): the day,
    week, month or year `offset` periods back from the latest. With `days`
    ('YYYY-MM-DD' first, last) only those dates are read, so the period is a
    calendar one even if a day in between has no data (Alexa uses this)."""
    offset = max(0, int(offset))
    # Use the last record of each day (MAX ts per day) rather than MAX() of
    # the daily-counter fields.  This avoids the midnight carryover bug where
    # the inverter hasn't yet reset its counter so the first few readings of a
    # new day still show yesterday's total.
    # Reads the daily_totals rollup rather than scanning snapshots. Finding the
    # last row of each day across the raw table cost 4.11s on a real 2.2M-row
    # database, and was paid on every request including period=day - which is
    # why a single day used to cost the same as a whole year. `p` is the plug-in
    # (EcoFlow) energy, 0 before it was installed, kept as its own column so the
    # UI can show the split while the solar and home totals below add it in.
    _ensure_daily_totals()
    daily_cte = "WITH daily AS (SELECT day, s, gi, go_, bc, bd, p, ev, hp FROM daily_totals)"
    params: tuple = ()
    if days:
        daily_cte = ("WITH daily AS (SELECT day, s, gi, go_, bc, bd, p, ev, hp FROM daily_totals "
                     "WHERE day BETWEEN ? AND ?)")
        params, offset = tuple(days), 0

    if period == "week":
        # Monday of the week: subtract (weekday+6)%7 days so Mon=0 offset
        monday_expr = "date(day, '-' || CAST((strftime('%w', day) + 6) % 7 AS INTEGER) || ' days')"
        sql = daily_cte + f"""
            SELECT {monday_expr}     AS period,
                ROUND(SUM(s) + SUM(p), 2) AS solar_kwh,
                ROUND(SUM(s),   2) AS inverter_solar_kwh,
                ROUND(SUM(p),   2) AS plugin_kwh,
                ROUND(SUM(ev),  2) AS ev_kwh,
                ROUND(SUM(hp),  2) AS hp_kwh,
                ROUND(SUM(gi),  2) AS grid_in_kwh,
                ROUND(SUM(go_), 2) AS grid_out_kwh,
                ROUND(SUM(bc),  2) AS bat_chg_kwh,
                ROUND(SUM(bd),  2) AS bat_dis_kwh,
                ROUND(MAX(0, SUM(s) + SUM(p) + SUM(gi) + SUM(bd) - SUM(go_) - SUM(bc)), 2) AS home_kwh
            FROM daily
            GROUP BY {monday_expr}
            ORDER BY 1 DESC
            LIMIT 1 OFFSET {offset}
        """
    elif period == "day":
        sql = f"""
            {daily_cte}
            SELECT day AS period,
                ROUND(s + p, 2) AS solar_kwh,
                ROUND(s,   2) AS inverter_solar_kwh,
                ROUND(p,   2) AS plugin_kwh,
                ROUND(ev,  2) AS ev_kwh,
                ROUND(hp,  2) AS hp_kwh,
                ROUND(gi,  2) AS grid_in_kwh,
                ROUND(go_, 2) AS grid_out_kwh,
                ROUND(bc,  2) AS bat_chg_kwh,
                ROUND(bd,  2) AS bat_dis_kwh,
                ROUND(MAX(0, s + p + gi + bd - go_ - bc), 2) AS home_kwh
            FROM daily
            ORDER BY day DESC
            LIMIT 1 OFFSET {offset}
        """
    elif period == "month":
        sql = daily_cte + f"""
            SELECT strftime('%Y-%m', day)   AS period,
                ROUND(SUM(s) + SUM(p), 2) AS solar_kwh,
                ROUND(SUM(s),   2) AS inverter_solar_kwh,
                ROUND(SUM(p),   2) AS plugin_kwh,
                ROUND(SUM(ev),  2) AS ev_kwh,
                ROUND(SUM(hp),  2) AS hp_kwh,
                ROUND(SUM(gi),  2) AS grid_in_kwh,
                ROUND(SUM(go_), 2) AS grid_out_kwh,
                ROUND(SUM(bc),  2) AS bat_chg_kwh,
                ROUND(SUM(bd),  2) AS bat_dis_kwh,
                ROUND(MAX(0, SUM(s) + SUM(p) + SUM(gi) + SUM(bd) - SUM(go_) - SUM(bc)), 2) AS home_kwh
            FROM daily
            GROUP BY strftime('%Y-%m', day)
            ORDER BY 1 DESC
            LIMIT 1 OFFSET {offset}
        """
    else:  # year
        sql = daily_cte + f"""
            SELECT strftime('%Y', day)      AS period,
                ROUND(SUM(s) + SUM(p), 2) AS solar_kwh,
                ROUND(SUM(s),   2) AS inverter_solar_kwh,
                ROUND(SUM(p),   2) AS plugin_kwh,
                ROUND(SUM(ev),  2) AS ev_kwh,
                ROUND(SUM(hp),  2) AS hp_kwh,
                ROUND(SUM(gi),  2) AS grid_in_kwh,
                ROUND(SUM(go_), 2) AS grid_out_kwh,
                ROUND(SUM(bc),  2) AS bat_chg_kwh,
                ROUND(SUM(bd),  2) AS bat_dis_kwh,
                ROUND(MAX(0, SUM(s) + SUM(p) + SUM(gi) + SUM(bd) - SUM(go_) - SUM(bc)), 2) AS home_kwh
            FROM daily
            GROUP BY strftime('%Y', day)
            ORDER BY 1 DESC
            LIMIT 1 OFFSET {offset}
        """

    with _db() as conn:
        rows = conn.execute(sql, params).fetchall()
    # Normalise: ensure the date field is always keyed as 'period'
    result = []
    for r in rows:
        d = dict(r)
        for old in ('day', 'date', 'yr', 'mon'):
            if old in d and 'period' not in d:
                d['period'] = d.pop(old)
        result.append(d)

    # ── Cost estimates (if tariff configured) ───────────────────────────────────
    if result and _tariff_configured():
        row  = result[0]
        pkey = row.get("period", "")
        if not TARIFF_TOU:
            # Flat rate: costs derive directly from the kWh columns already in the result
            n_days   = len(_dates_for_period(period, pkey))
            imp_cost = round((row.get("grid_in_kwh",  0) or 0) * TARIFF_IMPORT_P, 2)
            exp_inc  = round((row.get("grid_out_kwh", 0) or 0) * TARIFF_EXPORT_P, 2)
            standing = round(TARIFF_STANDING_P * n_days, 2)
            row["cost"] = {
                "currency_symbol":   TARIFF_CURRENCY,
                "import_cost_p":     imp_cost,
                "export_income_p":   exp_inc,
                "standing_charge_p": standing,
                "total_cost_p":      round(imp_cost + standing, 2),
                "net_cost_p":        round(imp_cost + standing - exp_inc, 2),
            }
        else:
            # TOU: aggregate from per-day cost cache (computing any missing days)
            c = _get_costs_for_period(period, pkey)
            if c:
                c["currency_symbol"] = TARIFF_CURRENCY
                # Only time-of-use costs come from the per-day cache, so only
                # they can be mid-back-fill. Flat rate is derived from the kWh
                # columns and is always complete.
                pending = _costs_pending()
                if pending:
                    c["pending_days"] = pending
                row["cost"] = c

    return result

@app.route("/api/hourly")
def api_hourly():
    """Hourly breakdown for a single day, derived from snapshot data.
    Energy per hour = inverter counter delta between consecutive hours
    (matches the daily totals exactly).  SOC and temps are hourly averages."""
    day = request.args.get("day", "")
    if not day:
        return jsonify({"ok": False, "error": "day required"}), 400
    return jsonify({"ok": True, "day": day, "hours": _hourly_rows(day)})


def _hourly_rows(day: str) -> list:
    """The 24 hours of one day ('YYYY-MM-DD'): energy per hour from counter
    deltas, with SoC and temperature averages. Shared with the MCP tools."""
    with _db() as conn:
        # Last counter values at the end of each hour (post-midnight-reset safe)
        last_rows = conn.execute("""
            SELECT CAST(strftime('%H', ts,'unixepoch','localtime') AS INTEGER) AS hr,
                   solar_today AS s, grid_in_today AS gi, grid_out_today AS go_,
                   bat_chg_today AS bc, bat_dis_today AS bd
            FROM snapshots
            WHERE date(ts,'unixepoch','localtime') = ?
              AND ts IN (
                  SELECT MAX(ts) FROM snapshots
                  WHERE date(ts,'unixepoch','localtime') = ?
                  GROUP BY strftime('%H', ts,'unixepoch','localtime')
              )
            ORDER BY hr
        """, (day, day)).fetchall()

        # Hourly averages for SOC + temperatures
        avg_rows = conn.execute("""
            SELECT CAST(strftime('%H', ts,'unixepoch','localtime') AS INTEGER) AS hr,
                   AVG(CASE WHEN soc BETWEEN 0 AND 100 THEN soc END) AS soc,
                   AVG(t_battery) AS tb, AVG(t_heatsink) AS th
            FROM snapshots
            WHERE date(ts,'unixepoch','localtime') = ?
            GROUP BY hr
        """, (day,)).fetchall()

        # EV charger / heat pump kWh per hour (#62), only for a column that
        # has readings that day - a house without them gets no extra keys.
        loads = {col: _hourly_load_kwh(conn, col, day) for col in ("ev_w", "hp_w")}

    last_by_hr = {r["hr"]: r for r in last_rows}
    avg_by_hr  = {r["hr"]: r for r in avg_rows}

    # Build 24 hours, computing counter deltas against the previous hour's totals
    hours = []
    prev = {"s": 0.0, "gi": 0.0, "go_": 0.0, "bc": 0.0, "bd": 0.0}
    for h in range(24):
        cur = last_by_hr.get(h)
        if cur is not None:
            d = {}
            for k in ("s", "gi", "go_", "bc", "bd"):
                delta = (cur[k] or 0) - prev[k]
                d[k] = round(max(0.0, delta), 3)
                prev[k] = max(prev[k], cur[k] or 0)   # never go backwards
            solar, gi, go_, bc, bd = d["s"], d["gi"], d["go_"], d["bc"], d["bd"]
            home = round(max(0.0, solar + gi + bd - go_ - bc), 3)
        else:
            solar = gi = go_ = bc = bd = home = 0.0

        a = avg_by_hr.get(h)
        hours.append({
            "hour":         h,
            "solar_kwh":    solar,
            "home_kwh":     home,
            "grid_in_kwh":  gi,
            "grid_out_kwh": go_,
            "bat_chg_kwh":  bc,
            "bat_dis_kwh":  bd,
            "soc":          round(a["soc"], 1) if a and a["soc"] is not None else None,
            "t_battery":    round(a["tb"], 1)  if a and a["tb"]  is not None else None,
            "t_heatsink":   round(a["th"], 1)  if a and a["th"]  is not None else None,
        })
        for col, key in (("ev_w", "ev_kwh"), ("hp_w", "hp_kwh")):
            if loads[col] is not None:
                hours[-1][key] = round(loads[col][h], 3)
    return hours


def _hourly_load_kwh(conn, col: str, day: str):
    """kWh per local hour of `day` from one watts column, integrated the same
    way as _integrate_kwh (each reading held until the next, gaps over the cap
    ignored). None when the column has no readings that day."""
    assert col in _KWH_COLUMNS
    t0 = int(time.mktime(datetime.strptime(day, "%Y-%m-%d").timetuple()))
    t1 = t0 + 2 * 86400            # bound only; rows are filtered by local hour below
    out = [0.0] * 24
    seen = False
    prev_ts = None
    for ts, w in conn.execute(
            f"SELECT ts, {col} FROM snapshots "
            f"WHERE ts >= ? AND ts < ? AND {col} IS NOT NULL ORDER BY ts", (t0, t1)):
        lt = time.localtime(ts)
        if time.strftime("%Y-%m-%d", lt) != day:
            break
        seen = True
        if prev_ts is not None:
            gap = ts - prev_ts
            if 0 < gap <= _EF_KWH_MAX_GAP:
                out[lt.tm_hour] += (w or 0) * gap / 3600.0 / 1000.0
        prev_ts = ts
    return out if seen else None


# ── Year in Review ────────────────────────────────────────────────────────────

_yr_cache: "dict[int, tuple]" = {}   # year -> (data_dict, fetched_ts)
_YR_TTL_CURRENT = 60      # 60 s for current year so today's live records track in near-real-time
_YR_TTL_PAST    = 86400   # 24 h for past years (historical, rarely changes)

# Carbon-offset badge factors.
# Every solar kWh generated displaces grid electricity that would otherwise have
# been imported, so total generation x grid factor = CO2 avoided.
_CO2_KG_PER_KWH  = 0.207   # UK grid average (DEFRA), kgCO2 per kWh electricity
_CO2_KG_PER_TREE = 21.0    # CO2 a mature tree absorbs in a year, kg
_CO2_KG_PER_MILE = 0.27    # tailpipe CO2 for an average petrol car, kg per mile

# ── Annual cost/savings projection ──────────────────────────────────────────
# Generic UK seasonal shape, used ONLY to project the part of the current year
# that hasn't happened yet -- every day we actually have data for uses that
# real data, never the curve. Solar follows typical UK PV climatology (broad
# Apr-Aug peak). Consumption is a moderate winter-weighted profile for the
# common GivEnergy retrofit household (gas heating, electric lighting/
# appliances -- not electric heating, so the swing is real but not dramatic).
# Both cross-checked against 12 months of real data (Andi Campbell, Jul 2026):
# solar matched well once one anomalous cloudy July was smoothed against his
# own June/August; consumption was intentionally NOT copied from his data,
# since his household runs a hot tub through summer that flattens what would
# otherwise be a sharper winter/summer swing for a typical (hot-tub-free) home.
_YR_SOLAR_WEIGHTS_RAW       = [3.3, 4.0, 8.3, 12.5, 13.7, 13.2, 12.7, 12.3, 9.5, 5.4, 3.1, 2.1]
_YR_CONSUMPTION_WEIGHTS_RAW = [10.0, 9.2, 8.5, 7.7, 7.2, 6.5, 6.3, 6.5, 7.2, 8.1, 9.3, 10.5]
_YR_SOLAR_WEIGHTS       = [w / sum(_YR_SOLAR_WEIGHTS_RAW)       for w in _YR_SOLAR_WEIGHTS_RAW]
_YR_CONSUMPTION_WEIGHTS = [w / sum(_YR_CONSUMPTION_WEIGHTS_RAW) for w in _YR_CONSUMPTION_WEIGHTS_RAW]
_YR_MIN_DATA_DAYS = 14   # don't project off less than this -- too noisy to be worth showing


# ── Plug-in solar detection ──────────────────────────────────────────────────
# Derived house load = solar + grid(+import/-export) + battery(+discharge/-charge).
# On a correctly-metered house that can never be negative: the inverter's own
# books always balance. If it IS persistently negative, something is generating
# on the house circuits that the inverter cannot see -- almost always a plug-in
# solar kit (UK-legal since 27 Aug 2026, <=800VA, socket-connected, no CT).
#
# Thresholds below are set from 30 days of real data on a system with NO plug-in
# solar (Andi's, Aug 2026). Two findings drove the design:
#   1. INSTANTANEOUS samples are useless -- 2% of them come out negative (worst
#      -2991W) purely from the solar/grid/battery registers not being sampled in
#      lockstep during transients (cloud edges, battery mode switches).
#   2. Bucketing into 15 minutes and taking the MEDIAN cancels that completely:
#      over the same 30 days the lowest bucket was +177W, nowhere near zero.
# Median, not mean, on purpose. A mean is only safe when buckets hold enough
# samples to dilute an outlier -- true at the default 10s poll (~90/bucket) but
# not at poll_interval=120s (~7/bucket), where one -3000W transient drags the
# mean below the threshold on its own. The median does not care how few samples
# there are, so the detector stays honest across every supported poll interval.
# Then require a sustained pattern across several days. A -100W threshold sits
# ~280W below the observed floor, so a false positive needs a fault, not just a
# quiet house.
_PLUGIN_BUCKET_SECS    = 900    # 15 minutes
_PLUGIN_MIN_SAMPLES    = 5      # ignore thin buckets (restarts, poll gaps)
_PLUGIN_THRESHOLD_W    = -100   # bucket mean below this = unexplained generation
_PLUGIN_MIN_BUCKETS    = 6      # ~1.5 h total across the window
_PLUGIN_MIN_DAYS       = 3      # ...spread over at least this many days
_PLUGIN_WINDOW_DAYS    = 14
_PLUGIN_TTL            = 6 * 3600   # re-check a few times a day, not per request
_plugin_cache: tuple = (None, 0.0)


def _detect_plugin_solar() -> dict:
    """Look for generation on the house circuits that the inverter can't see.

    Returns {"detected": bool, ...evidence}. Never raises -- detection is a
    nice-to-have, so any failure degrades to "not detected"."""
    global _plugin_cache
    cached, fetched = _plugin_cache
    if cached is not None and (time.time() - fetched) < _PLUGIN_TTL:
        return cached

    result = {"detected": False, "buckets": 0, "days": 0, "lowest_w": None}
    try:
        cutoff = int(time.time()) - _PLUGIN_WINDOW_DAYS * 86400
        with _db() as conn:
            rows = conn.execute(
                "SELECT ts, solar_w, battery_w, battery_charging, battery_discharging, "
                "       grid_w, grid_importing, grid_exporting "
                "FROM snapshots WHERE ts > ? ORDER BY ts", (cutoff,)).fetchall()

        buckets: dict = {}
        for r in rows:
            grid = (r["grid_w"] or 0) * (1 if r["grid_importing"] else -1 if r["grid_exporting"] else 0)
            batt = (r["battery_w"] or 0) * (1 if r["battery_discharging"] else -1 if r["battery_charging"] else 0)
            derived = (r["solar_w"] or 0) + grid + batt
            buckets.setdefault(r["ts"] // _PLUGIN_BUCKET_SECS, []).append(derived)

        flagged_days = set()
        flagged = 0
        lowest = None
        for slot, vals in buckets.items():
            if len(vals) < _PLUGIN_MIN_SAMPLES:
                continue
            vals.sort()
            mid = len(vals) // 2
            median = vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2
            if lowest is None or median < lowest:
                lowest = median
            if median < _PLUGIN_THRESHOLD_W:
                flagged += 1
                flagged_days.add(datetime.fromtimestamp(slot * _PLUGIN_BUCKET_SECS).date())

        result = {
            "detected": flagged >= _PLUGIN_MIN_BUCKETS and len(flagged_days) >= _PLUGIN_MIN_DAYS,
            "buckets":  flagged,
            "days":     len(flagged_days),
            "lowest_w": round(lowest) if lowest is not None else None,
        }
        if result["detected"]:
            log.info("Plug-in solar signature detected: %d buckets over %d days, lowest %sW",
                     flagged, len(flagged_days), result["lowest_w"])
    except Exception as exc:
        log.debug("Plug-in solar detection skipped: %s", exc)

    _plugin_cache = (result, time.time())
    return result


def _plugin_solar_hint() -> dict:
    """What the front end needs: whether to show the one-time hint at all."""
    # If the EcoFlow integration is on we are MEASURING the plug-in solar, so
    # asking the user whether they have any would be absurd.
    if ECOFLOW_ENABLED or PLUGIN_SOLAR_DECLARED or PLUGIN_SOLAR_NOTIFIED:
        return {"show": False, "declared": PLUGIN_SOLAR_DECLARED or ECOFLOW_ENABLED}
    d = _detect_plugin_solar()
    return {"show": bool(d["detected"]), "declared": False,
            "lowest_w": d.get("lowest_w"), "days": d.get("days")}


# ── EcoFlow STREAM integration ───────────────────────────────────────────────
# Reads the AC watts an EcoFlow STREAM plug-in solar system feeds into the
# house, so house load and solar totals can be corrected for generation the
# GivEnergy inverter physically cannot see (the STREAM sits downstream of the
# grid CT).
#
# Findings from probing real hardware (BK01 serial, Sep 2026) -- several of
# these contradict EcoFlow's own published docs, so do not "fix" them back:
#
#  1. SIGNATURE EXCLUDES THE QUERY PARAMS. The docs say params are sorted and
#     prepended before accessKey/nonce/timestamp. Doing that returns 8521
#     "signature is wrong" on every endpoint. Signing only accessKey, nonce and
#     timestamp works. This is not a false positive: a bogus serial returns
#     8512 "no permission", so the server does read and authorise the serial.
#  2. HTTP /device/quota/all RETURNS NOTHING for this hardware -- code 0 with no
#     `data` key at all, even using the confirmed main-device serial. MQTT is
#     the only route that yields live figures.
#  3. THE FIELD IS `gridConnectionPower`, in REAL WATTS as a float. It is NOT
#     `invOutputWatts` (that is the older PowerStream) and it is NOT in
#     deci-watts (that is also the older PowerStream).
#  4. POSITIVE MEANS FEEDING THE HOUSE. The docs state the opposite ("input
#     power is positive, feed-in power is negative"). Measured against the
#     device's own PV input: powGetPv 21.826 + powGetPv2 21.073 = 42.90 W in,
#     gridConnectionPower = +42.9 W out. Getting this backwards would double
#     the error instead of removing it, so it is checked, not assumed.
#     A negative value has never been observed; we clamp those to zero for the
#     correction and log them, rather than guessing what they mean.
#  5. MESSAGES ARE DELTAS, NOT SNAPSHOTS. The device reports its own cadence:
#     incremental every 2 s, full state every 120 s. Each message carries only
#     what changed, so state must be merged and carried forward.
#  6. THE DEVICE GOES OFFLINE OVERNIGHT and does not return until the panels
#     make roughly 11 W. That is normal, not a fault -- it must never be
#     reported as an error, and it is why unknown is stored as NULL.
_EF_BASE          = "https://api-e.ecoflow.com"
_EF_LIST_PATH     = "/iot-open/sign/device/list"
_EF_CERT_PATH     = "/iot-open/sign/certification"
_EF_FIELD_AC      = "gridConnectionPower"   # AC watts into the house (+ve)
_EF_FIELD_PV1     = "powGetPv"
_EF_FIELD_PV2     = "powGetPv2"
# SILENCE IS NOT STALENESS. This is a delta protocol: the device only sends a
# field when it CHANGES, so no news really does mean no change. Measured on real
# hardware 21 Sep 2026 -- with output steady, more than 170 s passed with no
# message at all while the device was demonstrably online and generating 167 W.
# An earlier version keyed validity off "when did gridConnectionPower last
# arrive", which made a perfectly healthy device read as offline for 40% of
# samples, once for 50 minutes straight.
#
# Validity is therefore: the MQTT link is up, the device has not declared itself
# offline, and we have received a value. The last value is carried forward,
# because that IS the current value until the device says otherwise.
#
# _EF_SILENCE_SECS is only a backstop for a device that vanishes WITHOUT sending
# status=0 (e.g. loses wifi mid-afternoon). It must stay comfortably above the
# device's own full-upload period (runtimePropertyFullUploadPeriod = 300 s) so
# that steady output never trips it.
_EF_SILENCE_SECS  = 900     # no quota traffic at all for this long => unknown
_EF_KEEPALIVE     = 60      # MQTT keepalive; we PINGREQ at half this
_EF_LINK_DEAD     = 150     # no packet at all (PINGRESP included) => reconnect
_EF_MAX_BACKOFF   = 300

_ef_lock          = threading.Lock()
_ef_state: dict   = {}       # merged quota fields, newest value wins
_ef_last_ac       = 0.0      # last time the AC power value itself arrived
_ef_last_msg      = 0.0      # last quota message of ANY kind (device is talking)
_ef_online        = False    # device's own /status topic
_ef_status        = "disabled"   # disabled|connecting|online|offline|error: …
_ef_serial        = ""       # resolved serial (configured or discovered)


def _ef_sign_headers():
    """Signed headers for the EcoFlow REST API.

    Deliberately signs ONLY accessKey/nonce/timestamp -- see finding 1 above.
    Query parameters are sent but NOT signed."""
    nonce = str(secrets.randbelow(900000) + 100000)
    ts    = str(int(time.time() * 1000))
    plain = f"accessKey={ECOFLOW_ACCESS_KEY}&nonce={nonce}&timestamp={ts}"
    sign  = hmac.new(ECOFLOW_SECRET_KEY.encode(), plain.encode(), hashlib.sha256).hexdigest()
    return {"accessKey": ECOFLOW_ACCESS_KEY, "nonce": nonce, "timestamp": ts,
            "sign": sign, "Content-Type": "application/json"}


def _ef_get(path, params=None):
    """GET an EcoFlow REST endpoint. Raises on transport or API-level error."""
    if not ECOFLOW_ACCESS_KEY or not ECOFLOW_SECRET_KEY:
        raise RuntimeError("EcoFlow access key / secret key not set")
    url = _EF_BASE + path + ("?" + urllib.parse.urlencode(params) if params else "")
    req = urllib.request.Request(url, headers=_ef_sign_headers(), method="GET")
    with urllib.request.urlopen(req, timeout=20) as r:
        body = json.loads(r.read().decode())
    # EcoFlow signals logical errors in the body, not the HTTP status.
    if str(body.get("code")) not in ("0", "None"):
        raise RuntimeError(f"EcoFlow API {body.get('code')}: {body.get('message')}")
    return body


def _ef_discover_serial() -> str:
    """Return the configured serial, or the first device on the account."""
    if ECOFLOW_SERIAL:
        return ECOFLOW_SERIAL
    devices = _ef_get(_EF_LIST_PATH).get("data") or []
    if not devices:
        raise RuntimeError("No devices on this EcoFlow account")
    sn = devices[0].get("sn", "")
    if not sn:
        raise RuntimeError("EcoFlow device list returned no serial")
    log.info("EcoFlow: discovered device %s (%s)", sn, devices[0].get("deviceName") or "unnamed")
    return sn


# ── Minimal MQTT 3.1.1 subscriber (stdlib only) ──────────────────────────────
# Deliberately hand-rolled rather than adding paho-mqtt: the app ships with a
# very small dependency list (and the Docker image ships without the modbus
# library at all), and a read-only subscriber needs only CONNECT, SUBSCRIBE,
# PINGREQ and PUBLISH parsing. Same reasoning as the hand-rolled Modbus frames.

def _mqtt_rl_encode(n: int) -> bytes:
    """MQTT 'remaining length' variable byte integer."""
    out = b""
    while True:
        digit = n % 128
        n //= 128
        out += bytes([digit | (0x80 if n else 0)])
        if not n:
            return out


def _mqtt_str(value) -> bytes:
    """MQTT length-prefixed UTF-8 string."""
    raw = value.encode() if isinstance(value, str) else value
    return struct.pack(">H", len(raw)) + raw


def _mqtt_read_packet(sock):
    """Read one MQTT packet. Returns (packet_type_byte, body) or (None, None)."""
    head = sock.recv(1)
    if not head:
        return None, None
    mult, length = 1, 0
    while True:
        b = sock.recv(1)
        if not b:
            return None, None
        length += (b[0] & 127) * mult
        if not (b[0] & 0x80):
            break
        mult *= 128
        if mult > 128 ** 4:
            raise RuntimeError("malformed MQTT remaining length")
    body = b""
    while len(body) < length:
        chunk = sock.recv(length - len(body))
        if not chunk:
            raise RuntimeError("MQTT connection closed mid-packet")
        body += chunk
    return head[0], body


def _ef_apply_quota(payload: dict):
    """Merge one delta message into the running state (finding 5).

    Any quota message proves the device is talking, so it refreshes the liveness
    clock. The AC-value clock is tracked separately for display only -- it must
    NOT gate validity, because a steady output legitimately produces no updates
    for minutes at a time."""
    global _ef_last_ac, _ef_last_msg
    with _ef_lock:
        _ef_state.update(payload)
        _ef_last_msg = time.time()
        if _EF_FIELD_AC in payload:
            _ef_last_ac = _ef_last_msg


def _ef_mqtt_session():
    """One connect-subscribe-read cycle. Returns when the connection drops."""
    global _ef_online, _ef_status, _ef_serial, _ef_last_ac, _ef_last_msg

    _ef_serial = _ef_discover_serial()
    cert = _ef_get(_EF_CERT_PATH).get("data") or {}
    account = cert.get("certificateAccount")
    password = cert.get("certificatePassword")
    host, port = cert.get("url"), int(cert.get("port") or 8883)
    if not all([account, password, host]):
        raise RuntimeError("EcoFlow certification response incomplete")

    ctx = ssl.create_default_context()
    raw = socket.create_connection((host, port), timeout=20)
    sock = ctx.wrap_socket(raw, server_hostname=host)
    try:
        client_id = "acbc_" + secrets.token_hex(8)
        var_header = _mqtt_str("MQTT") + bytes([0x04, 0xC2]) + struct.pack(">H", _EF_KEEPALIVE)
        payload = _mqtt_str(client_id) + _mqtt_str(account) + _mqtt_str(password)
        sock.sendall(bytes([0x10]) + _mqtt_rl_encode(len(var_header + payload)) + var_header + payload)

        ptype, body = _mqtt_read_packet(sock)
        if ptype != 0x20 or len(body) < 2 or body[1] != 0:
            raise RuntimeError(f"MQTT CONNACK refused (type={ptype}, body={body!r})")

        topic_quota  = f"/open/{account}/{_ef_serial}/quota"
        topic_status = f"/open/{account}/{_ef_serial}/status"
        sub = (struct.pack(">H", 1)
               + _mqtt_str(topic_quota)  + bytes([0])
               + _mqtt_str(topic_status) + bytes([0]))
        sock.sendall(bytes([0x82]) + _mqtt_rl_encode(len(sub)) + sub)
        ptype, body = _mqtt_read_packet(sock)
        if ptype != 0x90:
            raise RuntimeError("MQTT SUBACK not received")

        _ef_status = "connected"
        log.info("EcoFlow: subscribed to %s", _ef_serial)

        sock.settimeout(10)
        last_ping = last_packet = time.time()
        while ECOFLOW_ENABLED:
            # Keepalive. The device is silent for hours overnight (finding 6) and
            # for minutes at a time whenever output is steady, so without this the
            # broker would drop us.
            if time.time() - last_ping > _EF_KEEPALIVE / 2:
                sock.sendall(bytes([0xC0, 0x00]))
                last_ping = time.time()
            # A wedged connection does not always close the socket. PINGRESP is
            # the only proof the broker is still there, so an unanswered ping
            # window means reconnect rather than sit here believing we are fine.
            if time.time() - last_packet > _EF_LINK_DEAD:
                raise RuntimeError("MQTT link silent (no PINGRESP) - reconnecting")
            try:
                ptype, body = _mqtt_read_packet(sock)
            except socket.timeout:
                continue
            if ptype is None:
                raise RuntimeError("MQTT connection closed by broker")
            last_packet = time.time()
            if (ptype & 0xF0) != 0x30:
                continue                      # PINGRESP / SUBACK / anything else
            tlen  = struct.unpack(">H", body[:2])[0]
            topic = body[2:2 + tlen].decode(errors="replace")
            try:
                msg = json.loads(body[2 + tlen:].decode())
            except Exception:
                continue
            if topic.endswith("/status"):
                online = bool((msg.get("params") or {}).get("status"))
                if online != _ef_online:
                    log.info("EcoFlow: device reported %s",
                             "online" if online else "offline (normal overnight)")
                _ef_online = online
                if not online:
                    # The device has explicitly said it is gone (overnight, or
                    # lost wifi). Drop the clocks so the last daytime figure is
                    # not carried forward into the dark.
                    _ef_last_msg = 0.0
                    _ef_last_ac  = 0.0
            elif isinstance(msg, dict):
                _ef_apply_quota(msg)
                _ef_online = True
    finally:
        try:
            sock.close()
        except Exception:
            pass


def _ef_loop():
    """Supervisor: keeps an MQTT session alive while the integration is on."""
    global _ef_status, _ef_online
    backoff = 5
    while True:
        if not ECOFLOW_ENABLED:
            _ef_status = "disabled"
            time.sleep(10)
            continue
        try:
            _ef_status = "connecting"
            _ef_mqtt_session()
            backoff = 5                       # clean exit (integration switched off)
        except Exception as exc:
            _ef_online = False
            _ef_status = f"error: {exc}"
            log.warning("EcoFlow: %s (retry in %ds)", exc, backoff)
            time.sleep(backoff)
            backoff = min(backoff * 2, _EF_MAX_BACKOFF)


def _ef_power_w():
    """AC watts the STREAM is feeding into the house right now.

    Returns None when the figure is unknown -- integration off, never connected,
    device offline, or the reading has gone stale. None is deliberately NOT zero:
    'we do not know' and 'it is generating nothing' are different claims, and
    only None is honest when the device has dropped off in daylight. Overnight
    the two happen to coincide, which is why NULL costs us nothing there."""
    if not ECOFLOW_ENABLED:
        return None
    with _ef_lock:
        value = _ef_state.get(_EF_FIELD_AC)
        # Liveness, not freshness-of-this-field. See the _EF_SILENCE_SECS note.
        alive = _ef_last_msg and (time.time() - _ef_last_msg) < _EF_SILENCE_SECS
    if value is None or not alive or not _ef_online:
        return None
    try:
        watts = float(value)
    except (TypeError, ValueError):
        return None
    if watts < 0:
        # Never seen in testing (finding 4). Log it rather than silently
        # subtracting from house load on a guess about what it means.
        log.info("EcoFlow: negative %s (%.1f W) -- treating as zero", _EF_FIELD_AC, watts)
        return 0.0
    return watts


def _ef_snapshot() -> dict:
    """Everything the UI needs about the EcoFlow, in one place."""
    watts = _ef_power_w()
    with _ef_lock:
        pv1 = _ef_state.get(_EF_FIELD_PV1)
        pv2 = _ef_state.get(_EF_FIELD_PV2)
        now = time.time()
        ac_age  = int(now - _ef_last_ac)  if _ef_last_ac  else None
        msg_age = int(now - _ef_last_msg) if _ef_last_msg else None
    return {
        "enabled":    ECOFLOW_ENABLED,
        "configured": bool(ECOFLOW_ACCESS_KEY and ECOFLOW_SECRET_KEY),
        "online":     bool(_ef_online),
        "status":     _ef_status,
        "serial":     _ef_serial,
        "power_w":    round(watts) if watts is not None else None,
        "pv1_w":      round(float(pv1), 1) if isinstance(pv1, (int, float)) else None,
        "pv2_w":      round(float(pv2), 1) if isinstance(pv2, (int, float)) else None,
        # Two separate clocks, and the distinction matters: value_age can be
        # minutes old on a perfectly healthy device that simply has nothing new
        # to report. Only msg_age says anything about liveness.
        "value_age_secs": ac_age,
        "msg_age_secs":   msg_age,
        "age_secs":       ac_age,   # retained for the existing UI field
    }


_EF_KWH_MAX_GAP = 120     # seconds; ignore longer gaps rather than inflating them
_ef_kwh_cache: dict = {}  # (column, day) -> (kwh, fetched_at)
_EF_KWH_TTL     = 60


_KWH_COLUMNS = ("plugin_w", "ev_w", "hp_w")   # the only columns integrated to kWh


def _integrate_kwh(conn, col: str, t0: int, t1: int) -> float:
    """kWh from one watts column over [t0, t1): power x elapsed time, ignoring
    gaps longer than the cap so a restart or an offline run cannot invent energy.
    NULL rows (source offline) contribute nothing."""
    assert col in _KWH_COLUMNS
    prev_ts, total = None, 0.0
    # ts range, not date(...,'localtime'): the latter cannot use the index and
    # costs a full table scan. The partial index on the column keeps it cheap.
    for ts, w in conn.execute(
            f"SELECT ts, {col} FROM snapshots "
            f"WHERE ts >= ? AND ts < ? AND {col} IS NOT NULL ORDER BY ts", (t0, t1)):
        if prev_ts is not None:
            gap = ts - prev_ts
            if 0 < gap <= _EF_KWH_MAX_GAP:
                total += (w or 0) * gap / 3600.0 / 1000.0
        prev_ts = ts
    return total


def _load_kwh_for_day(col: str, day: str) -> float:
    """Integrate a recorded watts column over one local calendar day.

    Derived from stored samples rather than a running accumulator so it is
    self-healing: a restart, a backfill or a corrected row all just work."""
    cached = _ef_kwh_cache.get((col, day))
    if cached and (time.time() - cached[1]) < _EF_KWH_TTL:
        return cached[0]
    try:
        with _db() as conn:
            t0, t1 = _local_day_bounds(day)
            total = _integrate_kwh(conn, col, t0, t1)
    except Exception as exc:
        log.debug("%s kWh for %s failed: %s", col, day, exc)
        return 0.0
    _ef_kwh_cache[(col, day)] = (total, time.time())
    return total


def _plugin_kwh_for_day(day: str) -> float:
    return _load_kwh_for_day("plugin_w", day)


def _plugin_kwh_today() -> float:
    return _plugin_kwh_for_day(datetime.now().strftime("%Y-%m-%d"))


# ── EV charger and heat pump (#62) ────────────────────────────────────────────
# Two simple pollers. Each keeps its last good reading; power_w() is None when
# that reading is too old, so a source going offline shows as "unknown" (NULL
# in the database), never as a believable 0 W.
_EV_POLL_SECS = 30           # myenergi's cloud: don't hammer it
_HP_POLL_SECS = 15           # EmonCMS on the LAN
_LOAD_MAX_BACKOFF = 300


class _LoadError(Exception):
    pass


class _LoadSource:
    def __init__(self, label: str, max_age: int):
        self.label, self.max_age = label, max_age
        self.lock = threading.Lock()
        self.watts = None
        self.at = 0.0                 # when the last good reading arrived
        self.status = "disabled"
        self.detail: dict = {}

    def ok(self, watts: float, detail: dict):
        with self.lock:
            self.watts, self.at, self.detail = max(0.0, float(watts)), time.time(), detail
            self.status = "ok"

    def fail(self, msg: str):
        with self.lock:
            self.status = f"error: {msg}"

    def off(self):
        with self.lock:
            self.watts, self.at, self.detail, self.status = None, 0.0, {}, "disabled"

    def power_w(self):
        with self.lock:
            if self.watts is None or time.time() - self.at > self.max_age:
                return None
            return self.watts

    def snapshot(self, enabled: bool, today_kwh: float) -> dict:
        w = self.power_w()
        with self.lock:
            age = int(time.time() - self.at) if self.at else None
            return {"enabled": enabled, "online": w is not None, "status": self.status,
                    "power_w": round(w) if w is not None else None,
                    "age_secs": age, "today_kwh": round(today_kwh, 2), **self.detail}


_ev = _LoadSource("EV charger", max_age=_EV_POLL_SECS * 4)
_hp = _LoadSource("heat pump",  max_age=_HP_POLL_SECS * 6)

_UA = {"User-Agent": "ACBC-GivEnergy-Dashboard"}

# myenergi: the director tells each account which server holds it (the
# X_MYENERGI-asn header). Only real myenergi servers are followed, so the hub
# serial and key are never sent anywhere else.
_MYENERGI_DIRECTOR = "https://director.myenergi.net"
_MYENERGI_ASN_RE   = re.compile(r"^s\d{1,3}\.myenergi\.net$")
_myenergi_host     = None
_ZAPPI_PLUG = {"A": "not connected", "B1": "connected", "B2": "waiting for the car",
               "C1": "ready to charge", "C2": "charging", "F": "fault"}
_ZAPPI_MODE = {1: "Fast", 2: "Eco", 3: "Eco+", 4: "Stopped"}


def _myenergi_get(path: str):
    """GET a myenergi API path with digest auth, following the account's server."""
    global _myenergi_host
    host = _myenergi_host or _MYENERGI_DIRECTOR
    for attempt in (1, 2):
        mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        mgr.add_password(None, host, EV_HUB_SERIAL, EV_API_KEY)
        opener = urllib.request.build_opener(urllib.request.HTTPDigestAuthHandler(mgr))
        try:
            with opener.open(urllib.request.Request(host + path, headers=_UA), timeout=15) as r:
                asn = (r.headers.get("X_MYENERGI-asn") or "").strip().lower()
                body = json.loads(r.read().decode("utf-8", "replace") or "null")
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise _LoadError("myenergi rejected the hub serial or API key")
            if host != _MYENERGI_DIRECTOR and attempt == 1:
                _myenergi_host, host = None, _MYENERGI_DIRECTOR    # account moved
                continue
            raise _LoadError(f"myenergi replied HTTP {exc.code}")
        if _MYENERGI_ASN_RE.match(asn) and "https://" + asn != host:
            _myenergi_host = "https://" + asn
        return body
    raise _LoadError("myenergi could not be reached")


def _zappi_parse(body) -> "tuple[float, dict]":
    """(watts into the car, detail) from a cgi-jstatus-Z reply. `div` is the
    charge power; several Zappis on one hub are added together."""
    zs = body.get("zappi") if isinstance(body, dict) else None
    if not isinstance(zs, list) or not zs:
        raise _LoadError("No Zappi found on this myenergi account")
    watts = 0.0
    for z in zs:
        try:
            watts += max(0.0, float(z.get("div") or 0))
        except (TypeError, ValueError):
            pass
    z = zs[0]
    detail = {"plug": _ZAPPI_PLUG.get(z.get("pst"), z.get("pst")),
              "mode": _ZAPPI_MODE.get(z.get("zmo")),
              "session_kwh": z.get("che"), "chargers": len(zs)}
    return watts, detail


def _ev_read() -> "tuple[float, dict]":
    return _zappi_parse(_myenergi_get("/cgi-jstatus-Z"))


def _emoncms_inputs(url: str, key: str) -> list:
    base = url.rstrip("/")
    q = "?" + urllib.parse.urlencode({"apikey": key}) if key else ""
    try:
        with urllib.request.urlopen(urllib.request.Request(
                f"{base}/input/list.json{q}", headers=_UA), timeout=10) as r:
            body = json.loads(r.read().decode("utf-8", "replace") or "null")
    except urllib.error.HTTPError as exc:
        raise _LoadError(f"EmonCMS replied HTTP {exc.code}")
    except (urllib.error.URLError, OSError) as exc:
        raise _LoadError(f"Could not reach EmonCMS at {base}: {getattr(exc, 'reason', exc)}")
    except ValueError:
        raise _LoadError("EmonCMS sent something that isn't JSON - check the address")
    if isinstance(body, dict):              # {"success": false, "message": ...}
        raise _LoadError(f"EmonCMS: {body.get('message') or 'request refused - check the API key'}")
    if not isinstance(body, list):
        raise _LoadError("EmonCMS sent an unexpected reply")
    return body


def _emoncms_pick(inputs: list, want: str):
    want = want.strip()
    if want.isdigit():
        return next((i for i in inputs if str(i.get("id")) == want), None)
    node, _, name = want.partition("/")
    return next((i for i in inputs if str(i.get("nodeid")) == node
                 and str(i.get("name")) == name), None)


def _hp_read() -> "tuple[float, dict]":
    if not HP_INPUT:
        raise _LoadError("Choose which EmonCMS input is the heat pump's power")
    inp = _emoncms_pick(_emoncms_inputs(HP_EMONCMS_URL, HP_API_KEY), HP_INPUT)
    if inp is None:
        raise _LoadError(f"EmonCMS has no input {HP_INPUT}")
    try:
        watts = float(inp.get("value"))
    except (TypeError, ValueError):
        raise _LoadError(f"Input {HP_INPUT} has no value yet")
    try:
        age = time.time() - float(inp.get("time") or 0)
    except (TypeError, ValueError):
        age = 0
    if age > _hp.max_age:
        raise _LoadError(f"Input {HP_INPUT} hasn't updated for {int(age // 60)} min")
    return watts, {"input": f"{inp.get('nodeid')}/{inp.get('name')}"}


def _load_loop(src: _LoadSource, enabled, read, every: int):
    backoff = every
    while True:
        if not enabled():
            src.off()
            time.sleep(10)
            continue
        try:
            watts, detail = read()
            src.ok(watts, detail)
            backoff = every
            time.sleep(every)
        except Exception as exc:
            src.fail(str(exc))
            log.warning("%s: %s (retry in %ds)", src.label, exc, backoff)
            time.sleep(backoff)
            backoff = min(backoff * 2, _LOAD_MAX_BACKOFF)


def _ev_ready() -> bool:
    return EV_ENABLED and bool(EV_HUB_SERIAL and EV_API_KEY)


def _hp_ready() -> bool:
    return HP_ENABLED and bool(HP_EMONCMS_URL)


def _ev_loop():
    _load_loop(_ev, _ev_ready, _ev_read, _EV_POLL_SECS)


def _hp_loop():
    _load_loop(_hp, _hp_ready, _hp_read, _HP_POLL_SECS)


def _today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")




# ── Daily rollup ──────────────────────────────────────────────────────────────
# Finding "the last snapshot of each day" across the whole table was the single
# biggest cost in the history views. Measured on a real 2.2M-row database:
#
#   SELECT MAX(ts) FROM snapshots GROUP BY date(ts,'unixepoch','localtime')
#
# took 4.11s, because date(...,'localtime') has to be computed for every row and
# cannot be indexed (SQLite rejects non-deterministic functions in an index).
# That cost was paid on EVERY history request including period=day, which is why
# asking for a single day cost the same as asking for a year.
#
# daily_totals caches one row per day. It is strictly a cache: each row is
# recomputed from snapshots with an indexed ts-range query, so a missing, stale
# or deleted row self-heals rather than becoming a silent wrong answer. Days are
# filled lazily, so the one-off backfill is spread over cheap indexed queries
# instead of one enormous scan.
_DAILY_REFRESH_DAYS = 2      # today and yesterday always recomputed - still moving


def _rollup_day(conn, day: str) -> None:
    """Recompute one day's rollup row from snapshots. Indexed, so it is cheap."""
    t0, t1 = _local_day_bounds(day)
    row = conn.execute(
        "SELECT ts, solar_today, grid_in_today, grid_out_today, "
        "       bat_chg_today, bat_dis_today "
        "FROM snapshots WHERE ts >= ? AND ts < ? ORDER BY ts DESC LIMIT 1",
        (t0, t1)).fetchone()
    if row is None:
        conn.execute("DELETE FROM daily_totals WHERE day = ?", (day,))
        return

    # Plug-in, EV and heat pump energy: power x elapsed time (see _integrate_kwh).
    total = _integrate_kwh(conn, "plugin_w", t0, t1)
    ev_kwh = _integrate_kwh(conn, "ev_w", t0, t1)
    hp_kwh = _integrate_kwh(conn, "hp_w", t0, t1)

    conn.execute(
        "INSERT INTO daily_totals (day,last_ts,s,gi,go_,bc,bd,p,ev,hp) "
        "VALUES (?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(day) DO UPDATE SET "
        "  last_ts=excluded.last_ts, s=excluded.s, gi=excluded.gi, go_=excluded.go_, "
        "  bc=excluded.bc, bd=excluded.bd, p=excluded.p, ev=excluded.ev, hp=excluded.hp",
        (day, row["ts"], row["solar_today"] or 0, row["grid_in_today"] or 0,
         row["grid_out_today"] or 0, row["bat_chg_today"] or 0,
         row["bat_dis_today"] or 0, round(total, 3), round(ev_kwh, 3), round(hp_kwh, 3)))


def _ensure_daily_totals() -> None:
    """Bring the rollup up to date: fill any missing day, refresh the recent ones.

    The day list comes from MIN(ts)/MAX(ts) arithmetic rather than a GROUP BY, so
    working out WHAT to check costs two indexed lookups instead of a full scan.
    Days with no data simply produce no row.
    """
    try:
        with _db() as conn:
            # Separate subqueries on purpose: SQLite only rewrites an aggregate
            # to an index lookup when the query has exactly ONE of MIN/MAX.
            # "SELECT MIN(ts), MAX(ts)" falls back to a full scan - 0.63s here.
            bounds = conn.execute(
                "SELECT (SELECT MIN(ts) FROM snapshots), "
                "       (SELECT MAX(ts) FROM snapshots)").fetchone()
            if not bounds or bounds[0] is None:
                return
            first = datetime.fromtimestamp(bounds[0]).date()
            last  = datetime.fromtimestamp(bounds[1]).date()
            have  = {r[0] for r in conn.execute("SELECT day FROM daily_totals")}

            # Recent days are still accumulating, so always recompute them.
            stale = {(last - timedelta(days=i)).strftime("%Y-%m-%d")
                     for i in range(_DAILY_REFRESH_DAYS)}

            todo, d = [], first
            while d <= last:
                key = d.strftime("%Y-%m-%d")
                if key not in have or key in stale:
                    todo.append(key)
                d += timedelta(days=1)

            if not todo:
                return
            if len(todo) > _DAILY_REFRESH_DAYS:
                log.info("Building daily history index for %d day(s) - "
                         "one-off, makes the history views fast", len(todo))
            for key in todo:
                _rollup_day(conn, key)
            conn.commit()
    except Exception as exc:
        log.warning("Daily rollup refresh failed: %s", exc)


def _local_day_bounds(day: str) -> tuple:
    """Unix timestamps bounding one LOCAL calendar day: [start, next_start).

    Queries filtered with `date(ts,'unixepoch','localtime') = ?` cannot use the
    ts index - SQLite has to compute the function for every row, which on a
    2.2M-row database is a 1.6s full scan for a single day. A plain ts range is
    indexed and effectively instant.

    Built with datetime rather than arithmetic so the local timezone's own DST
    rules decide the boundaries: the clock-change days are 23 and 25 hours long,
    and assuming 86400 would silently clip or double-count an hour on each.
    """
    d = datetime.strptime(day, "%Y-%m-%d")
    start = datetime(d.year, d.month, d.day)
    nxt   = start + timedelta(days=1)
    return int(start.timestamp()), int(nxt.timestamp())


def _days_in_month(year: int, month: int) -> int:
    nxt = datetime(year + 1, 1, 1) if month == 12 else datetime(year, month + 1, 1)
    return (nxt - datetime(year, month, 1)).days


def _days_in_year(year: int) -> int:
    return (datetime(year + 1, 1, 1) - datetime(year, 1, 1)).days


def _weight_for_days(weights: list, day_strs: list) -> float:
    """Sum of a monthly seasonal curve's per-day share across a specific set of
    calendar dates (YYYY-MM-DD strings) -- NOT an elapsed-since-Jan-1 fraction.
    A fresh install's data doesn't start on 1 Jan, so scaling by "how much of
    the year has elapsed" silently assumes data exists for months that were
    never recorded, understating the projection by however much of the year
    predates the install. Summing the curve's weight only for the days we
    actually have gets this right regardless of when the data starts, whether
    it's contiguous, or whether there are gaps from downtime."""
    total = 0.0
    for d in day_strs:
        y, m, _ = d.split("-")
        y, m = int(y), int(m)
        total += weights[m - 1] / _days_in_month(y, m)
    return total


def _avg_tou_import_rate() -> float:
    """Time-weighted average import rate (p/kWh) across a full day, ignoring
    when THIS household actually imports. Used as the no-battery baseline for
    the solar/battery savings estimate -- a battery deliberately shifts
    imports into cheap windows, so the rate actually paid would understate
    what a no-battery household on the same tariff would really pay."""
    if TARIFF_SOURCE in _VARIABLE_RATE_SOURCES:
        with _db() as conn:
            row = conn.execute("SELECT AVG(import_p) FROM agile_rates").fetchone()
        return float(row[0]) if row and row[0] else TARIFF_IMPORT_P
    if not TARIFF_TOU:
        return TARIFF_IMPORT_P
    covered = 0
    weighted = 0.0
    for w in TARIFF_TOU:
        s = int(w["start"][:2]) * 60 + int(w["start"][3:5])
        e = int(w["end"][:2])   * 60 + int(w["end"][3:5])
        dur = (e - s) if s < e else (1440 - s + e)
        if dur <= 0:
            continue
        weighted += dur * w["rate_p"]
        covered  += dur
    weighted += max(0, 1440 - covered) * TARIFF_IMPORT_P
    return weighted / 1440.0


def _avg_tou_export_rate() -> float:
    """Time-weighted average export rate (p/kWh) across a full day. Used as
    the conservative fallback rate for solar generation not yet recorded when
    projecting the rest of the year -- see _project_year_totals."""
    if TARIFF_SOURCE in _VARIABLE_RATE_SOURCES:
        with _db() as conn:
            row = conn.execute("SELECT AVG(export_p) FROM agile_rates").fetchone()
        return float(row[0]) if row and row[0] else TARIFF_EXPORT_P
    if not TARIFF_TOU:
        return TARIFF_EXPORT_P
    covered = 0
    weighted = 0.0
    for w in TARIFF_TOU:
        s = int(w["start"][:2]) * 60 + int(w["start"][3:5])
        e = int(w["end"][:2])   * 60 + int(w["end"][3:5])
        dur = (e - s) if s < e else (1440 - s + e)
        if dur <= 0:
            continue
        weighted += dur * w.get("export_rate_p", TARIFF_EXPORT_P)
        covered  += dur
    weighted += max(0, 1440 - covered) * TARIFF_EXPORT_P
    return weighted / 1440.0


def _yr_savings_p(home_kwh: float, import_cost_p: float, export_income_p: float) -> float:
    """What you'd have paid buying all Home kWh from the grid at the no-battery
    average rate, versus what you actually paid. Standing charge cancels out
    of this comparison -- you'd pay it either way, solar or not."""
    return home_kwh * _avg_tou_import_rate() - import_cost_p + export_income_p


def _remaining_import_export_kwh(year: int, day_strs: list,
                                  annual_home_kwh: float, annual_solar_kwh: float) -> tuple:
    """Estimate import/export kWh for the days of `year` NOT already recorded
    (`day_strs`), by netting the seasonal curves' monthly consumption against
    solar month by month: that month's solar first offsets that month's
    consumption, only the shortfall becomes import, only the surplus becomes
    export. This is deliberately simpler than modelling battery timing within
    a day/month -- it's a coarse monthly balance, not an hour-by-hour
    simulation -- but it captures the real seasonal asymmetry (winter's low
    solar means most consumption becomes import; shoulder months net mostly
    to export) using the curves already driving the annual kWh totals, with
    no new data or per-household calibration needed."""
    recorded_per_month = [0] * 13
    for d in day_strs:
        recorded_per_month[int(d[5:7])] += 1
    import_kwh = 0.0
    export_kwh = 0.0
    for m in range(1, 13):
        dim = _days_in_month(year, m)
        remaining_days = dim - recorded_per_month[m]
        if remaining_days <= 0:
            continue
        frac    = remaining_days / dim
        cons_m  = annual_home_kwh  * _YR_CONSUMPTION_WEIGHTS[m - 1] * frac
        solar_m = annual_solar_kwh * _YR_SOLAR_WEIGHTS[m - 1]       * frac
        if solar_m >= cons_m:
            export_kwh += solar_m - cons_m
        else:
            import_kwh += cons_m - solar_m
    return import_kwh, export_kwh


# How the rest of the current year is estimated (tester feedback, Dec 2026).
# The seasonal curves alone priced every remaining day by netting generic
# monthly solar against consumption: winter came out as pure import at the
# all-day average rate with no export at all - blind to a battery charging in
# the cheap window and exporting in the evening, so a Flux household's
# December was projected far too dear. Real money per day is better evidence
# than any model of it, so in order of preference a remaining day uses:
#   1. the same date last year, scaled by how this year compares with last
#      year over the recent window (import and export scaled separately - net
#      can sit near zero, where a ratio blows up);
#   2. the household's own recent per-day import and export, for days near
#      enough to today that the season has not moved on;
#   3. the seasonal curves, only for days far from any real data - a fresh
#      summer install must not price its January at a June rate.
_YR_RECENT_DAYS     = 30          # most recent complete days that set the per-day rate
_YR_RECENT_MIN_DAYS = 14          # fewer than this and the recent rate is not used
_YR_RECENT_LOOKBACK = 45          # how far back to look for those days
_YR_RECENT_REACH    = 31          # remaining days within this many days of today use it
_YR_RATIO_MIN, _YR_RATIO_MAX = 0.5, 2.0


def _yr_last_year(day: str):
    """The same calendar date a year earlier; None for 29 Feb."""
    if day[5:] == "02-29":
        return None
    return f"{int(day[:4]) - 1}{day[4:]}"


def _yr_day_data(days: list, home_fn) -> dict:
    """{day: {home, solar, imp, exp}} for those of `days` with a daily_totals
    row. imp/exp are None where the day has no daily_costs row yet."""
    days = sorted(set(d for d in days if d))
    if not days:
        return {}
    out = {}
    try:
        with _db() as conn:
            for i in range(0, len(days), 500):
                chunk = days[i:i + 500]
                ph = ",".join("?" * len(chunk))
                for r in conn.execute(
                        f"SELECT t.day, t.s, t.gi, t.go_, t.bc, t.bd, t.p, "
                        f"c.import_cost_p AS imp, c.export_income_p AS exp "
                        f"FROM daily_totals t LEFT JOIN daily_costs c ON c.date = t.day "
                        f"WHERE t.day IN ({ph})", chunk):
                    out[r["day"]] = {
                        "home":  home_fn(r),
                        # Same as the year review's solar: plug-in included.
                        "solar": (r["s"] or 0) + (r["p"] or 0),
                        "imp":   r["imp"],
                        "exp":   r["exp"],
                    }
    except Exception as e:
        log.warning("Year projection: day data read failed: %s", e)
    return out


def _project_year_totals(year: int, daily_rows: list, total_solar: float, home_fn) -> dict:
    """Extend actual year-to-date totals into a full-year estimate. Every
    complete day already recorded uses its real data; the rest of the year,
    today included (it is still part-way through), is estimated - see the
    notes above _YR_RECENT_DAYS. A completed past year is 100% real data and
    needs no projection at all."""
    now = datetime.now()
    is_current_year = (year == now.year)
    data_days  = len(daily_rows)
    total_home = sum(home_fn(r) for r in daily_rows)
    base = {"data_days": data_days, "min_data_days": _YR_MIN_DATA_DAYS,
            "currency_symbol": TARIFF_CURRENCY}

    if not _tariff_configured():
        return {**base, "is_final": not is_current_year,
                "has_enough_data": data_days >= _YR_MIN_DATA_DAYS,
                "net_cost_p": None, "savings_p": None}

    if not is_current_year:
        actual   = _get_costs_for_period("year", str(year))
        import_p = actual.get("import_cost_p",   0) or 0
        export_p = actual.get("export_income_p", 0) or 0
        return {**base, "is_final": True, "has_enough_data": True,
                "net_cost_p":       actual.get("net_cost_p"),
                "savings_p":        round(_yr_savings_p(total_home, import_p, export_p), 2),
                "annual_home_kwh":  round(total_home, 0),
                "annual_solar_kwh": round(total_solar, 0)}

    # Today is still accumulating (its evening export, say, has not happened
    # yet), so it is not "to date" - it is estimated like any other day left.
    today     = now.strftime("%Y-%m-%d")
    past_rows = [r for r in daily_rows if r["day"] != today]
    past_days = [r["day"] for r in past_rows]

    if len(past_rows) < _YR_MIN_DATA_DAYS:
        actual = _get_costs_for_period("year", str(year))
        return {**base, "is_final": False, "has_enough_data": False,
                "net_cost_p": actual.get("net_cost_p"), "savings_p": None}

    past_home  = sum(home_fn(r) for r in past_rows)
    past_solar = total_solar - sum((r["s"] or 0) + (r["p"] or 0)
                                   for r in daily_rows if r["day"] == today)

    # Curve-based annual totals: the last-resort estimate for remaining days
    # with no real data to go on. A user's annual override stands in for the
    # curve here and ONLY here - it fills the days that have no real data, so
    # once a full year of real data exists it no longer affects anything.
    w_solar = max(_weight_for_days(_YR_SOLAR_WEIGHTS,       past_days), 0.01)
    w_cons  = max(_weight_for_days(_YR_CONSUMPTION_WEIGHTS, past_days), 0.01)
    curve_home  = YR_CONSUMPTION_OVERRIDE_KWH or (past_home  / w_cons)
    curve_solar = YR_SOLAR_OVERRIDE_KWH       or (past_solar / w_solar)

    jan1 = datetime(year, 1, 1)
    all_days  = [(jan1 + timedelta(days=i)).strftime("%Y-%m-%d")
                 for i in range(_days_in_year(year))]
    past_set  = set(past_days)
    remaining = [d for d in all_days if d not in past_set]

    recent_cand = [(now - timedelta(days=i)).strftime("%Y-%m-%d")
                   for i in range(1, _YR_RECENT_LOOKBACK + 1)]
    ly_needed = [_yr_last_year(d) for d in remaining + recent_cand]
    ly_needed = [d for d in ly_needed if d]
    _ensure_daily_costs(recent_cand + ly_needed)

    to_date = _yr_day_data(past_days, home_fn)
    recent  = _yr_day_data(recent_cand, home_fn)
    ly_data = _yr_day_data(ly_needed, home_fn)

    import_p = sum((v["imp"] or 0) for v in to_date.values())
    export_p = sum((v["exp"] or 0) for v in to_date.values())

    window = [d for d in recent_cand
              if d in recent and recent[d]["imp"] is not None][:_YR_RECENT_DAYS]
    have_recent = len(window) >= _YR_RECENT_MIN_DAYS
    rec_imp = sum(recent[d]["imp"] for d in window) / len(window) if have_recent else 0.0
    rec_exp = sum(recent[d]["exp"] for d in window) / len(window) if have_recent else 0.0

    pairs = []
    for d in window:
        ly = _yr_last_year(d)
        if ly and ly in ly_data and ly_data[ly]["imp"] is not None:
            pairs.append((d, ly))

    def _ratio(key):
        if len(pairs) < _YR_RECENT_MIN_DAYS:
            return 1.0
        this = sum(recent[d][key]  for d, _ in pairs)
        last = sum(ly_data[l][key] for _, l in pairs)
        if last < len(pairs):     # under 1p a day last year: nothing to scale by
            return 1.0
        return min(max(this / last, _YR_RATIO_MIN), _YR_RATIO_MAX)

    r_imp, r_exp = _ratio("imp"), _ratio("exp")

    rem_home = rem_solar = 0.0
    curve_days = set()
    for d in remaining:
        ly  = _yr_last_year(d)
        lyd = ly_data.get(ly) if ly else None
        if lyd:
            rem_home  += lyd["home"]
            rem_solar += lyd["solar"]
        else:
            rem_home  += curve_home  * _weight_for_days(_YR_CONSUMPTION_WEIGHTS, [d])
            rem_solar += curve_solar * _weight_for_days(_YR_SOLAR_WEIGHTS,       [d])
        if lyd and lyd["imp"] is not None:
            import_p += lyd["imp"] * r_imp
            export_p += (lyd["exp"] or 0) * r_exp
        elif have_recent and abs((datetime.strptime(d, "%Y-%m-%d") - now).days) <= _YR_RECENT_REACH:
            import_p += rec_imp
            export_p += rec_exp
        else:
            curve_days.add(d)

    if curve_days:
        rec_set = [d for d in all_days if d not in curve_days]
        c_imp, c_exp = _remaining_import_export_kwh(year, rec_set, curve_home, curve_solar)
        import_p += c_imp * _avg_tou_import_rate()
        export_p += c_exp * _avg_tou_export_rate()

    # Never below what has already happened this year, today's part included.
    annual_home_kwh  = max(past_home  + rem_home,  total_home)
    annual_solar_kwh = max(past_solar + rem_solar, total_solar)

    # Standing charge is a flat daily fee, not seasonal -- no curve needed,
    # just the current rate across the full year.
    standing_p = TARIFF_STANDING_P * _days_in_year(year)

    return {**base, "is_final": False, "has_enough_data": True,
            "net_cost_p":       round(import_p + standing_p - export_p, 2),
            "savings_p":        round(_yr_savings_p(annual_home_kwh, import_p, export_p), 2),
            "annual_home_kwh":  round(annual_home_kwh, 0),
            "annual_solar_kwh": round(annual_solar_kwh, 0)}


def _year_review_data(year: int) -> dict:
    year_str = str(year)
    _ensure_daily_totals()
    # Back-fill the year's costs BEFORE reading them below. The cost rows are
    # read once at the top, but the back-fill used to be triggered later, from
    # _project_year_totals - so the very first view of a year read an empty
    # daily_costs and showed £0 on every best/worst tile, correcting itself only
    # on a refresh. Idempotent, and a no-op once the rows exist.
    _ensure_daily_costs(_dates_for_period("year", year_str))
    with _db() as conn:
        # Daily totals: last snapshot per day holds the inverter's final register values.
        # Same "last per day" pattern as api_history to avoid midnight carryover.
        # Today IS included here. The per-metric split below decides which tiles
        # may use today's partial (still-accumulating) totals: "record high"
        # tiles count today, "lowest day" tiles exclude it so a part-day doesn't
        # masquerade as the minimum.
        # `p` is plug-in (EcoFlow) energy for the day. Days before it was
        # installed have no plugin_w rows, so they contribute 0 and every past
        # year is bit-for-bit unchanged -- which is what makes this safe to apply
        # here rather than only going forward.
        # Reads the daily_totals rollup - see the note in api_history. The day
        # column is a 'YYYY-MM-DD' string, so the year is a prefix match on the
        # primary key rather than a function over every snapshot row.
        daily_rows = list(conn.execute(
            "SELECT day, s, gi, go_, bc, bd, p, ev, hp FROM daily_totals "
            "WHERE day LIKE ? ORDER BY day",
            (year_str + "-%",)
        ))
        cost_rows = list(conn.execute(
            "SELECT date, import_cost_p, export_income_p FROM daily_costs "
            "WHERE strftime('%Y', date) = ?",
            (year_str,)
        ))

    costs = {r["date"]: dict(r) for r in cost_rows}

    # daily_costs only gets today's row written at end of day, so for the current
    # year splice in the live in-memory accumulators so today's tiles can show
    # their running £ income / cost too.
    today = datetime.now().strftime("%Y-%m-%d")
    if year == datetime.now().year:
        costs[today] = {"import_cost_p":   _today_import_cost_p,
                        "export_income_p": _today_export_income_p}

    def _home(r):
        s  = r["s"]  or 0; gi = r["gi"] or 0; go = r["go_"] or 0
        bc = r["bc"] or 0; bd = r["bd"] or 0
        p  = r["p"]  or 0          # plug-in solar the inverter cannot see
        return max(0.0, s + p + gi + bd - go - bc)

    def _pick(pairs, top):
        if not pairs:
            return None
        day, val = (max if top else min)(pairs, key=lambda x: x[1])
        c = costs.get(day, {})
        return {"date": day, "kwh": round(val, 2),
                "import_cost_p":   round(float(c.get("import_cost_p",   0) or 0), 2),
                "export_income_p": round(float(c.get("export_income_p", 0) or 0), 2)}

    # Two candidate sets. "record high" tiles (best solar/export, worst import,
    # highest demand) count today; "lowest day" tiles (worst solar, most
    # efficient home) exclude it so a still-accumulating part-day can't win.
    def _rows(include_today):
        return daily_rows if include_today else [r for r in daily_rows if r["day"] != today]

    _all  = _rows(True)
    _past = _rows(False)

    # Best/worst solar days and the annual total count ALL generation, plug-in
    # included -- a day is not a worse solar day because some of the sun landed
    # on panels the inverter cannot meter.
    def _solar(r): return (r["s"] or 0) + (r["p"] or 0)
    solar_best  = [(r["day"], _solar(r)) for r in _all  if _solar(r) > 0.1]
    solar_worst = [(r["day"], _solar(r)) for r in _past if _solar(r) > 0.1]
    import_days = [(r["day"], r["gi"] ) for r in _all  if (r["gi"] or 0) > 0.1]
    export_days = [(r["day"], r["go_"]) for r in _all  if (r["go_"]or 0) > 0.1]
    home_high   = [(r["day"], _home(r)) for r in _all  if _home(r)      > 0.1]
    home_eff    = [(r["day"], _home(r)) for r in _past if _home(r)      > 0.1]

    # Carbon offset: total solar generated this year (today included) displaces
    # grid electricity, giving CO2 avoided and its tree / car-mile equivalents.
    total_solar = sum(_solar(r) for r in daily_rows)
    co2_kg      = total_solar * _CO2_KG_PER_KWH

    projection = _project_year_totals(year, daily_rows, total_solar, _home)

    return {
        "year":       year,
        "data_days":  len(daily_rows),
        "solar":      {"best": _pick(solar_best,  True),  "worst": _pick(solar_worst, False)},
        "export":     {"best": _pick(export_days, True)},
        "import":     {"worst": _pick(import_days, True)},
        "home":       {"best": _pick(home_eff,    False), "worst": _pick(home_high,   True)},
        "carbon":     {"solar_kwh": round(total_solar, 0),
                       "co2_kg":    round(co2_kg, 1),
                       "trees":     round(co2_kg / _CO2_KG_PER_TREE),
                       "miles":     round(co2_kg / _CO2_KG_PER_MILE)},
        "projection": projection,
        # EV charging and heat pump energy for the year (#62). Both are already
        # inside the home figures above; these say how much of Home they were.
        "loads":      {"ev_kwh": round(sum(r["ev"] or 0 for r in daily_rows), 1),
                       "hp_kwh": round(sum(r["hp"] or 0 for r in daily_rows), 1)},
        "currency_symbol": TARIFF_CURRENCY,
    }


@app.route("/api/year_review")
def api_year_review():
    now_year = datetime.now().year
    try:
        year = int(request.args.get("year", now_year))
    except ValueError:
        return jsonify({"ok": False, "error": "invalid year"}), 400
    ttl = _YR_TTL_CURRENT if year == now_year else _YR_TTL_PAST
    cached, fetched = _yr_cache.get(year, (None, 0))
    if cached and (time.time() - fetched) < ttl:
        return jsonify(cached)
    try:
        data = _year_review_data(year)
    except Exception as exc:
        log.warning("Year review query failed: %s", exc)
        return jsonify({"ok": False, "error": str(exc)}), 500
    # Do not cache a part-computed answer for 24 hours - a year viewed while its
    # costs are still back-filling would stay wrong until the TTL expired.
    pending = _costs_pending()
    if pending:
        data = dict(data)
        data["costs_pending_days"] = pending
    else:
        _yr_cache[year] = (data, time.time())
    return jsonify(data)


@app.route("/api/power")
def api_power():
    """Per-minute averaged power (W) for a single day.
    Signed: battery charging and grid export are negative (cost to user)."""
    day = request.args.get("day", "")
    if not day:
        return jsonify({"ok": False, "error": "day required"}), 400
    try:
        t0, t1 = _local_day_bounds(day)
    except ValueError:
        return jsonify({"ok": False, "error": "bad day format, expected YYYY-MM-DD"}), 400

    with _db() as conn:
        rows = conn.execute("""
            SELECT
                (ts / 60) * 60                                          AS t,
                ROUND(AVG(solar_w))                                     AS solar_w,
                ROUND(AVG(home_w))                                      AS home_w,
                ROUND(AVG(CASE WHEN battery_charging = 1
                               THEN -CAST(battery_w AS REAL)
                               ELSE  CAST(battery_w AS REAL) END))     AS battery_w,
                ROUND(AVG(CASE WHEN grid_importing = 1
                               THEN -CAST(grid_w AS REAL)
                               ELSE  CAST(grid_w AS REAL) END))        AS grid_w,
                ROUND(AVG(CASE WHEN soc BETWEEN 0 AND 100 THEN soc END)) AS soc,
                ROUND(AVG(plugin_w))                                    AS plugin_w,
                ROUND(AVG(ev_w))                                        AS ev_w,
                ROUND(AVG(hp_w))                                        AS hp_w,
                ROUND(AVG(grid_v),  1)                                  AS grid_v,
                ROUND(AVG(grid_hz), 2)                                  AS grid_hz
            FROM snapshots
            WHERE ts >= ? AND ts < ?
            GROUP BY ts / 60
            ORDER BY t
        """, (t0, t1)).fetchall()

    return jsonify({"ok": True, "day": day, "points": [dict(r) for r in rows],
                    "plugin_kwh": round(_plugin_kwh_for_day(day), 2),
                    "ev_kwh": round(_load_kwh_for_day("ev_w", day), 2),
                    "hp_kwh": round(_load_kwh_for_day("hp_w", day), 2)})

@app.route("/healthz")
def healthz():
    """Liveness probe for Docker / orchestrators. Returns 200 whenever the web
    app is up, regardless of inverter connectivity — inverter state is reported
    separately by /api/data (which returns 503 when the inverter is unreachable,
    making it unsuitable as a container health check)."""
    return jsonify({"ok": True, "version": APP_VERSION}), 200


@app.route("/")
def index():
    return send_from_directory(str(Path(__file__).parent), "dashboard.html")

@app.route("/manifest.json")
def manifest():
    return send_from_directory(str(Path(__file__).parent), "manifest.json")

@app.route("/sw.js")
def service_worker():
    resp = make_response(send_from_directory(str(Path(__file__).parent), "sw.js"))
    resp.headers["Content-Type"] = "application/javascript"
    resp.headers["Service-Worker-Allowed"] = "/"
    return resp

@app.route("/icons/<path:filename>")
def icons(filename):
    return send_from_directory(str(Path(__file__).parent / "icons"), filename)

# ── Alexa skill (Echo Show) ───────────────────────────────────────────────────
# A private custom skill whose HTTPS endpoint is this server's /alexa, reached
# through the same Cloudflare Tunnel as the dashboard. Answers spoken questions
# from the live cache and, on devices with a screen, opens /echo full-screen via
# the Alexa Web API for Games (the dashboard plus a small bridge script that
# lets voice switch views). Quick charge / discharge by voice is off unless
# [alexa] allow_control = yes.
#
# Every request is verified the way Amazon requires of a self-hosted endpoint:
# signing certificate URL, certificate chain to a trusted root issued for
# echo-api.amazon.com, SHA-256 body signature, a 150 s timestamp window, and
# our own skill ID. Anything that fails is rejected, so the public URL cannot
# be used to drive the inverter.
try:
    from cryptography import x509 as _x509                                     # type: ignore
    from cryptography.hazmat.primitives import hashes as _hashes               # type: ignore
    from cryptography.hazmat.primitives.asymmetric import padding as _padding  # type: ignore
    from cryptography.x509.verification import PolicyBuilder as _PolicyBuilder, Store as _Store  # type: ignore
    _ALEXA_CRYPTO = True
except Exception:
    _ALEXA_CRYPTO = False

ALEXA_HTML_CDN        = "https://cdn.html.games.alexa.a2z.com"
_ALEXA_MAX_SKEW_S     = 150
_ALEXA_HTML_TIMEOUT_S = 1800   # longest idle time the Echo allows an HTML app
_ALEXA_LIVE, _ALEXA_HIST = {"view": "live"}, {"view": "history"}
_ALEXA_VIEWS = {               # VIEW_NAME slot value -> message for the /echo bridge
    "live": _ALEXA_LIVE, "live view": _ALEXA_LIVE, "home": _ALEXA_LIVE,
    "dashboard": _ALEXA_LIVE, "flow": _ALEXA_LIVE,
    "history": _ALEXA_HIST, "graph": _ALEXA_HIST, "graphs": _ALEXA_HIST, "chart": _ALEXA_HIST,
    "costs": _ALEXA_HIST, "solar split": _ALEXA_HIST, "tariff": _ALEXA_HIST,
    "hourly": {"view": "hourly"}, "power graph": {"view": "hourly"}, "today": {"view": "hourly"},
    "year in review": {"view": "yr-review"}, "year": {"view": "yr-review"},
    "forecast": {"view": "live", "modal": "forecast"},
    "solar forecast": {"view": "live", "modal": "forecast"},
    "battery": {"view": "live", "modal": "battery"},
    "battery detail": {"view": "live", "modal": "battery"},
    "battery cells": {"view": "live", "modal": "battery"},
    "schedule": {"view": "schedule"}, "scheduler": {"view": "schedule"},
}
# COST_PERIOD slot values: (history period, how many periods back)
_ALEXA_PERIOD_BASE = {
    "today": ("day", 0), "yesterday": ("day", 1),
    "this week": ("week", 0), "last week": ("week", 1),
    "this month": ("month", 0), "last month": ("month", 1),
    "this year": ("year", 0), "last year": ("year", 1),
}
_ALEXA_CONFIRM_S = 120          # how long a "switch to storage mode?" question stays open
_alexa_chain_cache: dict = {}   # cert URL -> (leaf, intermediates)
_alexa_roots = None


class AlexaVerifyError(Exception):
    pass


def _alexa_cert_url_ok(url: str) -> bool:
    """Amazon's rules for SignatureCertChainUrl."""
    try:
        u = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    path = u.path
    while "/./" in path:
        path = path.replace("/./", "/")
    return (u.scheme.lower() == "https"
            and (u.hostname or "").lower() == "s3.amazonaws.com"
            and u.port in (None, 443)
            and path.startswith("/echo.api/")
            and "/../" not in path)


def _alexa_trust_roots() -> list:
    """System CA bundle (certifi as a fallback), loaded once."""
    global _alexa_roots
    if _alexa_roots is None:
        roots, paths = [], ssl.get_default_verify_paths()
        candidates = [paths.cafile, paths.openssl_cafile, "/etc/ssl/certs/ca-certificates.crt"]
        try:
            import certifi   # type: ignore
            candidates.append(certifi.where())
        except Exception:
            pass
        for f in candidates:
            if f and os.path.isfile(f):
                try:
                    roots = _x509.load_pem_x509_certificates(Path(f).read_bytes())
                    break
                except Exception as exc:
                    log.debug("Alexa: could not load CA bundle %s (%s)", f, exc)
        _alexa_roots = roots
    return _alexa_roots


def _alexa_fetch_chain(url: str):
    if url not in _alexa_chain_cache:
        with urllib.request.urlopen(url, timeout=5) as r:
            certs = _x509.load_pem_x509_certificates(r.read())
        if not certs:
            raise AlexaVerifyError("empty certificate chain")
        _alexa_chain_cache[url] = (certs[0], certs[1:])
    return _alexa_chain_cache[url]


def _alexa_verify(headers, body: bytes, payload: dict, now: float = None) -> None:
    """Raise AlexaVerifyError unless this is a genuine request for our skill."""
    if not _ALEXA_CRYPTO:
        raise AlexaVerifyError("the cryptography package is not installed")
    url = headers.get("SignatureCertChainUrl", "")
    sig = headers.get("Signature-256", "")
    if not url or not sig:
        raise AlexaVerifyError("missing signature headers")
    if not _alexa_cert_url_ok(url):
        raise AlexaVerifyError(f"untrusted certificate URL {url!r}")
    try:
        leaf, intermediates = _alexa_fetch_chain(url)
        roots = _alexa_trust_roots()
        if not roots:
            raise AlexaVerifyError("no trusted root certificates available")
        verifier = (_PolicyBuilder().store(_Store(roots))
                    .build_server_verifier(_x509.DNSName("echo-api.amazon.com")))
        verifier.verify(leaf, intermediates)   # chain, validity dates and SAN
        leaf.public_key().verify(base64.b64decode(sig), body,
                                 _padding.PKCS1v15(), _hashes.SHA256())
    except AlexaVerifyError:
        raise
    except Exception as exc:
        raise AlexaVerifyError(f"signature check failed: {exc}") from exc

    ts = str((payload.get("request") or {}).get("timestamp", ""))
    try:
        sent = datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        raise AlexaVerifyError(f"bad timestamp {ts!r}")
    if abs((now if now is not None else time.time()) - sent) > _ALEXA_MAX_SKEW_S:
        raise AlexaVerifyError("request timestamp is too old")

    system = (payload.get("context") or {}).get("System") or {}
    app_id = ((system.get("application") or {}).get("applicationId")
              or ((payload.get("session") or {}).get("application") or {}).get("applicationId"))
    if app_id != ALEXA_SKILL_ID:
        raise AlexaVerifyError(f"request is for a different skill ({app_id})")


# ·· Speech helpers ···········································································

def _say_w(w) -> str:
    w = abs(int(w or 0))
    return f"{w / 1000:.1f} kilowatts" if w >= 1000 else f"{w} watts"


def _say_num(k) -> str:
    k = float(k or 0)
    return f"{k:.0f}" if abs(k) >= 100 else f"{k:.1f}"


def _say_kwh(k) -> str:
    return f"{_say_num(k)} kilowatt hours"


_CURRENCY_WORDS = {"£": ("pound", "pounds", "penny", "pence"),
                   "€": ("euro", "euros", "cent", "cents"),
                   "$": ("dollar", "dollars", "cent", "cents")}


def _say_money(cur: str, pence) -> str:
    """Money the way it's spoken: '42 pounds 10', '85 pence', '3 pounds and 5 pence'."""
    p = int(abs(float(pence or 0)) + 0.5)
    w = _CURRENCY_WORDS.get(cur)
    if not w:
        return f"{cur}{p / 100:.2f}"
    major, minor = divmod(p, 100)
    small = f"{minor} {w[2] if minor == 1 else w[3]}"
    if not major:
        return small
    s = f"{major} {w[0] if major == 1 else w[1]}"
    if minor >= 10:
        return f"{s} {minor}"
    return f"{s} and {small}" if minor else s


def _say_rate(p) -> str:
    """A unit rate in pence (cents) per kWh."""
    unit = (_CURRENCY_WORDS.get(TARIFF_CURRENCY) or ("", "", "", "pence"))[3]
    p = float(p or 0)
    num = f"{abs(p):.1f}".rstrip("0").rstrip(".")
    return f"{'minus ' if p < 0 else ''}{num} {unit} a kilowatt hour"


def _say_time(t) -> str:
    """A clock time as spoken: '2 am', '6:30 pm', 'midnight'."""
    if (t.hour, t.minute) == (0, 0):
        return "midnight"
    if (t.hour, t.minute) == (12, 0):
        return "midday"
    h = t.hour % 12 or 12
    sfx = "am" if t.hour < 12 else "pm"
    return f"{h} {sfx}" if t.minute == 0 else f"{h}:{t.minute:02d} {sfx}"


def _say_hhmm(hhmm: str) -> str:
    h, m = (int(x) for x in hhmm.split(":")[:2])
    return _say_time(datetime(2000, 1, 1, h, m))


def _ordinal(n: int) -> str:
    sfx = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{sfx}"


def _say_date(d, today) -> str:
    if d == today:
        return "today"
    if d == today - timedelta(days=1):
        return "yesterday"
    if (d.year, d.month) == (today.year, today.month):
        return f"{d:%A} the {_ordinal(d.day)}"
    return f"{_ordinal(d.day)} of {d:%B}" + ("" if d.year == today.year else f" {d.year}")


def _say_duration(hours: float) -> str:
    mins = hours * 60
    if mins < 55:
        return f"about {max(5, int(round(mins / 5)) * 5)} minutes"
    if hours >= 10:
        return f"about {int(round(hours))} hours"
    half = round(hours * 2) / 2
    whole = int(half)
    if half != whole:
        return f"about {whole} and a half hours"
    return f"about {whole} hour" + ("" if whole == 1 else "s")


def _say_mass(kg: float) -> str:
    return f"{kg / 1000:.1f} tonnes" if kg >= 1000 else f"{kg:.0f} kilograms"


# ·· UK dates and calendar periods ············································

def _uk_dst(utc: datetime) -> bool:
    """British Summer Time: from 01:00 UTC on the last Sunday of March to 01:00
    UTC on the last Sunday of October."""
    def last_sunday(month):
        d = datetime(utc.year, month, 31, 1)      # March and October both have 31 days
        return d - timedelta(days=(d.weekday() + 1) % 7)
    return last_sunday(3) <= utc < last_sunday(10)


def _alexa_now(ts: float = None) -> datetime:
    """Wall-clock time in Europe/London. Worked out here rather than with
    zoneinfo, so it needs no time-zone database (Windows has none)."""
    utc = datetime.fromtimestamp(time.time() if ts is None else ts, timezone.utc)
    utc = utc.replace(tzinfo=None)
    return utc + timedelta(hours=1) if _uk_dst(utc) else utc


def _alexa_period(label: str, today, back: int = 0) -> dict:
    """The calendar dates a spoken period covers. Weeks start on Monday; 'this'
    periods run from their start to today, 'last' ones are the whole previous
    period. `back` steps that many periods further back (for comparisons)."""
    kind, n = _ALEXA_PERIOD_BASE[label]
    n += back
    if kind == "day":
        start = end = today - timedelta(days=n)
        key = start.isoformat()
    elif kind == "week":
        start = today - timedelta(days=today.weekday() + 7 * n)
        end = start + timedelta(days=6)
        key = start.isoformat()
    elif kind == "month":
        y, m = divmod(today.year * 12 + today.month - 1 - n, 12)
        start = today.replace(year=y, month=m + 1, day=1)
        y2, m2 = divmod(y * 12 + m + 1, 12)
        end = start.replace(year=y2, month=m2 + 1) - timedelta(days=1)
        key = start.strftime("%Y-%m")
    else:
        start = today.replace(year=today.year - n, month=1, day=1)
        end = start.replace(month=12, day=31)
        key = str(start.year)
    if back:
        if n == 1:
            label = {"day": "yesterday", "week": "last week", "month": "last month",
                     "year": "last year"}[kind]
        else:
            label = {"day": _say_date(start, today), "week": "the week before",
                     "month": f"{start:%B}", "year": str(start.year)}[kind]
    return {"label": label, "period": kind, "back": n, "key": key,
            "start": start, "end": min(end, today), "to_date": n == 0}


def _alexa_when(p: dict) -> str:
    """'This month so far', 'Last week' - the start of a spoken answer."""
    s = p["label"][0].upper() + p["label"][1:]
    return s + " so far" if p["to_date"] else s


def _alexa_period_slot(intent: str, slots: dict, default: str = "today",
                       name: str = "period") -> dict:
    """The period a request is about, with what was heard and whether it was
    assumed - logged so a misheard period can be diagnosed."""
    slot = slots.get(name) or {}
    label = _alexa_slot_match(slot, _ALEXA_PERIOD_BASE)
    p = _alexa_period(label or default, _alexa_now().date())
    p["assumed"] = label is None
    log.info("Alexa: %s period heard=%r -> %s (%s to %s)%s", intent, slot.get("value") or "",
             p["label"], p["start"], p["end"], " [assumed]" if p["assumed"] else "")
    return p


def _alexa_row(p: dict) -> "dict | None":
    rows = _history_rows(p["period"], 0, (p["start"].isoformat(), p["end"].isoformat()))
    return rows[0] if rows else None


def _alexa_history_view(p: dict) -> dict:
    return {"view": "history", "period": p["period"], "offset": p["back"]}


def _alexa_timed(fn, timeout: float):
    """Run a slow read (the inverter, the BMS) in a thread, so it can't push the
    reply past Alexa's 8 second limit."""
    box: dict = {}

    def run():
        try:
            box["v"] = fn()
        except Exception as exc:
            box["e"] = exc
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout)
    if "e" in box:
        raise box["e"]
    if "v" not in box:
        raise TimeoutError(f"no answer within {timeout:.0f}s")
    return box["v"]


_alexa_ctrl = {"ts": 0.0, "state": None}


def _alexa_control_state(max_age: float = 60) -> "dict | None":
    """The inverter's settings (mode, reserve, EPS), read at most once a minute."""
    if _alexa_ctrl["state"] and time.time() - _alexa_ctrl["ts"] < max_age:
        return _alexa_ctrl["state"]
    try:
        st = _alexa_timed(_read_control_state, 5.0)
    except Exception as exc:
        log.info("Alexa: inverter settings not read (%s)", exc)
        return None
    if not st.get("ok"):
        return None
    _alexa_ctrl.update(ts=time.time(), state=st)
    return st


def _alexa_reserve() -> "tuple[int, bool]":
    """Battery reserve percent, and whether it was actually read."""
    st = _alexa_control_state()
    if st and st.get("soc_reserve") is not None:
        return int(st["soc_reserve"]), True
    return (SCHEDULER_BASELINE_SOC_RESERVE if SCHEDULER_ENABLED else 4), False


# ·· Live answers ·············································································

def _alexa_live() -> dict:
    with _lock:
        data = dict(_cached) if _cached else {}
    now = time.time()
    data["quick_charge_active"]    = _quick_charge_until    > now
    data["quick_discharge_active"] = _quick_discharge_until > now
    if data and ECOFLOW_ENABLED:
        # Added for /api/data rather than kept in the cache, so add it here too
        try:
            data["plugin_w"]     = _ef_snapshot()["power_w"] or 0
            data["plugin_today"] = round(_plugin_kwh_today(), 2)
        except Exception as exc:
            log.debug("Alexa: plug-in solar not read (%s)", exc)
    return data


def _alexa_battery_text(d: dict) -> str:
    s = f"The battery is at {d.get('soc', 0)} percent"
    cap = _battery_capacity_kwh()
    if cap:
        s += f", about {cap * (d.get('soc') or 0) / 100:.1f} kilowatt hours"
    if d.get("battery_charging"):
        s += f", charging at {_say_w(d.get('battery_w'))}"
    elif d.get("battery_discharging"):
        s += f", discharging at {_say_w(d.get('battery_w'))}"
    else:
        s += ", and idle"
    return s + "."


def _alexa_solar_text(d: dict) -> str:
    solar_w = (d.get("solar_w") or 0) + (d.get("plugin_w") or 0)
    today   = (d.get("solar_today") or 0) + (d.get("plugin_today") or 0)
    return f"Solar is making {_say_w(solar_w)} right now, and {_say_kwh(today)} so far today."


def _alexa_home_text(d: dict) -> str:
    home_w = (d.get("home_w") or 0) + (d.get("plugin_w") or 0)
    return f"The house is using {_say_w(home_w)}."


def _alexa_grid_text(d: dict) -> str:
    if d.get("grid_importing"):
        now = f"You're importing {_say_w(d.get('grid_w'))} from the grid."
    elif d.get("grid_exporting"):
        now = f"You're exporting {_say_w(d.get('grid_w'))} to the grid."
    else:
        now = "Nothing is going to or from the grid."
    return (f"{now} Today you've imported {_say_kwh(d.get('grid_in_today'))} "
            f"and exported {_say_kwh(d.get('grid_out_today'))}.")


def _alexa_today_text(d: dict) -> str:
    s = (f"Today, solar has made {_say_kwh(d.get('solar_today'))}. "
         f"You've imported {_say_kwh(d.get('grid_in_today'))} "
         f"and exported {_say_kwh(d.get('grid_out_today'))}.")
    cur = d.get("currency_symbol") or ""
    if d.get("import_cost_p") is not None and cur:
        s += f" Imports have cost about {_say_money(cur, d['import_cost_p'])}"
        if d.get("export_income_p"):
            s += f" and exports have earned {_say_money(cur, d['export_income_p'])}"
        s += "."
    return s


def _alexa_summary_text(d: dict) -> str:
    s = (f"{_alexa_battery_text(d)} Solar is making {_say_w(d.get('solar_w'))} "
         f"and the house is using {_say_w(d.get('home_w'))}.")
    # Today's costs so far: import, standing charge, export credit, net
    c = _get_costs_for_period("day", datetime.now().strftime("%Y-%m-%d"))
    if c:
        cur, net = TARIFF_CURRENCY, c.get("net_cost_p") or 0
        parts = [f"import {_say_money(cur, c.get('import_cost_p'))}"]
        if c.get("standing_charge_p"):
            parts.append(f"standing charge {_say_money(cur, c['standing_charge_p'])}")
        if c.get("export_income_p"):
            parts.append(f"export credit {_say_money(cur, c['export_income_p'])}")
        s += f" Today so far: {', '.join(parts)}, so "
        s += f"{_say_money(cur, net)} net." if net >= 0 else f"you're {_say_money(cur, net)} in credit."
    return s


def _alexa_slot_match(slot, known):
    """The entry of `known` a slot refers to, or None. Prefers the canonical value
    Alexa matched a synonym to, then the words actually spoken."""
    slot = slot or {}
    names = [v.get("value", {}).get("name", "")
             for auth in ((slot.get("resolutions") or {}).get("resolutionsPerAuthority") or [])
             if (auth.get("status") or {}).get("code") == "ER_SUCCESS_MATCH"
             for v in auth.get("values") or []]
    names.append(slot.get("value") or "")
    return next((n.lower().strip() for n in names if n and n.lower().strip() in known), None)


# ·· Money ····················································································

def _alexa_cost_text(p: dict) -> "tuple[str, str | None]":
    """Spoken cost breakdown for a period, and the energy figures to offer after."""
    row = _alexa_row(p)
    if not row:
        return f"I don't have any data for {p['label']}.", None
    energy = (f"You imported {_say_kwh(row.get('grid_in_kwh'))} "
              f"and exported {_say_kwh(row.get('grid_out_kwh'))}.")
    c = row.get("cost")
    if not c:
        return (f"{_alexa_when(p)}: {energy} There's no tariff set up in the dashboard, "
                "so I can't work out the costs.", None)
    cur = c.get("currency_symbol") or ""
    parts = [f"import {_say_money(cur, c.get('import_cost_p'))}"]
    if c.get("export_income_p"):
        parts.append(f"export credit {_say_money(cur, c['export_income_p'])}")
    if c.get("standing_charge_p"):
        parts.append(f"standing charge {_say_money(cur, c['standing_charge_p'])}")
    net = c.get("net_cost_p")
    if net is None:
        net = ((c.get("import_cost_p") or 0) + (c.get("standing_charge_p") or 0)
               - (c.get("export_income_p") or 0))
    s = f"{_alexa_when(p)}: {', '.join(parts)}, so "
    s += f"{_say_money(cur, net)} net." if net >= 0 else f"you're {_say_money(cur, net)} in credit."
    if c.get("pending_days"):
        s += " Some days are still being worked out, so this may change."
    return s, energy


def _alexa_earnings_text(p: dict) -> str:
    row = _alexa_row(p)
    if not row:
        return f"I don't have any data for {p['label']}."
    kwh = _say_kwh(row.get("grid_out_kwh"))
    c = row.get("cost")
    if not c:
        return (f"{_alexa_when(p)}, you exported {kwh}. There's no tariff set up, "
                "so I can't say what it earned.")
    return (f"{_alexa_when(p)}, exports earned "
            f"{_say_money(c.get('currency_symbol') or '', c.get('export_income_p'))} from {kwh}.")


def _alexa_savings_text(p: dict) -> str:
    row = _alexa_row(p)
    if not row:
        return f"I don't have any data for {p['label']}."
    c = row.get("cost")
    if not c:
        return "There's no tariff set up in the dashboard, so I can't work out savings."
    saved = _yr_savings_p(row.get("home_kwh") or 0, c.get("import_cost_p") or 0,
                          c.get("export_income_p") or 0)
    cur = c.get("currency_symbol") or ""
    if saved <= 0:
        return f"{_alexa_when(p)}, solar and the battery haven't saved anything yet."
    return (f"{_alexa_when(p)}, solar and the battery together have saved about "
            f"{_say_money(cur, saved)}, compared with buying all "
            f"{_say_kwh(row.get('home_kwh'))} from the grid.")


def _alexa_year_review_text() -> str:
    now = datetime.now()
    yr = _year_review_data(now.year)
    cur = yr.get("currency_symbol") or TARIFF_CURRENCY
    carbon = yr.get("carbon") or {}
    s = (f"This year so far, solar has made {_say_kwh(carbon.get('solar_kwh'))}, "
         f"saving about {_say_mass(carbon.get('co2_kg') or 0)} of carbon dioxide.")
    best = (yr.get("solar") or {}).get("best")
    if best:
        d = datetime.strptime(best["date"], "%Y-%m-%d").date()
        s += f" The best solar day was {_say_date(d, now.date())}, with {_say_kwh(best['kwh'])}."
    proj = yr.get("projection") or {}
    if proj.get("net_cost_p") is not None and proj.get("has_enough_data"):
        s += f" The estimated net cost for the whole year is {_say_money(cur, proj['net_cost_p'])}"
        if proj.get("savings_p"):
            s += f", with savings of about {_say_money(cur, proj['savings_p'])}"
        s += "."
    elif not proj.get("has_enough_data"):
        s += " There isn't enough data yet for a full-year estimate."
    return s


# ·· Tariff ···················································································

_ALEXA_TARIFF_NAMES = {
    "octopus_agile": "Octopus Agile", "octopus_tracker": "Octopus Tracker",
    "octopus_cosy": "Cosy Octopus", "octopus_go": "Octopus Go",
    "octopus_flux": "Octopus Flux", "octopus_intelligent_flux": "Intelligent Octopus Flux",
    "octopus_flexible": "Octopus Flexible", "edf_freephase": "EDF FreePhase Dynamic",
}


def _alexa_rate_slots(now: float, hours: int = 24) -> list:
    """(start, import rate) for each half hour from now, as far as rates are known."""
    start = now - now % 1800
    if TARIFF_SOURCE in _VARIABLE_RATE_SOURCES:
        with _db() as conn:
            rows = conn.execute(
                "SELECT slot_start, import_p FROM agile_rates WHERE slot_start >= ? "
                "AND slot_start < ? ORDER BY slot_start",
                (_agile_slot_start(start), _agile_slot_start(start + hours * 3600))).fetchall()
        return [(datetime.strptime(r[0], "%Y-%m-%dT%H:%M:%SZ")
                 .replace(tzinfo=timezone.utc).timestamp(), float(r[1])) for r in rows]
    return [(t, _tariff_import_rate(t))
            for t in range(int(start), int(start + hours * 3600), 1800)]


def _alexa_flat(slots: list) -> bool:
    return len({round(r, 2) for _, r in slots}) <= 1


def _alexa_cheapest(slots: list, n: int = 4) -> "tuple[float, float] | None":
    """Start and average rate of the cheapest unbroken run of n half hours."""
    n = max(1, min(n, len(slots)))
    best = None
    for i in range(len(slots) - n + 1):
        win = slots[i:i + n]
        if win[-1][0] - win[0][0] != (n - 1) * 1800:
            continue
        avg = sum(r for _, r in win) / n
        if best is None or avg < best[1]:
            best = (win[0][0], avg)
    return best


def _alexa_at(ts: float) -> str:
    """'2 am', or '2 am tomorrow' when it isn't today."""
    t, today = _alexa_now(ts), _alexa_now().date()
    return _say_time(t) + ("" if t.date() == today else " tomorrow")


def _alexa_tariff_text(kind: "str | None") -> str:
    if not _tariff_configured():
        return "There's no tariff set up in the dashboard yet."
    now = time.time()
    name = _ALEXA_TARIFF_NAMES.get(TARIFF_SOURCE) or (
        "a time of use tariff" if TARIFF_TOU else "a flat rate tariff")
    if kind == "standing charge":
        num = f"{TARIFF_STANDING_P:.2f}".rstrip("0").rstrip(".")
        unit = (_CURRENCY_WORDS.get(TARIFF_CURRENCY) or ("", "", "", "pence"))[3]
        return f"The standing charge is {num} {unit} a day."
    if kind == "export":
        return f"Exports earn {_say_rate(_tariff_export_rate(now))} right now."
    if kind == "tariff":
        return (f"You're on {name}. Imports cost {_say_rate(_tariff_import_rate(now))} "
                f"right now, and exports earn {_say_rate(_tariff_export_rate(now))}.")
    rate = _tariff_import_rate(now)
    s = f"Electricity costs {_say_rate(rate)} right now."
    slots = _alexa_rate_slots(now)
    if not slots or _alexa_flat(slots):
        return s + " Your rate is the same all day."
    rates = [r for _, r in slots]
    avg = sum(rates) / len(rates)
    if rate <= min(rates) + 0.5:
        s += " That's as cheap as it gets in the next day."
    elif rate <= avg * 0.9:
        s += " That's cheaper than usual."
    elif rate >= avg * 1.15:
        s += " That's on the expensive side."
    else:
        s += " That's about average."
    nxt = next(((t, r) for t, r in slots if abs(r - rate) >= 0.05), None)
    if nxt:
        s += f" It changes to {_say_rate(nxt[1])} at {_alexa_at(nxt[0])}."
    return s


def _alexa_cheapest_text(when: "str | None") -> str:
    if not _tariff_configured():
        return "There's no tariff set up in the dashboard yet."
    now = time.time()
    slots = _alexa_rate_slots(now)
    if not slots:
        return "I don't have the coming rates yet. Try again later."
    if _alexa_flat(slots):
        return "Your rates are flat, so it costs the same whatever time you use power."
    today = _alexa_now(now)
    if when == "tonight":
        lo = today.replace(hour=18, minute=0, second=0, microsecond=0)
        hi = lo + timedelta(hours=14)                      # to 8 am
        slots = [(t, r) for t, r in slots if lo <= _alexa_now(t) < hi] or slots
    elif when == "today":
        slots = [(t, r) for t, r in slots if _alexa_now(t).date() == today.date()] or slots
    best = _alexa_cheapest(slots)
    if not best:
        return "I don't have enough of the coming rates to say."
    t, avg = best
    start = "start now" if t <= now else f"are from {_alexa_at(t)}"
    s = f"The cheapest two hours {start}, at an average of {_say_rate(avg)}."
    if TARIFF_SOURCE in _VARIABLE_RATE_SOURCES and slots[-1][0] - now < 20 * 3600:
        s += " Later rates aren't published yet."
    return s


def _alexa_good_time_text(d: dict) -> str:
    if d.get("grid_exporting") and (d.get("grid_w") or 0) >= 1000:
        return f"Yes, you're exporting {_say_w(d.get('grid_w'))} of spare solar right now."
    if not _tariff_configured():
        return "There's no tariff set up, so I can't compare prices."
    now = time.time()
    slots = _alexa_rate_slots(now)
    rate = _tariff_import_rate(now)
    if not slots or _alexa_flat(slots):
        return "Your rates are flat, so any time costs the same."
    best = _alexa_cheapest(slots)
    if not best:
        return f"Power costs {_say_rate(rate)} right now."
    t, avg = best
    if rate <= avg + 1:
        return f"Yes, now is about as cheap as it gets, at {_say_rate(rate)}."
    return (f"It'd be cheaper from {_alexa_at(t)}, at about {_say_rate(avg)}, "
            f"compared with {_say_rate(rate)} now.")


# ·· Forecast and weather ·····················································

def _alexa_recent_solar() -> "float | None":
    """Average daily solar over the last two weeks, for 'is that a good day?'."""
    today = datetime.now().date()
    _ensure_daily_totals()
    with _db() as conn:
        row = conn.execute("SELECT AVG(s + p) FROM daily_totals WHERE day >= ? AND day < ?",
                           ((today - timedelta(days=14)).isoformat(), today.isoformat())).fetchone()
    return float(row[0]) if row and row[0] else None


def _alexa_forecast_text(day: "str | None") -> str:
    if not _sf_configured():
        return "The solar forecast isn't set up. You can add it under Settings, Integrations."
    with _lock:
        sf = dict(_sf_cached)
    if not sf:
        return "The solar forecast hasn't been fetched yet. Try again in a few minutes."
    now = datetime.now()
    t_key, m_key = now.date().isoformat(), (now.date() + timedelta(days=1)).isoformat()
    days = {d["date"]: d["value"] / 1000 for d in sf.get("watt_hours_day", [])}
    stamp = now.strftime("%Y-%m-%d %H:%M:%S")
    left = sum(p["value"] for p in sf.get("watt_hours_period", [])
               if p["timestamp"][:10] == t_key and p["timestamp"] > stamp) / 1000
    today, tomorrow = days.get(t_key), days.get(m_key)
    typical = _alexa_recent_solar()

    def verdict(k):
        if not typical:
            return ""
        avg = f"the last two weeks' average of {_say_num(typical)}"
        if k >= typical * 1.2:
            return f" That's better than {avg}."
        if k <= typical * 0.8:
            return f" That's below {avg}."
        return f" That's about the same as {avg}."

    if day == "tomorrow" or (day is None and today is None):
        if tomorrow is None:
            return "There's no forecast for tomorrow yet."
        return f"Forecast.Solar expects {_say_kwh(tomorrow)} tomorrow.{verdict(tomorrow)}"
    if today is None:
        return "There's no forecast for today."
    s = f"Forecast.Solar expects {_say_kwh(today)} today"
    s += f", with about {_say_num(left)} still to come" if left >= 0.1 else ", and it's mostly done"
    if day == "today" or tomorrow is None:
        return s + "." + verdict(today)
    s += f", and {_say_kwh(tomorrow)} tomorrow"
    if tomorrow >= today * 1.15:
        return s + ", so tomorrow looks better."
    if tomorrow <= today * 0.85:
        return s + ", so today is the better day."
    return s + ", so they're much the same."


_MET_WEATHER = {
    0: "clear", 1: "sunny", 2: "partly cloudy", 3: "partly cloudy", 5: "misty", 6: "foggy",
    7: "cloudy", 8: "overcast", 9: "light showers", 10: "light showers", 11: "drizzly",
    12: "raining lightly", 13: "heavy showers", 14: "heavy showers", 15: "raining heavily",
    16: "sleet showers", 17: "sleet showers", 18: "sleeting", 19: "hail showers",
    20: "hail showers", 21: "hailing", 22: "light snow showers", 23: "light snow showers",
    24: "snowing lightly", 25: "heavy snow showers", 26: "heavy snow showers",
    27: "snowing heavily", 28: "thundery showers", 29: "thundery showers", 30: "thundery",
}
_COMPASS = {"N": "northerly", "NNE": "northerly", "NE": "north-easterly", "ENE": "easterly",
            "E": "easterly", "ESE": "easterly", "SE": "south-easterly", "SSE": "southerly",
            "S": "southerly", "SSW": "southerly", "SW": "south-westerly", "WSW": "westerly",
            "W": "westerly", "WNW": "westerly", "NW": "north-westerly", "NNW": "northerly"}


def _alexa_weather_text() -> str:
    if not (MET_API_KEY and MET_GEOHASH):
        return "Weather isn't set up. You can add a Met Office key under Settings, Integrations."
    with _lock:
        w = dict(_weather_cached)
    if not w.get("ok"):
        return "I don't have a weather reading yet."
    s = f"At the house it's {w.get('temp')} degrees"
    sky = _MET_WEATHER.get(w.get("weather_code"))
    if sky:
        s += f" and {sky}"
    wind = _COMPASS.get(str(w.get("wind_dir") or "").upper())
    if w.get("wind_mph"):
        s += f", with a {w['wind_mph']} mile an hour {wind or ''} wind".replace("  ", " ")
    if w.get("humidity") is not None:
        s += f" and {round(w['humidity'])} percent humidity"
    return s + "."


# ·· Battery ··················································································

def _alexa_battery_detail_text(d: dict, detail: "str | None") -> str:
    if detail == "temperature":
        t = d.get("t_battery")
        return "I don't have a battery temperature." if t is None else \
            f"The battery is at {float(t):.1f} degrees."
    cap = _battery_capacity_kwh()
    if detail == "capacity":
        if not cap:
            return "I don't know the battery's capacity yet."
        reserve, read = _alexa_reserve()
        usable = max(0.0, cap * ((d.get("soc") or 0) - reserve) / 100)
        s = (f"About {usable:.1f} kilowatt hours is usable before the {reserve} percent "
             f"reserve, out of {cap:.1f} in total.")
        return s if read else "I couldn't read the reserve setting, so this assumes it. " + s
    try:
        bms = _alexa_timed(_battery_modules, 6.0)
    except Exception as exc:
        log.info("Alexa: BMS read failed (%s)", exc)
        return "I couldn't reach the battery management system just now. Try again in a moment."
    if not bms.get("ok"):
        return ("Battery health isn't available on this inverter." if bms.get("unsupported")
                else "I couldn't read the battery management system just now.")
    mods = bms["modules"]
    cycles = max((m.get("cycles") or 0) for m in mods)
    if detail == "cycles":
        return f"The battery has done {cycles} charge cycles."
    healthy = all(m.get("status_ok") for m in mods)
    cells = [c for m in mods for c in (m.get("cells_mv") or []) if c]
    s = ("The battery reports healthy, with no warnings." if healthy
         else "The battery is reporting a warning. Have a look at the battery detail in the dashboard.")
    s += f" It's done {cycles} cycles"
    if cells:
        s += f", and the cells are balanced to within {max(cells) - min(cells)} millivolts"
    return s + "."


def _alexa_runtime_text(d: dict, goal: "str | None") -> str:
    cap = _battery_capacity_kwh()
    if not cap:
        return "I don't know the battery's capacity yet."
    soc = d.get("soc") or 0
    now = _alexa_now()
    if goal == "full" or (goal is None and d.get("battery_charging")):
        if soc >= 99:
            return "The battery is already full."
        if not d.get("battery_charging") or not d.get("battery_w"):
            return f"The battery isn't charging at the moment. It's at {soc} percent."
        hours = cap * (100 - soc) / 100 * 1000 / d["battery_w"]
        return (f"At {_say_w(d['battery_w'])}, it'll be full in {_say_duration(hours)}, "
                f"around {_say_time(now + timedelta(hours=hours))}.")
    reserve, _ = _alexa_reserve()
    usable = cap * max(0, soc - reserve) / 100
    if usable <= 0:
        return f"The battery is down to its {reserve} percent reserve."
    if d.get("battery_discharging") and d.get("battery_w"):
        load = d["battery_w"]
    else:
        with _db() as conn:
            row = conn.execute("SELECT AVG(home_w - solar_w) FROM snapshots WHERE ts >= ?",
                               (int(time.time()) - 7200,)).fetchone()
        load = float(row[0]) if row and row[0] else 0
    if load < 50:
        return (f"The battery has {usable:.1f} kilowatt hours to use, and solar is covering "
                "the house at the moment.")
    hours = usable * 1000 / load
    end = now + timedelta(hours=hours)
    s = (f"At around {_say_w(load)}, the battery's {usable:.1f} usable kilowatt hours "
         f"will last {_say_duration(hours)}, until about {_say_time(end)}"
         + ("" if end.date() == now.date() else " tomorrow") + ".")
    if 14 <= now.hour < 23:
        evening = now.replace(hour=23, minute=30, second=0, microsecond=0)
        s += (" That should see you through the evening." if end >= evening
              else " It may run out before the end of the evening.")
    return s


# ·· Inverter, plug-in solar, system ··········································

def _alexa_inverter_text(d: dict, aspect: "str | None") -> str:
    online = time.time() - (d.get("ts") or 0) < max(120, POLL_INTERVAL * 6)
    v, hz = d.get("grid_v"), d.get("grid_hz")
    if aspect == "voltage":
        if not v:
            return "I don't have a grid voltage reading."
        ok = 216 <= v <= 253
        return f"Grid voltage is {v:.0f} volts, " + ("which is normal." if ok else
                                                    "which is outside the normal range.")
    if aspect == "frequency":
        if not hz:
            return "I don't have a grid frequency reading."
        return f"The grid is at {hz:.2f} hertz" + (", which is normal." if 49.5 <= hz <= 50.5
                                                   else ", which is outside the normal range.")
    if aspect == "online":
        return (f"Yes, the inverter is online and reporting {_status_label(d.get('status')).lower()}."
                if online else "No, the dashboard hasn't heard from the inverter for a while.")
    st = _alexa_control_state()
    if aspect == "backup":
        if not st:
            return "I couldn't read the inverter's settings just now."
        if not st.get("eps_supported"):
            return "This inverter doesn't have a backup power setting I can read."
        return f"Backup power is switched {'on' if st.get('eps_enabled') else 'off'}."
    if st:
        mode = ("eco mode" if not st.get("enable_discharge") else
                "storage mode, set to export" if st.get("battery_power_mode") == 0 else
                "storage mode")
    else:
        mode = None
    if aspect == "mode":
        if not mode:
            return "I couldn't read the inverter's mode just now."
        s = f"The inverter is in {mode}."
        if SCHEDULER_ENABLED:
            s += " The scheduler is on, so it may change that."
        return s
    s = ("The inverter is online" if online else "The inverter seems to be offline")
    s += f" and reporting {_status_label(d.get('status')).lower()}."
    if mode:
        s += f" It's in {mode}."
    if v:
        s += f" Grid voltage is {v:.0f} volts."
    return s


def _alexa_plugin_text(d: dict) -> str:
    if not ECOFLOW_ENABLED:
        return "Plug-in solar isn't set up in the dashboard."
    now_w, today = d.get("plugin_w") or 0, d.get("plugin_today") or 0
    total = (d.get("solar_today") or 0) + today
    s = (f"The plug-in panels are making {_say_w(now_w)}, and "
         f"{_say_kwh(today)} so far today")
    if total > 0.05:
        s += f", {100 * today / total:.0f} percent of today's solar"
    return s + "."


def _alexa_solar_split_text(p: dict) -> str:
    row = _alexa_row(p)
    if not row or not row.get("solar_kwh"):
        return f"I don't have any solar data for {p['label']}."
    solar, exp = row.get("solar_kwh") or 0, row.get("grid_out_kwh") or 0
    used = max(0.0, solar - exp)
    home, imp = row.get("home_kwh") or 0, row.get("grid_in_kwh") or 0
    s = (f"{_alexa_when(p)}, solar made {_say_kwh(solar)}. You used {_say_num(used)} of it "
         f"yourselves, {100 * used / solar:.0f} percent, and exported {_say_num(exp)}.")
    if home > 0:
        s += (f" Solar and the battery covered {100 * max(0.0, 1 - imp / home):.0f} percent "
              "of what the house used.")
    return s


def _alexa_compare_text(p: dict, other: dict) -> str:
    a, b = _alexa_row(p), _alexa_row(other)
    if not a or not b:
        return f"I don't have data for both {p['label']} and {other['label']}."

    def line(p_, r):
        s = (f"{_alexa_when(p_)}: solar {_say_num(r.get('solar_kwh'))}, "
             f"house {_say_num(r.get('home_kwh'))} kilowatt hours")
        c = r.get("cost")
        if c and c.get("net_cost_p") is not None:
            cur = c.get("currency_symbol") or ""
            s += (f", net cost {_say_money(cur, c['net_cost_p'])}" if c["net_cost_p"] >= 0
                  else f", {_say_money(cur, c['net_cost_p'])} in credit")
        return s + "."
    s = f"{line(p, a)} {line(other, b)}"
    sa, sb = a.get("solar_kwh") or 0, b.get("solar_kwh") or 0
    if not p["to_date"]:
        if sa > sb * 1.05:
            s += f" So {p['label']} made more solar."
        elif sa < sb * 0.95:
            s += f" So {p['label']} made less solar."
    return s


_ALEXA_RECORDS = ("best solar day", "worst solar day", "highest usage day",
                  "peak usage", "peak solar")


def _alexa_records_text(kind: str, p: dict) -> str:
    today = _alexa_now().date()
    first, last = p["start"].isoformat(), p["end"].isoformat()
    if kind in ("peak usage", "peak solar"):
        col = "home_w" if kind == "peak usage" else "solar_w"
        lo = int(datetime.combine(p["start"], datetime.min.time()).timestamp())
        hi = int(datetime.combine(p["end"] + timedelta(days=1), datetime.min.time()).timestamp())
        with _db() as conn:
            row = conn.execute(f"SELECT ts, {col} FROM snapshots WHERE ts >= ? AND ts < ? "
                               f"ORDER BY {col} DESC LIMIT 1", (lo, hi)).fetchone()
        if not row or not row[1]:
            return f"I don't have any readings for {p['label']}."
        at = datetime.fromtimestamp(row[0])
        when = _say_time(at) + ("" if p["period"] == "day" else f" on {_say_date(at.date(), today)}")
        what = "house usage" if kind == "peak usage" else "solar"
        return f"The highest {what} {p['label']} was {_say_w(row[1])}, at {when}."
    _ensure_daily_totals()
    home = "MAX(0, s + p + gi + bd - go_ - bc)"
    expr, order = {"best solar day": ("s + p", "DESC"), "worst solar day": ("s + p", "ASC"),
                   "highest usage day": (home, "DESC")}[kind]
    # A part-day can't be the worst day, so today is left out of 'worst'
    if kind == "worst solar day" and last == today.isoformat() and first != last:
        last = (today - timedelta(days=1)).isoformat()
    with _db() as conn:
        row = conn.execute(f"SELECT day, {expr} FROM daily_totals WHERE day BETWEEN ? AND ? "
                           f"ORDER BY 2 {order} LIMIT 1", (first, last)).fetchone()
    if not row:
        return f"I don't have any data for {p['label']}."
    d = datetime.strptime(row[0], "%Y-%m-%d").date()
    noun = {"best solar day": "best solar day", "worst solar day": "worst solar day",
            "highest usage day": "day the house used most"}[kind]
    return f"The {noun} {p['label']} was {_say_date(d, today)}, with {_say_kwh(row[1])}."


def _alexa_rule_phrase(r: dict) -> str:
    span = f"from {_say_hhmm(r['start'])} to {_say_hhmm(r['end'])}"
    if r["action"] == "charge":
        s = f"a charge {span}, to {r.get('target_soc') or 100} percent"
        return s + (", using predictive charging" if r.get("predictive") else "")
    if r["action"] == "export":
        return f"an export {span}, down to {r.get('target_soc') or 4} percent"
    return f"a hold {span}"


def _alexa_next_rule(rules: list, now: datetime, action: str = None):
    """The next rule to start after `now`, and when: (datetime, rule) or None."""
    best = None
    for r in rules:
        if action and r["action"] != action:
            continue
        h, m = (int(x) for x in r["start"].split(":"))
        for k in range(8):
            day = now + timedelta(days=k)
            if not r["days_mask"] & (1 << day.weekday()):
                continue
            at = day.replace(hour=h, minute=m, second=0, microsecond=0)
            if at > now:
                if best is None or at < best[0]:
                    best = (at, r)
                break
    return best


def _alexa_day_word(at: datetime, now: datetime) -> str:
    if at.date() == now.date():
        return "tonight" if at.hour >= 17 else "today"
    if at.date() == now.date() + timedelta(days=1):
        return "tonight" if at.hour < 8 else "tomorrow"
    return f"on {at:%A}"


def _alexa_scheduler_text() -> str:
    rules = _sched_load_rules()
    if not SCHEDULER_ENABLED:
        return "The scheduler is switched off" + (
            f", with {len(rules)} rule{'' if len(rules) == 1 else 's'} ready." if rules else ".")
    now = datetime.now()
    s = f"The scheduler is on, with {SCHEDULER_BASELINE} mode in between rules."
    if time.time() < _sched_hold_until:
        s += f" It's holding the battery charge until {_alexa_at(_sched_hold_until)}."
    else:
        t_min = now.hour * 60 + now.minute
        active = [r for r in rules if r["days_mask"] & (1 << now.weekday())
                  and _block_contains(r["start"], r["end"], t_min)]
        if active:
            r = max(active, key=lambda r: _SCHED_PRECEDENCE[r["action"]])
            s += f" Right now it's running {_alexa_rule_phrase(r)}."
        else:
            s += " No rule is active right now."
    nxt = _alexa_next_rule(rules, now)
    if nxt:
        s += f" Next is {_alexa_rule_phrase(nxt[1])}, {_alexa_day_word(nxt[0], now)}."
    elif not rules:
        s += " There are no rules set up."
    return s


def _alexa_predictive_text() -> str:
    rules = [r for r in _sched_load_rules() if r["action"] == "charge"]
    pred = [r for r in rules if r.get("predictive")]
    if not SCHEDULER_ENABLED:
        return "The scheduler is switched off, so nothing is set to charge overnight."
    now = datetime.now()
    if not pred:
        nxt = _alexa_next_rule(rules, now)
        s = "Predictive charging isn't switched on."
        if nxt:
            s += f" The next charge is {_alexa_rule_phrase(nxt[1])}, {_alexa_day_word(nxt[0], now)}."
        return s
    nxt = _alexa_next_rule(pred, now)
    when = f" {_alexa_day_word(nxt[0], now)}" if nxt else ""
    target = _compute_predictive_target()
    kwh = _get_tomorrow_forecast_kwh()
    if target is None:
        fixed = (nxt[1] if nxt else pred[0]).get("target_soc") or 100
        return (f"Predictive charging is on, but there's no forecast to work from, "
                f"so the charge{when} will go to its set {fixed} percent.")
    return (f"Predictive charging is on. With {_say_kwh(kwh)} of solar forecast for tomorrow, "
            f"the battery will charge to {target} percent{when}.")


def _alexa_health_text(d: dict, aspect: "str | None") -> str:
    today = datetime.now().date()
    start = int(datetime.combine(today, datetime.min.time()).timestamp())
    with _db() as conn:
        events = conn.execute("SELECT ts, kind, message FROM event_log WHERE ts >= ? "
                              "ORDER BY ts DESC", (start,)).fetchall()
    lost = [e for e in events if "Lost connection" in (e["message"] or "")]
    faults = [e for e in events if e["kind"] == "fault"]
    name, when = _last_backup_info()
    online = time.time() - (d.get("ts") or 0) < max(120, POLL_INTERVAL * 6)

    def backup():
        if not BACKUP_ENABLED:
            return "Automatic backups are switched off."
        if not when:
            return "There hasn't been a backup yet."
        at = datetime.strptime(when, "%Y-%m-%d %H:%M")
        return f"The last backup was {_say_date(at.date(), today)} at {_say_time(at)}."

    def update():
        if not CHECK_UPDATES:
            return "Update checks are switched off."
        if _update_info.get("available"):
            return f"Version {_update_info.get('latest')} is available."
        return f"You're up to date, on version {APP_VERSION}."

    def connection():
        if not lost:
            return "The inverter hasn't dropped out today."
        n = len(lost)
        return (f"The connection to the inverter dropped {n} time{'' if n == 1 else 's'} today, "
                f"most recently at {_say_time(datetime.fromtimestamp(lost[0]['ts']))}.")

    if aspect == "backup":
        return backup()
    if aspect == "update":
        return update()
    if aspect == "connection":
        return connection()
    if aspect == "log":
        if not events:
            return "Nothing has been logged today."
        lines = [f"At {_say_time(datetime.fromtimestamp(e['ts']))}, "
                 f"{(e['message'] or '').replace('→', 'to').rstrip('.')}." for e in events[:3]]
        return "The latest entries: " + " ".join(lines)
    problems = []
    if not online:
        problems.append("the dashboard hasn't heard from the inverter for a while")
    if faults:
        problems.append(f"there {'was' if len(faults) == 1 else 'were'} {len(faults)} "
                        f"fault{'' if len(faults) == 1 else 's'} logged today")
    if lost:
        problems.append(f"the connection dropped {len(lost)} time{'' if len(lost) == 1 else 's'}")
    if problems:
        return "Not quite: " + ", and ".join(problems) + ". " + backup()
    return f"Everything looks fine. The inverter is online. {backup()} {update()}"


# ·· Controls (confirmed before they run) ·····································

def _alexa_control_blocked() -> "str | None":
    if not ALEXA_ALLOW_CONTROL:
        return ("Voice control is switched off. Turn on allow control in the Alexa "
                "section of the config file.")
    if REQUIRE_AUTH:
        return ("Controls need the dashboard password, so they only work in the app. "
                "Turn off require password for controls to use them by voice.")
    return None


_ALEXA_TIME_WORDS = {"MO": "07:00", "AF": "12:00", "EV": "17:00", "NI": "21:00"}


def _alexa_until(value: str, now: datetime) -> "datetime | None":
    """The next time an AMAZON.TIME value comes round."""
    v = _ALEXA_TIME_WORDS.get(value or "", value or "")
    try:
        h, m = (int(x) for x in v.split(":")[:2])
        at = now.replace(hour=h, minute=m, second=0, microsecond=0)
    except ValueError:
        return None
    return at if at > now else at + timedelta(days=1)


def _alexa_plan(intent: str, slots: dict) -> "tuple[str, dict | None]":
    """What a control intent would do, as (question, pending action) - or
    (reason it can't, None)."""
    blocked = _alexa_control_blocked()
    if blocked:
        return blocked, None
    if intent in ("QuickChargeIntent", "QuickDischargeIntent",
                  "CancelQuickChargeIntent", "CancelQuickDischargeIntent"):
        if not QUICK_ACTIONS_ENABLED:
            return "Quick actions aren't enabled in the dashboard settings.", None
        action = "charge" if "Charge" in intent else "discharge"
        start = not intent.startswith("Cancel")
        q = (f"Start a quick {action} for an hour." if start else f"Cancel the quick {action}.")
        return q, {"do": "quick", "action": action, "start": start}
    if intent == "ModeIntent":
        mode = _alexa_slot_match(slots.get("mode"), ("eco", "storage"))
        if not mode:
            return "Do you want eco mode or storage mode?", None
        return f"Switch the inverter to {mode} mode.", {"do": "mode", "value": mode}
    if intent == "ExportIntent":
        how = _alexa_slot_match(slots.get("export_mode"), ("export", "demand only")) or "export"
        q = ("Let the battery export at full power when it discharges." if how == "export"
             else "Set the battery to demand only, so it won't export.")
        return q, {"do": "export", "value": how}
    if intent == "ReserveIntent":
        try:
            pct = int(float((slots.get("percent") or {}).get("value")))
        except (TypeError, ValueError):
            return "What percentage should the reserve be?", None
        if not 4 <= pct <= 100:
            return "The reserve has to be between 4 and 100 percent.", None
        return f"Set the battery reserve to {pct} percent.", {"do": "reserve", "value": pct}
    if intent == "HoldChargeIntent":
        if not SCHEDULER_ENABLED:
            return ("Holding the charge uses the scheduler, which is switched off. "
                    "Say turn the scheduler on first."), None
        now = _alexa_now()
        at = _alexa_until((slots.get("until") or {}).get("value"), now)
        if not at:
            return "Until what time?", None
        until = time.time() + (at - now).total_seconds()
        day = "" if at.date() == now.date() else " tomorrow"
        return (f"Hold the battery charge until {_say_time(at)}{day}.",
                {"do": "hold", "until": until})
    if intent == "SchedulerToggleIntent":
        on = _alexa_slot_match(slots.get("state"), ("on", "off"))
        if not on:
            return "Do you want the scheduler on or off?", None
        if (on == "on") == SCHEDULER_ENABLED:
            return f"The scheduler is already {on}.", None
        return f"Turn the scheduler {on}.", {"do": "scheduler", "value": on == "on"}
    if intent == "ClockSyncIntent":
        return "Set the inverter's clock to the dashboard's time.", {"do": "clock"}
    return "Sorry, I can't do that.", None


def _alexa_run(p: dict) -> str:
    """Carry out a confirmed control and say what happened."""
    global _sched_hold_until
    blocked = _alexa_control_blocked()
    if blocked:
        return blocked
    do = p.get("do")
    log.info("Alexa: control %s confirmed", json.dumps(p))
    _alexa_ctrl["ts"] = 0.0                          # settings are about to change
    if do == "quick":
        res = _quick_action_apply(p["action"], bool(p["start"]))
        if not res.get("ok"):
            return f"Sorry, that didn't work. {res.get('error', '')}".strip()
        return (f"Done, quick {p['action']} started for an hour." if p["start"]
                else f"Done, the quick {p['action']} is cancelled.")
    if do == "hold":
        _sched_hold_until = float(p["until"])
        return (f"Done, holding the battery charge until {_alexa_at(_sched_hold_until)}. "
                "The scheduler takes over again after that.")
    if do == "scheduler":
        _sched_set_config({"master_enabled": bool(p["value"])})
        return f"Done, the scheduler is now {'on' if SCHEDULER_ENABLED else 'off'}."
    cmd = {"mode":    ("set_mode_storage" if p.get("value") == "storage" else "set_mode_dynamic", {}),
           "export":  ("set_discharge_mode", {"value": 0 if p.get("value") == "export" else 1}),
           "reserve": ("set_soc_reserve", {"value": p.get("value")}),
           "clock":   ("sync_time", {})}.get(do)
    if not cmd:
        return "Sorry, I've lost track of what to change. Please ask again."
    res = _execute_control(*cmd)
    if not res.get("ok"):
        return f"Sorry, that didn't work. {res.get('message', '')}".strip()
    if do == "mode":
        s = f"Done, the inverter is now in {p['value']} mode."
        return s + (" The scheduler is on, so it may change that at its next rule."
                    if SCHEDULER_ENABLED else "")
    if do == "export":
        return ("Done, the battery will export when it discharges." if p["value"] == "export"
                else "Done, the battery is on demand only.")
    if do == "reserve":
        return f"Done, the battery reserve is now {p['value']} percent."
    return f"Done, the inverter clock is set to {_say_time(_alexa_now())}."


# ·· Request handling ·························································

def _alexa_has_screen(payload: dict) -> bool:
    dev = (((payload.get("context") or {}).get("System") or {}).get("device") or {})
    return "Alexa.Presentation.HTML" in (dev.get("supportedInterfaces") or {})


_ALEXA_TILED_MIN_PX = 1600   # screen width in device pixels


def _alexa_layout(payload: dict) -> str:
    """Tiled on a big Show (the 15" reports 1920 wide), Classic on the smaller
    ones: the 9" (1280x800, so 962x602 CSS pixels) squashes the six tiles.
    Auto can't decide this - it picks the phone layout on any touch screen."""
    vp = (payload.get("context") or {}).get("Viewport") or {}
    return "tiled" if (vp.get("pixelWidth") or 0) >= _ALEXA_TILED_MIN_PX else "classic"


def _alexa_response(speech: str, payload: dict, view: dict = None, end: bool = False,
                    reprompt: str = None, ask: str = None, state: dict = None) -> dict:
    """Build the reply. On a screen device the dashboard stays up with the
    session (shouldEndSession left out), and `view` - a message for the /echo
    bridge such as {"view": "history", "period": "week", "offset": 1} - goes
    to the page that is already open, or starts it there. `ask` ends the
    reply with a question (kept open for an answer); `state` is remembered for
    that answer - details to give on "yes", or a control waiting to be confirmed."""
    attrs = dict((payload.get("session") or {}).get("attributes") or {})
    for k in ("more", "pending"):
        attrs.pop(k, None)
    attrs.update(state or {})
    if ask:
        speech = f"{speech} {ask}"
        reprompt = reprompt or ask
    resp: dict = {"outputSpeech": {"type": "PlainText", "text": speech}} if speech else {}
    if reprompt:
        resp["reprompt"] = {"outputSpeech": {"type": "PlainText", "text": reprompt}}
    screen = _alexa_has_screen(payload) and not end
    if screen and attrs.get("html_open"):
        if view:
            resp["directives"] = [{"type": "Alexa.Presentation.HTML.HandleMessage",
                                   "message": view}]
    elif screen:
        resp["directives"] = [{
            "type": "Alexa.Presentation.HTML.Start",
            "data": view or {"view": "live"},
            "request": {"uri": f"https://{request.host}/echo?layout={_alexa_layout(payload)}",
                        "method": "GET"},
            "configuration": {"timeoutInSeconds": _ALEXA_HTML_TIMEOUT_S},
        }]
        attrs["html_open"] = True
    if end:
        resp["shouldEndSession"] = True
    elif not screen:
        resp["shouldEndSession"] = reprompt is None
    return {"version": "1.0", "sessionAttributes": attrs, "response": resp}


_ALEXA_HELP = ("You can ask things like: how much is in the battery, what did this month "
               "cost, what's the solar forecast for tomorrow, or when is power cheapest "
               "tonight. If voice control is on, you can also say switch to eco mode.")
_ALEXA_TRY = ("what did this week cost", "what's the solar forecast for tomorrow",
              "how long will the battery last", "when is power cheapest tonight",
              "how much of today's solar did we use")
# Intents whose answer depends on a period, so "what about last month?" can follow on
_ALEXA_PERIOD_INTENTS = {"CostIntent": "today", "EarningsIntent": "today",
                         "SavingsIntent": "this year", "SolarSplitIntent": "today",
                         "CompareIntent": "today", "RecordsIntent": None}


def _alexa_period_answer(intent: str, slots: dict, payload: dict) -> dict:
    """Answers that take a period: costs, earnings, savings, solar split,
    comparisons and records."""
    state = {"last": intent}
    if intent == "RecordsIntent":
        attrs = (payload.get("session") or {}).get("attributes") or {}
        kind = (_alexa_slot_match(slots.get("record"), _ALEXA_RECORDS)
                or attrs.get("record") or "peak usage")
        state["record"] = kind
        p = _alexa_period_slot(intent, slots, "today" if kind.startswith("peak") else "this month")
        return _alexa_response(_alexa_records_text(kind, p), payload, state=state)
    p = _alexa_period_slot(intent, slots, _ALEXA_PERIOD_INTENTS[intent])
    if intent == "CostIntent":
        speech, energy = _alexa_cost_text(p)
        if p["assumed"] and energy:
            return _alexa_response(f"I'll assume you mean today. {speech}", payload,
                                   view=_alexa_history_view(p), state=state,
                                   ask="Want this week, this month or this year?")
        return _alexa_response(speech, payload, view=_alexa_history_view(p),
                               state={**state, "more": energy} if energy else state,
                               ask="Want the energy figures?" if energy else None)
    if intent == "EarningsIntent":
        return _alexa_response(_alexa_earnings_text(p), payload,
                               view=_alexa_history_view(p), state=state)
    if intent == "SavingsIntent":
        return _alexa_response(_alexa_savings_text(p), payload, state=state)
    if intent == "SolarSplitIntent":
        return _alexa_response(_alexa_solar_split_text(p), payload,
                               view=_alexa_history_view(p), state=state)
    # CompareIntent: with the other period, or the one before
    other_label = _alexa_slot_match(slots.get("versus"), _ALEXA_PERIOD_BASE)
    today = _alexa_now().date()
    other = (_alexa_period(other_label, today) if other_label
             else _alexa_period(p["label"], today, back=1))
    return _alexa_response(_alexa_compare_text(p, other), payload,
                           view=_alexa_history_view(p), state=state)


def _alexa_handle(payload: dict) -> dict:
    req   = payload.get("request") or {}
    rtype = req.get("type", "")
    dev = (((payload.get("context") or {}).get("System") or {}).get("device") or {})
    vp  = (payload.get("context") or {}).get("Viewport") or {}
    if rtype == "Alexa.Presentation.HTML.Message":
        # The /echo page's report: browser, screen size and any script errors
        log.info("Alexa: Echo page report %s", json.dumps(req.get("message"))[:2000])
        return {"version": "1.0", "response": {}}
    intent = (req.get("intent") or {}).get("name", "")
    slots  = (req.get("intent") or {}).get("slots") or {}
    heard  = {k: v.get("value") for k, v in slots.items() if (v or {}).get("value")}
    log.info("Alexa: %s %s%s (screen=%s, interfaces=%s, viewport=%s, reason=%s)", rtype, intent,
             f" {heard}" if heard else "", _alexa_has_screen(payload),
             ",".join(sorted(dev.get("supportedInterfaces") or {})) or "none",
             f"{vp.get('pixelWidth')}x{vp.get('pixelHeight')} {vp.get('shape', '')}".strip()
             if vp else "none", req.get("reason", ""))
    if rtype == "SessionEndedRequest" and req.get("error"):
        # How Alexa reports a directive it could not carry out, e.g. the page failing to open
        log.warning("Alexa: session ended with error %s (reason %s)",
                    req["error"], req.get("reason"))
    if rtype == "SessionEndedRequest" or rtype.startswith("Alexa.Presentation.HTML."):
        return {"version": "1.0", "response": {}}

    d = _alexa_live()
    if not d:
        return _alexa_response("The dashboard can't reach the inverter right now.", payload, end=True)
    if rtype == "LaunchRequest":
        # A Show opens the dashboard without a word; a speaker gets the summary
        if _alexa_has_screen(payload):
            return _alexa_response("", payload)
        return _alexa_response(_alexa_summary_text(d), payload,
                               reprompt="What would you like to know?")
    if rtype != "IntentRequest":
        return {"version": "1.0", "response": {}}

    attrs = (payload.get("session") or {}).get("attributes") or {}
    if intent in ("AMAZON.StopIntent", "AMAZON.CancelIntent", "AMAZON.NavigateHomeIntent"):
        return _alexa_response("Okay.", payload, end=True)
    if intent == "AMAZON.YesIntent":
        pending = attrs.get("pending")
        if pending and time.time() < pending.get("expires", 0):
            return _alexa_response(_alexa_run(pending), payload)
        if pending:
            return _alexa_response("That question timed out, so I haven't changed anything. "
                                   "Please ask again.", payload)
        if attrs.get("more"):
            return _alexa_response(attrs["more"], payload)
        return _alexa_response("Okay.", payload)
    if intent == "AMAZON.NoIntent":
        return _alexa_response("Okay, I'll leave it." if attrs.get("pending") else "Okay.",
                               payload)
    if intent == "AMAZON.HelpIntent":
        return _alexa_response(_ALEXA_HELP, payload, reprompt="What would you like to know?")

    texts = {"BatteryIntent": _alexa_battery_text, "SolarIntent": _alexa_solar_text,
             "HomeIntent": _alexa_home_text, "GridIntent": _alexa_grid_text,
             "TodayIntent": _alexa_today_text, "SummaryIntent": _alexa_summary_text,
             "PlugInSolarIntent": _alexa_plugin_text, "GoodTimeIntent": _alexa_good_time_text}
    if intent in texts:
        return _alexa_response(texts[intent](d), payload)
    if intent == "PeriodOnlyIntent":
        # "What about last month?" - the same question as before, for another period
        intent = attrs.get("last") if attrs.get("last") in _ALEXA_PERIOD_INTENTS else "CostIntent"
    if intent in _ALEXA_PERIOD_INTENTS:
        return _alexa_period_answer(intent, slots, payload)
    if intent == "YearReviewIntent":
        return _alexa_response(_alexa_year_review_text(), payload, view={"view": "yr-review"})
    if intent == "TariffIntent":
        kind = _alexa_slot_match(slots.get("rate"), ("import", "export", "standing charge", "tariff"))
        return _alexa_response(_alexa_tariff_text(kind), payload)
    if intent == "CheapestTimeIntent":
        when = _alexa_slot_match(slots.get("when"), ("today", "tonight"))
        return _alexa_response(_alexa_cheapest_text(when), payload)
    if intent == "ForecastIntent":
        day = _alexa_slot_match(slots.get("day"), ("today", "tomorrow"))
        return _alexa_response(_alexa_forecast_text(day), payload,
                               view={"view": "live", "modal": "forecast"})
    if intent == "WeatherIntent":
        return _alexa_response(_alexa_weather_text(), payload)
    if intent == "BatteryDetailIntent":
        detail = _alexa_slot_match(slots.get("detail"), ("health", "temperature", "cycles", "capacity"))
        return _alexa_response(_alexa_battery_detail_text(d, detail), payload,
                               view={"view": "live", "modal": "battery"} if detail in (None, "health", "cycles") else None)
    if intent == "BatteryRuntimeIntent":
        goal = _alexa_slot_match(slots.get("goal"), ("full", "empty"))
        return _alexa_response(_alexa_runtime_text(d, goal), payload)
    if intent == "InverterStatusIntent":
        aspect = _alexa_slot_match(slots.get("inverter_part"),
                                   ("mode", "online", "backup", "voltage", "frequency"))
        return _alexa_response(_alexa_inverter_text(d, aspect), payload)
    if intent == "SchedulerIntent":
        return _alexa_response(_alexa_scheduler_text(), payload)
    if intent == "PredictiveChargeIntent":
        return _alexa_response(_alexa_predictive_text(), payload)
    if intent == "SystemHealthIntent":
        aspect = _alexa_slot_match(slots.get("system_part"), ("backup", "update", "connection", "log"))
        return _alexa_response(_alexa_health_text(d, aspect), payload)
    if intent == "ShowViewIntent":
        spoken = _alexa_slot_match(slots.get("view"), _ALEXA_VIEWS)
        view = _ALEXA_VIEWS.get(spoken)
        if not view:
            return _alexa_response("I can show the live view, history, the power graph, the "
                                   "solar forecast, the battery, the schedule or year in review.",
                                   payload)
        if view["view"] == "schedule" and REQUIRE_AUTH:
            return _alexa_response("The schedule needs the dashboard password, so I can't "
                                   "open it here. Ask me what the scheduler is doing instead.",
                                   payload)
        return _alexa_response("Okay.", payload, view=view)
    if intent in ("QuickChargeIntent", "QuickDischargeIntent", "CancelQuickChargeIntent",
                  "CancelQuickDischargeIntent", "ModeIntent", "ExportIntent", "ReserveIntent",
                  "HoldChargeIntent", "SchedulerToggleIntent", "ClockSyncIntent"):
        question, pending = _alexa_plan(intent, slots)
        if not pending:
            return _alexa_response(question, payload)
        pending["expires"] = time.time() + _ALEXA_CONFIRM_S
        return _alexa_response(question, payload, ask="Are you sure?", state={"pending": pending})
    tip = _ALEXA_TRY[int(time.time()) % len(_ALEXA_TRY)]
    return _alexa_response(f"Sorry, I didn't get that. Try asking: {tip}.", payload,
                           reprompt="What would you like to know?")


@app.route("/alexa", methods=["POST"])
def alexa_endpoint():
    if not ALEXA_SKILL_ID:
        return jsonify({"ok": False, "error": "Not found"}), 404
    body = request.get_data(cache=True)
    try:
        payload = json.loads(body)
        _alexa_verify(request.headers, body, payload)
    except (ValueError, AlexaVerifyError) as exc:
        log.warning("Alexa: rejected request - %s", exc)
        return jsonify({"ok": False, "error": "Bad request"}), 400
    return jsonify(_alexa_handle(payload))


# Injected into dashboard.html for the Echo: the Alexa HTML SDK plus a listener
# that hands view changes from the skill to the page's own showView(), and for
# history the period (setPeriod) and how many periods back (histOffset).
_ALEXA_BRIDGE = f"""<script src="{ALEXA_HTML_CDN}/alexa-html/latest/alexa-html.js"></script>
<script>
(function () {{
  if (!window.Alexa) return;
  function go(m) {{
    if (!m || !m.view || typeof showView !== 'function') return;
    // Pop-ups (solar forecast, battery detail) open over the live view
    if (typeof closeSolarForecast === 'function') closeSolarForecast();
    var bm = document.getElementById('batt-modal');
    if (bm) bm.classList.remove('open');
    showView(m.view);
    if (m.modal === 'forecast' && typeof openSolarForecast === 'function') openSolarForecast();
    if (m.modal === 'battery' && typeof openBattModal === 'function') openBattModal();
    if (m.period && typeof loadHistory === 'function') {{
      // setPeriod() with an offset, in one fetch (top-level lets are shared)
      histPeriod = m.period;
      histOffset = m.offset || 0;
      document.querySelectorAll('.period-btn').forEach(function (b) {{
        b.classList.toggle('active', b.dataset.p === m.period); }});
      loadHistory();
    }}
  }}
  Alexa.create({{version: '1.1'}}).then(function (r) {{
    if (!r.alexa) return;
    go(r.message);
    r.alexa.skill.onMessage(go);
    // Report the browser, screen and any script errors back to the skill log
    setTimeout(function () {{
      try {{
        r.alexa.skill.sendMessage({{echo_report: {{
          ua: navigator.userAgent, w: window.innerWidth, h: window.innerHeight,
          dpr: window.devicePixelRatio, script_ok: typeof showView === 'function',
          errors: (window.__echoErr || []).slice(0, 10)}}}});
      }} catch (e) {{}}
    }}, 5000);
  }}).catch(function () {{}});
}})();
</script>
"""


# Old-browser-safe (ES5) on purpose: it must run even where the dashboard's own
# script cannot. Five seconds in, it reports straight to /echo/report, which
# works whether or not the Alexa SDK started.
#
# It also fits the dashboard to the Echo before the page builds:
#  - The Echo's web view has DOM storage switched off (localStorage is null),
#    which stopped start-up at the first getItem - "Connecting..." for ever. An
#    in-memory stand-in lets it run; nothing there needs to persist.
#  The Start URL sets the layout (?layout=tiled on a 15" Show, classic on a
#  9" - see _alexa_layout), as Auto would pick the phone layout on a touch screen.
_ECHO_ERROR_CATCHER = """<script>(function(){var ok=false;try{ok=!!window.localStorage;}catch(e){}
if(!ok){var m={},s={getItem:function(k){return Object.prototype.hasOwnProperty.call(m,k)?m[k]:null;},
setItem:function(k,v){m[k]=String(v);},removeItem:function(k){delete m[k];},clear:function(){m={};},
key:function(i){return Object.keys(m)[i]||null;}};
Object.defineProperty(s,'length',{get:function(){return Object.keys(m).length;}});
try{Object.defineProperty(window,'localStorage',{value:s,configurable:true});}catch(e){}}})();</script>
<script>window.__echoErr=[];window.addEventListener('error',function(e){
window.__echoErr.push((e.message||'error')+' @'+String(e.filename||'').split('/').pop()+':'+e.lineno);});
setTimeout(function(){try{var d=JSON.stringify({ua:navigator.userAgent,w:window.innerWidth,
h:window.innerHeight,dpr:window.devicePixelRatio,alexa_sdk:!!window.Alexa,
script_ok:typeof showView==='function',errors:window.__echoErr.slice(0,10)});
new Image().src='/echo/report?d='+encodeURIComponent(d).slice(0,3000);}catch(x){}},5000);</script>
"""
_echo_reports: list = []   # timestamps, to cap how often /echo/report can log


@app.route("/echo/report")
def echo_report():
    """Diagnostics from the Echo page (browser, screen, script errors). Public,
    so it only logs while the skill is configured, at most 20 times an hour."""
    if not ALEXA_SKILL_ID:
        return ("", 404)
    now = time.time()
    _echo_reports[:] = [t for t in _echo_reports if now - t < 3600]
    if len(_echo_reports) < 20:
        _echo_reports.append(now)
        log.info("Alexa: Echo page report %s", request.args.get("d", "")[:3000])
    return ("", 204)


@app.route("/echo")
def echo_page():
    if not ALEXA_SKILL_ID:
        return jsonify({"ok": False, "error": "Not found"}), 404
    html = (Path(__file__).parent / "dashboard.html").read_text(encoding="utf-8")
    # Collect script errors from the very start, for the bridge's report
    h = html.find("<head>")
    if h >= 0:
        h += len("<head>")
        html = html[:h] + _ECHO_ERROR_CATCHER + html[h:]
    i = html.rfind("</body>")
    html = html[:i] + _ALEXA_BRIDGE + html[i:] if i >= 0 else html + _ALEXA_BRIDGE
    resp = make_response(html)
    resp.headers["Content-Type"]  = "text/html; charset=utf-8"
    resp.headers["Cache-Control"] = "no-cache"
    return resp


# ── Embedding (#61) ───────────────────────────────────────────────────────────
# By default nothing may show the dashboard inside a frame. That is what stops
# another site loading it invisibly over its own page and tricking clicks onto
# the inverter controls. [server] frame_ancestors relaxes it for exact, listed
# origins only - e.g. a Home Assistant "Webpage" dashboard:
#     frame_ancestors = http://homeassistant.local:8123
# Each entry must be a bare scheme://host[:port] origin. Anything else (paths,
# wildcards, "*") is skipped with a log line rather than silently widening the
# policy or silently dropping it.
_FRAME_ORIGIN_RE = re.compile(r"^https?://[a-z0-9.-]+(:\d{1,5})?$", re.IGNORECASE)


def _parse_frame_ancestors(raw: str) -> list:
    origins = []
    for item in re.split(r"[\s,]+", raw or ""):
        item = item.strip().rstrip("/")
        if not item:
            continue
        if _FRAME_ORIGIN_RE.match(item):
            if item.lower() not in origins:
                origins.append(item.lower())
        else:
            log.warning("frame_ancestors: ignoring %r - each entry must be an origin "
                        "like http://homeassistant.local:8123", item)
    return origins


FRAME_ANCESTORS = _parse_frame_ancestors(FRAME_ANCESTORS_RAW)


# ── AI assistants: MCP server (v3.5) ───────────────────────────────────────────
# Lets the user's own AI (Claude, ChatGPT, LM Studio, Cursor ...) read the
# dashboard through the Model Context Protocol. Streamable HTTP transport with
# JSON replies only (no SSE stream, no sessions): every POST /mcp carries one
# JSON-RPC message and gets its answer straight back. Plain JSON-RPC, so no
# library is needed.
#
# Phase 1 is read-only. No tool opens a connection to the inverter (the dongle
# is single-client, see #63): live figures come from the listen loop's cache,
# history from the same helpers the UI uses, so the AI sees the UI's numbers.
#
# Always token-protected, whatever require_auth says. Only a SHA-256 hash of
# the token is stored; the token itself is shown once, when it is made.

_MCP_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
_MCP_RATE_MAX = 120                 # requests per minute, all clients together
_mcp_hits: list = []
_mcp_hits_lock = threading.Lock()

_MCP_INSTRUCTIONS = (
    "ACBC GivEnergy Dashboard: a home solar and battery system. "
    "Power is in watts (W), energy in kWh, money in pence (p) with the currency "
    "symbol given; costs include the standing charge where stated. Times are the "
    "home's local time (UK). Use the tools for every figure and don't estimate or "
    "total numbers yourself when a tool can give them: get_energy_history already "
    "sums any date range. 'home' is the house's consumption, 'plugin' is plug-in "
    "solar (EcoFlow) that is not wired through the inverter. EV charging and heat "
    "pump figures are parts of home, not extra to it. If control tools are "
    "listed, they change the real inverter: say what you are about to do and get the "
    "user's go-ahead first, and check get_live_status and get_schedule beforehand."
)


def _mcp_token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _mcp_token_ok(header: str) -> bool:
    if not MCP_TOKEN_HASH or not header.startswith("Bearer "):
        return False
    return hmac.compare_digest(_mcp_token_hash(header[7:].strip()), MCP_TOKEN_HASH)


def _mcp_rate_ok(now: float = None) -> bool:
    now = time.time() if now is None else now
    with _mcp_hits_lock:
        while _mcp_hits and _mcp_hits[0] < now - 60:
            _mcp_hits.pop(0)
        if len(_mcp_hits) >= _MCP_RATE_MAX:
            return False
        _mcp_hits.append(now)
        return True


def _mcp_origin_ok(origin: str, host: str) -> bool:
    """MCP servers must refuse browser requests from other sites (DNS
    rebinding). Desktop and cloud clients send no Origin at all."""
    if not origin:
        return True
    return urllib.parse.urlsplit(origin).netloc.lower() == (host or "").lower()


class _McpToolError(Exception):
    """A tool failed in a way the AI should be told about (bad dates, no data)."""


def _mcp_local(ts: float) -> str:
    return _alexa_now(ts).strftime("%Y-%m-%d %H:%M")


def _mcp_date(v, name: str):
    try:
        return datetime.strptime(str(v), "%Y-%m-%d").date()
    except ValueError:
        raise _McpToolError(f"{name} must be a date like 2026-12-04")


# ·· Tools ····················································································

def _mcp_live_status(_args: dict) -> dict:
    d = _alexa_live()
    if not d or not d.get("ok", True) or "soc" not in d:
        raise _McpToolError("No live data yet - the dashboard is still connecting to the inverter.")
    now = time.time()

    def direction(on_a, on_b, a, b):
        return a if d.get(on_a) else b if d.get(on_b) else "idle"

    out = {
        "time": _mcp_local(now),
        "data_age_s": int(now - d["ts"]) if d.get("ts") else None,
        "battery_soc_pct": d.get("soc"),
        "battery_capacity_kwh": _battery_capacity_kwh(),
        "solar_w": d.get("solar_w"),
        "home_w": d.get("home_w"),
        "battery_w": d.get("battery_w"),
        "battery": direction("battery_charging", "battery_discharging", "charging", "discharging"),
        "grid_w": d.get("grid_w"),
        "grid": direction("grid_importing", "grid_exporting", "importing", "exporting"),
        "inverter_status": _status_label(d["status"]) if d.get("status") is not None else None,
        "battery_temp_c": d.get("t_battery"),
        "inverter_temp_c": d.get("t_heatsink"),
        "today": {
            "solar_kwh": d.get("solar_today"),
            "grid_import_kwh": d.get("grid_in_today"),
            "grid_export_kwh": d.get("grid_out_today"),
            "battery_charge_kwh": d.get("bat_chg_today"),
            "battery_discharge_kwh": d.get("bat_dis_today"),
        },
        "scheduler": {"enabled": SCHEDULER_ENABLED, "status": _sched_last_status,
                      "baseline": SCHEDULER_BASELINE},
        "quick_charge_active": d.get("quick_charge_active", False),
        "quick_export_active": d.get("quick_discharge_active", False),
        "hold_until": _mcp_local(_sched_hold_until) if now < _sched_hold_until else None,
        "ai_control_allowed": MCP_ALLOW_CONTROL,
    }
    if ECOFLOW_ENABLED:
        out["plugin_solar_w"] = d.get("plugin_w")
        out["today"]["plugin_solar_kwh"] = d.get("plugin_today")
    # EV charger and heat pump: parts of home_w, not extra to it (#62)
    if EV_ENABLED:
        out["ev_charging_w"] = round(_ev.power_w()) if _ev.power_w() is not None else None
        out["today"]["ev_charging_kwh"] = round(_load_kwh_for_day("ev_w", _today_str()), 2)
    if HP_ENABLED:
        out["heat_pump_w"] = round(_hp.power_w()) if _hp.power_w() is not None else None
        out["today"]["heat_pump_kwh"] = round(_load_kwh_for_day("hp_w", _today_str()), 2)
    if _tariff_configured():
        out["today"].update({
            "currency_symbol": TARIFF_CURRENCY,
            "import_cost_p": round(d.get("import_cost_p") or 0, 2),
            "export_income_p": round(d.get("export_income_p") or 0, 2),
            "standing_charge_p": TARIFF_STANDING_P,
        })
        out["rate_now"] = {"import_p_per_kwh": round(_tariff_import_rate(now), 2),
                           "export_p_per_kwh": round(_tariff_export_rate(now), 2)}
    if AXLE_ENABLED:
        ev = _axle_event
        out["axle_grid_event"] = None if not ev else {
            "start": _mcp_local(ev["start"]), "end": _mcp_local(ev["end"]),
            "type": ev["type"], "opted_out": ev["opted_out"],
            "active_now": ev["start"] <= now < ev["end"]}
    return out


def _mcp_day_costs(days: list) -> dict:
    """day -> (import p, export p, standing p), the same figures History uses."""
    if not days or not _tariff_configured():
        return {}
    if not TARIFF_TOU:
        return {}                     # flat rate: worked out from the kWh below
    today = datetime.now().strftime("%Y-%m-%d")
    past = [x for x in days if x != today]
    out = {}
    if past:
        _ensure_daily_costs(past)
        with _db() as conn:
            for i in range(0, len(past), 500):
                chunk = past[i:i + 500]
                for r in conn.execute(
                        "SELECT date, import_cost_p, export_income_p, standing_charge_p "
                        f"FROM daily_costs WHERE date IN ({','.join('?' * len(chunk))})", chunk):
                    out[r[0]] = (r[1] or 0, r[2] or 0, r[3] or 0)
    if today in days:
        with _lock:
            out[today] = (_cached.get("import_cost_p", 0) or 0,
                          _cached.get("export_income_p", 0) or 0, TARIFF_STANDING_P)
    return out


def _mcp_group_key(day: str, group: str) -> str:
    if group == "day":
        return day
    if group == "month":
        return day[:7]
    if group == "year":
        return day[:4]
    d = datetime.strptime(day, "%Y-%m-%d").date()
    return (d - timedelta(days=d.weekday())).isoformat()       # Monday


def _mcp_energy_history(args: dict) -> dict:
    group = str(args.get("group_by") or "day").lower()
    if group not in ("day", "week", "month", "year"):
        raise _McpToolError("group_by must be day, week, month or year")
    today = _alexa_now().date()
    end = _mcp_date(args["end_date"], "end_date") if args.get("end_date") else today
    if not args.get("start_date"):
        raise _McpToolError("start_date is required")
    start = _mcp_date(args["start_date"], "start_date")
    end = min(end, today)
    if start > end:
        raise _McpToolError("start_date is after end_date (or in the future)")
    if group == "day" and (end - start).days > 400:
        raise _McpToolError("For more than 400 days, group by week, month or year")
    _ensure_daily_totals()
    with _db() as conn:
        rows = conn.execute(
            "SELECT day, s, gi, go_, bc, bd, p, ev, hp FROM daily_totals WHERE day BETWEEN ? AND ? "
            "ORDER BY day", (start.isoformat(), end.isoformat())).fetchall()
    costs = _mcp_day_costs([r["day"] for r in rows])
    flat = _tariff_configured() and not TARIFF_TOU
    fields = ("s", "gi", "go_", "bc", "bd", "p", "ev", "hp", "imp", "exp", "sc")

    def blank():
        return {k: 0.0 for k in fields} | {"days": 0}

    groups: dict = {}
    total = blank()
    for r in rows:
        if flat:
            c = ((r["gi"] or 0) * TARIFF_IMPORT_P, (r["go_"] or 0) * TARIFF_EXPORT_P,
                 TARIFF_STANDING_P)
        else:
            c = costs.get(r["day"], (0, 0, 0))
        for g in (groups.setdefault(_mcp_group_key(r["day"], group), blank()), total):
            for k in ("s", "gi", "go_", "bc", "bd", "p", "ev", "hp"):
                g[k] += r[k] or 0
            g["imp"] += c[0]; g["exp"] += c[1]; g["sc"] += c[2]
            g["days"] += 1

    def shape(key, g):
        o = {"period": key, "days_with_data": g["days"],
             "solar_kwh": round(g["s"] + g["p"], 2),
             "home_kwh": round(max(0, g["s"] + g["p"] + g["gi"] + g["bd"] - g["go_"] - g["bc"]), 2),
             "grid_import_kwh": round(g["gi"], 2), "grid_export_kwh": round(g["go_"], 2),
             "battery_charge_kwh": round(g["bc"], 2), "battery_discharge_kwh": round(g["bd"], 2)}
        if ECOFLOW_ENABLED or g["p"]:
            o["plugin_solar_kwh"] = round(g["p"], 2)
        # Parts of home_kwh, not extra to it
        if EV_ENABLED or g["ev"]:
            o["ev_charging_kwh"] = round(g["ev"], 2)
        if HP_ENABLED or g["hp"]:
            o["heat_pump_kwh"] = round(g["hp"], 2)
        if _tariff_configured():
            o.update({"import_cost_p": round(g["imp"], 2), "export_income_p": round(g["exp"], 2),
                      "standing_charge_p": round(g["sc"], 2),
                      "net_cost_p": round(g["imp"] + g["sc"] - g["exp"], 2)})
        return o

    out = {"start_date": start.isoformat(), "end_date": end.isoformat(), "group_by": group,
           "periods": [shape(k, g) for k, g in groups.items()],
           "total": shape(f"{start.isoformat()} to {end.isoformat()}", total)}
    if _tariff_configured():
        out["currency_symbol"] = TARIFF_CURRENCY
        pending = _costs_pending()
        if pending:
            out["note"] = (f"Costs for {pending} day(s) are still being worked out in the "
                           "background, so cost figures may be low. Ask again in a few minutes.")
    if not rows:
        out["note"] = "No data recorded in this date range."
    return out


def _mcp_hourly(args: dict) -> dict:
    day = _mcp_date(args.get("date", ""), "date").isoformat()
    hours = _hourly_rows(day)
    if not any(h["soc"] is not None for h in hours):
        raise _McpToolError(f"No data recorded on {day}")
    return {"date": day, "hours": hours,
            "note": "Energy per hour in kWh. soc is the hour's average battery %."}


def _mcp_year_review(args: dict) -> dict:
    year = int(args.get("year") or datetime.now().year)
    if not 2000 <= year <= 2100:
        raise _McpToolError("year looks wrong")
    return _year_review_data(year)


_MCP_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _mcp_schedule(_args: dict) -> dict:
    with _db() as conn:
        rules = [_rule_row(r) for r in conn.execute(
            "SELECT * FROM schedules ORDER BY start_hhmm, id")]
    for r in rules:
        m = r.pop("days_mask")
        r["days"] = "every day" if m == 127 else ", ".join(
            n for i, n in enumerate(_MCP_DAYS) if m & (1 << i))
        r["power_pct_of_max"] = r.pop("power_pct") * 2       # stored 0-50 = 0-100%
    out = {"scheduler_enabled": SCHEDULER_ENABLED, "status": _sched_last_status,
           "baseline_mode_outside_rules": SCHEDULER_BASELINE,
           "baseline_reserve_soc_pct": SCHEDULER_BASELINE_SOC_RESERVE,
           "max_charge_w": MAX_CHARGE_W, "max_discharge_w": MAX_DISCHARGE_W,
           "rules": rules,
           "note": ("Rules run in 30-minute blocks. charge fills to target_soc; export "
                    "sends the battery to the grid down to target_soc; hold keeps the "
                    "battery from discharging.")}
    if AXLE_ENABLED:
        out["axle"] = {"min_soc_pct_in_evening_events": AXLE_MIN_SOC,
                       "max_soc_pct_before_events": AXLE_MAX_SOC,
                       "evening_window": "-".join(AXLE_DEEP_FLOOR_WINDOW),
                       "no_charge_window": "-".join(AXLE_NO_CHARGE_WINDOW)}
    return out


def _mcp_tariff(args: dict) -> dict:
    if not _tariff_configured():
        raise _McpToolError("No tariff is set up in the dashboard.")
    now = time.time()
    hours = max(1, min(48, int(args.get("hours") or 24)))
    slots = _alexa_rate_slots(now, hours)
    out = {"source": TARIFF_SOURCE, "currency_symbol": TARIFF_CURRENCY,
           "standing_charge_p_per_day": TARIFF_STANDING_P,
           "import_now_p_per_kwh": round(_tariff_import_rate(now), 2),
           "export_now_p_per_kwh": round(_tariff_export_rate(now), 2),
           "price_bands": []}
    # Runs of half hours at the same prices, merged into one band each (a TOU
    # day is a handful of bands rather than 48 lines).
    for t, r in slots:
        imp, exp = round(r, 2), round(_tariff_export_rate(t), 2)
        bands = out["price_bands"]
        if bands and bands[-1]["import_p_per_kwh"] == imp and bands[-1]["export_p_per_kwh"] == exp:
            bands[-1]["to"] = _mcp_local(t + 1800)
        else:
            bands.append({"from": _mcp_local(t), "to": _mcp_local(t + 1800),
                          "import_p_per_kwh": imp, "export_p_per_kwh": exp})
    best = _alexa_cheapest(slots, 4)
    if best and not _alexa_flat(slots):
        out["cheapest_2h_import"] = {"start": _mcp_local(best[0]),
                                     "average_p_per_kwh": round(best[1], 2)}
    return out


def _mcp_forecast(_args: dict) -> dict:
    out = {}
    if _sf_configured():
        with _lock:
            sf = dict(_sf_cached)
        if sf:
            now = datetime.now()
            keep = {now.date().isoformat(), (now.date() + timedelta(days=1)).isoformat()}
            out["solar_forecast"] = {
                "source": "Forecast.Solar",
                "kwh_by_day": {x["date"]: round(x["value"] / 1000, 2)
                               for x in sf.get("watt_hours_day", [])},
                "kwh_by_hour": {x["timestamp"][:16]: round(x["value"] / 1000, 2)
                                for x in sf.get("watt_hours_period", [])
                                if x["timestamp"][:10] in keep and x["value"]},
            }
            typical = _alexa_recent_solar()
            if typical:
                out["solar_forecast"]["average_daily_solar_last_14_days_kwh"] = round(typical, 2)
        else:
            out["solar_forecast"] = "configured but not fetched yet"
    else:
        out["solar_forecast"] = "not set up"
    with _lock:
        wx = dict(_weather_cached)
    out["weather_now"] = wx or "not set up"
    if wx and "weather_code" in wx:
        wx["description"] = _MET_WEATHER.get(wx["weather_code"], "")
    return out


def _mcp_event_log(args: dict) -> dict:
    limit = max(1, min(200, int(args.get("limit") or 50)))
    rows = _log_rows(limit)
    return {"entries": [{"time": _mcp_local(r["ts"]), "kind": r["kind"], "message": r["message"]}
                        for r in rows]}


# ·· Control tools (phase 2) ··················································
# Listed, and callable, only while [mcp] allow_control is on. Each one goes
# through the same code as the dashboard's own buttons (quick actions, the
# scheduler's timed hold, the schedule table, the control panel) - there are no
# raw register writes. Extra limits on top:
#   - never charge during an Axle event or the Axle no-charge window, and never
#     hold through an Axle event (it would stop the paid export);
#   - export rules can't stop below the scheduler reserve;
#   - while the scheduler is on, the reserve belongs to it, so set_reserve is
#     refused (change a rule instead);
#   - at most _MCP_CONTROL_MAX actions an hour;
#   - every action, done or refused, goes in the event log as "AI: ...".

_MCP_CONTROL_MAX = 10               # control actions per rolling hour
_mcp_control_hits: list = []
_MCP_HOLD_MAX_H = 24


def _mcp_control_rate_ok(now: float = None) -> bool:
    now = time.time() if now is None else now
    with _mcp_hits_lock:
        while _mcp_control_hits and _mcp_control_hits[0] < now - 3600:
            _mcp_control_hits.pop(0)
        if len(_mcp_control_hits) >= _MCP_CONTROL_MAX:
            return False
        _mcp_control_hits.append(now)
        return True


def _mcp_axle_block(what: str, until: float = None) -> "str | None":
    """Why `what` would clash with an Axle event (now, or before `until`)."""
    if not AXLE_ENABLED or not _axle_event or _axle_event.get("opted_out"):
        return None
    ev, now = _axle_event, time.time()
    if ev["start"] <= now < ev["end"]:
        return f"An Axle grid event is running until {_mcp_local(ev['end'])}, so I won't {what} now."
    if until is not None and now < ev["start"] < until:
        return (f"An Axle grid event starts at {_mcp_local(ev['start'])}, so I won't {what} "
                "past then - the battery needs to export during the event.")
    return None


def _mcp_in_no_charge_window(now: float = None) -> bool:
    if not AXLE_ENABLED:
        return False
    t = _alexa_now(now)
    m = t.hour * 60 + t.minute
    s, e = (int(x[:2]) * 60 + int(x[3:]) for x in AXLE_NO_CHARGE_WINDOW)
    return (s <= m < e) if s < e else (m >= s or m < e)


def _mcp_done(msg: str) -> dict:
    _log_event("info", f"AI: {msg}")
    return {"done": True, "message": msg}


def _mcp_refuse(msg: str):
    _log_event("info", f"AI request refused: {msg}")
    raise _McpToolError(msg)


def _mcp_quick(action: str, args: dict) -> dict:
    name = "charge" if action == "charge" else "export"
    start = str(args.get("action") or "start").lower()
    if start not in ("start", "cancel"):
        raise _McpToolError("action must be start or cancel")
    if not QUICK_ACTIONS_ENABLED:
        _mcp_refuse("Quick actions are switched off in the dashboard settings.")
    if start == "start" and action == "charge":
        blocked = _mcp_axle_block("charge from the grid")
        if blocked:
            _mcp_refuse(blocked)
        if _mcp_in_no_charge_window():
            _mcp_refuse("It's inside the no-charge window ("
                        + "-".join(AXLE_NO_CHARGE_WINDOW) + "), so I won't charge from the grid now.")
    res = _quick_action_apply(action, start == "start")
    if not res.get("ok"):
        raise _McpToolError(f"Quick {name} failed: {res.get('error', 'unknown error')}")
    if start == "cancel":
        return _mcp_done(f"quick {name} cancelled")
    end = _quick_charge_until if action == "charge" else _quick_discharge_until
    extra = (f" up to {QUICK_CHARGE_TARGET_SOC}%" if action == "charge"
             else f" down to {max(4, SCHEDULER_BASELINE_SOC_RESERVE)}%")
    return _mcp_done(f"quick {name} started{extra}, until {_mcp_local(end)}")


def _mcp_quick_charge(args: dict) -> dict:
    return _mcp_quick("charge", args)


def _mcp_quick_export(args: dict) -> dict:
    return _mcp_quick("discharge", args)


def _mcp_hold(args: dict) -> dict:
    """Stop the battery discharging until a time, through the scheduler."""
    global _sched_hold_until
    until_s = str(args.get("until") or "").strip().lower()
    if until_s == "cancel":
        if time.time() >= _sched_hold_until:
            return {"done": False, "message": "There was no hold to cancel."}
        _sched_hold_until = 0.0
        return _mcp_done("hold cancelled, the schedule is back in charge")
    if not SCHEDULER_ENABLED:
        _mcp_refuse("The hold works through the scheduler, which is switched off.")
    now = _alexa_now()
    at = _alexa_until(until_s, now) if re.fullmatch(r"\d{1,2}:\d{2}", until_s) else None
    if not at:
        raise _McpToolError("until must be a time like 16:00, or 'cancel'")
    until = time.time() + (at - now).total_seconds()
    if until - time.time() > _MCP_HOLD_MAX_H * 3600:
        raise _McpToolError(f"A hold can last at most {_MCP_HOLD_MAX_H} hours.")
    blocked = _mcp_axle_block("hold the battery", until)
    if blocked:
        _mcp_refuse(blocked)
    _sched_hold_until = until
    return _mcp_done(f"holding the battery (no discharge) until {_mcp_local(until)}, "
                     "then the schedule takes over again")


def _mcp_rule(rule_id) -> dict:
    try:
        rid = int(rule_id)
    except (TypeError, ValueError):
        raise _McpToolError("rule_id must be a number from get_schedule")
    with _db() as conn:
        r = conn.execute("SELECT * FROM schedules WHERE id=?", (rid,)).fetchone()
    if not r:
        raise _McpToolError(f"There is no schedule rule {rid}. Use get_schedule to see the rules.")
    return _rule_row(r)


def _mcp_rule_text(r: dict) -> str:
    s = f"rule {r['id']} ({r['action']} {r['start']}-{r['end']}"
    if r["target_soc"] is not None:
        s += f" to {r['target_soc']}%"
    if r["action"] in ("charge", "export") and r.get("power_pct") is not None:
        s += f" at {r['power_pct'] * 2}% power"          # stored 0-50 = 0-100%
    return s + ")"


def _mcp_set_rule_enabled(args: dict) -> dict:
    r = _mcp_rule(args.get("rule_id"))
    if not isinstance(args.get("enabled"), bool):
        raise _McpToolError("enabled must be true or false")
    on = args["enabled"]
    if r["enabled"] == on:
        return {"done": False, "message": f"{_mcp_rule_text(r)} is already {'on' if on else 'off'}."}
    _mcp_save_undo("set_rule_enabled")
    with _db() as conn:
        conn.execute("UPDATE schedules SET enabled=? WHERE id=?", (int(on), r["id"]))
        conn.commit()
    return _mcp_done(f"{_mcp_rule_text(r)} switched {'on' if on else 'off'}")


def _mcp_set_rule_target(args: dict) -> dict:
    r = _mcp_rule(args.get("rule_id"))
    if r["action"] not in ("charge", "export"):
        raise _McpToolError("Only charge and export rules have a target %.")
    try:
        pct = int(args.get("target_soc"))
    except (TypeError, ValueError):
        raise _McpToolError("target_soc must be a whole number")
    floor = max(4, SCHEDULER_BASELINE_SOC_RESERVE) if r["action"] == "export" else 4
    if not floor <= pct <= 100:
        _mcp_refuse(f"The target for {_mcp_rule_text(r)} must be between {floor} and 100%"
                    + (" (exports never go below the scheduler reserve)." if floor > 4 else "."))
    if r["predictive"]:
        _mcp_refuse(f"{_mcp_rule_text(r)} sets its own target from the solar forecast.")
    if r["target_soc"] == pct:
        return {"done": False, "message": f"{_mcp_rule_text(r)} is already {pct}%."}
    old = _mcp_rule_text(r)
    _mcp_save_undo("set_rule_target")
    with _db() as conn:
        conn.execute("UPDATE schedules SET target_soc=? WHERE id=?", (pct, r["id"]))
        conn.commit()
    return _mcp_done(f"{old} target changed to {pct}%")


def _mcp_set_reserve(args: dict) -> dict:
    if SCHEDULER_ENABLED:
        _mcp_refuse("The scheduler is on and sets the reserve itself. Change a schedule "
                    "rule instead, or turn the scheduler off in the dashboard.")
    try:
        pct = int(args.get("percent"))
    except (TypeError, ValueError):
        raise _McpToolError("percent must be a whole number")
    if not 4 <= pct <= 100:
        raise _McpToolError("The reserve must be between 4 and 100%.")
    res = _execute_control("set_soc_reserve", {"value": pct})
    if not res.get("ok"):
        raise _McpToolError(f"Setting the reserve failed: {res.get('message', 'unknown error')}")
    return _mcp_done(f"battery reserve set to {pct}%")


_START_CANCEL = {"action": {"type": "string", "enum": ["start", "cancel"],
                            "description": "default start"}}
_MCP_CONTROL_TOOLS = {
    "quick_charge": (_mcp_quick_charge, "Quick charge",
        "Charge the battery from the grid for one hour (up to the quick-charge target set "
        "in the dashboard), or cancel a running quick charge. Refused during an Axle event "
        "or the no-charge window.", _START_CANCEL, []),
    "quick_export": (_mcp_quick_export, "Quick export",
        "Export the battery to the grid at full power for one hour, stopping at the "
        "scheduler reserve, or cancel a running quick export.", _START_CANCEL, []),
    "hold_battery": (_mcp_hold, "Hold the battery",
        "Stop the battery discharging until a time today or tomorrow (solar can still "
        "charge it); the house runs from the grid meanwhile. Needs the scheduler on. "
        "until='cancel' ends a hold early.",
        {"until": {"type": "string", "description": "HH:MM, or cancel"}}, ["until"]),
    "set_rule_enabled": (_mcp_set_rule_enabled, "Switch a schedule rule on or off",
        "Turn one schedule rule on or off. Get rule ids from get_schedule.",
        {"rule_id": {"type": "integer"}, "enabled": {"type": "boolean"}},
        ["rule_id", "enabled"]),
    "set_rule_target": (_mcp_set_rule_target, "Change a rule's target",
        "Change the target battery % of a charge rule (charge up to) or an export rule "
        "(export down to; never below the scheduler reserve).",
        {"rule_id": {"type": "integer"}, "target_soc": {"type": "integer"}},
        ["rule_id", "target_soc"]),
    "set_reserve": (_mcp_set_reserve, "Set the battery reserve",
        "Set the battery reserve %. Only when the scheduler is off - otherwise change "
        "a schedule rule.", {"percent": {"type": "integer"}}, ["percent"]),
}


# ·· Schedule programming tools ·················································
# So people can work out a schedule with their AI and then have it programmed.
# Every rule goes through _validate_rule (the schedule page's own checks) plus
# the AI limits below. Before each AI change the whole schedule (rules and
# settings) is saved, so undo_schedule_change can put it back exactly.

_MCP_MAX_RULES = 20
_MCP_DAY_NAMES = {n.lower(): i for i, n in enumerate(_MCP_DAYS)}
_MCP_UNDO_PATH = _DATA_DIR / "ai_schedule_undo.json"


def _mcp_days_mask(days) -> int:
    if days is None or (isinstance(days, str) and days.strip().lower() in ("", "every day", "all")):
        return 127
    if isinstance(days, str):
        days = [d for d in re.split(r"[\s,]+", days) if d]
    mask = 0
    for d in days:
        k = str(d).strip().lower()[:3]
        if k not in _MCP_DAY_NAMES:
            raise _McpToolError(f"Unknown day '{d}' - use Mon, Tue, Wed, Thu, Fri, Sat, Sun")
        mask |= 1 << _MCP_DAY_NAMES[k]
    if not mask:
        raise _McpToolError("days must name at least one day")
    return mask


def _mcp_window_blocks(start: str, end: str) -> set:
    s, e = _hhmm_to_min(start), _hhmm_to_min(end)
    return {m for m in range(0, 1440, 30) if _block_contains(start, end, m)} if s != e else set()


def _mcp_clean_rule(spec: dict) -> dict:
    """An AI-supplied rule, checked and in the schedule table's own form."""
    if not isinstance(spec, dict):
        raise _McpToolError("Each rule must be an object")
    data = {"action": spec.get("action"), "start": spec.get("start"), "end": spec.get("end"),
            "days_mask": _mcp_days_mask(spec.get("days")),
            "predictive": bool(spec.get("predictive", False))}
    if spec.get("target_soc") is not None:
        data["target_soc"] = spec["target_soc"]
    elif str(spec.get("action")).lower() in ("charge", "export"):
        raise _McpToolError(f"A {spec.get('action')} rule needs target_soc")
    try:
        pct = int(spec.get("power_pct", 100))
    except (TypeError, ValueError):
        raise _McpToolError("power_pct must be a whole number, 1-100")
    if not 1 <= pct <= 100:
        raise _McpToolError("power_pct must be between 1 and 100")
    # Stored 0-50 = 0-100%, so power moves in 2% steps. An odd figure rounds DOWN
    # (75 -> 74%): never more power than was asked for. The reply's rule text
    # gives the figure actually set.
    data["power_pct"] = max(1, pct // 2)
    try:
        clean = _validate_rule(data)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise _McpToolError(str(exc))
    clean["enabled"] = bool(spec.get("enabled", True))
    label = f"{clean['action']} {clean['start']}-{clean['end']}"
    if clean["action"] == "export":
        floor = max(4, SCHEDULER_BASELINE_SOC_RESERVE)
        if clean["target_soc"] < floor:
            _mcp_refuse(f"{label}: exports can't go below the scheduler reserve ({floor}%).")
    if clean["action"] == "charge" and AXLE_ENABLED:
        clash = _mcp_window_blocks(clean["start"], clean["end"]) & \
            _mcp_window_blocks(*AXLE_NO_CHARGE_WINDOW)
        if clash:
            _mcp_refuse(f"{label}: overlaps the no-charge window "
                        f"({'-'.join(AXLE_NO_CHARGE_WINDOW)}), so it can't charge then.")
    return clean


def _mcp_rule_from_row(r: dict) -> dict:
    """A stored rule as create_rule/update_rule input."""
    return {"action": r["action"], "start": r["start"], "end": r["end"],
            "days": [n for i, n in enumerate(_MCP_DAYS) if r["days_mask"] & (1 << i)],
            "target_soc": r["target_soc"], "power_pct": max(1, r["power_pct"] * 2),
            "predictive": r["predictive"], "enabled": r["enabled"]}


def _mcp_all_rules() -> list:
    with _db() as conn:
        return [_rule_row(r) for r in conn.execute("SELECT * FROM schedules ORDER BY start_hhmm, id")]


def _mcp_insert(conn, c: dict) -> int:
    cur = conn.execute(
        "INSERT INTO schedules (enabled, action, start_hhmm, end_hhmm, days_mask, target_soc, "
        "power_pct, predictive, created) VALUES (?,?,?,?,?,?,?,?,?)",
        (int(c["enabled"]), c["action"], c["start"], c["end"], c["days_mask"],
         c["target_soc"], c["power_pct"], int(c["predictive"]), int(time.time())))
    return cur.lastrowid


def _mcp_save_undo(what: str) -> None:
    """Keep the schedule as it is now, so the AI change about to happen can be undone."""
    snap = {"saved": time.time(), "before": what, "rules": _mcp_all_rules(),
            "settings": {"master_enabled": SCHEDULER_ENABLED, "baseline": SCHEDULER_BASELINE,
                         "baseline_soc_reserve": SCHEDULER_BASELINE_SOC_RESERVE}}
    _MCP_UNDO_PATH.write_text(json.dumps(snap), encoding="utf-8")


def _mcp_create_rule(args: dict) -> dict:
    clean = _mcp_clean_rule(args)
    if len(_mcp_all_rules()) >= _MCP_MAX_RULES:
        _mcp_refuse(f"The schedule already has {_MCP_MAX_RULES} rules.")
    _mcp_save_undo("create_rule")
    with _db() as conn:
        rid = _mcp_insert(conn, clean)
        conn.commit()
    return _mcp_done(f"added {_mcp_rule_text(dict(clean, id=rid))}") | {"rule_id": rid}


def _mcp_update_rule(args: dict) -> dict:
    old = _mcp_rule(args.get("rule_id"))
    spec = _mcp_rule_from_row(old)
    for k in ("action", "start", "end", "days", "target_soc", "power_pct", "predictive", "enabled"):
        if k in args:
            spec[k] = args[k]
    if spec["action"] == "hold":
        spec["target_soc"] = None
    clean = _mcp_clean_rule(spec)
    _mcp_save_undo("update_rule")
    with _db() as conn:
        conn.execute(
            "UPDATE schedules SET enabled=?, action=?, start_hhmm=?, end_hhmm=?, days_mask=?, "
            "target_soc=?, power_pct=?, predictive=? WHERE id=?",
            (int(clean["enabled"]), clean["action"], clean["start"], clean["end"],
             clean["days_mask"], clean["target_soc"], clean["power_pct"],
             int(clean["predictive"]), old["id"]))
        conn.commit()
    return _mcp_done(f"{_mcp_rule_text(old)} changed to {_mcp_rule_text(dict(clean, id=old['id']))}")


def _mcp_delete_rule(args: dict) -> dict:
    r = _mcp_rule(args.get("rule_id"))
    _mcp_save_undo("delete_rule")
    with _db() as conn:
        conn.execute("DELETE FROM schedules WHERE id=?", (r["id"],))
        conn.commit()
    return _mcp_done(f"deleted {_mcp_rule_text(r)}")


def _mcp_replace_schedule(args: dict) -> dict:
    specs = args.get("rules")
    if not isinstance(specs, list):
        raise _McpToolError("rules must be a list of rules")
    if len(specs) > _MCP_MAX_RULES:
        raise _McpToolError(f"At most {_MCP_MAX_RULES} rules")
    cleans = []
    for i, spec in enumerate(specs, 1):
        try:
            cleans.append(_mcp_clean_rule(spec))
        except _McpToolError as exc:
            raise _McpToolError(f"Rule {i}: {exc}") from None
    _mcp_save_undo("replace_schedule")
    with _db() as conn:                      # one transaction: never half a schedule
        conn.execute("DELETE FROM schedules")
        ids = [_mcp_insert(conn, c) for c in cleans]
        conn.commit()
    summary = "; ".join(_mcp_rule_text(dict(c, id=i)) for c, i in zip(cleans, ids)) or "no rules"
    return _mcp_done(f"schedule replaced with {len(cleans)} rule(s): {summary}") | {"rule_ids": ids}


def _mcp_schedule_settings(args: dict) -> dict:
    change = {}
    if "enabled" in args:
        if not isinstance(args["enabled"], bool):
            raise _McpToolError("enabled must be true or false")
        change["master_enabled"] = args["enabled"]
    if "baseline" in args:
        b = str(args["baseline"]).lower()
        if b not in _SCHED_BASELINES:
            raise _McpToolError(f"baseline must be one of {', '.join(_SCHED_BASELINES)}")
        change["baseline"] = b
    if "baseline_reserve" in args:
        try:
            pct = int(args["baseline_reserve"])
        except (TypeError, ValueError):
            raise _McpToolError("baseline_reserve must be a whole number")
        if not 4 <= pct <= 100:
            raise _McpToolError("baseline_reserve must be between 4 and 100")
        low = [r for r in _mcp_all_rules() if r["action"] == "export" and r["enabled"]
               and (r["target_soc"] or 4) < pct]
        if low:
            _mcp_refuse(f"{_mcp_rule_text(low[0])} exports below {pct}%. Raise its target first.")
        change["baseline_soc_reserve"] = pct
    if not change:
        raise _McpToolError("Give at least one of enabled, baseline, baseline_reserve")
    _mcp_save_undo("set_schedule_settings")
    _sched_set_config(change)
    return _mcp_done(f"schedule settings: scheduler {'on' if SCHEDULER_ENABLED else 'off'}, "
                     f"outside rules {SCHEDULER_BASELINE}, reserve {SCHEDULER_BASELINE_SOC_RESERVE}%")


def _mcp_undo(_args: dict) -> dict:
    try:
        snap = json.loads(_MCP_UNDO_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"done": False, "message": "There is no AI schedule change to undo."}
    with _db() as conn:
        conn.execute("DELETE FROM schedules")
        for r in snap["rules"]:
            conn.execute(
                "INSERT INTO schedules (id, enabled, action, start_hhmm, end_hhmm, days_mask, "
                "target_soc, power_pct, predictive, created) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (r["id"], int(r["enabled"]), r["action"], r["start"], r["end"], r["days_mask"],
                 r["target_soc"], r["power_pct"], int(r["predictive"]), int(time.time())))
        conn.commit()
    _sched_set_config(snap["settings"])
    _MCP_UNDO_PATH.unlink(missing_ok=True)
    return _mcp_done(f"undid the last AI schedule change ({snap['before']} at "
                     f"{_mcp_local(snap['saved'])}); {len(snap['rules'])} rule(s) restored")


_RULE_PROPS = {
    "action": {"type": "string", "enum": ["charge", "hold", "export"],
               "description": "charge = fill from the grid up to target_soc; export = send the "
                              "battery to the grid down to target_soc; hold = no discharge"},
    "start": {"type": "string", "description": "HH:MM, on the half hour"},
    "end": {"type": "string", "description": "HH:MM, on the half hour; before start = past midnight"},
    "days": {"type": "array", "items": {"type": "string", "enum": list(_MCP_DAYS)},
             "description": "default every day"},
    "target_soc": {"type": "integer", "description": "battery % (charge and export rules)"},
    "power_pct": {"type": "integer", "description": "1-100% of the inverter's maximum, default 100. "
                  "Set in 2% steps: an odd number rounds down (75 becomes 74)"},
    "predictive": {"type": "boolean",
                   "description": "charge rules only: set the target from the solar forecast"},
    "enabled": {"type": "boolean", "description": "default true"},
}
_RULE_RULES = (" Rules may overlap: export beats charge, charge beats hold; outside every "
               "rule the baseline mode runs. Export rules can't go below the scheduler reserve.")
_MCP_CONTROL_TOOLS.update({
    "create_rule": (_mcp_create_rule, "Add a schedule rule",
        "Add one rule to the battery schedule." + _RULE_RULES,
        _RULE_PROPS, ["action", "start", "end"]),
    "update_rule": (_mcp_update_rule, "Change a schedule rule",
        "Change any fields of one rule; fields left out keep their value." + _RULE_RULES,
        {"rule_id": {"type": "integer"}, **_RULE_PROPS}, ["rule_id"]),
    "delete_rule": (_mcp_delete_rule, "Delete a schedule rule",
        "Delete one schedule rule.", {"rule_id": {"type": "integer"}}, ["rule_id"]),
    "replace_schedule": (_mcp_replace_schedule, "Program a whole schedule",
        "Replace every schedule rule with this list in one go - use it to program a schedule "
        "worked out with the user. All rules are checked first; if any is wrong nothing "
        "changes. undo_schedule_change puts the old one back." + _RULE_RULES,
        {"rules": {"type": "array", "items": {"type": "object", "properties": _RULE_PROPS,
                                              "required": ["action", "start", "end"]}}},
        ["rules"]),
    "set_schedule_settings": (_mcp_schedule_settings, "Scheduler settings",
        "Turn the scheduler on or off, choose the baseline mode used outside rules "
        "(eco or storage), or set the scheduler reserve %.",
        {"enabled": {"type": "boolean"}, "baseline": {"type": "string", "enum": list(_SCHED_BASELINES)},
         "baseline_reserve": {"type": "integer", "description": "4-100"}}, []),
    "undo_schedule_change": (_mcp_undo, "Undo the last AI schedule change",
        "Put the schedule (rules and settings) back as it was before the last change made "
        "through these tools.", {}, []),
})


_DATE = {"type": "string", "description": "YYYY-MM-DD"}
_MCP_TOOLS = {
    "get_live_status": (_mcp_live_status, "Live status",
        "Right now: battery % and power flows (solar, home, battery, grid), today's "
        "running totals and costs, current import/export rate, scheduler state and "
        "any Axle grid event.", {}, []),
    "get_energy_history": (_mcp_energy_history, "Energy history",
        "Energy (kWh) and costs for any date range, as one row per day, week, month or "
        "year plus a total for the whole range. Use it for comparisons such as this "
        "month against last month, or this year against last year.",
        {"start_date": _DATE, "end_date": {**_DATE, "description": "YYYY-MM-DD, default today"},
         "group_by": {"type": "string", "enum": ["day", "week", "month", "year"],
                      "description": "default day"}}, ["start_date"]),
    "get_hourly": (_mcp_hourly, "Hour-by-hour day",
        "One day hour by hour: kWh for solar, home, grid and battery, plus average "
        "battery % and temperatures.", {"date": _DATE}, ["date"]),
    "get_year_review": (_mcp_year_review, "Year review",
        "A year's summary: totals, records, best and worst days and months, and savings.",
        {"year": {"type": "integer", "description": "default this year"}}, []),
    "get_schedule": (_mcp_schedule, "Schedule",
        "The battery schedule: whether it is on, each charge/hold/export rule with its "
        "times, days and target %, the mode used outside rules, and Axle event limits.",
        {}, []),
    "get_tariff": (_mcp_tariff, "Tariff and prices",
        "Electricity prices: import and export rate now, the standing charge, each "
        "half hour ahead, and the cheapest two-hour window.",
        {"hours": {"type": "integer", "description": "how far ahead, 1-48, default 24"}}, []),
    "get_forecast": (_mcp_forecast, "Solar forecast and weather",
        "Solar generation forecast for today and tomorrow (by day and by hour), the "
        "recent average for comparison, and the current weather.", {}, []),
    "get_event_log": (_mcp_event_log, "Event log",
        "Recent dashboard events and control actions, newest first: scheduler "
        "changes, Axle events, errors.",
        {"limit": {"type": "integer", "description": "1-200, default 50"}}, []),
}


def _mcp_tool_list() -> list:
    tools = [(n, t, True) for n, t in _MCP_TOOLS.items()]
    if MCP_ALLOW_CONTROL:
        tools += [(n, t, False) for n, t in _MCP_CONTROL_TOOLS.items()]
    return [{"name": name, "title": title, "description": desc,
             "inputSchema": {"type": "object", "properties": props, "required": req,
                             "additionalProperties": False},
             "annotations": {"title": title, "readOnlyHint": ro, "destructiveHint": False,
                             "openWorldHint": False}}
            for name, (_fn, title, desc, props, req), ro in tools]


def _mcp_call(params: dict) -> dict:
    name = params.get("name")
    args = params.get("arguments") or {}
    control = name in _MCP_CONTROL_TOOLS and MCP_ALLOW_CONTROL
    if not (name in _MCP_TOOLS or control) or not isinstance(args, dict):
        raise _McpRpcError(-32602, f"Unknown tool: {name}")
    fn = (_MCP_CONTROL_TOOLS if control else _MCP_TOOLS)[name][0]
    t0 = time.time()
    try:
        if control and not _mcp_control_rate_ok():
            raise _McpToolError(f"That's {_MCP_CONTROL_MAX} control actions in the last hour - "
                                "wait a while before changing anything else.")
        result = fn(args)
        text, err = json.dumps(result, default=str, separators=(",", ":"),
                               ensure_ascii=False), False
    except _McpToolError as exc:
        text, err = str(exc), True
    except Exception as exc:
        log.warning("MCP: %s failed: %s", name, exc)
        text, err = f"{name} failed: {exc}", True
    log.info("MCP: %s %s in %.0f ms%s", name, json.dumps(args)[:200],
             (time.time() - t0) * 1000, " (error)" if err else "")
    return {"content": [{"type": "text", "text": text}], "isError": err}


class _McpRpcError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def _mcp_handle(msg) -> "dict | None":
    """One JSON-RPC message in, its reply out (None for a notification)."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "method" not in msg:
        return {"jsonrpc": "2.0", "id": msg.get("id") if isinstance(msg, dict) else None,
                "error": {"code": -32600, "message": "Invalid request"}}
    method, mid = msg["method"], msg.get("id")
    params = msg.get("params") or {}
    if "id" not in msg:
        return None                                    # notifications need no reply
    try:
        if method == "initialize":
            want = params.get("protocolVersion")
            client = (params.get("clientInfo") or {}).get("name", "?")
            log.info("MCP: %s connected (protocol %s)", client, want)
            result = {"protocolVersion": want if want in _MCP_VERSIONS else _MCP_VERSIONS[0],
                      "capabilities": {"tools": {"listChanged": False}},
                      "serverInfo": {"name": "acbc-givenergy-dashboard",
                                     "title": "ACBC GivEnergy Dashboard",
                                     "version": APP_VERSION},
                      "instructions": _MCP_INSTRUCTIONS}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": _mcp_tool_list()}
        elif method == "tools/call":
            result = _mcp_call(params)
        elif method in ("resources/list", "prompts/list"):
            result = {method.split("/")[0]: []}
        else:
            raise _McpRpcError(-32601, f"Method not found: {method}")
        return {"jsonrpc": "2.0", "id": mid, "result": result}
    except _McpRpcError as exc:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": exc.code, "message": exc.message}}


def _mcp_error(status: int, message: str, code: int = -32000):
    resp = make_response(jsonify({"jsonrpc": "2.0", "id": None,
                                  "error": {"code": code, "message": message}}), status)
    if status == 401:
        resp.headers["WWW-Authenticate"] = 'Bearer realm="acbc-dashboard"'
    return resp


@app.route("/mcp", methods=["POST", "GET", "DELETE"])
def mcp_endpoint():
    if not MCP_ENABLED:
        return jsonify({"ok": False, "error": "Not found"}), 404
    if not _mcp_origin_ok(request.headers.get("Origin", ""), request.host):
        log.warning("MCP: refused a browser request from %s", request.headers.get("Origin"))
        return _mcp_error(403, "Origin not allowed")
    if not _mcp_token_ok(request.headers.get("Authorization", "")):
        log.warning("MCP: bad or missing token from %s", request.remote_addr)
        return _mcp_error(401, "Missing or wrong access token")
    if request.method != "POST":
        # No server-to-client stream and no sessions to end.
        resp = make_response("", 405)
        resp.headers["Allow"] = "POST"
        return resp
    pv = request.headers.get("MCP-Protocol-Version")
    if pv and pv not in _MCP_VERSIONS:
        return _mcp_error(400, f"Unsupported MCP protocol version {pv}")
    if not _mcp_rate_ok():
        return _mcp_error(429, "Too many requests - slow down")
    try:
        msg = json.loads(request.get_data(cache=False) or b"")
    except ValueError:
        return _mcp_error(400, "Parse error", -32700)
    if isinstance(msg, list):                          # 2025-03-26 batches
        replies = [r for r in (_mcp_handle(m) for m in msg) if r is not None]
        return (jsonify(replies), 200) if replies else ("", 202)
    reply = _mcp_handle(msg)
    if reply is None:
        return "", 202
    return jsonify(reply)


@app.route("/api/mcp/token", methods=["POST"])
def api_mcp_token():
    """Make a new MCP access token (shown once) or revoke the current one."""
    global MCP_TOKEN_HASH, MCP_ENABLED
    if not _authorised():
        return jsonify({"ok": False, "error": "Unauthorised"}), 401
    revoke = (request.get_json(silent=True) or {}).get("action") == "revoke"
    token = None if revoke else "acbc_" + secrets.token_urlsafe(32)
    cfg = configparser.ConfigParser(inline_comment_prefixes=(";", "#"))
    cfg.read(_CONFIG_PATH)
    if not cfg.has_section("mcp"):
        cfg.add_section("mcp")
    MCP_TOKEN_HASH = _mcp_token_hash(token) if token else ""
    cfg.set("mcp", "token_hash", MCP_TOKEN_HASH)
    if revoke:
        MCP_ENABLED = False
        cfg.set("mcp", "enabled", "no")
    with open(_CONFIG_PATH, "w") as f:
        cfg.write(f)
    _log_event("info", "AI assistant access token revoked" if revoke
               else "New AI assistant access token made")
    return jsonify({"ok": True, "token": token, "enabled": MCP_ENABLED})


@app.after_request
def add_security_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    if FRAME_ANCESTORS:
        # X-Frame-Options cannot express an allow-list, and a DENY there would
        # override the CSP in some browsers, so it is only sent when no
        # embedding is configured.
        frame = "frame-ancestors 'self' " + " ".join(FRAME_ANCESTORS)
    else:
        response.headers["X-Frame-Options"] = "DENY"
        frame = "frame-ancestors 'none'"
    # CSP: allow inline scripts/styles (single-page app requirement) but block
    # external origins, object embeds, and framing from outside. The Echo page
    # alone may also load Amazon's Alexa HTML SDK.
    alexa = f" {ALEXA_HTML_CDN}" if request.path == "/echo" else ""
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        f"script-src 'self' 'unsafe-inline'{alexa}; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; "
        f"connect-src 'self'{alexa}; "
        "font-src 'self' data:; "
        "object-src 'none'; "
        "base-uri 'self'; "
        + frame
    )
    return response


# ── Entry point ────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    _apply_pending_imports()  # swap in a staged restore before opening the DB
    init_db()
    _configure_syslog()       # before the threads start, so startup is forwarded too
    if FRAME_ANCESTORS:
        log.info("Embedding allowed from: %s", ", ".join(FRAME_ANCESTORS))
    elif FRAME_ANCESTORS_RAW.strip():
        log.warning("frame_ancestors is set but no entry was valid - embedding stays blocked")

    t = threading.Thread(target=_data_loop, daemon=True)
    t.start()

    # Scheduler block engine — inert until the master switch is enabled.
    threading.Thread(target=_scheduler_loop,    daemon=True).start()
    threading.Thread(target=_sched_drift_loop,  daemon=True).start()
    threading.Thread(target=_axle_loop,         daemon=True).start()

    # Quick-action startup recovery: re-arm the in-memory timer or run housekeeping
    # if a quick action was active when the process last stopped.
    threading.Thread(target=_qa_startup_recovery, daemon=True).start()

    # Auto-tariff rate fetcher — startup check + daily 16:30 / 20:00 cron.
    threading.Thread(target=_rate_fetch_loop, daemon=True).start()

    # EcoFlow STREAM MQTT subscriber — inert until the integration is enabled.
    threading.Thread(target=_ef_loop, daemon=True).start()

    # EV charger (myenergi) and heat pump (EmonCMS) readers (#62) - inert until enabled.
    threading.Thread(target=_ev_loop, daemon=True).start()
    threading.Thread(target=_hp_loop, daemon=True).start()

    # Cost back-fill worker — idle unless imported history needs costing.
    threading.Thread(target=_cost_backfill_loop, daemon=True).start()

    # Inverter facts: battery bank capacity, and clock drift. Scheduled slots are
    # enforced against the inverter's own RTC, so drift silently stops rules
    # firing (#53); a stale capacity quietly skews predictive charge.
    threading.Thread(target=_inverter_facts_loop, daemon=True).start()

    # Delayed first update check — runs 30s after startup so the inverter
    # connection settles before we make an outbound request.
    def _deferred_update_check():
        time.sleep(30)
        _check_for_update()
    threading.Thread(target=_deferred_update_check, daemon=True).start()

    # Wait for first successful poll
    print("ACBC - GivEnergy Portal - connecting to inverter...")
    for _ in range(20):
        time.sleep(0.5)
        with _lock:
            if _cached or _error:
                break

    with _lock:
        if _cached:
            print(f"OK First reading: solar={_cached['solar_w']}W  soc={_cached['soc']}%")
        else:
            print(f"WARN Could not reach inverter: {_error}")

    import socket
    host_ip = socket.gethostbyname(socket.gethostname())
    print(f"\nDashboard ready:")
    print(f"   Local:   http://localhost:{WEB_PORT}")
    print(f"   Network: http://{host_ip}:{WEB_PORT}  <-- open on your phone")
    print("\nPress Ctrl+C to stop.\n")

    # Serve with waitress (a small production-grade WSGI server) when available.
    # This gives a clean console with no dev-server warning or per-request spam.
    # Falls back to Flask's built-in server if waitress isn't installed.
    try:
        import logging as _logging
        _logging.getLogger("waitress").setLevel(_logging.ERROR)
        from waitress import serve
        serve(app, host="0.0.0.0", port=WEB_PORT, threads=8)
    except ImportError:
        # Quieten Flask's dev-server banner + per-request access logs
        import logging as _logging
        _logging.getLogger("werkzeug").setLevel(_logging.ERROR)
        try:
            from flask import cli as _cli
            _cli.show_server_banner = lambda *a, **k: None
        except Exception:
            pass
        app.run(host="0.0.0.0", port=WEB_PORT, debug=False, use_reloader=False)
