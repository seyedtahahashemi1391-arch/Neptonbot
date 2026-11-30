"""Opt-in platform-scoped polling primitive.

This module is intentionally not imported by bot.py and starts no threads.
It provides a single polling transaction that can be used after a platform's
worker and delivery lifecycle have been integrated and reviewed.
"""
from __future__ import annotations

import time
from contextlib import AbstractContextManager
from typing import Any, Callable

from platform_storage import (
    acquire_platform_runtime_lease,
    renew_platform_runtime_lease,
)
from runtime_storage import PlatformInboxStorage, PlatformRuntimeContext


class PlatformPollingError(RuntimeError):
    """A platform poll could not be safely persisted."""


class PlatformPoller:
    def __init__(
        self,
        *,
        platform_id: str,
        adapter: Any,
        db_factory: Callable[[], AbstractContextManager[Any]],
        owner_id: str,
        lease_seconds: float = 180.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.context = PlatformRuntimeContext(platform_id)
        if not callable(getattr(adapter, "fetch_updates", None)):
            raise TypeError("adapter must provide fetch_updates")
        if not callable(db_factory):
            raise TypeError("db_factory must be callable")
        if not isinstance(owner_id, str) or not owner_id or len(owner_id) > 256:
            raise ValueError("owner_id must contain 1..256 characters")
        self.adapter = adapter
        self.db_factory = db_factory
        self.owner_id = owner_id
        self.lease_seconds = lease_seconds
        self.clock = clock

    def _provider_offset(self, stored_cursor: str | None) -> str | int | None:
        if stored_cursor is None:
            return None
        if self.context.platform_id in {"telegram", "bale"}:
            try:
                offset = int(stored_cursor)
            except (TypeError, ValueError) as exc:
                raise PlatformPollingError("Numeric provider cursor is invalid") from exc
            if offset < 0:
                raise PlatformPollingError("Numeric provider cursor is invalid")
            return offset
        return stored_cursor

    def release(self) -> bool:
        """Release this poller's lease during a controlled shutdown."""
        from platform_storage import release_platform_runtime_lease

        with self.db_factory() as db:
            return release_platform_runtime_lease(
                db, self.context.platform_id, self.owner_id, float(self.clock())
            )

    def poll_once(self) -> int:
        """Fetch one batch and atomically persist inbox rows plus its cursor."""
        with self.db_factory() as db:
            now = float(self.clock())
            if not acquire_platform_runtime_lease(
                db, self.context.platform_id, self.owner_id, now, self.lease_seconds
            ):
                return 0
            from platform_storage import get_platform_cursor

            stored_cursor = get_platform_cursor(db, self.context.platform_id)

        batch = self.adapter.fetch_updates(self._provider_offset(stored_cursor))
        messages = getattr(batch, "messages", None)
        next_cursor = getattr(batch, "next_offset", None)
        if not isinstance(messages, (tuple, list)):
            raise PlatformPollingError("Adapter returned an invalid message batch")
        if next_cursor is not None:
            if isinstance(next_cursor, bool) or not isinstance(next_cursor, (str, int)):
                raise PlatformPollingError("Adapter returned an invalid cursor")
            next_cursor = str(next_cursor)
            if not next_cursor:
                raise PlatformPollingError("Adapter returned an empty cursor")

        now = float(self.clock())
        with self.db_factory() as db:
            if not renew_platform_runtime_lease(
                db, self.context.platform_id, self.owner_id, now, self.lease_seconds
            ):
                raise PlatformPollingError("Polling lease was lost before inbox commit")
            storage = PlatformInboxStorage(db)
            updates = []
            for message in messages:
                if getattr(message, "platform", None) != self.context.platform_id:
                    raise PlatformPollingError("Adapter returned a cross-platform message")
                update_id = getattr(message, "update_id", None)
                chat_id = getattr(message, "chat_id", None)
                text = getattr(message, "text", None)
                if update_id is None:
                    raise PlatformPollingError("Message update has no deduplication identifier")
                updates.append({
                    "update_id": update_id,
                    "processed_at": now,
                    "chat_id": chat_id,
                    "message_text": text,
                })
            storage.persist_inbox_batch(self.context, updates, next_cursor)
        return len(updates)
