import os
import sqlite3
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

from app.retention import expired_downloads, expired_ttylogs

REPO = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 1, tzinfo=UTC)
OLD, NEW = "a" * 64, "b" * 64


def _db():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE ttylogs (ttylog_path TEXT, close_time TEXT)")
    db.execute("CREATE TABLE session_files (shasum TEXT, timestamp TEXT)")
    return db


def test_ttylog_kept_while_a_recent_session_replays_it():
    db = _db()
    db.executemany(
        "INSERT INTO ttylogs VALUES (?, ?)",
        [
            (f"var/lib/cowrie/tty/{OLD}", "2026-01-01T00:00:00Z"),
            (f"var/lib/cowrie/tty/{NEW}", "2026-01-01T00:00:00Z"),
            # Same content, later session, other path spelling: still in use.
            (f"lib/cowrie/tty/{NEW}", "2026-11-30T00:00:00Z"),
            ("var/lib/cowrie/tty/../../etc", "2026-01-01T00:00:00Z"),
        ],
    )
    assert expired_ttylogs(db, 180, NOW) == [OLD]
    assert expired_ttylogs(db, 0, NOW) == []


def test_download_kept_while_a_recent_session_fetched_it():
    db = _db()
    db.executemany(
        "INSERT INTO session_files VALUES (?, ?)",
        [(OLD, "2026-01-01T00:00:00Z"), (NEW, "2026-01-01T00:00:00Z"), (NEW, "2026-11-30T00:00:00Z"), ("", "2026-01-01")],
    )
    assert expired_downloads(db, 180, NOW) == [OLD]
    assert expired_downloads(db, 0, NOW) == []


def _age(path: Path, days: int):
    t = time.time() - days * 86400
    os.utime(path, (t, t))


def _volume(tmp_path):
    var = tmp_path / "vol"
    for d in ("log/cowrie", "lib/cowrie/tty", "lib/cowrie/downloads"):
        (var / d).mkdir(parents=True)
    return var


def _run(tmp_path, var, docker_output, *args):
    fake = tmp_path / "fake-docker"
    fake.write_text(f"#!/bin/sh\nprintf '%s' '{docker_output}'\n")
    fake.chmod(0o755)
    env_file = tmp_path / "host.env"
    env_file.write_text(f"COWRIE_JSON={var}/log/cowrie/cowrie.json\nCOWRIE_LOG_KEEP_DAYS=90\n")
    env_file.chmod(0o600)
    env = {"PATH": os.environ["PATH"], "HONEYPOT_HOST_ENV": str(env_file), "DOCKER": str(fake)}
    return subprocess.run(
        ["bash", str(REPO / "scripts/cowrie-retention.sh"), *args], env=env, capture_output=True, text=True, timeout=30
    )


def test_logs_gzipped_then_expired_live_log_untouched(tmp_path):
    var = _volume(tmp_path)
    logs = var / "log/cowrie"
    (logs / "cowrie.json").write_text("live")
    (logs / "cowrie.json.2026-12-10").write_text("yesterday")
    _age(logs / "cowrie.json.2026-12-10", 2)
    (logs / "cowrie.json.2026-12-12").write_text("just rotated")
    (logs / "cowrie.log.2026-08-01.gz").write_text("old")
    _age(logs / "cowrie.log.2026-08-01.gz", 120)
    _age(logs / "cowrie.json", 5)

    out = _run(tmp_path, var, "")
    assert out.returncode == 0, out.stderr
    assert sorted(p.name for p in logs.iterdir()) == [
        "cowrie.json",
        "cowrie.json.2026-12-10.gz",
        "cowrie.json.2026-12-12",
    ]


def test_expired_files_need_both_database_and_disk_age(tmp_path):
    var = _volume(tmp_path)
    tty = var / "lib/cowrie/tty"
    old, fresh = tty / OLD, tty / NEW
    old.write_text("x")
    fresh.write_text("x")
    _age(old, 200)
    link = var / "lib/cowrie/downloads" / ("c" * 64)
    link.symlink_to(old)

    listing = f"tty {OLD}\ntty {NEW}\ntty ../../../etc/passwd\ndownload {'c' * 64}\n"
    dry = _run(tmp_path, var, listing, "--dry-run")
    assert dry.returncode == 0, dry.stderr
    assert old.exists()
    assert f"would: rm -f {old}" in dry.stdout

    out = _run(tmp_path, var, listing)
    assert out.returncode == 0, out.stderr
    assert not old.exists()
    assert fresh.exists()
    assert link.is_symlink()
    assert "1 ttylog(s), 0 download(s)" in out.stdout
