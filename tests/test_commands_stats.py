from datetime import UTC, datetime, timedelta

from app.commands_stats import get_commands_stats
from app.db import connect


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _seed_session_with_commands(db, session_id, connect_time, commands):
    db.execute(
        "INSERT INTO sessions (session_id, src_ip, connect_time) VALUES (?, '1.2.3.4', ?)",
        (session_id, connect_time),
    )
    for text, ts in commands:
        db.execute(
            "INSERT INTO commands (session_id, timestamp, input_text) VALUES (?, ?, ?)",
            (session_id, ts, text),
        )


def test_ranks_commands_by_occurrence_count_descending(tmp_path):
    db = connect(tmp_path / "db.sqlite3")
    now = datetime.now(UTC)
    _seed_session_with_commands(db, "s1", _iso(now), [("whoami", _iso(now)), ("ls", _iso(now))])
    _seed_session_with_commands(db, "s2", _iso(now), [("whoami", _iso(now))])
    db.commit()

    result = get_commands_stats(db, "all", "", limit=25, offset=0)
    assert result["items"][0]["input_text"] == "whoami"
    assert result["items"][0]["n"] == 2
    assert result["items"][1]["input_text"] == "ls"
    assert result["items"][1]["n"] == 1
    assert result["total"] == 2


def test_last_seen_is_the_max_timestamp_for_that_command(tmp_path):
    db = connect(tmp_path / "db.sqlite3")
    earlier = datetime.now(UTC) - timedelta(hours=2)
    later = datetime.now(UTC)
    _seed_session_with_commands(db, "s1", _iso(earlier), [("whoami", _iso(earlier))])
    _seed_session_with_commands(db, "s2", _iso(later), [("whoami", _iso(later))])
    db.commit()

    result = get_commands_stats(db, "all", "", limit=25, offset=0)
    assert result["items"][0]["last_seen"] == _iso(later)


def test_period_filters_via_the_session_connect_time(tmp_path):
    db = connect(tmp_path / "db.sqlite3")
    now = datetime.now(UTC)
    old = now - timedelta(days=10)
    _seed_session_with_commands(db, "recent", _iso(now), [("whoami", _iso(now))])
    _seed_session_with_commands(db, "old", _iso(old), [("ls", _iso(old))])
    db.commit()

    result_24h = get_commands_stats(db, "24h", "", limit=25, offset=0)
    assert [i["input_text"] for i in result_24h["items"]] == ["whoami"]

    result_all = get_commands_stats(db, "all", "", limit=25, offset=0)
    assert sorted(i["input_text"] for i in result_all["items"]) == ["ls", "whoami"]


def test_q_filters_by_substring(tmp_path):
    db = connect(tmp_path / "db.sqlite3")
    now = datetime.now(UTC)
    _seed_session_with_commands(
        db, "s1", _iso(now), [("wget http://evil.example/x", _iso(now)), ("whoami", _iso(now))]
    )
    db.commit()

    result = get_commands_stats(db, "all", "wget", limit=25, offset=0)
    assert [i["input_text"] for i in result["items"]] == ["wget http://evil.example/x"]


def test_q_with_percent_wildcard_does_not_crash(tmp_path):
    db = connect(tmp_path / "db.sqlite3")
    now = datetime.now(UTC)
    _seed_session_with_commands(db, "s1", _iso(now), [("whoami", _iso(now))])
    db.commit()

    result = get_commands_stats(db, "all", "%", limit=25, offset=0)
    assert result["total"] >= 0


def test_pagination_limit_and_offset(tmp_path):
    db = connect(tmp_path / "db.sqlite3")
    now = datetime.now(UTC)
    _seed_session_with_commands(
        db, "s1", _iso(now), [("a", _iso(now)), ("b", _iso(now)), ("c", _iso(now))]
    )
    db.commit()

    result = get_commands_stats(db, "all", "", limit=1, offset=1)
    assert len(result["items"]) == 1
    assert result["total"] == 3


