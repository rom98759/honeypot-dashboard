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


def _seed_realistic(db):
    """45 days up to now, with the edge cases the rollups must agree on."""
    now = datetime.now(UTC)
    ips = ["10.0.0.1", "10.0.0.2", "10.0.0.3", "10.0.0.4"]
    creds = [("root", "1234"), ("admin", None), ("root", "admin"), (None, None)]
    for ip, country in zip(ips, ["France", "Bulgaria", "Bulgaria", None], strict=True):
        if country:
            db.execute(
                "INSERT INTO geo_cache (ip, country, country_code, looked_up_at) VALUES (?, ?, ?, ?)",
                (ip, country, country[:2], _iso(now)),
            )
    k = 0
    for d in range(45):
        for h in (1, 7, 13, 22):
            k += 1
            user, password = creds[k % 4]
            _session(
                db,
                f"r{k}",
                now - timedelta(days=d, hours=h, minutes=k % 50),
                ip=ips[k % 4] if k % 7 else ips[(k + 1) % 4],
                user=user,
                password=password,
                duration=None if k % 5 == 0 else (k * 7919) % 2_000_000,
                protocol="telnet" if k % 6 == 0 else "ssh",
                commands=[["uname -a"], ["id", "uname -a"], [f"echo {k % 3}"], []][k % 4],
            )
    db.commit()


def test_overview_and_commands_identical_with_rollups(tmp_path):
    from app.commands_stats import get_commands_stats
    from app.overview_stats import get_overview_stats
    from app.periods import period_cutoff

    db = connect(tmp_path / "db.sqlite3")
    _seed_realistic(db)
    periods = ("all", "30d")
    live_overview = {p: get_overview_stats(db, p) for p in periods}
    live_commands = {(p, off): get_commands_stats(db, p, "", 3, off) for p in periods for off in (0, 3, 50)}

    refresh_rollups(db)
    for p in periods:
        assert rollup_window(db, period_cutoff(p)) is not None
        assert get_overview_stats(db, p) == live_overview[p], p
    for (p, off), expected in live_commands.items():
        assert get_commands_stats(db, p, "", 3, off) == expected, (p, off)


def test_search_filter_ignores_rollups(tmp_path):
    from app.overview_stats import get_overview_stats

    db = connect(tmp_path / "db.sqlite3")
    _seed_realistic(db)
    filtered = get_overview_stats(db, "all", {"filter": "ip:10.0.0.2"})
    refresh_rollups(db)
    db.execute("DELETE FROM rollup_ip_day")  # a filtered overview must not read the rollups
    assert get_overview_stats(db, "all", {"filter": "ip:10.0.0.2"}) == filtered
