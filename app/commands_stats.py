import sqlite3

from app.periods import period_cutoff


def commands_from(sessions_first: bool) -> str:
    """FROM clause joining commands to sessions (aliases c and s).

    When the sessions side is selective (a period cutoff or a filter), CROSS JOIN pins the order
    so the scan starts from idx_sessions_connect_time instead of reading every command.
    """
    if sessions_first:
        return "sessions s CROSS JOIN commands c ON c.session_id = s.session_id"
    return "commands c JOIN sessions s ON s.session_id = c.session_id"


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

    # One grouping pass gives both the page and the distinct total: a separate
    # COUNT(DISTINCT) sorted every command a second time.
    rows = db.execute(
        "SELECT input_text, n, last_seen, COUNT(*) OVER () AS total FROM ("
        "SELECT c.input_text, COUNT(*) AS n, MAX(c.timestamp) AS last_seen "
        f"FROM {source} "
        "WHERE 1=1" + where + " "
        "GROUP BY c.input_text"
        ") ORDER BY n DESC, input_text ASC LIMIT ? OFFSET ?",
        [*params, limit, offset],
    ).fetchall()
    if rows:
        total = rows[0]["total"]
    else:
        # Past the last page the window has no row to carry the total.
        total = db.execute(
            f"SELECT COUNT(DISTINCT c.input_text) AS n FROM {source} WHERE 1=1" + where,
            params,
        ).fetchone()["n"]

    return {
        "items": [{"input_text": r["input_text"], "n": r["n"], "last_seen": r["last_seen"]} for r in rows],
        "total": total,
    }
