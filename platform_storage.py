"""Platform-scoped durable state primitives.

The legacy Soroush queue remains authoritative for existing production
traffic. The request-limit table is shared by the legacy Soroush worker and
the opt-in platform workers; the platform inbox/queue/outbox tables are used
only when the multi-platform runtime is explicitly enabled.
"""
from __future__ import annotations

import json
import math
import re
import time
from contextlib import contextmanager
from typing import Any, Iterator

_PLATFORM_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


def _has_open_transaction(db: Any) -> bool:
    state = getattr(db, "in_transaction", False)
    return bool(state() if callable(state) else state)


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

    db.execute("""
        CREATE TABLE IF NOT EXISTS platform_cancel_requests (
            platform_id TEXT NOT NULL,
            platform_queue_id TEXT NOT NULL,
            requested_at DOUBLE PRECISION NOT NULL,
            PRIMARY KEY(platform_id, platform_queue_id)
        )
    """)

    db.execute("""
        CREATE TABLE IF NOT EXISTS platform_admin_identity (
            platform_id TEXT PRIMARY KEY,
            platform_chat_id TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS platform_request_limits (
            platform_id TEXT NOT NULL,
            platform_chat_id TEXT NOT NULL,
            window_started_at DOUBLE PRECISION NOT NULL,
            request_count INTEGER NOT NULL DEFAULT 0,
            last_queue_id TEXT,
            last_decision TEXT,
            last_denied_notice_at DOUBLE PRECISION,
            PRIMARY KEY (platform_id, platform_chat_id)
        )
    """)

    db.execute("""
        INSERT INTO platform_admin_identity(platform_id, platform_chat_id)
        SELECT 'soroush', value
        FROM bot_state
        WHERE key = 'admin_chat_id' AND value IS NOT NULL AND value <> ''
        ON CONFLICT(platform_id) DO NOTHING
    """)

    # Preserve the Soroush cursor exactly as text: other providers may use
    # opaque cursors that must never be parsed or incremented.
    db.execute("""
        INSERT INTO platform_polling_state(platform_id, cursor, updated_at)
        SELECT 'soroush', value, 0
        FROM bot_state
        WHERE key = 'polling_offset' AND value IS NOT NULL
        ON CONFLICT(platform_id) DO UPDATE SET
            cursor = excluded.cursor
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


def acquire_platform_runtime_lease(
    db: Any,
    platform_id: str,
    owner_id: str,
    now: float,
    lease_seconds: float = 180.0,
) -> bool:
    """Atomically acquire an exclusive runtime lease for one platform."""
    platform_id = _platform_id(platform_id)
    if not isinstance(owner_id, str) or not owner_id or len(owner_id) > 256:
        raise ValueError("owner_id must contain 1..256 characters")
    if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(float(now)):
        raise ValueError("now must be a finite timestamp")
    if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, (int, float)):
        raise ValueError("lease_seconds must be a positive finite number")
    if not math.isfinite(float(lease_seconds)) or float(lease_seconds) <= 0:
        raise ValueError("lease_seconds must be a positive finite number")
    now = float(now)
    lease_until = now + float(lease_seconds)
    with platform_transaction(db):
        result = db.execute("""
            INSERT INTO platform_runtime_leases(
                platform_id, owner_id, lease_until, updated_at
            ) VALUES(?, ?, ?, ?)
            ON CONFLICT(platform_id) DO UPDATE SET
                owner_id = excluded.owner_id,
                lease_until = excluded.lease_until,
                updated_at = excluded.updated_at
            WHERE platform_runtime_leases.lease_until <= ?
               OR platform_runtime_leases.owner_id = excluded.owner_id
        """, (platform_id, owner_id, lease_until, now, now))
        return result.rowcount == 1


def renew_platform_runtime_lease(
    db: Any,
    platform_id: str,
    owner_id: str,
    now: float,
    lease_seconds: float = 180.0,
) -> bool:
    """Extend a lease only while its current owner still holds it."""
    platform_id = _platform_id(platform_id)
    if not isinstance(owner_id, str) or not owner_id or len(owner_id) > 256:
        raise ValueError("owner_id must contain 1..256 characters")
    if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(float(now)):
        raise ValueError("now must be a finite timestamp")
    if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, (int, float)):
        raise ValueError("lease_seconds must be a positive finite number")
    if not math.isfinite(float(lease_seconds)) or float(lease_seconds) <= 0:
        raise ValueError("lease_seconds must be a positive finite number")
    now = float(now)
    with platform_transaction(db):
        result = db.execute("""
            UPDATE platform_runtime_leases
            SET lease_until = ?, updated_at = ?
            WHERE platform_id = ? AND owner_id = ? AND lease_until > ?
        """, (now + float(lease_seconds), now, platform_id, owner_id, now))
        return result.rowcount == 1


def release_platform_runtime_lease(
    db: Any, platform_id: str, owner_id: str, now: float
) -> bool:
    """Release only the lease owned by the caller; never another runtime's."""
    platform_id = _platform_id(platform_id)
    if not isinstance(owner_id, str) or not owner_id or len(owner_id) > 256:
        raise ValueError("owner_id must contain 1..256 characters")
    if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(float(now)):
        raise ValueError("now must be a finite timestamp")
    with platform_transaction(db):
        result = db.execute("""
            DELETE FROM platform_runtime_leases
            WHERE platform_id = ? AND owner_id = ?
        """, (platform_id, owner_id))
        return result.rowcount == 1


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


def get_platform_admin_chat_id(db: Any, platform_id: str) -> str | None:
    platform_id = _platform_id(platform_id)
    row = db.execute("""
        SELECT platform_chat_id FROM platform_admin_identity
        WHERE platform_id = ?
    """, (platform_id,)).fetchone()
    return str(row["platform_chat_id"]) if row is not None else None


def set_platform_admin_chat_id(
    db: Any, platform_id: str, chat_id: str | int | None
) -> bool:
    platform_id = _platform_id(platform_id)
    if chat_id is None:
        if _has_open_transaction(db):
            return db.execute(
                "DELETE FROM platform_admin_identity WHERE platform_id = ?",
                (platform_id,),
            ).rowcount > 0
        with platform_transaction(db):
            return db.execute(
                "DELETE FROM platform_admin_identity WHERE platform_id = ?",
                (platform_id,),
            ).rowcount > 0
    normalized_chat_id = _chat_id(chat_id)
    if _has_open_transaction(db):
        db.execute("""
            INSERT INTO platform_admin_identity(platform_id, platform_chat_id)
            VALUES(?, ?)
            ON CONFLICT(platform_id) DO UPDATE SET
                platform_chat_id = excluded.platform_chat_id
        """, (platform_id, normalized_chat_id))
    else:
        with platform_transaction(db):
            db.execute("""
                INSERT INTO platform_admin_identity(platform_id, platform_chat_id)
                VALUES(?, ?)
                ON CONFLICT(platform_id) DO UPDATE SET
                    platform_chat_id = excluded.platform_chat_id
            """, (platform_id, normalized_chat_id))
    return True


def consume_platform_request_limit(
    db: Any, platform_id: str, chat_id: str | int, queue_id: str | int,
    now: float, max_requests: int, window_seconds: float,
) -> str:
    """Apply a per-platform, per-private-chat fixed-window request quota.

    Returns allowed, notice, or silent. Reprocessing the same queue item
    returns its original decision, so retries do not consume quota twice.
    """
    platform_id = _platform_id(platform_id)
    chat_id = _chat_id(chat_id)
    queue_id = _platform_queue_id(queue_id)
    if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(float(now)):
        raise ValueError("now must be a finite timestamp")
    if isinstance(max_requests, bool) or not isinstance(max_requests, int) or not 1 <= max_requests <= 10000:
        raise ValueError("max_requests must be between 1 and 10000")
    if isinstance(window_seconds, bool) or not isinstance(window_seconds, (int, float)) or not math.isfinite(float(window_seconds)) or not 1 <= window_seconds <= 86400:
        raise ValueError("window_seconds must be between 1 and 86400")
    now = float(now)
    window_seconds = float(window_seconds)
    with platform_transaction(db):
        db.execute("""
            INSERT INTO platform_request_limits(
                platform_id, platform_chat_id, window_started_at, request_count,
                last_queue_id, last_decision, last_denied_notice_at
            ) VALUES(?, ?, ?, 0, NULL, NULL, NULL)
            ON CONFLICT(platform_id, platform_chat_id) DO NOTHING
        """, (platform_id, chat_id, now))
        lock_suffix = " FOR UPDATE" if getattr(db, "is_postgres", False) else ""
        row = db.execute("""
            SELECT window_started_at, request_count, last_queue_id,
                   last_decision, last_denied_notice_at
            FROM platform_request_limits
            WHERE platform_id = ? AND platform_chat_id = ?
        """ + lock_suffix, (platform_id, chat_id)).fetchone()
        if row["last_queue_id"] == queue_id and row["last_decision"] in {"allowed", "notice", "silent"}:
            return str(row["last_decision"])
        window_started_at = float(row["window_started_at"])
        request_count = int(row["request_count"] or 0)
        last_notice = row["last_denied_notice_at"]
        if now < window_started_at or now - window_started_at >= window_seconds:
            window_started_at = now
            request_count = 0
            last_notice = None
        if request_count < max_requests:
            request_count += 1
            decision = "allowed"
        elif last_notice is None or now - float(last_notice) >= window_seconds:
            decision = "notice"
            last_notice = now
        else:
            decision = "silent"
        db.execute("""
            UPDATE platform_request_limits
            SET window_started_at = ?, request_count = ?, last_queue_id = ?,
                last_decision = ?, last_denied_notice_at = ?
            WHERE platform_id = ? AND platform_chat_id = ?
        """, (window_started_at, request_count, queue_id, decision, last_notice, platform_id, chat_id))
    return decision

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


def _platform_queue_id(value: str | int) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError("queue_id must be a string or integer")
    normalized = str(value)
    if not normalized or len(normalized) > 512:
        raise ValueError("queue_id must contain 1..512 characters")
    return normalized


PLATFORM_WORKER_LEASE_SECONDS = 600


def claim_platform_next(
    db: Any,
    platform_id: str,
    worker_id: str,
    now: float,
) -> dict[str, Any] | None:
    """Claim the oldest eligible item and quarantine ambiguous expired sends."""
    platform_id = _platform_id(platform_id)
    if not isinstance(worker_id, str) or not worker_id or len(worker_id) > 256:
        raise ValueError("worker_id must contain 1..256 characters")
    if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(float(now)):
        raise ValueError("now must be a finite timestamp")
    now = float(now)
    lease_until = now + PLATFORM_WORKER_LEASE_SECONDS

    with platform_transaction(db):
        expired = db.execute("""
            SELECT platform_queue_id
            FROM platform_message_queue
            WHERE platform_id = ? AND status = 'processing' AND lease_until < ?
        """, (platform_id, now)).fetchall()
        for expired_row in expired:
            expired_id = _platform_queue_id(expired_row["platform_queue_id"])
            # A crash after provider acceptance but before receipt persistence is
            # ambiguous. Never make an expired 'sending' receipt retryable.
            db.execute("""
                UPDATE platform_delivery_outbox
                SET status = 'uncertain', updated_at = ?,
                    last_error = 'worker lease expired while delivery was sending'
                WHERE platform_id = ? AND platform_queue_id = ? AND status = 'sending'
            """, (now, platform_id, expired_id))
        db.execute("""
            UPDATE platform_message_queue AS q
            SET status = CASE WHEN EXISTS (
                    SELECT 1 FROM platform_delivery_outbox AS d
                    WHERE d.platform_id = q.platform_id
                      AND d.platform_queue_id = q.platform_queue_id
                      AND d.status = 'uncertain'
                ) THEN 'blocked' ELSE 'pending' END,
                locked_by = NULL, lease_until = 0,
                last_error = CASE WHEN EXISTS (
                    SELECT 1 FROM platform_delivery_outbox AS d
                    WHERE d.platform_id = q.platform_id
                      AND d.platform_queue_id = q.platform_queue_id
                      AND d.status = 'uncertain'
                ) THEN 'delivery outcome uncertain; manual review required'
                ELSE q.last_error END
            WHERE q.platform_id = ? AND q.status = 'processing' AND q.lease_until < ?
        """, (platform_id, now))

        eligible_sql = """
            SELECT q.*
            FROM platform_message_queue AS q
            WHERE q.platform_id = ?
              AND q.status = 'pending'
              AND q.retry_at <= ?
              AND NOT EXISTS (
                  SELECT 1 FROM platform_message_queue AS earlier
                  WHERE earlier.platform_id = q.platform_id
                    AND earlier.platform_chat_id = q.platform_chat_id
                    AND (
                        earlier.queued_at < q.queued_at
                        OR (
                            earlier.queued_at = q.queued_at
                            AND (
                                LENGTH(earlier.platform_queue_id) < LENGTH(q.platform_queue_id)
                                OR (
                                    LENGTH(earlier.platform_queue_id) = LENGTH(q.platform_queue_id)
                                    AND earlier.platform_queue_id < q.platform_queue_id
                                )
                            )
                        )
                    )
              )
            ORDER BY q.queued_at, LENGTH(q.platform_queue_id), q.platform_queue_id
            LIMIT 1
        """
        claim_sql = eligible_sql + " FOR UPDATE OF q SKIP LOCKED" if getattr(db, "is_postgres", False) else eligible_sql
        row = db.execute(claim_sql, (platform_id, now)).fetchone()
        if row is None:
            return None
        queue_id = _platform_queue_id(row["platform_queue_id"])
        changed = db.execute("""
            UPDATE platform_message_queue
            SET status = 'processing', locked_by = ?, lease_until = ?
            WHERE platform_id = ? AND platform_queue_id = ? AND status = 'pending'
        """, (worker_id, lease_until, platform_id, queue_id)).rowcount
        if changed != 1:
            return None
        claimed = dict(row)
        claimed.update(status="processing", locked_by=worker_id, lease_until=lease_until)
        return claimed


def renew_platform_claim(
    db: Any,
    platform_id: str,
    queue_id: str | int,
    worker_id: str,
    lease_until: float,
) -> bool:
    """Extend a live queue claim only while the same worker still owns it."""
    platform_id = _platform_id(platform_id)
    queue_id = _platform_queue_id(queue_id)
    if not isinstance(worker_id, str) or not worker_id or len(worker_id) > 256:
        raise ValueError("worker_id must contain 1..256 characters")
    if isinstance(lease_until, bool) or not isinstance(lease_until, (int, float)):
        raise ValueError("lease_until must be a finite future timestamp")
    if not math.isfinite(float(lease_until)) or float(lease_until) <= time.time():
        raise ValueError("lease_until must be a finite future timestamp")
    if _has_open_transaction(db):
        changed = db.execute("""
            UPDATE platform_message_queue
            SET lease_until = ?
            WHERE platform_id = ? AND platform_queue_id = ?
              AND status = 'processing' AND locked_by = ?
        """, (float(lease_until), platform_id, queue_id, worker_id)).rowcount
    else:
        with platform_transaction(db):
            changed = db.execute("""
                UPDATE platform_message_queue
                SET lease_until = ?
                WHERE platform_id = ? AND platform_queue_id = ?
                  AND status = 'processing' AND locked_by = ?
            """, (float(lease_until), platform_id, queue_id, worker_id)).rowcount
    return changed == 1


def persist_platform_response_plan(
    db: Any,
    platform_id: str,
    queue_id: str | int,
    worker_id: str,
    response_plan: Any,
    lease_until: float,
    history_user: str | None = None,
    history_assistant: str | None = None,
    clear_history: bool = False,
    feedback_action: str | None = None,
) -> bool:
    """Atomically persist a worker-owned response plan and its outbox receipts."""
    platform_id = _platform_id(platform_id)
    queue_id = _platform_queue_id(queue_id)
    if not isinstance(worker_id, str) or not worker_id or len(worker_id) > 256:
        raise ValueError("worker_id must contain 1..256 characters")
    if isinstance(lease_until, bool) or not isinstance(lease_until, (int, float)):
        raise ValueError("lease_until must be a finite timestamp")
    if not math.isfinite(float(lease_until)):
        raise ValueError("lease_until must be a finite timestamp")
    if isinstance(response_plan, (str, bytes)) or not isinstance(response_plan, (list, tuple)):
        raise ValueError("response_plan must be a sequence of mappings")
    if history_user is not None and not isinstance(history_user, str):
        raise ValueError("history_user must be a string or None")
    if history_assistant is not None and not isinstance(history_assistant, str):
        raise ValueError("history_assistant must be a string or None")
    if not isinstance(clear_history, bool):
        raise ValueError("clear_history must be a boolean")
    if feedback_action not in (None, "set", "clear"):
        raise ValueError("feedback_action must be None, 'set', or 'clear'")

    normalized: list[dict[str, Any]] = []
    outbox_rows: list[tuple[str, str, str | None]] = []
    for part in response_plan:
        if not isinstance(part, dict):
            raise ValueError("each response plan item must be a mapping")
        chat_id = part.get("chat_id")
        if isinstance(chat_id, bool) or not isinstance(chat_id, (str, int)) or not str(chat_id):
            raise ValueError("response plan chat_id must be a non-empty string or integer")
        message_text = part.get("text")
        if not isinstance(message_text, str):
            raise ValueError("response plan text must be a string")
        item = dict(part)
        normalized.append(item)
        markup = item.get("reply_markup")
        try:
            markup_json = json.dumps(markup, ensure_ascii=False) if markup is not None else None
        except (TypeError, ValueError) as exc:
            raise ValueError("reply_markup must be JSON serializable") from exc
        outbox_rows.append((str(chat_id), message_text, markup_json))

    try:
        serialized = json.dumps(normalized, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise ValueError("response_plan must be JSON serializable") from exc

    now = time.time()
    with platform_transaction(db):
        changed = db.execute("""
            UPDATE platform_message_queue
            SET response_plan = ?, response_index = 0,
                history_user = ?, history_assistant = ?, clear_history = ?,
                feedback_action = ?, lease_until = ?
            WHERE platform_id = ? AND platform_queue_id = ?
              AND status = 'processing' AND locked_by = ?
              AND response_plan IS NULL
              AND NOT EXISTS (
                  SELECT 1 FROM platform_cancel_requests c
                  WHERE c.platform_id = platform_message_queue.platform_id
                    AND c.platform_queue_id = platform_message_queue.platform_queue_id
              )
        """, (
            serialized, history_user, history_assistant,
            1 if clear_history else 0, feedback_action, float(lease_until),
            platform_id, queue_id, worker_id,
        )).rowcount
        if changed != 1:
            return False
        for index, (chat_id, message_text, markup_json) in enumerate(outbox_rows):
            db.execute("""
                INSERT INTO platform_delivery_outbox(
                    platform_id, platform_queue_id, response_index, platform_chat_id,
                    message_text, reply_markup, status, attempts, created_at, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?)
                ON CONFLICT(platform_id, platform_queue_id, response_index) DO NOTHING
            """, (
                platform_id, queue_id, index, chat_id, message_text,
                markup_json, now, now,
            ))
    return True


def get_platform_delivery(
    db: Any, platform_id: str, queue_id: str | int, response_index: int
) -> dict[str, Any] | None:
    platform_id = _platform_id(platform_id)
    queue_id = _platform_queue_id(queue_id)
    if isinstance(response_index, bool) or not isinstance(response_index, int) or response_index < 0:
        raise ValueError("response_index must be a non-negative integer")
    row = db.execute("""
        SELECT platform_queue_id, response_index, platform_chat_id, message_text,
               reply_markup, status, attempts, created_at, updated_at, last_error
        FROM platform_delivery_outbox
        WHERE platform_id = ? AND platform_queue_id = ? AND response_index = ?
    """, (platform_id, queue_id, response_index)).fetchone()
    return dict(row) if row is not None else None


def transition_platform_delivery(
    db: Any,
    platform_id: str,
    queue_id: str | int,
    response_index: int,
    expected_status: str,
    new_status: str,
    reason: str | None = None,
) -> bool:
    """Compare-and-set one receipt; ambiguous outcomes are permanently quarantined."""
    platform_id = _platform_id(platform_id)
    queue_id = _platform_queue_id(queue_id)
    if isinstance(response_index, bool) or not isinstance(response_index, int) or response_index < 0:
        raise ValueError("response_index must be a non-negative integer")
    allowed = {
        ("pending", "sending"),
        ("sending", "sent"),
        ("sending", "pending"),  # only for a provider-confirmed definite rejection
        ("sending", "uncertain"),
    }
    if (expected_status, new_status) not in allowed:
        if expected_status == "uncertain":
            raise ValueError("uncertain deliveries cannot transition to another status")
        raise ValueError("unsupported delivery status transition")
    if reason is not None and not isinstance(reason, str):
        raise ValueError("reason must be a string or None")

    now = time.time()
    if new_status == "sent":
        last_error = None
    elif new_status == "pending":
        last_error = (reason or "delivery was rejected and is safe to retry")[:500]
    elif new_status == "uncertain":
        last_error = (reason or "delivery outcome uncertain")[:500]
    else:
        last_error = None

    attempts_sql = ", attempts = attempts + 1" if (expected_status, new_status) == ("pending", "sending") else ""
    cancel_guard = ""
    if (expected_status, new_status) == ("pending", "sending"):
        cancel_guard = """
            AND NOT EXISTS (
                SELECT 1 FROM platform_cancel_requests c
                WHERE c.platform_id = platform_delivery_outbox.platform_id
                  AND c.platform_queue_id = platform_delivery_outbox.platform_queue_id
            )
        """
    if _has_open_transaction(db):
        changed = db.execute(f"""
            UPDATE platform_delivery_outbox
            SET status = ?, updated_at = ?, last_error = ?{attempts_sql}
            WHERE platform_id = ? AND platform_queue_id = ?
              AND response_index = ? AND status = ?{cancel_guard}
        """, (
            new_status, now, last_error, platform_id, queue_id,
            response_index, expected_status,
        )).rowcount
    else:
        with platform_transaction(db):
            changed = db.execute(f"""
                UPDATE platform_delivery_outbox
                SET status = ?, updated_at = ?, last_error = ?{attempts_sql}
                WHERE platform_id = ? AND platform_queue_id = ?
                  AND response_index = ? AND status = ?{cancel_guard}
            """, (
                new_status, now, last_error, platform_id, queue_id,
                response_index, expected_status,
            )).rowcount
    return changed == 1



PLATFORM_MAX_HISTORY_MESSAGES = 40


def advance_platform_response(
    db: Any,
    platform_id: str,
    queue_id: str | int,
    worker_id: str,
    response_index: int,
) -> bool:
    """Advance the response cursor after its matching receipt is durably sent."""
    platform_id = _platform_id(platform_id)
    queue_id = _platform_queue_id(queue_id)
    if not isinstance(worker_id, str) or not worker_id or len(worker_id) > 256:
        raise ValueError("worker_id must contain 1..256 characters")
    if isinstance(response_index, bool) or not isinstance(response_index, int) or response_index < 0:
        raise ValueError("response_index must be a non-negative integer")

    with platform_transaction(db):
        suffix = " FOR UPDATE" if getattr(db, "is_postgres", False) else ""
        row = db.execute("""
            SELECT response_index, response_plan
            FROM platform_message_queue
            WHERE platform_id = ? AND platform_queue_id = ?
              AND status = 'processing' AND locked_by = ?
        """ + suffix, (platform_id, queue_id, worker_id)).fetchone()
        if row is None or int(row["response_index"] or 0) != response_index:
            return False
        if row["response_plan"] is None:
            return False
        try:
            plan = json.loads(row["response_plan"])
        except (TypeError, ValueError) as exc:
            raise RuntimeError("Stored platform response plan is invalid JSON") from exc
        if not isinstance(plan, list) or response_index >= len(plan):
            return False
        receipt = db.execute("""
            SELECT status FROM platform_delivery_outbox
            WHERE platform_id = ? AND platform_queue_id = ? AND response_index = ?
        """, (platform_id, queue_id, response_index)).fetchone()
        if receipt is None or receipt["status"] != "sent":
            return False
        changed = db.execute("""
            UPDATE platform_message_queue
            SET response_index = response_index + 1
            WHERE platform_id = ? AND platform_queue_id = ?
              AND status = 'processing' AND locked_by = ?
              AND response_index = ?
        """, (platform_id, queue_id, worker_id, response_index)).rowcount
        return changed == 1



def is_platform_cancel_requested(
    db: Any, platform_id: str, queue_id: str | int
) -> bool:
    platform_id = _platform_id(platform_id)
    queue_id = _platform_queue_id(queue_id)
    row = db.execute("""
        SELECT 1 FROM platform_cancel_requests
        WHERE platform_id = ? AND platform_queue_id = ?
    """, (platform_id, queue_id)).fetchone()
    return row is not None


def cancel_platform_item(
    db: Any, platform_id: str, queue_id: str | int, worker_id: str
) -> bool:
    """Suppress a cancelled in-flight response unless a provider send is ambiguous."""
    platform_id = _platform_id(platform_id)
    queue_id = _platform_queue_id(queue_id)
    if not isinstance(worker_id, str) or not worker_id or len(worker_id) > 256:
        raise ValueError("worker_id must contain 1..256 characters")
    with platform_transaction(db):
        suffix = " FOR UPDATE" if getattr(db, "is_postgres", False) else ""
        row = db.execute("""
            SELECT response_plan FROM platform_message_queue
            WHERE platform_id = ? AND platform_queue_id = ?
              AND status = 'processing' AND locked_by = ?
        """ + suffix, (platform_id, queue_id, worker_id)).fetchone()
        if row is None or not is_platform_cancel_requested(db, platform_id, queue_id):
            return False
        ambiguous = db.execute("""
            SELECT 1 FROM platform_delivery_outbox
            WHERE platform_id = ? AND platform_queue_id = ?
              AND status IN ('sending', 'uncertain')
            LIMIT 1
        """, (platform_id, queue_id)).fetchone()
        if ambiguous is not None:
            return False
        if row["response_plan"] is None:
            db.execute("""
                DELETE FROM platform_message_queue
                WHERE platform_id = ? AND platform_queue_id = ?
                  AND status = 'processing' AND locked_by = ?
            """, (platform_id, queue_id, worker_id))
            db.execute("""
                DELETE FROM platform_cancel_requests
                WHERE platform_id = ? AND platform_queue_id = ?
            """, (platform_id, queue_id))
            return True
        try:
            plan = json.loads(row["response_plan"])
        except (TypeError, ValueError) as exc:
            raise RuntimeError("Stored platform response plan is invalid JSON") from exc
        if not isinstance(plan, list):
            raise RuntimeError("Stored platform response plan is not a list")
        db.execute("""
            UPDATE platform_delivery_outbox
            SET status = 'cancelled', updated_at = ?,
                last_error = 'suppressed by private-chat /cancel request'
            WHERE platform_id = ? AND platform_queue_id = ? AND status = 'pending'
        """, (time.time(), platform_id, queue_id))
        db.execute("""
            UPDATE platform_message_queue
            SET response_index = ?
            WHERE platform_id = ? AND platform_queue_id = ?
              AND status = 'processing' AND locked_by = ?
        """, (len(plan), platform_id, queue_id, worker_id))
        return True


def complete_platform_item(
    db: Any, platform_id: str, queue_id: str | int, worker_id: str
) -> bool:
    """Atomically apply conversation effects and remove a fully delivered item."""
    platform_id = _platform_id(platform_id)
    queue_id = _platform_queue_id(queue_id)
    if not isinstance(worker_id, str) or not worker_id or len(worker_id) > 256:
        raise ValueError("worker_id must contain 1..256 characters")

    with platform_transaction(db):
        row = db.execute("""
            SELECT * FROM platform_message_queue
            WHERE platform_id = ? AND platform_queue_id = ?
              AND status = 'processing' AND locked_by = ?
        """ + (" FOR UPDATE" if getattr(db, "is_postgres", False) else ""),
        (platform_id, queue_id, worker_id)).fetchone()
        if row is None or row["response_plan"] is None:
            return False
        cancelled = db.execute("""
            SELECT 1 FROM platform_cancel_requests
            WHERE platform_id = ? AND platform_queue_id = ?
        """, (platform_id, queue_id)).fetchone() is not None
        try:
            plan = json.loads(row["response_plan"])
        except (TypeError, ValueError) as exc:
            raise RuntimeError("Stored platform response plan is invalid JSON") from exc
        if not isinstance(plan, list):
            raise RuntimeError("Stored platform response plan is not a list")
        if int(row["response_index"] or 0) != len(plan):
            return False
        pending = db.execute("""
            SELECT COUNT(*) AS n FROM platform_delivery_outbox
            WHERE platform_id = ? AND platform_queue_id = ? AND status NOT IN ('sent', 'cancelled')
        """, (platform_id, queue_id)).fetchone()["n"]
        total = db.execute("""
            SELECT COUNT(*) AS n FROM platform_delivery_outbox
            WHERE platform_id = ? AND platform_queue_id = ?
        """, (platform_id, queue_id)).fetchone()["n"]
        if int(pending) or int(total) != len(plan):
            return False

        chat_id = _chat_id(row["platform_chat_id"])
        now = time.time()
        if not cancelled and row["clear_history"]:
            db.execute("""
                DELETE FROM platform_conversation_history
                WHERE platform_id = ? AND platform_chat_id = ?
            """, (platform_id, chat_id))
        elif not cancelled and row["history_user"] is not None and row["history_assistant"] is not None:
            db.executemany("""
                INSERT INTO platform_conversation_history(
                    platform_id, platform_chat_id, entry_id, role, content, created_at
                ) VALUES(?, ?, ?, ?, ?, ?)
                ON CONFLICT(platform_id, entry_id) DO NOTHING
            """, (
                (platform_id, chat_id, f"queue:{queue_id}:0-user", "user", row["history_user"], now),
                (platform_id, chat_id, f"queue:{queue_id}:1-assistant", "assistant", row["history_assistant"], now),
            ))
            db.execute("""
                DELETE FROM platform_conversation_history
                WHERE platform_id = ? AND platform_chat_id = ?
                  AND entry_id NOT IN (
                    SELECT entry_id FROM platform_conversation_history
                    WHERE platform_id = ? AND platform_chat_id = ?
                    ORDER BY created_at DESC, entry_id DESC LIMIT ?
                  )
            """, (platform_id, chat_id, platform_id, chat_id, PLATFORM_MAX_HISTORY_MESSAGES))

        if not cancelled and row["feedback_action"] == "set":
            set_platform_feedback_pending(db, platform_id, chat_id, True)
        elif not cancelled and row["feedback_action"] == "clear":
            set_platform_feedback_pending(db, platform_id, chat_id, False)

        db.execute("""
            DELETE FROM platform_cancel_requests
            WHERE platform_id = ? AND platform_queue_id = ?
        """, (platform_id, queue_id))
        db.execute("""
            DELETE FROM platform_message_queue
            WHERE platform_id = ? AND platform_queue_id = ?
              AND status = 'processing' AND locked_by = ?
        """, (platform_id, queue_id, worker_id))
        return True


def retry_platform_item(
    db: Any, platform_id: str, queue_id: str | int, worker_id: str,
    retry_at: float, reason: str,
) -> bool:
    """Release a worker-owned item only when no delivery may have succeeded."""
    platform_id = _platform_id(platform_id)
    queue_id = _platform_queue_id(queue_id)
    if not isinstance(worker_id, str) or not worker_id or len(worker_id) > 256:
        raise ValueError("worker_id must contain 1..256 characters")
    if isinstance(retry_at, bool) or not isinstance(retry_at, (int, float)) or not math.isfinite(float(retry_at)):
        raise ValueError("retry_at must be a finite timestamp")
    if not isinstance(reason, str):
        raise ValueError("reason must be a string")
    with platform_transaction(db):
        row = db.execute("""
            SELECT 1 FROM platform_message_queue
            WHERE platform_id = ? AND platform_queue_id = ?
              AND status = 'processing' AND locked_by = ?
        """, (platform_id, queue_id, worker_id)).fetchone()
        if row is None:
            return False
        unsafe = db.execute("""
            SELECT 1 FROM platform_delivery_outbox
            WHERE platform_id = ? AND platform_queue_id = ?
              AND status IN ('sent', 'sending', 'uncertain')
            LIMIT 1
        """, (platform_id, queue_id)).fetchone()
        if unsafe is not None:
            return False
        changed = db.execute("""
            UPDATE platform_message_queue
            SET status = 'pending', retry_at = ?, last_error = ?,
                lease_until = 0, locked_by = NULL, attempts = attempts + 1
            WHERE platform_id = ? AND platform_queue_id = ?
              AND status = 'processing' AND locked_by = ?
        """, (float(retry_at), reason[:500], platform_id, queue_id, worker_id)).rowcount
        return changed == 1


def dead_letter_platform_item(
    db: Any, platform_id: str, queue_id: str | int, worker_id: str, reason: str
) -> dict[str, Any] | None:
    """Move a worker-owned item to durable dead letters without retrying receipts."""
    platform_id = _platform_id(platform_id)
    queue_id = _platform_queue_id(queue_id)
    if not isinstance(worker_id, str) or not worker_id or len(worker_id) > 256:
        raise ValueError("worker_id must contain 1..256 characters")
    if not isinstance(reason, str):
        raise ValueError("reason must be a string")
    with platform_transaction(db):
        row = db.execute("""
            SELECT * FROM platform_message_queue
            WHERE platform_id = ? AND platform_queue_id = ?
              AND status = 'processing' AND locked_by = ?
        """ + (" FOR UPDATE" if getattr(db, "is_postgres", False) else ""),
        (platform_id, queue_id, worker_id)).fetchone()
        if row is None:
            return None
        dead_id = f"queue:{queue_id}"
        db.execute("""
            INSERT INTO platform_dead_letters(
                platform_id, platform_dead_letter_id, original_platform_queue_id,
                update_id, platform_chat_id, message_text, response_plan,
                response_index, attempts, last_error, failed_at, status
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open')
            ON CONFLICT(platform_id, platform_dead_letter_id) DO NOTHING
        """, (
            platform_id, dead_id, queue_id, row["update_id"],
            row["platform_chat_id"], row["message_text"], row["response_plan"],
            row["response_index"], int(row["attempts"] or 0) + 1,
            (reason or row["last_error"] or "retry limit reached")[:500], time.time(),
        ))
        db.execute("""
            DELETE FROM platform_cancel_requests
            WHERE platform_id = ? AND platform_queue_id = ?
        """, (platform_id, queue_id))
        db.execute("""
            DELETE FROM platform_message_queue
            WHERE platform_id = ? AND platform_queue_id = ?
              AND status = 'processing' AND locked_by = ?
        """, (platform_id, queue_id, worker_id))
        result = dict(row)
        result["platform_dead_letter_id"] = dead_id
        return result


def get_platform_history(
    db: Any, platform_id: str, chat_id: str | int, limit: int
) -> list[dict[str, str]]:
    """Return the latest platform-scoped history entries in chronological order."""
    platform_id = _platform_id(platform_id)
    chat_id = _chat_id(chat_id)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be a positive integer")
    rows = db.execute("""
        SELECT role, content FROM platform_conversation_history
        WHERE platform_id = ? AND platform_chat_id = ?
        ORDER BY created_at DESC, entry_id DESC
        LIMIT ?
    """, (platform_id, chat_id, limit)).fetchall()
    return [
        {"role": row["role"], "content": row["content"]}
        for row in reversed(rows)
    ]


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



def persist_platform_inbox_batch(
    db: Any,
    platform_id: str,
    updates: list[tuple[Any, ...]],
    next_cursor: str | None,
    updated_at: float,
) -> int:
    """Atomically deduplicate updates, enqueue message updates, and advance cursor.

    Each update is either (update_id, processed_at) for a non-message event or
    (update_id, processed_at, chat_id, message_text) for a message. The caller
    must hold the platform polling lease. A failed queue insert rolls back both
    the deduplication marker and cursor advancement.
    """
    platform_id = _platform_id(platform_id)
    if not isinstance(updates, list):
        raise ValueError("updates must be a list")
    if next_cursor is not None and (not isinstance(next_cursor, str) or not next_cursor):
        raise ValueError("cursor must be a non-empty opaque string or None")
    if isinstance(updated_at, bool) or not isinstance(updated_at, (int, float)) or not math.isfinite(float(updated_at)):
        raise ValueError("updated_at must be a finite timestamp")

    normalized: list[tuple[str | int, float, str | None, str | None]] = []
    for item in updates:
        if not isinstance(item, (tuple, list)) or len(item) not in (2, 4):
            raise ValueError("each update must contain 2 or 4 fields")
        update_id, processed_at = item[0], item[1]
        if isinstance(update_id, bool) or not isinstance(update_id, (str, int)) or (not update_id and update_id != 0):
            raise ValueError("update_id must be a non-empty string or integer")
        if isinstance(processed_at, bool) or not isinstance(processed_at, (int, float)) or not math.isfinite(float(processed_at)):
            raise ValueError("processed_at must be a finite timestamp")
        chat_id = None
        message_text = None
        if len(item) == 4:
            chat_id, message_text = item[2], item[3]
            if chat_id is None or message_text is None:
                if chat_id is not None or message_text is not None:
                    raise ValueError("chat_id and message_text must be provided together")
            else:
                chat_id = _chat_id(chat_id)
                if not isinstance(message_text, str):
                    raise ValueError("message_text must be a string")
                _platform_queue_id(update_id)
        normalized.append((update_id, float(processed_at), chat_id, message_text))

    inserted = 0
    with platform_transaction(db):
        for update_id, processed_at, chat_id, message_text in normalized:
            if mark_platform_update_processed(db, platform_id, update_id, processed_at):
                inserted += 1
                if chat_id is not None:
                    db.execute("""
                        INSERT INTO platform_message_queue(
                            platform_id, platform_queue_id, update_id,
                            platform_chat_id, message_text, queued_at, attempts,
                            status, retry_at, response_index, lease_until, clear_history
                        ) VALUES(?, ?, ?, ?, ?, ?, 0, 'pending', 0, 0, 0, 0)
                        ON CONFLICT(platform_id, platform_queue_id) DO NOTHING
                    """, (
                        platform_id, str(update_id), str(update_id), chat_id,
                        message_text, processed_at,
                    ))
                    command = message_text.strip().split(maxsplit=1)[0].split("@", 1)[0].lower() if message_text.strip() else ""
                    if command == "/cancel":
                        active = db.execute("""
                            SELECT platform_queue_id
                            FROM platform_message_queue
                            WHERE platform_id = ? AND platform_chat_id = ?
                              AND status = 'processing'
                            ORDER BY queued_at DESC, LENGTH(platform_queue_id) DESC,
                                     platform_queue_id DESC
                            LIMIT 1
                        """, (platform_id, chat_id)).fetchone()
                        if active is not None:
                            db.execute("""
                                INSERT INTO platform_cancel_requests(
                                    platform_id, platform_queue_id, requested_at
                                ) VALUES(?, ?, ?)
                                ON CONFLICT(platform_id, platform_queue_id)
                                DO UPDATE SET requested_at = excluded.requested_at
                            """, (platform_id, str(active["platform_queue_id"]), processed_at))
        set_platform_cursor(db, platform_id, next_cursor, float(updated_at))
    return inserted



def mirror_soroush_inbox_batch_in_transaction(
    db: Any,
    processed_updates: list[tuple[str | int, float]],
    queued_messages: list[tuple[int, str | int | None, str | int, str, float]],
    next_cursor: str | None,
    updated_at: float,
) -> None:
    """Mirror already-written legacy inbox rows into shadow tables.

    The caller MUST have an active transaction that already contains the
    corresponding legacy processed_updates, message_queue and bot_state writes.
    This function deliberately does not begin, commit, or roll back a
    transaction. It preserves legacy message_queue IDs as platform queue IDs,
    making parity checks deterministic. Any exception must abort the caller's
    entire transaction.
    """
    if not getattr(db, "in_transaction", False):
        raise RuntimeError("legacy/platform inbox mirroring requires caller transaction")
    if not isinstance(processed_updates, list) or not isinstance(queued_messages, list):
        raise ValueError("processed_updates and queued_messages must be lists")
    if next_cursor is not None and (not isinstance(next_cursor, str) or not next_cursor):
        raise ValueError("next_cursor must be a non-empty string or None")
    if isinstance(updated_at, bool) or not isinstance(updated_at, (int, float)) or not math.isfinite(float(updated_at)):
        raise ValueError("updated_at must be a finite timestamp")

    normalized_processed: list[tuple[str, float]] = []
    for update_id, processed_at in processed_updates:
        if isinstance(update_id, bool) or not isinstance(update_id, (str, int)) or not str(update_id):
            raise ValueError("processed update ID must be a non-empty string or integer")
        if isinstance(processed_at, bool) or not isinstance(processed_at, (int, float)) or not math.isfinite(float(processed_at)):
            raise ValueError("processed_at must be finite")
        normalized_processed.append((str(update_id), float(processed_at)))

    normalized_queue: list[tuple[str, str, str, str, float]] = []
    for queue_id, update_id, chat_id, message_text, queued_at in queued_messages:
        if isinstance(queue_id, bool) or not isinstance(queue_id, int) or queue_id <= 0:
            raise ValueError("legacy queue_id must be a positive integer")
        if update_id is not None and (isinstance(update_id, bool) or not isinstance(update_id, (str, int))):
            raise ValueError("update_id must be a string, integer, or None")
        if not isinstance(message_text, str):
            raise ValueError("message_text must be a string")
        if isinstance(queued_at, bool) or not isinstance(queued_at, (int, float)) or not math.isfinite(float(queued_at)):
            raise ValueError("queued_at must be finite")
        normalized_queue.append((str(queue_id), str(update_id) if update_id is not None else None,
                                 _chat_id(chat_id), message_text, float(queued_at)))

    for update_id, processed_at in normalized_processed:
        db.execute("""
            INSERT INTO platform_processed_updates(platform_id, update_id, processed_at)
            VALUES('soroush', ?, ?)
            ON CONFLICT(platform_id, update_id) DO NOTHING
        """, (update_id, processed_at))

    for queue_id, update_id, chat_id, message_text, queued_at in normalized_queue:
        db.execute("""
            INSERT INTO platform_message_queue(
                platform_id, platform_queue_id, update_id, platform_chat_id,
                message_text, queued_at, attempts, status, retry_at,
                response_index, lease_until, clear_history
            ) VALUES('soroush', ?, ?, ?, ?, ?, 0, 'pending', 0, 0, 0, 0)
            ON CONFLICT(platform_id, platform_queue_id) DO NOTHING
        """, (queue_id, update_id, chat_id, message_text, queued_at))

    if next_cursor is not None:
        set_platform_cursor(db, "soroush", next_cursor, float(updated_at))



def initialize_platform_delivery_storage(db: Any) -> None:
    """Create and refresh Soroush shadow copies of durable queue/delivery state."""
    db.execute("""
        CREATE TABLE IF NOT EXISTS platform_message_queue (
            platform_id TEXT NOT NULL, platform_queue_id TEXT NOT NULL,
            update_id TEXT, platform_chat_id TEXT NOT NULL, message_text TEXT NOT NULL,
            queued_at DOUBLE PRECISION NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending', retry_at DOUBLE PRECISION NOT NULL DEFAULT 0,
            last_error TEXT, response_plan TEXT, response_index INTEGER NOT NULL DEFAULT 0,
            lease_until DOUBLE PRECISION NOT NULL DEFAULT 0, locked_by TEXT,
            history_user TEXT, history_assistant TEXT, clear_history INTEGER NOT NULL DEFAULT 0,
            feedback_action TEXT, PRIMARY KEY(platform_id, platform_queue_id)
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS idx_platform_queue_ready
        ON platform_message_queue(platform_id, status, retry_at, platform_queue_id)
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS idx_platform_queue_chat
        ON platform_message_queue(platform_id, platform_chat_id, platform_queue_id)
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS platform_cancel_requests (
            platform_id TEXT NOT NULL,
            platform_queue_id TEXT NOT NULL,
            requested_at DOUBLE PRECISION NOT NULL,
            PRIMARY KEY(platform_id, platform_queue_id)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS platform_delivery_outbox (
            platform_id TEXT NOT NULL, platform_queue_id TEXT NOT NULL,
            response_index INTEGER NOT NULL, platform_chat_id TEXT NOT NULL,
            message_text TEXT NOT NULL, reply_markup TEXT,
            status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
            created_at DOUBLE PRECISION NOT NULL, updated_at DOUBLE PRECISION NOT NULL,
            last_error TEXT, PRIMARY KEY(platform_id, platform_queue_id, response_index)
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS idx_platform_outbox_status
        ON platform_delivery_outbox(platform_id, status, updated_at)
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS platform_dead_letters (
            platform_id TEXT NOT NULL, platform_dead_letter_id TEXT NOT NULL,
            original_platform_queue_id TEXT, update_id TEXT,
            platform_chat_id TEXT NOT NULL, message_text TEXT NOT NULL,
            response_plan TEXT, response_index INTEGER NOT NULL DEFAULT 0,
            attempts INTEGER NOT NULL, last_error TEXT, failed_at DOUBLE PRECISION NOT NULL,
            status TEXT NOT NULL DEFAULT 'open', requeued_at DOUBLE PRECISION,
            requeued_platform_queue_id TEXT,
            PRIMARY KEY(platform_id, platform_dead_letter_id)
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS idx_platform_dead_letters_status
        ON platform_dead_letters(platform_id, status, failed_at)
    """)
    # Refresh mutable snapshots on startup until cutover; never reinterpret
    # sending/uncertain receipts as pending sends.
    db.execute("""
        INSERT INTO platform_message_queue(
            platform_id, platform_queue_id, update_id, platform_chat_id, message_text,
            queued_at, attempts, status, retry_at, last_error, response_plan,
            response_index, lease_until, locked_by, history_user, history_assistant,
            clear_history, feedback_action
        )
        SELECT 'soroush', CAST(id AS TEXT), CAST(update_id AS TEXT), chat_id, message_text,
               queued_at, attempts, status, retry_at, last_error, response_plan,
               response_index, lease_until, locked_by, history_user, history_assistant,
               clear_history, feedback_action
        FROM message_queue WHERE 1=1
        ON CONFLICT(platform_id, platform_queue_id) DO UPDATE SET
            update_id=excluded.update_id, platform_chat_id=excluded.platform_chat_id,
            message_text=excluded.message_text, queued_at=excluded.queued_at,
            attempts=excluded.attempts, status=excluded.status, retry_at=excluded.retry_at,
            last_error=excluded.last_error, response_plan=excluded.response_plan,
            response_index=excluded.response_index, lease_until=excluded.lease_until,
            locked_by=excluded.locked_by, history_user=excluded.history_user,
            history_assistant=excluded.history_assistant,
            clear_history=excluded.clear_history, feedback_action=excluded.feedback_action
    """)
    db.execute("""
        INSERT INTO platform_delivery_outbox(
            platform_id, platform_queue_id, response_index, platform_chat_id,
            message_text, reply_markup, status, attempts, created_at, updated_at, last_error
        )
        SELECT 'soroush', CAST(queue_id AS TEXT), response_index, chat_id,
               message_text, reply_markup, status, attempts, created_at, updated_at, last_error
        FROM delivery_outbox WHERE 1=1
        ON CONFLICT(platform_id, platform_queue_id, response_index) DO UPDATE SET
            platform_chat_id=excluded.platform_chat_id, message_text=excluded.message_text,
            reply_markup=excluded.reply_markup, status=excluded.status,
            attempts=excluded.attempts, created_at=excluded.created_at,
            updated_at=excluded.updated_at, last_error=excluded.last_error
    """)
    db.execute("""
        INSERT INTO platform_dead_letters(
            platform_id, platform_dead_letter_id, original_platform_queue_id, update_id,
            platform_chat_id, message_text, response_plan, response_index, attempts,
            last_error, failed_at, status, requeued_at, requeued_platform_queue_id
        )
        SELECT 'soroush', CAST(id AS TEXT), CAST(original_queue_id AS TEXT),
               CAST(update_id AS TEXT), chat_id, message_text, response_plan,
               response_index, attempts, last_error, failed_at, status,
               requeued_at, CAST(requeued_queue_id AS TEXT)
        FROM dead_letters WHERE 1=1
        ON CONFLICT(platform_id, platform_dead_letter_id) DO UPDATE SET
            original_platform_queue_id=excluded.original_platform_queue_id,
            update_id=excluded.update_id, platform_chat_id=excluded.platform_chat_id,
            message_text=excluded.message_text, response_plan=excluded.response_plan,
            response_index=excluded.response_index, attempts=excluded.attempts,
            last_error=excluded.last_error, failed_at=excluded.failed_at,
            status=excluded.status, requeued_at=excluded.requeued_at,
            requeued_platform_queue_id=excluded.requeued_platform_queue_id
    """)


def audit_platform_delivery_storage(db: Any, platform_id: str = "soroush") -> dict[str, Any]:
    """Compare legacy Soroush delivery rows with their platform-scoped shadow copies.

    This is a read-only pre-cutover gate. It never mutates either schema.
    """
    platform_id = _platform_id(platform_id)
    specifications = {
        "queue": (
            "message_queue", "platform_message_queue", "id", "platform_queue_id",
            ("update_id", "platform_chat_id:chat_id", "message_text", "queued_at",
             "attempts", "status", "retry_at", "last_error", "response_plan",
             "response_index", "lease_until", "locked_by", "history_user",
             "history_assistant", "clear_history", "feedback_action"),
        ),
        "outbox": (
            "delivery_outbox", "platform_delivery_outbox", "queue_id", "platform_queue_id",
            ("response_index", "platform_chat_id:chat_id", "message_text", "reply_markup",
             "status", "attempts", "created_at", "updated_at", "last_error"),
        ),
        "dead_letters": (
            "dead_letters", "platform_dead_letters", "id", "platform_dead_letter_id",
            ("original_platform_queue_id:original_queue_id", "update_id",
             "platform_chat_id:chat_id", "message_text", "response_plan",
             "response_index", "attempts", "last_error", "failed_at", "status",
             "requeued_at", "requeued_platform_queue_id:requeued_queue_id"),
        ),
    }
    report: dict[str, Any] = {"platform_id": platform_id, "ok": True, "tables": {}}
    for name, spec in specifications.items():
        legacy, shadow, legacy_key, shadow_key, columns = spec
        if name == "outbox":
            key_join = (
                f"CAST(l.{legacy_key} AS TEXT) = s.{shadow_key} "
                "AND l.response_index = s.response_index"
            )
            key_filter = "s.response_index IS NULL"
            reverse_join = (
                f"CAST(l.{legacy_key} AS TEXT) = s.{shadow_key} "
                "AND l.response_index = s.response_index"
            )
            reverse_filter = f"l.{legacy_key} IS NULL"
        else:
            key_join = f"CAST(l.{legacy_key} AS TEXT) = s.{shadow_key}"
            key_filter = f"s.{shadow_key} IS NULL"
            reverse_join = key_join
            reverse_filter = f"l.{legacy_key} IS NULL"

        missing = db.execute(f"""
            SELECT COUNT(*) AS n FROM {legacy} l
            LEFT JOIN {shadow} s ON s.platform_id = ? AND {key_join}
            WHERE {key_filter}
        """, (platform_id,)).fetchone()["n"]
        extra = db.execute(f"""
            SELECT COUNT(*) AS n FROM {shadow} s
            LEFT JOIN {legacy} l ON {reverse_join}
            WHERE s.platform_id = ? AND {reverse_filter}
        """, (platform_id,)).fetchone()["n"]
        differences = []
        for column in columns:
            if ":" in column:
                shadow_column, legacy_column = column.split(":", 1)
            else:
                shadow_column = legacy_column = column
            if column in ("update_id", "original_platform_queue_id:original_queue_id",
                          "requeued_platform_queue_id:requeued_queue_id"):
                left = f"CAST(l.{legacy_column} AS TEXT)"
                right = f"s.{shadow_column}"
            else:
                left = f"l.{legacy_column}"
                right = f"s.{shadow_column}"
            differences.append(f"{left} IS DISTINCT FROM {right}")
        mismatch = db.execute(f"""
            SELECT COUNT(*) AS n FROM {legacy} l
            JOIN {shadow} s ON s.platform_id = ? AND {key_join}
            WHERE {" OR ".join(differences)}
        """, (platform_id,)).fetchone()["n"]
        legacy_count = db.execute(f"SELECT COUNT(*) AS n FROM {legacy}").fetchone()["n"]
        shadow_count = db.execute(
            f"SELECT COUNT(*) AS n FROM {shadow} WHERE platform_id = ?",
            (platform_id,),
        ).fetchone()["n"]
        result = {
            "legacy_count": int(legacy_count),
            "shadow_count": int(shadow_count),
            "missing": int(missing),
            "extra": int(extra),
            "mismatched": int(mismatch),
        }
        report["tables"][name] = result
        if missing or extra or mismatch:
            report["ok"] = False
    return report



def audit_platform_state_storage(db: Any, platform_id: str = "soroush") -> dict[str, Any]:
    """Read-only full-state parity and conservative cutover preflight.

    Run inside a caller-managed, consistent read transaction. This function
    never repairs data, changes delivery state, or enables runtime cutover.
    """
    platform_id = _platform_id(platform_id)
    delivery = audit_platform_delivery_storage(db, platform_id)
    report: dict[str, Any] = {
        "platform_id": platform_id,
        "ok": True,
        "cutover_safe": False,
        "delivery": delivery,
        "state": {},
        "blockers": [],
    }

    cursor_rows = db.execute(
        "SELECT value FROM bot_state WHERE key = 'polling_offset'"
    ).fetchall()
    scoped_cursor = db.execute(
        "SELECT cursor FROM platform_polling_state WHERE platform_id = ?",
        (platform_id,),
    ).fetchall()
    legacy_cursor = cursor_rows[0]["value"] if cursor_rows else None
    shadow_cursor = scoped_cursor[0]["cursor"] if scoped_cursor else None
    cursor_ok = legacy_cursor == shadow_cursor
    report["state"]["cursor"] = {
        "legacy_present": bool(cursor_rows),
        "shadow_present": bool(scoped_cursor),
        "matches": cursor_ok,
    }

    processed = db.execute("""
        SELECT
            (SELECT COUNT(*) FROM processed_updates) AS legacy_count,
            (SELECT COUNT(*) FROM platform_processed_updates WHERE platform_id = ?) AS shadow_count,
            (SELECT COUNT(*) FROM processed_updates l
             LEFT JOIN platform_processed_updates s
               ON s.platform_id = ? AND s.update_id = CAST(l.update_id AS TEXT)
             WHERE s.update_id IS NULL) AS missing,
            (SELECT COUNT(*) FROM platform_processed_updates s
             LEFT JOIN processed_updates l ON CAST(l.update_id AS TEXT) = s.update_id
             WHERE s.platform_id = ? AND l.update_id IS NULL) AS extra
    """, (platform_id, platform_id, platform_id)).fetchone()
    processed_ok = int(processed["missing"]) == 0 and int(processed["extra"]) == 0
    report["state"]["processed_updates"] = {
        "legacy_count": int(processed["legacy_count"]),
        "shadow_count": int(processed["shadow_count"]),
        "missing": int(processed["missing"]),
        "extra": int(processed["extra"]),
        "matches": processed_ok,
    }

    history = db.execute("""
        SELECT
            (SELECT COUNT(*) FROM conversation_history) AS legacy_count,
            (SELECT COUNT(*) FROM platform_conversation_history WHERE platform_id = ?) AS shadow_count,
            (SELECT COUNT(*) FROM conversation_history l
             LEFT JOIN platform_conversation_history s
               ON s.platform_id = ? AND s.entry_id = 'legacy:' || CAST(l.id AS TEXT)
             WHERE s.entry_id IS NULL
                OR s.platform_chat_id IS DISTINCT FROM l.chat_id
                OR s.role IS DISTINCT FROM l.role
                OR s.content IS DISTINCT FROM l.content
                OR s.created_at IS DISTINCT FROM l.created_at) AS missing_or_mismatched,
            (SELECT COUNT(*) FROM platform_conversation_history s
             LEFT JOIN conversation_history l
               ON s.entry_id = 'legacy:' || CAST(l.id AS TEXT)
             WHERE s.platform_id = ? AND s.entry_id LIKE 'legacy:%' AND l.id IS NULL) AS extra
    """, (platform_id, platform_id, platform_id)).fetchone()
    history_ok = int(history["missing_or_mismatched"]) == 0 and int(history["extra"]) == 0
    report["state"]["conversation_history"] = {
        "legacy_count": int(history["legacy_count"]),
        "shadow_count": int(history["shadow_count"]),
        "missing_or_mismatched": int(history["missing_or_mismatched"]),
        "extra": int(history["extra"]),
        "matches": history_ok,
    }

    feedback = db.execute("""
        SELECT
            (SELECT COUNT(*) FROM feedback_pending) AS legacy_count,
            (SELECT COUNT(*) FROM platform_feedback_pending WHERE platform_id = ?) AS shadow_count,
            (SELECT COUNT(*) FROM feedback_pending l
             LEFT JOIN platform_feedback_pending s
               ON s.platform_id = ? AND s.platform_chat_id = l.chat_id
             WHERE s.platform_chat_id IS NULL) AS missing,
            (SELECT COUNT(*) FROM platform_feedback_pending s
             LEFT JOIN feedback_pending l ON l.chat_id = s.platform_chat_id
             WHERE s.platform_id = ? AND l.chat_id IS NULL) AS extra
    """, (platform_id, platform_id, platform_id)).fetchone()
    feedback_ok = int(feedback["missing"]) == 0 and int(feedback["extra"]) == 0
    report["state"]["feedback_pending"] = {
        "legacy_count": int(feedback["legacy_count"]),
        "shadow_count": int(feedback["shadow_count"]),
        "missing": int(feedback["missing"]),
        "extra": int(feedback["extra"]),
        "matches": feedback_ok,
    }

    active_queue = db.execute("""
        SELECT COUNT(*) AS n FROM message_queue
        WHERE status IN ('pending', 'processing')
    """).fetchone()["n"]
    ambiguous_outbox = db.execute("""
        SELECT COUNT(*) AS n FROM delivery_outbox
        WHERE status IN ('sending', 'uncertain')
    """).fetchone()["n"]
    open_dead_letters = db.execute("""
        SELECT COUNT(*) AS n FROM dead_letters WHERE status = 'open'
    """).fetchone()["n"]
    report["state"]["runtime_quiescence"] = {
        "active_queue_rows": int(active_queue),
        "ambiguous_outbox_rows": int(ambiguous_outbox),
        "open_dead_letters": int(open_dead_letters),
    }

    if not delivery["ok"]:
        report["blockers"].append("delivery_shadow_mismatch")
    if not cursor_ok:
        report["blockers"].append("polling_cursor_mismatch")
    if not processed_ok:
        report["blockers"].append("processed_updates_mismatch")
    if not history_ok:
        report["blockers"].append("conversation_history_mismatch")
    if not feedback_ok:
        report["blockers"].append("feedback_pending_mismatch")
    if int(active_queue):
        report["blockers"].append("queue_not_drained")
    if int(ambiguous_outbox):
        report["blockers"].append("ambiguous_delivery_requires_manual_reconciliation")
    if int(open_dead_letters):
        report["blockers"].append("open_dead_letters_require_review")

    report["ok"] = not any(
        item.endswith("_mismatch") for item in report["blockers"]
    )
    report["cutover_safe"] = report["ok"] and not report["blockers"]
    return report



@contextmanager
def platform_transaction(db: Any) -> Iterator[Any]:
    """Run platform-state writes atomically on a caller-owned connection.

    Used by the request quota and platform-state mutations. Nested transactions
    are rejected rather than silently committing or rolling back a transaction
    owned elsewhere.
    """
    if _has_open_transaction(db):
        raise RuntimeError("platform_transaction does not support nested transactions")
    db.execute("BEGIN")
    try:
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
