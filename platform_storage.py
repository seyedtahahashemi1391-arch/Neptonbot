"""Additive, platform-scoped durable state primitives.

The production Soroush path remains authoritative. These shadow tables are
backfilled idempotently and are not read by live workers until a separately
reviewed, atomic queue/inbox/outbox migration is completed.
"""
from __future__ import annotations

import re
from typing import Any

_PLATFORM_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


def _platform_id(value: str) -> str:
    if not isinstance(value, str) or not _PLATFORM_RE.fullmatch(value):
        raise ValueError("platform_id must be a normalized platform identifier")
    return value


def _chat_id(value: str) -> str:
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        raise ValueError("chat_id must be a string or integer")
    normalized = str(value)
    if not normalized or len(normalized) > 512:
        raise ValueError("chat_id must contain 1..512 characters")
    return normalized


def platform_chat_key(platform_id: str, chat_id: str | int) -> str:
    """Return an unambiguous stable key; raw provider IDs are never rewritten."""
    platform_id = _platform_id(platform_id)
    chat_id = _chat_id(chat_id)
    return f"{platform_id}:{len(chat_id)}:{chat_id}"


def initialize_platform_storage(db: Any) -> None:
    """Create scoped tables and idempotently import legacy Soroush state."""
    db.execute("""
        CREATE TABLE IF NOT EXISTS platform_polling_state (
            platform_id TEXT PRIMARY KEY,
            cursor TEXT,
            updated_at DOUBLE PRECISION NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS platform_processed_updates (
            platform_id TEXT NOT NULL,
            update_id TEXT NOT NULL,
            processed_at DOUBLE PRECISION NOT NULL,
            PRIMARY KEY (platform_id, update_id)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS platform_runtime_leases (
            platform_id TEXT PRIMARY KEY,
            owner_id TEXT NOT NULL,
            lease_until DOUBLE PRECISION NOT NULL,
            updated_at DOUBLE PRECISION NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS platform_conversation_history (
            platform_id TEXT NOT NULL,
            platform_chat_id TEXT NOT NULL,
            entry_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            created_at DOUBLE PRECISION NOT NULL,
            PRIMARY KEY (platform_id, entry_id)
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS idx_platform_history_chat
        ON platform_conversation_history(platform_id, platform_chat_id, created_at, entry_id)
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS platform_feedback_pending (
            platform_id TEXT NOT NULL,
            platform_chat_id TEXT NOT NULL,
            PRIMARY KEY (platform_id, platform_chat_id)
        )
    """)

    # Preserve the Soroush cursor exactly as text: other providers may use
    # opaque cursors that must never be parsed or incremented.
    db.execute("""
        INSERT INTO platform_polling_state(platform_id, cursor, updated_at)
        SELECT 'soroush', value, 0
        FROM bot_state
        WHERE key = 'polling_offset' AND value IS NOT NULL
        ON CONFLICT(platform_id) DO NOTHING
    """)
    db.execute("""
        INSERT INTO platform_processed_updates(platform_id, update_id, processed_at)
        SELECT 'soroush', CAST(update_id AS TEXT), processed_at
        FROM processed_updates
        WHERE 1 = 1
        ON CONFLICT(platform_id, update_id) DO NOTHING
    """)
    # Keep a deterministic reference to each legacy history row so rerunning
    # this migration cannot duplicate it. New entries can use UUID-based IDs.
    db.execute("""
        INSERT INTO platform_conversation_history(
            platform_id, platform_chat_id, entry_id, role, content, created_at
        )
        SELECT 'soroush', chat_id, 'legacy:' || CAST(id AS TEXT),
               role, content, created_at
        FROM conversation_history
        WHERE 1 = 1
        ON CONFLICT(platform_id, entry_id) DO NOTHING
    """)
    db.execute("""
        INSERT INTO platform_feedback_pending(platform_id, platform_chat_id)
        SELECT 'soroush', chat_id
        FROM feedback_pending
        WHERE 1 = 1
        ON CONFLICT(platform_id, platform_chat_id) DO NOTHING
    """)


def get_platform_cursor(db: Any, platform_id: str) -> str | None:
    platform_id = _platform_id(platform_id)
    row = db.execute(
        "SELECT cursor FROM platform_polling_state WHERE platform_id = ?",
        (platform_id,),
    ).fetchone()
    if row is None:
        return None
    return row["cursor"] if hasattr(row, "keys") else row[0]


def set_platform_cursor(
    db: Any, platform_id: str, cursor: str | None, updated_at: float
) -> None:
    platform_id = _platform_id(platform_id)
    if cursor is not None and (not isinstance(cursor, str) or not cursor):
        raise ValueError("cursor must be a non-empty opaque string or None")
    db.execute("""
        INSERT INTO platform_polling_state(platform_id, cursor, updated_at)
        VALUES(?, ?, ?)
        ON CONFLICT(platform_id) DO UPDATE SET
            cursor = excluded.cursor,
            updated_at = excluded.updated_at
    """, (platform_id, cursor, float(updated_at)))


def mark_platform_update_processed(
    db: Any, platform_id: str, update_id: str | int, processed_at: float
) -> bool:
    platform_id = _platform_id(platform_id)
    if isinstance(update_id, bool) or not isinstance(update_id, (str, int)):
        raise ValueError("update_id must be a string or integer")
    normalized_id = str(update_id)
    if not normalized_id:
        raise ValueError("update_id cannot be empty")
    result = db.execute("""
        INSERT INTO platform_processed_updates(platform_id, update_id, processed_at)
        VALUES(?, ?, ?)
        ON CONFLICT(platform_id, update_id) DO NOTHING
    """, (platform_id, normalized_id, float(processed_at)))
    return result.rowcount > 0


def set_platform_feedback_pending(
    db: Any, platform_id: str, chat_id: str | int, pending: bool
) -> None:
    platform_id = _platform_id(platform_id)
    chat_id = _chat_id(chat_id)
    if pending:
        db.execute("""
            INSERT INTO platform_feedback_pending(platform_id, platform_chat_id)
            VALUES(?, ?)
            ON CONFLICT(platform_id, platform_chat_id) DO NOTHING
        """, (platform_id, chat_id))
    else:
        db.execute("""
            DELETE FROM platform_feedback_pending
            WHERE platform_id = ? AND platform_chat_id = ?
        """, (platform_id, chat_id))


def is_platform_feedback_pending(
    db: Any, platform_id: str, chat_id: str | int
) -> bool:
    platform_id = _platform_id(platform_id)
    chat_id = _chat_id(chat_id)
    row = db.execute("""
        SELECT 1 FROM platform_feedback_pending
        WHERE platform_id = ? AND platform_chat_id = ?
    """, (platform_id, chat_id)).fetchone()
    return row is not None
