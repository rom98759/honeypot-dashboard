import re
import sqlite3
from datetime import UTC, datetime, timedelta

from app.commands_stats import (
    COMMAND_ROLLUP_PERIODS,
    ROLLUP_PERIODS,
    commands_from,
    rank_commands,
    rank_commands_rollup,
    total_commands_rollup,
)
from app.correlation import currently_banned_query
from app.periods import bucket_expr, period_cutoff, period_delta
from app.proxied_ip import PROXIED_SOURCE_IP
from app.rollups import DURATION_BUCKET_SQL, Window, live_sessions_from, rollup_window
from app.search_filter import compile_filter

DURATION_BUCKETS = ["<10s", "10-60s", "1-5min", "5-30min", ">30min"]
FILTER_KEYS = ("country", "protocol", "ip", "username")
# A Cowrie session with no closed event yet; older ones are crashed/rotated, not live.
ACTIVE_WINDOW = timedelta(hours=1)
FAIL2BAN_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2}),(\d{3})$")


def _fail2ban_ts_to_iso(raw: str | None) -> str | None:
    """fail2ban writes host-local time with no zone; the VPS runs in UTC, so
    reading it as UTC gives the browser a timestamp it can localize."""
    if raw is None:
        return None
    m = FAIL2BAN_TS_RE.match(raw)
    return f"{m[1]}T{m[2]}.{m[3]}Z" if m else raw


def _filter_clause(filters: dict | None) -> tuple[str, list]:
    """`filters`: the search text under "filter", plus the older single-value keys."""
    filters = dict(filters or {})
    text = filters.pop("filter", None)
    sql, params, _ = compile_filter(text, **{k: v for k, v in filters.items() if v})
    return sql, params


def _sessions_source(cutoff: str | None) -> str:
    """FROM clause for the sessions-only queries (alias s).

    With a period, the planner would rather walk a covering index that matches the GROUP BY
    (e.g. idx_sessions_user_pass) over the whole history than the few rows of the period."""
    return "sessions s INDEXED BY idx_sessions_connect_time" if cutoff else "sessions s"


def _totals_dict(total, unique_ips, login_attempts, dur_sum, dur_cnt) -> dict:
    return {
        "total_connections": total or 0,
        "unique_ips": unique_ips,
        "login_attempts": login_attempts or 0,
        "avg_duration_ms": round(dur_sum / dur_cnt) if dur_cnt else None,
    }


def _totals(db: sqlite3.Connection, src: str, where: str, params: list) -> dict:
    row = db.execute(
        "SELECT COUNT(*) AS total, COUNT(DISTINCT src_ip) AS unique_ips, "
        "SUM(CASE WHEN login_username IS NOT NULL THEN 1 ELSE 0 END) AS login_attempts, "
        "SUM(duration_ms) AS dur_sum, COUNT(duration_ms) AS dur_cnt "
        f"FROM {src} WHERE 1=1" + where,
        params,
    ).fetchone()
    return _totals_dict(*row)


def _totals_rollup(db: sqlite3.Connection, win: Window) -> dict:
    live = live_sessions_from(win)
    rolled = db.execute(
        "SELECT SUM(n), SUM(n * has_login), SUM(dur_sum), SUM(dur_cnt) "
        f"FROM rollup_sessions_day WHERE {win.days_sql}",
        win.days_params,
    ).fetchone()
    fresh = db.execute(
        "SELECT COUNT(*), SUM(login_username IS NOT NULL), SUM(duration_ms), COUNT(duration_ms) " + live,
        win.live_params,
    ).fetchone()
    unique_ips = db.execute(
        f"SELECT COUNT(*) FROM (SELECT src_ip FROM rollup_ip_day WHERE {win.days_sql} "
        f"UNION SELECT s.src_ip {live})",
        [*win.days_params, *win.live_params],
    ).fetchone()[0]
    return _totals_dict(
        (rolled[0] or 0) + fresh[0],
        unique_ips,
        (rolled[1] or 0) + (fresh[1] or 0),
        (rolled[2] or 0) + (fresh[2] or 0),
        (rolled[3] or 0) + fresh[3],
    )


