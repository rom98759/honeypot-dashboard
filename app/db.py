import functools
import hashlib
import ipaddress
import sqlite3
from pathlib import Path

from app.rollups import ROLLUP_SCHEMA

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    src_ip TEXT NOT NULL,
    src_port INTEGER,
    protocol TEXT,
    connect_time TEXT NOT NULL,
    close_time TEXT,
    duration_ms INTEGER,
    login_username TEXT,
    login_password TEXT,
    login_success INTEGER
);

CREATE TABLE IF NOT EXISTS commands (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    timestamp TEXT NOT NULL,
    input_text TEXT NOT NULL,
    -- command_hash(input_text), set by a trigger: grouping on it never sorts the text
    input_hash INTEGER
);

CREATE TABLE IF NOT EXISTS ttylogs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    ttylog_path TEXT NOT NULL,
    close_time TEXT NOT NULL,
    size INTEGER,
    duration_ms INTEGER
);

CREATE TABLE IF NOT EXISTS geo_cache (
    ip TEXT PRIMARY KEY,
    country TEXT,
    city TEXT,
    looked_up_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ip_enrichment (
    ip TEXT PRIMARY KEY,
    asn INTEGER,
    asn_org TEXT,
    reverse_dns TEXT,
    abuseipdb_score INTEGER,
    abuseipdb_total_reports INTEGER,
    abuseipdb_last_reported_at TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    looked_up_at TEXT
);

CREATE TABLE IF NOT EXISTS fail2ban_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ip TEXT NOT NULL,
    action TEXT NOT NULL,
    jail TEXT NOT NULL,
    timestamp TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sshd_auth_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ip TEXT NOT NULL,
    result TEXT NOT NULL,
    timestamp TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ingest_offsets (
    source TEXT PRIMARY KEY,
    inode INTEGER NOT NULL,
    offset INTEGER NOT NULL
);

-- Per-ttylog counters kept up to date at ingestion (app/fingerprint_stats.py) so the
-- campaigns page never re-aggregates the full ttylogs x sessions join.
CREATE TABLE IF NOT EXISTS fingerprint_stats (
    ttylog_path TEXT PRIMARY KEY,
    sessions INTEGER NOT NULL,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    sample_session_id TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fingerprint_ips (
    ttylog_path TEXT NOT NULL,
    ip TEXT NOT NULL,
    sessions INTEGER NOT NULL,
    PRIMARY KEY (ttylog_path, ip)
);

CREATE TABLE IF NOT EXISTS fingerprint_days (
    ttylog_path TEXT NOT NULL,
    day TEXT NOT NULL,
    sessions INTEGER NOT NULL,
    PRIMARY KEY (ttylog_path, day)
);

CREATE TABLE IF NOT EXISTS admin_networks (
    cidr TEXT PRIMARY KEY,
    note TEXT,
    created_at TEXT NOT NULL
);

-- Files fetched, written or uploaded by attackers (app/session_files.py). Empty strings
-- instead of NULL so the UNIQUE constraint also dedupes rows without a URL or a hash.
CREATE TABLE IF NOT EXISTS session_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    kind TEXT NOT NULL,
    shasum TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    filename TEXT NOT NULL DEFAULT '',
    UNIQUE (session_id, timestamp, kind, shasum, url, filename)
);

-- One-off startup jobs already done (name -> when).
CREATE TABLE IF NOT EXISTS backfills (
    name TEXT PRIMARY KEY,
    done_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_session_files_shasum ON session_files(shasum);
-- Covering indexes: the overview's full-history tops read them in order instead of sorting
-- every session. (src_ip, connect_time) supersedes the former src_ip-only index.
DROP INDEX IF EXISTS idx_sessions_src_ip;
CREATE INDEX IF NOT EXISTS idx_sessions_ip_time ON sessions(src_ip, connect_time);
CREATE INDEX IF NOT EXISTS idx_sessions_user_pass ON sessions(login_username, login_password);
CREATE INDEX IF NOT EXISTS idx_sessions_pass ON sessions(login_password);
CREATE INDEX IF NOT EXISTS idx_sessions_connect_time ON sessions(connect_time);
CREATE INDEX IF NOT EXISTS idx_fail2ban_events_ip_timestamp ON fail2ban_events(ip, timestamp);
CREATE INDEX IF NOT EXISTS idx_fail2ban_events_timestamp ON fail2ban_events(timestamp);
CREATE INDEX IF NOT EXISTS idx_sshd_auth_events_ip ON sshd_auth_events(ip);
CREATE INDEX IF NOT EXISTS idx_commands_session_id ON commands(session_id);
-- Indexing the full command text cost more disk than the table itself (multi-KB payloads) and
-- made the commands page slower than one sort per query; VACUUM afterwards to reclaim the space.
DROP INDEX IF EXISTS idx_commands_input_text;
CREATE INDEX IF NOT EXISTS idx_ttylogs_session_id ON ttylogs(session_id);
CREATE INDEX IF NOT EXISTS idx_ttylogs_path_session ON ttylogs(ttylog_path, session_id);
"""


def connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.create_function("ip_in_network", 2, _ip_in_network, deterministic=True)
    conn.create_function("command_hash", 1, command_hash, deterministic=True)
    conn.executescript(SCHEMA)
    conn.executescript(ROLLUP_SCHEMA)
    _migrate_geo_cache_coordinates(conn)
    _migrate_commands_input_hash(conn)
    conn.commit()
    return conn


@functools.lru_cache(maxsize=64)
def _network(cidr: str):
    return ipaddress.ip_network(cidr, strict=False)


def _ip_in_network(ip: str | None, network: str) -> int:
    """SQL ip_in_network(ip, cidr): search filters on ranges that are not octet-aligned."""
    try:
        return int(ipaddress.ip_address(ip) in _network(network))
    except (TypeError, ValueError):
        return 0


def command_hash(text: str | None) -> int | None:
    """64-bit key for a command text. Grouping ~1M commands by their full text sorted hundreds
    of MB of multi-KB payloads; a collision would merge two commands in the tops, odds ~1e-8."""
    if text is None:
        return None
    return int.from_bytes(hashlib.blake2b(text.encode(), digest_size=8).digest(), "big", signed=True)


def _migrate_commands_input_hash(conn: sqlite3.Connection) -> None:
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(commands)").fetchall()}
    if "input_hash" not in columns:
        conn.execute("ALTER TABLE commands ADD COLUMN input_hash INTEGER")
        conn.execute("UPDATE commands SET input_hash = command_hash(input_text)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_commands_hash_ts ON commands(input_hash, timestamp)")
    # A trigger rather than the ingester: every insert path (and test fixture) gets the hash.
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS commands_input_hash AFTER INSERT ON commands "
        "WHEN NEW.input_hash IS NULL BEGIN "
        "UPDATE commands SET input_hash = command_hash(NEW.input_text) WHERE id = NEW.id; END"
    )


def _migrate_geo_cache_coordinates(conn: sqlite3.Connection) -> None:
    """
    SQLite has no ALTER TABLE ... ADD COLUMN IF NOT EXISTS, so check first. Runs
    on every connect() call — idempotent, and a PRAGMA plus at most two ALTER
    statements is cheap next to the 5s ingestion polling this app already does.
    """
    existing_columns = {row["name"] for row in conn.execute("PRAGMA table_info(geo_cache)").fetchall()}
    if "latitude" not in existing_columns:
        conn.execute("ALTER TABLE geo_cache ADD COLUMN latitude REAL")
    if "longitude" not in existing_columns:
        conn.execute("ALTER TABLE geo_cache ADD COLUMN longitude REAL")
    if "country_code" not in existing_columns:
        conn.execute("ALTER TABLE geo_cache ADD COLUMN country_code TEXT")
