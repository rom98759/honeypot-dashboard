"""Lists Cowrie artefacts no recent session still needs, for scripts/cowrie-retention.sh.

Cowrie names ttylogs and captured files after the hash of their content, so one file serves
every session that replayed the same bot script: age on disk says nothing about whether a
recent session points to it. Only the last session referencing a file decides.

Usage (inside the dashboard container): python -m app.retention TTY_DAYS DOWNLOADS_DAYS
Prints "tty <name>" and "download <sha256>" lines; 0 days disables that kind.
"""

import os
import re
import sqlite3
import sys
from datetime import UTC, datetime, timedelta

# Basenames only: the host script deletes what it reads here as root.
TTY_NAME_RE = re.compile(r"[0-9a-f]{64}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")


def _cutoff(days: int, now: datetime) -> str:
    return (now - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def expired_ttylogs(db: sqlite3.Connection, days: int, now: datetime) -> list[str]:
    if days <= 0:
        return []
    names: dict[str, str] = {}
    for path, last in db.execute("SELECT ttylog_path, MAX(close_time) FROM ttylogs GROUP BY ttylog_path"):
        name = path.rsplit("/", 1)[-1]
        # Same file under two path spellings: keep the most recent use.
        if last and last > names.get(name, ""):
            names[name] = last
    cutoff = _cutoff(days, now)
    return sorted(n for n, last in names.items() if last < cutoff and TTY_NAME_RE.fullmatch(n))


def expired_downloads(db: sqlite3.Connection, days: int, now: datetime) -> list[str]:
    if days <= 0:
        return []
    rows = db.execute(
        "SELECT shasum FROM session_files WHERE shasum != '' GROUP BY shasum HAVING MAX(timestamp) < ?",
        (_cutoff(days, now),),
    )
    return sorted(s for (s,) in rows if SHA256_RE.fullmatch(s))


def main(argv: list[str]) -> int:
    if len(argv) != 2 or not all(a.isdigit() for a in argv):
        print("usage: python -m app.retention TTY_DAYS DOWNLOADS_DAYS", file=sys.stderr)
        return 2
    tty_days, downloads_days = (int(a) for a in argv)
    db_path = os.environ.get("DASHBOARD_DB_PATH", "/data/dashboard.sqlite3")
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    now = datetime.now(UTC)
    for name in expired_ttylogs(db, tty_days, now):
        print(f"tty {name}")
    for sha in expired_downloads(db, downloads_days, now):
        print(f"download {sha}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