def _live_parts(db: sqlite3.Connection, period: str, src: str, where: str, params: list) -> dict:
    """Every session- and command-based block, computed from the raw rows."""
    # Aggregate per IP first, then look up the geo rows: joining first did one lookup per session.
    top_offenders = db.execute(
        "SELECT a.src_ip, a.n, a.last_seen, g.country, g.country_code FROM ("
        "SELECT s.src_ip, COUNT(*) AS n, MAX(s.connect_time) AS last_seen "
        f"FROM {src} WHERE s.src_ip != ?" + where + " "
        "GROUP BY s.src_ip ORDER BY n DESC, s.src_ip LIMIT 10"
        ") a LEFT JOIN geo_cache g ON g.ip = a.src_ip ORDER BY a.n DESC, a.src_ip",
        [PROXIED_SOURCE_IP or "", *params],
    ).fetchall()

    countries = db.execute(
        "SELECT g.country, g.country_code, SUM(a.n) AS n FROM ("
        f"SELECT s.src_ip, COUNT(*) AS n FROM {src} WHERE 1=1" + where + " GROUP BY s.src_ip"
        ") a JOIN geo_cache g ON g.ip = a.src_ip "
        "WHERE g.country IS NOT NULL "
        "GROUP BY g.country, g.country_code ORDER BY n DESC, g.country",
        params,
    ).fetchall()

    bucket = bucket_expr(period, "s.connect_time")
    timeline = db.execute(
        f"SELECT {bucket} AS bucket, COUNT(*) AS n, "
        "SUM(CASE WHEN login_username IS NOT NULL THEN 1 ELSE 0 END) AS logins "
        f"FROM {src} WHERE 1=1" + where + " "
        "GROUP BY bucket ORDER BY bucket",
        params,
    ).fetchall()

    protocol_split = db.execute(
        f"SELECT COALESCE(protocol, 'ssh') AS protocol, COUNT(*) AS n FROM {src} WHERE 1=1"
        + where + " GROUP BY COALESCE(protocol, 'ssh') ORDER BY n DESC, protocol",
        params,
    ).fetchall()

    credentials = _live_credentials(db, src, where, params)

    commands_source = commands_from(sessions_first=bool(where))
    ranked, _ = rank_commands(db, commands_source, where, params, 10, 0)
    # Denominator for the commands list: a share of the top 10 alone would overstate every row.
    total_commands = db.execute(
        f"SELECT COUNT(*) AS n FROM {commands_source} WHERE 1=1" + where, params
    ).fetchone()["n"]

    durations = db.execute(
        f"SELECT {DURATION_BUCKET_SQL} AS bucket, COUNT(*) AS n "
        f"FROM {src} WHERE duration_ms IS NOT NULL" + where + " GROUP BY bucket",
        params,
    ).fetchall()

    return {
        "top_offenders": top_offenders,
        "countries": countries,
        "timeline": timeline,
        "protocol_split": protocol_split,
        **credentials,
        "top_commands": ranked,
        "total_commands": total_commands,
        "durations": durations,
    }


def _live_credentials(db: sqlite3.Connection, src: str, where: str, params: list) -> dict:
    def top_values(column: str) -> list:
        return db.execute(
            f"SELECT {column} AS value, COUNT(*) AS n FROM {src} "
            f"WHERE {column} IS NOT NULL" + where + " "
            "GROUP BY value ORDER BY n DESC, value LIMIT 10",
            params,
        ).fetchall()

    return {
        "top_credentials": db.execute(
            f"SELECT login_username, login_password, COUNT(*) AS n FROM {src} "
            "WHERE login_username IS NOT NULL" + where + " "
            "GROUP BY login_username, login_password ORDER BY n DESC, login_username, login_password LIMIT 10",
            params,
        ).fetchall(),
        "top_usernames": top_values("login_username"),
        "top_passwords": top_values("login_password"),
    }


