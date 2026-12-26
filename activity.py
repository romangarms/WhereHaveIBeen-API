"""
Accepted and rejected sign-ins per username, for troubleshooting phones that
never show up. One row per (username, outcome, kind), so it stays small. Kept
apart from users.db so the write on every upload can't lock or damage it.
"""

import logging
import os
import sqlite3
import threading
import time
from contextlib import closing

from config import Config

log = logging.getLogger("activity")

OK = "ok"
UNKNOWN_USER = "unknown_user"
WRONG_PASSWORD = "wrong_password"
INACTIVE = "inactive"
CROSS_ACCOUNT = "cross_account"
NO_CREDENTIALS = "no_credentials"

UPLOAD = "upload"
VIEW = "view"

# A phone in move mode uploads every second.
OK_INTERVAL_S = 60
# Usernames in rejected requests are chosen by whoever sends them.
MAX_REJECTED_ROWS = 1000
MAX_TEXT = 100

_lock = threading.Lock()
_last_ok = {}


def _connect():
    conn = sqlite3.connect(Config.ACTIVITY_DB_PATH, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS sign_ins (
            username TEXT, outcome TEXT, kind TEXT, client TEXT,
            first_at INTEGER, last_at INTEGER, count INTEGER,
            PRIMARY KEY (username, outcome, kind));
        CREATE TABLE IF NOT EXISTS started (at INTEGER);
    """)
    return conn


def _ensure_started(conn, now):
    conn.execute("INSERT INTO started SELECT ? WHERE NOT EXISTS (SELECT 1 FROM started)", (now,))


def record(username, outcome, kind, client=""):
    """Never raises: a full disk must not turn uploads away."""
    now = int(time.time())
    name = username.strip().lower()[:MAX_TEXT]
    try:
        with _lock:
            if outcome == OK:
                if now - _last_ok.get((name, kind), 0) < OK_INTERVAL_S:
                    return
                _last_ok[(name, kind)] = now
            os.makedirs(os.path.dirname(Config.ACTIVITY_DB_PATH) or ".", exist_ok=True)
            with closing(_connect()) as conn, conn:
                _ensure_started(conn, now)
                conn.execute(
                    "INSERT INTO sign_ins VALUES (?, ?, ?, ?, ?, ?, 1) "
                    "ON CONFLICT (username, outcome, kind) DO UPDATE SET "
                    "client = excluded.client, last_at = excluded.last_at, count = count + 1",
                    (name, outcome, kind, (client or "")[:MAX_TEXT], now, now))
                if outcome != OK:
                    conn.execute(
                        "DELETE FROM sign_ins WHERE rowid IN (SELECT rowid FROM sign_ins "
                        "WHERE outcome != ? ORDER BY last_at DESC, rowid DESC LIMIT -1 OFFSET ?)",
                        (OK, MAX_REJECTED_ROWS))
    except (sqlite3.Error, OSError) as e:
        log.warning("activity: could not record a sign-in: %s", e)


def load():
    """(rows newest first, when recording began)."""
    with _lock, closing(_connect()) as conn, conn:
        _ensure_started(conn, int(time.time()))
        rows = [dict(r) for r in conn.execute("SELECT * FROM sign_ins ORDER BY last_at DESC")]
        return rows, conn.execute("SELECT at FROM started").fetchone()[0]


def forget(username):
    name = username.lower()
    try:
        with _lock, closing(_connect()) as conn, conn:
            conn.execute("DELETE FROM sign_ins WHERE username = ?", (name,))
            for kind in (UPLOAD, VIEW):
                _last_ok.pop((name, kind), None)
    except sqlite3.Error as e:
        log.warning("activity: could not forget an account: %s", e)
