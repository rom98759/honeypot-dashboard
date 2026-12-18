"""Per-day totals of closed days, so full-history stats add up a few thousand rows instead of
grouping every session and command on each page load.

Days before `boundary` (the start of yesterday, UTC) are rolled up; yesterday and today stay
live. Keeping yesterday live leaves a day for sessions open at midnight to close and for their
commands to arrive. A session or command ingested later for an already rolled-up day (backlog
after downtime) moves its day back into the rebuild: refresh_rollups compares the sessions rowid
and commands id with the highest ones it saw last time. In-place updates of an old session
(close time of a session open for more than a day) are not tracked: their day is rebuilt only
if something else touches it.
"""

import sqlite3
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

ROLLUP_SCHEMA = """
CREATE TABLE IF NOT EXISTS rollup_sessions_day (
    day TEXT NOT NULL,
    protocol TEXT NOT NULL,
    dur_bucket TEXT NOT NULL,  -- '' when duration_ms is NULL
    has_login INTEGER NOT NULL,
    n INTEGER NOT NULL,
    dur_sum INTEGER,
    dur_cnt INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rollup_sessions_day ON rollup_sessions_day(day);

CREATE TABLE IF NOT EXISTS rollup_ip_day (
    day TEXT NOT NULL,
    src_ip TEXT NOT NULL,
    n INTEGER NOT NULL,
    last_seen TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rollup_ip_day ON rollup_ip_day(day);

CREATE TABLE IF NOT EXISTS rollup_cred_day (
    day TEXT NOT NULL,
    login_username TEXT,
    login_password TEXT,
    n INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rollup_cred_day ON rollup_cred_day(day);

-- Commands count on the day their session started, like every period filter.
CREATE TABLE IF NOT EXISTS rollup_cmd_day (
    day TEXT NOT NULL,
    input_hash INTEGER,
    n INTEGER NOT NULL,
    last_seen TEXT NOT NULL,
    any_id INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rollup_cmd_day ON rollup_cmd_day(day);

CREATE TABLE IF NOT EXISTS rollup_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

DURATION_BUCKET_SQL = (
    "CASE "
    "WHEN duration_ms IS NULL THEN '' "
    "WHEN duration_ms < 10000 THEN '<10s' "
    "WHEN duration_ms < 60000 THEN '10-60s' "
    "WHEN duration_ms < 300000 THEN '1-5min' "
    "WHEN duration_ms < 1800000 THEN '5-30min' "
    "ELSE '>30min' END"
)

TABLES = ("rollup_sessions_day", "rollup_ip_day", "rollup_cred_day", "rollup_cmd_day")


def boundary_for(now: datetime) -> str:
    """First day that stays live: yesterday."""
    return (now.astimezone(UTC).date() - timedelta(days=1)).isoformat()


def _state(db: sqlite3.Connection) -> dict[str, str]:
    return {r[0]: r[1] for r in db.execute("SELECT key, value FROM rollup_state")}


def _rebuild(db: sqlite3.Connection, start_day: str, boundary: str) -> None:
    for table in TABLES:
        db.execute(f"DELETE FROM {table} WHERE day >= ?", (start_day,))
    span = "connect_time >= ? AND connect_time < ?"
    params = (start_day, boundary)
    db.execute(
        "INSERT INTO rollup_sessions_day "
        "SELECT substr(connect_time, 1, 10), COALESCE(protocol, 'ssh'), " + DURATION_BUCKET_SQL + ", "
        "login_username IS NOT NULL, COUNT(*), SUM(duration_ms), COUNT(duration_ms) "
        f"FROM sessions WHERE {span} GROUP BY 1, 2, 3, 4",
        params,
    )
    db.execute(
        "INSERT INTO rollup_ip_day SELECT substr(connect_time, 1, 10), src_ip, COUNT(*), MAX(connect_time) "
        f"FROM sessions WHERE {span} GROUP BY 1, 2",
        params,
    )
    db.execute(
        "INSERT INTO rollup_cred_day SELECT substr(connect_time, 1, 10), login_username, login_password, COUNT(*) "
        f"FROM sessions WHERE {span} AND (login_username IS NOT NULL OR login_password IS NOT NULL) "
        "GROUP BY 1, 2, 3",
        params,
    )
    db.execute(
        "INSERT INTO rollup_cmd_day "
        "SELECT substr(s.connect_time, 1, 10), c.input_hash, COUNT(*), MAX(c.timestamp), MIN(c.id) "
        "FROM sessions s INDEXED BY idx_sessions_connect_time "
        "CROSS JOIN commands c ON c.session_id = s.session_id "
        "WHERE s.connect_time >= ? AND s.connect_time < ? GROUP BY 1, 2",
        params,
    )


def refresh_rollups(db: sqlite3.Connection, now: datetime | None = None) -> str | None:
    """Brings the rollups up to date; returns the first rebuilt day, or None if nothing changed.

    Cheap when nothing changed: two range lookups on the rowid and commands id."""
    boundary = boundary_for(now or datetime.now(UTC))
    state = _state(db)
    sess_mark = db.execute("SELECT COALESCE(MAX(rowid), 0) FROM sessions").fetchone()[0]
    cmd_mark = db.execute("SELECT COALESCE(MAX(id), 0) FROM commands").fetchone()[0]

    starts: list[str] = []
    if "boundary" not in state:
        starts.append("")
    else:
        if boundary > state["boundary"]:
            starts.append(state["boundary"])
        late_session = db.execute(
            "SELECT MIN(substr(connect_time, 1, 10)) FROM sessions WHERE rowid > ? AND connect_time < ?",
            (int(state["sessions_rowid"]), boundary),
        ).fetchone()[0]
        late_command = db.execute(
            "SELECT MIN(substr(s.connect_time, 1, 10)) FROM commands c "
            "JOIN sessions s ON s.session_id = c.session_id WHERE c.id > ? AND s.connect_time < ?",
            (int(state["commands_id"]), boundary),
        ).fetchone()[0]
        starts += [d for d in (late_session, late_command) if d]

    start = min(starts) if starts else None
    if start is not None:
        _rebuild(db, start, boundary)
    db.executemany(
        "INSERT OR REPLACE INTO rollup_state (key, value) VALUES (?, ?)",
        [("boundary", boundary), ("sessions_rowid", str(sess_mark)), ("commands_id", str(cmd_mark))],
    )
    db.commit()
    return start


@dataclass(frozen=True)
class Window:
    """A [start, end) span of session connect times, split into rolled-up days and live edges.

    `days_sql` filters the rollup tables (column `day`); `live_sql` filters sessions (alias s),
    and is "0" when no live part is left."""

    days_sql: str
    days_params: list
    live_sql: str
    live_params: list


def _next_day(ts: str) -> str:
    return (date.fromisoformat(ts[:10]) + timedelta(days=1)).isoformat()


def rollup_window(db: sqlite3.Connection, start: str | None, end: str | None = None) -> Window | None:
    """None when the rollups cannot serve this span (not built yet, or no full day to read)."""
    row = db.execute("SELECT value FROM rollup_state WHERE key = 'boundary'").fetchone()
    if row is None:
        return None
    boundary = row[0]
    first_day = _next_day(start) if start else ""
    last_day = min(boundary, end[:10]) if end else boundary
    if first_day >= last_day:
        return None

    live, live_params = [], []
    if start:
        live.append("(s.connect_time >= ? AND s.connect_time < ?)")
        live_params += [start, first_day]
    if end is None:
        live.append("s.connect_time >= ?")
        live_params.append(last_day)
    elif end > last_day:
        live.append("(s.connect_time >= ? AND s.connect_time < ?)")
        live_params += [last_day, end]
    return Window(
        days_sql="day >= ? AND day < ?",
        days_params=[first_day, last_day],
        live_sql="(" + " OR ".join(live) + ")" if live else "0",
        live_params=live_params,
    )


def live_sessions_from(win: Window) -> str:
    """FROM ... WHERE clause for the live part of `win` (alias s; params: win.live_params)."""
    if win.live_sql == "0":
        return "FROM sessions s WHERE 0"
    return f"FROM sessions s INDEXED BY idx_sessions_connect_time WHERE {win.live_sql}"