def _rollup_parts(db: sqlite3.Connection, win: Window, period: str) -> dict:
    """The same blocks as _live_parts, with the closed days read from the rollup tables.

    Every query is "rollup rows UNION ALL live rows (count 1 each)", then aggregated again.
    Only for day buckets: the timeline of the periods served here is per day."""
    live = live_sessions_from(win)
    both = [*win.days_params, *win.live_params]
    d = win.days_sql

    ips = (
        f"SELECT src_ip, n, last_seen FROM rollup_ip_day WHERE {d} "
        f"UNION ALL SELECT s.src_ip, 1, s.connect_time {live}"
    )
    top_offenders = db.execute(
        "SELECT a.src_ip, a.n, a.last_seen, g.country, g.country_code FROM ("
        f"SELECT src_ip, SUM(n) AS n, MAX(last_seen) AS last_seen FROM ({ips}) WHERE src_ip != ? "
        "GROUP BY src_ip ORDER BY n DESC, src_ip LIMIT 10"
        ") a LEFT JOIN geo_cache g ON g.ip = a.src_ip ORDER BY a.n DESC, a.src_ip",
        [*both, PROXIED_SOURCE_IP or ""],
    ).fetchall()

    countries = db.execute(
        "SELECT g.country, g.country_code, SUM(a.n) AS n FROM ("
        f"SELECT src_ip, SUM(n) AS n FROM ({ips}) GROUP BY src_ip"
        ") a JOIN geo_cache g ON g.ip = a.src_ip "
        "WHERE g.country IS NOT NULL "
        "GROUP BY g.country, g.country_code ORDER BY n DESC, g.country",
        both,
    ).fetchall()

    timeline = db.execute(
        "SELECT bucket, SUM(n) AS n, SUM(logins) AS logins FROM ("
        f"SELECT day AS bucket, n, n * has_login AS logins FROM rollup_sessions_day WHERE {d} "
        f"UNION ALL SELECT substr(s.connect_time, 1, 10), 1, s.login_username IS NOT NULL {live}"
        ") GROUP BY bucket ORDER BY bucket",
        both,
    ).fetchall()

    protocol_split = db.execute(
        "SELECT protocol, SUM(n) AS n FROM ("
        f"SELECT protocol, n FROM rollup_sessions_day WHERE {d} "
        f"UNION ALL SELECT COALESCE(s.protocol, 'ssh'), 1 {live}"
        ") GROUP BY protocol ORDER BY n DESC, protocol",
        both,
    ).fetchall()

    if period == "all":
        # Over the whole history the covering credential indexes beat adding up rollup rows.
        credentials = _live_credentials(db, "sessions s", "", [])
    else:
        credentials = _rollup_credentials(db, win)

    if period in COMMAND_ROLLUP_PERIODS:
        ranked, _ = rank_commands_rollup(db, win, 10, 0)
        total_commands = total_commands_rollup(db, win)
    else:
        ranked, _ = rank_commands(db, commands_from(sessions_first=False), "", [], 10, 0)
        total_commands = db.execute(f"SELECT COUNT(*) AS n FROM {commands_from(sessions_first=False)}").fetchone()["n"]

    durations = db.execute(
        "SELECT bucket, SUM(n) AS n FROM ("
        f"SELECT dur_bucket AS bucket, n FROM rollup_sessions_day WHERE {d} AND dur_bucket != '' "
        f"UNION ALL SELECT {DURATION_BUCKET_SQL}, 1 {live} AND s.duration_ms IS NOT NULL"
        ") GROUP BY bucket",
        both,
    ).fetchall()

    return {
        "top_offenders": top_offenders,
        "countries": countries,
        "timeline": timeline,
        "protocol_split": protocol_split,
        **credentials,
        "top_commands": ranked,
        "total_commands": total_commands,
        "durations": durations,
    }


def _rollup_credentials(db: sqlite3.Connection, win: Window) -> dict:
    live = live_sessions_from(win)
    both = [*win.days_params, *win.live_params]
    d = win.days_sql

    def top_values(column: str) -> list:
        return db.execute(
            f"SELECT {column} AS value, SUM(n) AS n FROM ("
            f"SELECT {column}, n FROM rollup_cred_day WHERE {d} AND {column} IS NOT NULL "
            f"UNION ALL SELECT s.{column}, 1 {live} AND s.{column} IS NOT NULL"
            ") GROUP BY value ORDER BY n DESC, value LIMIT 10",
            both,
        ).fetchall()

    return {
        "top_credentials": db.execute(
            "SELECT login_username, login_password, SUM(n) AS n FROM ("
            f"SELECT login_username, login_password, n FROM rollup_cred_day WHERE {d} AND login_username IS NOT NULL "
            f"UNION ALL SELECT s.login_username, s.login_password, 1 {live} AND s.login_username IS NOT NULL"
            ") GROUP BY login_username, login_password "
            "ORDER BY n DESC, login_username, login_password LIMIT 10",
            both,
        ).fetchall(),
        "top_usernames": top_values("login_username"),
        "top_passwords": top_values("login_password"),
    }


