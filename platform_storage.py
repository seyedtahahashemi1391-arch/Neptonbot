"""Additive, platform-scoped durable state primitives.

This module is intentionally not wired into the production polling path yet.
The legacy Soroush runtime remains authoritative until the complete queue,
history, outbox, and lease migration is reviewed as one atomic change.
"""
from __future__ import annotations

import re
from typing import Any

_PLATFORM_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


def _platform_id(value: str) -> str:
    if not isinstance(value, str) or not _PLATFORM_RE.fullmatch(value):
        raise ValueError("platform_id must be a normalized platform identifier")
    return value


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
    # Preserve the existing Soroush cursor exactly as text. Do not convert it
    # to an integer here: future providers use opaque string cursors.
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
