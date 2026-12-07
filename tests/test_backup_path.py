r"""Tests for the backup folder setting and the streamed daily backup (v3.6).

Run:  venv\Scripts\python.exe -m pytest tests\test_backup_path.py
"""
import configparser
import gzip
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import dashboard_server as ds  # noqa: E402

_PATCHED = ("_CONFIG_PATH", "_authorised", "DB_PATH", "BACKUPS_DIR", "BACKUP_PATH",
            "BACKUP_ENABLED", "BACKUP_KEEP_DAYS", "_backup_last_error", "_backup_failed_day",
            "_stream_db_gz")


@pytest.fixture
def env(tmp_path):
    saved = {k: getattr(ds, k) for k in _PATCHED}
    cfgp = tmp_path / "config.ini"
    cfgp.write_text("[server]\nweb_port = 7890\n")
    ds._CONFIG_PATH = str(cfgp)
    ds._authorised = lambda: True
    ds.DB_PATH = tmp_path / "history.db"
    ds.init_db()
    with ds._db() as conn:
        conn.executemany("INSERT INTO snapshots (ts, soc) VALUES (?, ?)",
                         [(1_700_000_000 + i * 15, i % 100) for i in range(2000)])
        conn.commit()
    ds.BACKUPS_DIR = tmp_path / "backups"
    ds.BACKUP_PATH, ds.BACKUP_ENABLED, ds.BACKUP_KEEP_DAYS = "", True, 7
    ds._backup_last_error = ds._backup_failed_day = None
    yield ds.app.test_client(), tmp_path, cfgp
    for k, v in saved.items():
        setattr(ds, k, v)


def rows_in(gz_path, tmp_path):
    out = tmp_path / "restored.db"
    out.write_bytes(gzip.decompress(gz_path.read_bytes()))
    c = sqlite3.connect(out)
    try:
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        return c.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
    finally:
        c.close()


def test_default_folder_backup_is_complete(env):
    _, tmp, _ = env
    ds._maybe_backup()
    files = list(ds.BACKUPS_DIR.iterdir())
    assert len(files) == 1 and files[0].name.startswith("history-")
    assert rows_in(files[0], tmp) == 2000
    assert ds._last_backup_info()[0] == files[0].name


def test_custom_folder_gets_the_backup_and_nothing_left_over(env):
    _, tmp, _ = env
    nas = tmp / "nas"
    nas.mkdir()
    ds.BACKUP_PATH = str(nas)
    ds._maybe_backup()
    names = [p.name for p in nas.iterdir()]
    assert len(names) == 1 and names[0].endswith(".db.gz")      # no .part or .tmpdb
    assert not ds.BACKUPS_DIR.exists()                         # nothing written locally
    assert rows_in(nas / names[0], tmp) == 2000


def test_missing_folder_is_never_created_and_fails_once_a_day(env):
    _, tmp, _ = env
    ds.BACKUP_PATH = str(tmp / "not-mounted" / "givenergy")
    ds._maybe_backup()
    assert not (tmp / "not-mounted").exists()
    assert "doesn't exist" in ds._backup_last_error
    with ds._db() as conn:
        msgs = [r["message"] for r in conn.execute("SELECT message FROM event_log")]
    assert sum("Daily backup failed" in m for m in msgs) == 1
    ds._maybe_backup()                                         # same day: no retry, no spam
    with ds._db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM event_log WHERE message LIKE "
                            "'Daily backup failed%'").fetchone()[0] == 1


def test_failed_backup_leaves_no_partial_file(env, monkeypatch):
    _, tmp, _ = env
    def boom(out):
        out.write_bytes(b"half a backup")
        raise OSError("disk full")
    monkeypatch.setattr(ds, "_stream_db_gz", boom)
    ds._maybe_backup()
    assert list(ds.BACKUPS_DIR.iterdir()) == []
    assert ds._backup_last_error == "disk full"


def test_streamed_path_is_used_when_available(env, monkeypatch):
    _, tmp, _ = env
    used = []
    def fake_stream(out):
        used.append(out.name)
        with gzip.open(out, "wb") as g:
            g.write(ds.DB_PATH.read_bytes())
        return True
    monkeypatch.setattr(ds, "_stream_db_gz", fake_stream)
    monkeypatch.setattr(ds, "_copy_db_gz", lambda out: pytest.fail("fallback used"))
    ds._maybe_backup()
    assert used and used[0].endswith(".db.gz.part")


def test_stream_falls_back_without_dbpage(env):
    _, tmp, _ = env
    has_dbpage = True
    try:
        sqlite3.connect(":memory:").execute("SELECT 1 FROM sqlite_dbpage")
    except sqlite3.OperationalError:
        has_dbpage = False
    out = tmp / "x.gz"
    assert ds._stream_db_gz(out) is has_dbpage
    if has_dbpage:
        assert rows_in(out, tmp) == 2000


def test_prune_works_in_custom_folder(env):
    _, tmp, _ = env
    nas = tmp / "nas"
    nas.mkdir()
    old = nas / "history-20200101.db.gz"
    old.write_bytes(b"x")
    os.utime(old, (1_600_000_000, 1_600_000_000))
    keep = nas / "notes.txt"
    keep.write_text("mine")
    ds.BACKUP_PATH = str(nas)
    ds._prune_backups(7)
    assert not old.exists() and keep.exists()


def test_settings_validate_and_save_path(env):
    c, tmp, cfgp = env
    r = c.post("/api/settings", json={"backup_path": "relative/dir"})
    assert r.status_code == 400 and "full path" in r.get_json()["error"]
    r = c.post("/api/settings", json={"backup_path": str(tmp / "missing")})
    assert r.status_code == 400 and "doesn't exist" in r.get_json()["error"]
    nas = tmp / "nas"
    nas.mkdir()
    ds._backup_failed_day, ds._backup_last_error = "20991231", "old failure"
    assert c.post("/api/settings", json={"backup_path": f"  {nas}  "}).get_json()["ok"]
    assert ds.BACKUP_PATH == str(nas) and ds._backup_last_error is None
    cfg = configparser.ConfigParser()
    cfg.read(cfgp)
    assert cfg.get("backup", "path") == str(nas)
    g = c.get("/api/settings").get_json()
    assert g["backup_path"] == str(nas) and g["backup_path_default"] == str(ds.BACKUPS_DIR)
    assert c.post("/api/settings", json={"backup_path": ""}).get_json()["ok"]
    assert ds.BACKUP_PATH == ""


def test_settings_reject_control_characters(env):
    c, tmp, _ = env
    r = c.post("/api/settings", json={"backup_path": str(tmp) + "\n[server]"})
    assert r.status_code == 400