def get_overview_stats(db: sqlite3.Connection, period: str, filters: dict | None = None) -> dict:
    cutoff = period_cutoff(period)
    filter_where, filter_params = _filter_clause(filters)
    where = (" AND s.connect_time >= ?" if cutoff else "") + filter_where
    params = ([cutoff] if cutoff else []) + filter_params
    src = _sessions_source(cutoff)
    # The rollups only know closed days and no search filter: anything else stays live.
    win = rollup_window(db, cutoff) if period in ROLLUP_PERIODS and not filter_where else None

    totals = _totals_rollup(db, win) if win else _totals(db, src, where, params)

    previous = None
    if cutoff:
        prev_start = (
            datetime.strptime(cutoff, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
            - period_delta(period)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        prev_win = rollup_window(db, prev_start, cutoff) if win else None
        if prev_win:
            previous = _totals_rollup(db, prev_win)
        else:
            previous = _totals(
                db,
                src,
                " AND s.connect_time >= ? AND s.connect_time < ?" + filter_where,
                [prev_start, cutoff] + filter_params,
            )

    active_since = (datetime.now(UTC) - ACTIVE_WINDOW).strftime("%Y-%m-%dT%H:%M:%SZ")
    active_sessions = db.execute(
        "SELECT COUNT(*) AS n FROM sessions s WHERE close_time IS NULL AND connect_time >= ?"
        + filter_where,
        [active_since] + filter_params,
    ).fetchone()["n"]

    banned_sql, banned_params = currently_banned_query()
    currently_banned = db.execute(
        f"SELECT COUNT(*) AS n FROM ({banned_sql})", banned_params
    ).fetchone()["n"]
    last_ban_at = _fail2ban_ts_to_iso(
        db.execute(
            "SELECT MAX(timestamp) AS t FROM fail2ban_events WHERE action IN ('Ban', 'Restore Ban')"
        ).fetchone()["t"]
    )

    parts = _rollup_parts(db, win, period) if win else _live_parts(db, period, src, where, params)

    duration_counts = {r["bucket"]: r["n"] for r in parts["durations"]}
    duration_distribution = [
        {"bucket": b, "n": duration_counts.get(b, 0)} for b in DURATION_BUCKETS
    ]

    bans_bucket = bucket_expr(period, "REPLACE(timestamp, ' ', 'T')")
    ban_where = " AND timestamp >= ?" if cutoff else ""
    ban_params = [cutoff] if cutoff else []
    bans_timeline = db.execute(
        f"SELECT {bans_bucket} AS bucket, COUNT(*) AS n FROM fail2ban_events "
        "WHERE action IN ('Ban', 'Restore Ban')" + ban_where + " "
        "GROUP BY bucket ORDER BY bucket",
        ban_params,
    ).fetchall()

    countries = [dict(r) for r in parts["countries"]]
    return {
        **totals,
        "previous": previous,
        "active_sessions": active_sessions,
        "currently_banned": currently_banned,
        "last_ban_at": last_ban_at,
        "top_offenders": [dict(r) for r in parts["top_offenders"]],
        "top_countries": countries[:10],
        "countries": countries,
        "timeline": [
            {"bucket": r["bucket"], "n": r["n"], "logins": r["logins"] or 0} for r in parts["timeline"]
        ],
        "protocol_split": [dict(r) for r in parts["protocol_split"]],
        "top_credentials": [dict(r) for r in parts["top_credentials"]],
        "top_usernames": [{"value": r["value"], "n": r["n"]} for r in parts["top_usernames"]],
        "top_passwords": [{"value": r["value"], "n": r["n"]} for r in parts["top_passwords"]],
        "top_commands": [{"input_text": r["input_text"], "n": r["n"]} for r in parts["top_commands"]],
        "total_commands": parts["total_commands"],
        "duration_distribution": duration_distribution,
        "bans_timeline": [{"bucket": r["bucket"], "n": r["n"]} for r in bans_timeline],
    }
