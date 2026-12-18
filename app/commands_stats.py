import sqlite3

from app.periods import period_cutoff


def commands_from(sessions_first: bool) -> str:
    """FROM clause for commands (alias c), joined to sessions (alias s) when sessions filter them.

    With a period cutoff or a filter, CROSS JOIN pins the order so the scan starts from
    idx_sessions_connect_time. Without either, the join only dropped the few commands whose
    session line never arrived, at the cost of one sessions lookup per command: commands alone
    are grouped straight from idx_commands_hash_ts.
    """
    if sessions_first:
        return "sessions s CROSS JOIN commands c ON c.session_id = s.session_id"
    return "commands c"


def rank_commands(
    db: sqlite3.Connection, source: str, where: str, params: list, limit: int, offset: int
) -> tuple[list[dict], int]:
    """Commands of `source` (commands_from) ranked by count, ties by text, and the distinct total.

    Groups on input_hash, so the full texts are never sorted: only rows that can still reach the
    requested page (count at least the page's last count) fetch their text for the tie-break.
    """
    rows = db.execute(
        "WITH g AS MATERIALIZED ("
        "SELECT c.input_hash AS h, COUNT(*) AS n, MAX(c.timestamp) AS last_seen, MIN(c.id) AS any_id "
        f"FROM {source} WHERE 1=1" + where + " GROUP BY c.input_hash"
        "), cut AS (SELECT n FROM g ORDER BY n DESC LIMIT 1 OFFSET ?) "
        "SELECT (SELECT input_text FROM commands WHERE id = g.any_id) AS input_text, n, last_seen, "
        "(SELECT COUNT(*) FROM g) AS total "
        "FROM g WHERE n >= COALESCE((SELECT n FROM cut), 0) "
        "ORDER BY n DESC, input_text ASC LIMIT ? OFFSET ?",
        [*params, limit + offset - 1, limit, offset],
    ).fetchall()
    if rows:
        total = rows[0]["total"]
    else:
        # Past the last page no row carries the total.
        total = db.execute(
            f"SELECT COUNT(DISTINCT c.input_hash) AS n FROM {source} WHERE 1=1" + where, params
        ).fetchone()["n"]
    items = [{"input_text": r["input_text"], "n": r["n"], "last_seen": r["last_seen"]} for r in rows]
    return items, total


def get_commands_stats(
    db: sqlite3.Connection,
    period: str,
    q: str,
    limit: int,
    offset: int,
    session_filter: tuple[str, list] = ("", []),
) -> dict:
    """`q` matches the command text; `session_filter` (search language, see search_filter)
    restricts which sessions count."""
    where_clauses = []
    params: list = []
    cutoff = period_cutoff(period)
    if cutoff:
        where_clauses.append("s.connect_time >= ?")
        params.append(cutoff)
    if q:
        where_clauses.append("c.input_text LIKE ?")
        params.append(f"%{q}%")
    if session_filter[0]:
        where_clauses.append("1=1" + session_filter[0])
        params.extend(session_filter[1])
    where = (" AND " + " AND ".join(where_clauses)) if where_clauses else ""
    source = commands_from(sessions_first=cutoff is not None or bool(session_filter[0]))

    items, total = rank_commands(db, source, where, params, limit, offset)
    return {"items": items, "total": total}
