from datetime import UTC, datetime, timedelta

from app.db import connect
from app.rollups import boundary_for, refresh_rollups, rollup_window

NOW = datetime(2026, 12, 10, 15, 0, tzinfo=UTC)


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000000Z")


def _session(db, sid, when, ip="1.2.3.4", user=None, password=None, duration=None, protocol="ssh", commands=()):
    db.execute(
        "INSERT INTO sessions (session_id, src_ip, protocol, connect_time, duration_ms, login_username, login_password) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (sid, ip, protocol, _iso(when), duration, user, password),
    )
    for i, text in enumerate(commands):
        db.execute(
            "INSERT INTO commands (session_id, timestamp, input_text) VALUES (?, ?, ?)",
            (sid, _iso(when + timedelta(seconds=i + 1)), text),
        )


def _seed(db):
    for d in range(5):
        day = NOW - timedelta(days=d)
        _session(db, f"a{d}", day - timedelta(hours=1), ip="10.0.0.1", user="root", password="1234",
                 duration=5000, commands=["uname -a", "id"])
        _session(db, f"b{d}", day - timedelta(hours=2), ip="10.0.0.2", duration=None, protocol="telnet",
                 commands=["uname -a"])
    db.commit()


def _rows(db, sql, *params):
    return [tuple(r) for r in db.execute(sql, params)]


def test_boundary_keeps_yesterday_live():
    assert boundary_for(NOW) == "2026-12-09"


def test_rollups_match_direct_counts_and_skip_live_days(tmp_path):
    db = connect(tmp_path / "db.sqlite3")
    _seed(db)
    assert refresh_rollups(db, NOW) == ""

    days = _rows(db, "SELECT DISTINCT day FROM rollup_ip_day ORDER BY day")
    assert days == [("2026-12-06",), ("2026-12-07",), ("2026-12-08",)]
    assert _rows(db, "SELECT SUM(n) FROM rollup_sessions_day") == _rows(
        db, "SELECT COUNT(*) FROM sessions WHERE connect_time < '2026-12-09'"
    )
    assert _rows(db, "SELECT protocol, dur_bucket, has_login, n, dur_sum, dur_cnt FROM rollup_sessions_day "
                     "WHERE day = '2026-12-08' ORDER BY protocol") == [
        ("ssh", "<10s", 1, 1, 5000, 1),
        ("telnet", "", 0, 1, None, 0),
    ]
    assert _rows(db, "SELECT login_username, login_password, SUM(n) FROM rollup_cred_day GROUP BY 1, 2") == [
        ("root", "1234", 3)
    ]
    assert _rows(db, "SELECT SUM(n) FROM rollup_cmd_day") == [(9,)]
    assert _rows(db, "SELECT COUNT(DISTINCT input_hash) FROM rollup_cmd_day") == [(2,)]


def test_refresh_is_a_no_op_until_something_changes(tmp_path):
    db = connect(tmp_path / "db.sqlite3")
    _seed(db)
    refresh_rollups(db, NOW)
    assert refresh_rollups(db, NOW) is None
    # A new session today is live data: no rebuild.
    _session(db, "today", NOW, commands=["ls"])
    db.commit()
    assert refresh_rollups(db, NOW) is None


def test_day_change_rolls_up_the_day_that_closed(tmp_path):
    db = connect(tmp_path / "db.sqlite3")
    _seed(db)
    refresh_rollups(db, NOW)
    assert refresh_rollups(db, NOW + timedelta(days=1)) == "2026-12-09"
    assert ("2026-12-09",) in _rows(db, "SELECT DISTINCT day FROM rollup_ip_day")
    assert ("2026-12-10",) not in _rows(db, "SELECT DISTINCT day FROM rollup_ip_day")


def test_late_rows_for_closed_days_rebuild_from_their_day(tmp_path):
    db = connect(tmp_path / "db.sqlite3")
    _seed(db)
    refresh_rollups(db, NOW)

    _session(db, "late", NOW - timedelta(days=3, hours=5), ip="10.9.9.9")
    db.commit()
    assert refresh_rollups(db, NOW) == "2026-12-07"
    assert ("2026-12-07", "10.9.9.9", 1) in _rows(db, "SELECT day, src_ip, n FROM rollup_ip_day")

    db.execute("INSERT INTO commands (session_id, timestamp, input_text) VALUES ('a4', 't', 'wget x')")
    db.commit()
    assert refresh_rollups(db, NOW) == "2026-12-06"
    assert _rows(db, "SELECT SUM(n) FROM rollup_cmd_day WHERE day = '2026-12-06'") == [(4,)]


def test_window_splits_full_days_and_live_edges(tmp_path):
    db = connect(tmp_path / "db.sqlite3")
    assert rollup_window(db, None) is None
    refresh_rollups(db, NOW)

    everything = rollup_window(db, None)
    assert everything.days_params == ["", "2026-12-09"]
    assert everything.live_sql == "(s.connect_time >= ?)"
    assert everything.live_params == ["2026-12-09"]

    recent = rollup_window(db, "2026-11-10T15:00:00Z")
    assert recent.days_params == ["2026-11-11", "2026-12-09"]
    assert recent.live_params == ["2026-11-10T15:00:00Z", "2026-11-11", "2026-12-09"]

    previous = rollup_window(db, "2026-10-11T15:00:00Z", "2026-11-10T15:00:00Z")
    assert previous.days_params == ["2026-10-12", "2026-11-10"]
    assert previous.live_params == ["2026-10-11T15:00:00Z", "2026-10-12", "2026-11-10", "2026-11-10T15:00:00Z"]

    # Less than a full closed day: nothing to read from the rollups.
    assert rollup_window(db, "2026-12-08T15:00:00Z") is None
