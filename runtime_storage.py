"""Provider-neutral storage contract and adapter for the opt-in platform runtime.

The protocol defines the provider-independent boundary. PlatformInboxStorage
implements it through platform_storage's SQLite/PostgreSQL primitives and is
used only by the explicitly enabled Telegram and Rubika workers. The
legacy Soroush queue/outbox remains on its existing runtime path.
"""
from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass
from typing import Any, Mapping, Protocol, Sequence, runtime_checkable

_PLATFORM_ID = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


@dataclass(frozen=True, slots=True)
class PlatformRuntimeContext:
    """Explicit identity carried from a provider adapter into shared storage."""

    platform_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.platform_id, str) or not _PLATFORM_ID.fullmatch(self.platform_id):
            raise ValueError("platform_id must be a normalized platform identifier")


@runtime_checkable
class PlatformRuntimeStorage(Protocol):
    """Atomic persistence operations required by the shared message runtime.

    Implementations must scope every operation by context.platform_id.
    Methods that change multiple durable records must be atomic. Implementors
    must preserve opaque provider cursors and must never turn an ambiguous
    delivery into a retryable pending delivery.
    """

    def persist_inbox_batch(
        self,
        context: PlatformRuntimeContext,
        updates: Sequence[Mapping[str, Any]],
        next_cursor: str | None,
    ) -> bool:
        """Atomically deduplicate/store updates and advance the platform cursor."""
        ...

    def claim_next(
        self, context: PlatformRuntimeContext, worker_id: str, now: float
    ) -> Mapping[str, Any] | None:
        """Atomically claim the next eligible item while preserving chat order."""
        ...

    def renew_claim(
        self, context: PlatformRuntimeContext, queue_id: str, worker_id: str,
        lease_until: float,
    ) -> bool:
        ...

    def persist_response_plan(
        self,
        context: PlatformRuntimeContext,
        queue_id: str,
        worker_id: str,
        response_plan: Sequence[Mapping[str, Any]],
        lease_until: float,
        history_user: str | None = None,
        history_assistant: str | None = None,
        clear_history: bool = False,
        feedback_action: str | None = None,
    ) -> bool:
        """Persist the claimed response plan and all outbox parts atomically."""
        ...

    def get_delivery(
        self, context: PlatformRuntimeContext, queue_id: str, response_index: int
    ) -> Mapping[str, Any] | None:
        ...

    def transition_delivery(
        self,
        context: PlatformRuntimeContext,
        queue_id: str,
        response_index: int,
        expected_status: str,
        new_status: str,
        reason: str | None = None,
    ) -> bool:
        """Use compare-and-set transitions; uncertain must never return to pending."""
        ...

    def advance_response(
        self, context: PlatformRuntimeContext, queue_id: str, worker_id: str,
        response_index: int,
    ) -> bool:
        """Advance only after the current outbox receipt is durably sent."""
        ...

    def complete_item(
        self, context: PlatformRuntimeContext, queue_id: str, worker_id: str
    ) -> bool:
        """Commit history/feedback effects and queue removal atomically."""
        ...

    def retry_item(
        self,
        context: PlatformRuntimeContext,
        queue_id: str,
        worker_id: str,
        retry_at: float,
        reason: str,
    ) -> bool:
        ...

    def move_to_dead_letter(
        self,
        context: PlatformRuntimeContext,
        queue_id: str,
        worker_id: str,
        reason: str,
    ) -> Mapping[str, Any] | None:
        ...


    def get_history(
        self, context: PlatformRuntimeContext, chat_id: str, limit: int
    ) -> Sequence[Mapping[str, Any]]:
        ...

    def consume_request_limit(
        self, context: PlatformRuntimeContext, chat_id: str,
        queue_id: str, now: float, max_requests: int, window_seconds: float,
    ) -> str:
        ...

    def set_feedback_pending(
        self, context: PlatformRuntimeContext, chat_id: str, pending: bool
    ) -> None:
        ...


    def get_admin_chat_id(
        self, context: PlatformRuntimeContext
    ) -> str | None:
        ...

    def is_cancel_requested(
        self, context: PlatformRuntimeContext, queue_id: str
    ) -> bool:
        ...

    def cancel_item(
        self, context: PlatformRuntimeContext, queue_id: str, worker_id: str
    ) -> bool:
        ...

    def set_admin_chat_id(
        self, context: PlatformRuntimeContext, chat_id: str | int | None
    ) -> bool:
        ...