def test_returns_empty_when_no_commands(tmp_path):
    db = connect(tmp_path / "db.sqlite3")
    result = get_commands_stats(db, "all", "", limit=25, offset=0)
    assert result == {"items": [], "total": 0}


def test_period_query_drives_from_sessions_index(tmp_path):
    # With a period cutoff the selective side is sessions; scanning every command first was
    # ~30x slower on the production database.
    from app.commands_stats import commands_from

    db = connect(tmp_path / "db.sqlite3")
    plan = " | ".join(
        row[3]
        for row in db.execute(
            "EXPLAIN QUERY PLAN SELECT c.input_text, COUNT(*) FROM "
            + commands_from(sessions_first=True)
            + " WHERE s.connect_time >= ? GROUP BY c.input_text",
            ["2026-01-01"],
        )
    )
    assert plan.startswith("SEARCH s USING INDEX idx_sessions_connect_time")
    assert "idx_commands_session_id" in plan


def test_total_survives_a_page_past_the_end(tmp_path):
    db = connect(tmp_path / "db.sqlite3")
    now = _iso(datetime.now(UTC))
    _seed_session_with_commands(db, "s1", now, [("whoami", now), ("ls", now), ("id", now)])
    db.commit()

    assert get_commands_stats(db, "all", "", limit=2, offset=2)["total"] == 3
    past = get_commands_stats(db, "all", "", limit=2, offset=10)
    assert past == {"items": [], "total": 3}


def test_full_text_index_is_dropped_from_existing_databases(tmp_path):
    db = connect(tmp_path / "db.sqlite3")
    db.execute("CREATE INDEX idx_commands_input_text ON commands(input_text)")
    db.commit()
    db.close()

    db = connect(tmp_path / "db.sqlite3")
    names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert "idx_commands_input_text" not in names


def test_ties_are_ordered_by_text_across_pages(tmp_path):
    db = connect(tmp_path / "db.sqlite3")
    now = _iso(datetime.now(UTC))
    # "top" twice, then four commands seen once: the page boundary falls inside the tie.
    _seed_session_with_commands(
        db, "s1", now, [("top", now), ("top", now), ("d", now), ("b", now), ("c", now), ("a", now)]
    )
    db.commit()

    first = get_commands_stats(db, "all", "", limit=3, offset=0)
    second = get_commands_stats(db, "all", "", limit=3, offset=3)
    assert [i["input_text"] for i in first["items"]] == ["top", "a", "b"]
    assert [i["input_text"] for i in second["items"]] == ["c", "d"]
    assert first["total"] == second["total"] == 5


def test_existing_database_gets_command_hashes(tmp_path):
    import sqlite3

    from app.db import command_hash

    path = tmp_path / "db.sqlite3"
    raw = sqlite3.connect(path)
    raw.execute(
        "CREATE TABLE commands (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, "
        "timestamp TEXT NOT NULL, input_text TEXT NOT NULL)"
    )
    raw.execute("INSERT INTO commands (session_id, timestamp, input_text) VALUES ('s1', 't', 'whoami')")
    raw.commit()
    raw.close()

    db = connect(path)
    db.execute("INSERT INTO commands (session_id, timestamp, input_text) VALUES ('s2', 't', 'whoami')")
    hashes = [r[0] for r in db.execute("SELECT input_hash FROM commands ORDER BY id")]
    assert hashes == [command_hash("whoami"), command_hash("whoami")]
    assert command_hash("whoami") != command_hash("whoami ")


def test_existing_database_swaps_in_covering_indexes(tmp_path):
    db = connect(tmp_path / "db.sqlite3")
    db.execute("CREATE INDEX idx_sessions_src_ip ON sessions(src_ip)")
    db.commit()
    db.close()

    db = connect(tmp_path / "db.sqlite3")
    names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert "idx_sessions_src_ip" not in names
    assert {"idx_sessions_ip_time", "idx_sessions_user_pass", "idx_sessions_pass", "idx_commands_hash_ts"} <= names
