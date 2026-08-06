"""
session_store.py
----------------
SQLite-backed persistent session store.
Replaces the in-memory dict so sessions survive server restarts
and the bot "never forgets" previous conversations.
"""

import json
import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

DB_PATH   = Path("sessions.db")
_lock     = threading.Lock()
TTL_DAYS  = 30   # sessions older than 30 days are purged on startup


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

def _get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    """Create tables and purge stale sessions. Call once at startup."""
    with _lock:
        conn = _get_conn()
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                phone       TEXT PRIMARY KEY,
                data        TEXT NOT NULL,
                updated_at  TEXT NOT NULL
            )
        """)
        # Purge sessions not touched in TTL_DAYS
        cutoff = (datetime.utcnow() - timedelta(days=TTL_DAYS)).isoformat()
        conn.execute("DELETE FROM sessions WHERE updated_at < ?", (cutoff,))
        conn.commit()
        conn.close()


# ---------------------------------------------------------------------------
# Public API  (drop-in replacement for dict-based user_sessions)
# ---------------------------------------------------------------------------

class SessionStore:
    """
    Dict-like interface backed by SQLite.
    Usage:
        store = SessionStore()
        store[phone]          # get session dict (creates empty if missing)
        store[phone] = {...}  # save session dict
        del store[phone]      # delete session
        phone in store        # check existence
    """

    def __getitem__(self, phone: str) -> dict:
        with _lock:
            conn = _get_conn()
            row  = conn.execute(
                "SELECT data FROM sessions WHERE phone = ?", (phone,)
            ).fetchone()
            conn.close()
        return json.loads(row["data"]) if row else {}

    def __setitem__(self, phone: str, data: dict):
        with _lock:
            conn = _get_conn()
            conn.execute(
                """INSERT INTO sessions (phone, data, updated_at)
                   VALUES (?, ?, ?)
                   ON CONFLICT(phone) DO UPDATE SET
                       data       = excluded.data,
                       updated_at = excluded.updated_at""",
                (phone, json.dumps(data, default=str), datetime.utcnow().isoformat()),
            )
            conn.commit()
            conn.close()

    def __delitem__(self, phone: str):
        with _lock:
            conn = _get_conn()
            conn.execute("DELETE FROM sessions WHERE phone = ?", (phone,))
            conn.commit()
            conn.close()

    def __contains__(self, phone: str) -> bool:
        with _lock:
            conn = _get_conn()
            row  = conn.execute(
                "SELECT 1 FROM sessions WHERE phone = ?", (phone,)
            ).fetchone()
            conn.close()
        return row is not None

    def setdefault(self, phone: str, default: dict = None) -> dict:
        """Return existing session or create + save a new one."""
        if phone not in self:
            data = default if default is not None else {}
            self[phone] = data
            return data
        return self[phone]

    def save(self, phone: str, data: dict):
        """Explicit save after mutating the returned dict."""
        self[phone] = data

    def get(self, phone: str, default=None):
        if phone not in self:
            return default
        return self[phone]