class PlatformInboxStorage:
    """Concrete provider-neutral adapter used by the opt-in platform workers.

    The caller must hold the exclusive polling lease for inbox writes and the
    current worker claim for queue lifecycle operations. This adapter does not
    replace the legacy Soroush queue/outbox path.
    """

    def __init__(self, db: Any) -> None:
        self._db = db

    def persist_inbox_batch(
        self,
        context: PlatformRuntimeContext,
        updates: Sequence[Mapping[str, Any]],
        next_cursor: str | None,
    ) -> bool:
        from platform_storage import persist_platform_inbox_batch

        if not isinstance(context, PlatformRuntimeContext):
            raise TypeError("context must be a PlatformRuntimeContext")
        if isinstance(updates, (str, bytes)) or not isinstance(updates, Sequence):
            raise ValueError("updates must be a sequence of mappings")

        normalized: list[tuple[Any, ...]] = []
        for item in updates:
            if not isinstance(item, Mapping):
                raise ValueError("each update must be a mapping")
            update_id = item.get("update_id")
            processed_at = item.get("processed_at")
            if isinstance(update_id, bool) or not isinstance(update_id, (str, int)):
                raise ValueError("update_id must be a string or integer")
            if not update_id and update_id != 0:
                raise ValueError("update_id cannot be empty")
            if isinstance(processed_at, bool) or not isinstance(processed_at, (int, float)):
                raise ValueError("processed_at must be numeric")
            if not math.isfinite(float(processed_at)):
                raise ValueError("processed_at must be finite")
            chat_id = item.get("chat_id")
            message_text = item.get("message_text")
            if (chat_id is None) != (message_text is None):
                raise ValueError("chat_id and message_text must be provided together")
            if chat_id is None:
                normalized.append((update_id, float(processed_at)))
            else:
                if isinstance(chat_id, bool) or not isinstance(chat_id, (str, int)) or not str(chat_id):
                    raise ValueError("chat_id must be a non-empty string or integer")
                if not isinstance(message_text, str):
                    raise ValueError("message_text must be a string")
                normalized.append((update_id, float(processed_at), str(chat_id), message_text))

        persist_platform_inbox_batch(
            self._db,
            context.platform_id,
            normalized,
            next_cursor,
            time.time(),
        )
        return True


    def advance_response(
        self, context: PlatformRuntimeContext, queue_id: str, worker_id: str,
        response_index: int,
    ) -> bool:
        from platform_storage import advance_platform_response

        if not isinstance(context, PlatformRuntimeContext):
            raise TypeError("context must be a PlatformRuntimeContext")
        return advance_platform_response(
            self._db, context.platform_id, queue_id, worker_id, response_index
        )

    def complete_item(
        self, context: PlatformRuntimeContext, queue_id: str, worker_id: str
    ) -> bool:
        from platform_storage import complete_platform_item

        if not isinstance(context, PlatformRuntimeContext):
            raise TypeError("context must be a PlatformRuntimeContext")
        return complete_platform_item(self._db, context.platform_id, queue_id, worker_id)

    def retry_item(
        self, context: PlatformRuntimeContext, queue_id: str, worker_id: str,
        retry_at: float, reason: str,
    ) -> bool:
        from platform_storage import retry_platform_item

        if not isinstance(context, PlatformRuntimeContext):
            raise TypeError("context must be a PlatformRuntimeContext")
        return retry_platform_item(
            self._db, context.platform_id, queue_id, worker_id, retry_at, reason
        )

    def move_to_dead_letter(
        self, context: PlatformRuntimeContext, queue_id: str, worker_id: str,
        reason: str,
    ) -> Mapping[str, Any] | None:
        from platform_storage import dead_letter_platform_item

        if not isinstance(context, PlatformRuntimeContext):
            raise TypeError("context must be a PlatformRuntimeContext")
        return dead_letter_platform_item(
            self._db, context.platform_id, queue_id, worker_id, reason
        )


    def get_history(
        self, context: PlatformRuntimeContext, chat_id: str, limit: int
    ) -> Sequence[Mapping[str, Any]]:
        from platform_storage import get_platform_history

        if not isinstance(context, PlatformRuntimeContext):
            raise TypeError("context must be a PlatformRuntimeContext")
        return get_platform_history(self._db, context.platform_id, chat_id, limit)

    def consume_request_limit(
        self, context: PlatformRuntimeContext, chat_id: str,
        queue_id: str, now: float, max_requests: int, window_seconds: float,
    ) -> str:
        from platform_storage import consume_platform_request_limit

        if not isinstance(context, PlatformRuntimeContext):
            raise TypeError("context must be a PlatformRuntimeContext")
        return consume_platform_request_limit(
            self._db, context.platform_id, chat_id, queue_id,
            now, max_requests, window_seconds,
        )

    def set_feedback_pending(
        self, context: PlatformRuntimeContext, chat_id: str, pending: bool
    ) -> None:
        from platform_storage import set_platform_feedback_pending

        if not isinstance(context, PlatformRuntimeContext):
            raise TypeError("context must be a PlatformRuntimeContext")
        if not isinstance(pending, bool):
            raise ValueError("pending must be a boolean")
        set_platform_feedback_pending(
            self._db, context.platform_id, chat_id, pending
        )

    def is_feedback_pending(
        self, context: PlatformRuntimeContext, chat_id: str
    ) -> bool:
        from platform_storage import is_platform_feedback_pending

        if not isinstance(context, PlatformRuntimeContext):
            raise TypeError("context must be a PlatformRuntimeContext")
        return is_platform_feedback_pending(
            self._db, context.platform_id, chat_id
        )


    def get_delivery(
        self, context: PlatformRuntimeContext, queue_id: str, response_index: int
    ) -> Mapping[str, Any] | None:
        from platform_storage import get_platform_delivery

        if not isinstance(context, PlatformRuntimeContext):
            raise TypeError("context must be a PlatformRuntimeContext")
        if isinstance(response_index, bool) or not isinstance(response_index, int) or response_index < 0:
            raise ValueError("response_index must be a non-negative integer")
        return get_platform_delivery(
            self._db, context.platform_id, queue_id, response_index
        )

    def transition_delivery(
        self,
        context: PlatformRuntimeContext,
        queue_id: str,
        response_index: int,
        expected_status: str,
        new_status: str,
        reason: str | None = None,
    ) -> bool:
        from platform_storage import transition_platform_delivery

        if not isinstance(context, PlatformRuntimeContext):
            raise TypeError("context must be a PlatformRuntimeContext")
        if isinstance(response_index, bool) or not isinstance(response_index, int) or response_index < 0:
            raise ValueError("response_index must be a non-negative integer")
        if reason is not None and not isinstance(reason, str):
            raise ValueError("reason must be a string or None")
        return transition_platform_delivery(
            self._db, context.platform_id, queue_id, response_index,
            expected_status, new_status, reason,
        )


    def persist_response_plan(
        self,
        context: PlatformRuntimeContext,
        queue_id: str,
        worker_id: str,
        response_plan: Sequence[Mapping[str, Any]],
        lease_until: float,
        history_user: str | None = None,
        history_assistant: str | None = None,
        clear_history: bool = False,
        feedback_action: str | None = None,
    ) -> bool:
        from platform_storage import persist_platform_response_plan

        if not isinstance(context, PlatformRuntimeContext):
            raise TypeError("context must be a PlatformRuntimeContext")
        return persist_platform_response_plan(
            self._db, context.platform_id, queue_id, worker_id,
            response_plan, lease_until, history_user, history_assistant,
            clear_history, feedback_action,
        )


    def renew_claim(
        self,
        context: PlatformRuntimeContext,
        queue_id: str,
        worker_id: str,
        lease_until: float,
    ) -> bool:
        from platform_storage import renew_platform_claim

        if not isinstance(context, PlatformRuntimeContext):
            raise TypeError("context must be a PlatformRuntimeContext")
        return renew_platform_claim(
            self._db, context.platform_id, queue_id, worker_id, lease_until
        )


    def get_admin_chat_id(
        self, context: PlatformRuntimeContext
    ) -> str | None:
        from platform_storage import get_platform_admin_chat_id

        if not isinstance(context, PlatformRuntimeContext):
            raise TypeError("context must be a PlatformRuntimeContext")
        return get_platform_admin_chat_id(self._db, context.platform_id)

    def is_cancel_requested(
        self, context: PlatformRuntimeContext, queue_id: str
    ) -> bool:
        from platform_storage import is_platform_cancel_requested

        if not isinstance(context, PlatformRuntimeContext):
            raise TypeError("context must be a PlatformRuntimeContext")
        return is_platform_cancel_requested(self._db, context.platform_id, queue_id)

    def cancel_item(
        self, context: PlatformRuntimeContext, queue_id: str, worker_id: str
    ) -> bool:
        from platform_storage import cancel_platform_item

        if not isinstance(context, PlatformRuntimeContext):
            raise TypeError("context must be a PlatformRuntimeContext")
        return cancel_platform_item(
            self._db, context.platform_id, queue_id, worker_id
        )

    def set_admin_chat_id(
        self, context: PlatformRuntimeContext, chat_id: str | int | None
    ) -> bool:
        from platform_storage import set_platform_admin_chat_id

        if not isinstance(context, PlatformRuntimeContext):
            raise TypeError("context must be a PlatformRuntimeContext")
        return set_platform_admin_chat_id(self._db, context.platform_id, chat_id)


    def claim_next(
        self,
        context: PlatformRuntimeContext,
        worker_id: str,
        now: float,
    ) -> Mapping[str, Any] | None:
        from platform_storage import claim_platform_next

        if not isinstance(context, PlatformRuntimeContext):
            raise TypeError("context must be a PlatformRuntimeContext")
        return claim_platform_next(
            self._db, context.platform_id, worker_id, now
        )
