"""Provider-neutral contract for the future platform-scoped runtime storage.

This module defines the boundary only. It deliberately contains no database
implementation and is not imported by the production bot until the contract
has concrete SQLite/PostgreSQL implementations and integration coverage.
"""
from __future__ import annotations

import re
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
        history_user: str | None = None,
        history_assistant: str | None = None,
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

    def set_feedback_pending(
        self, context: PlatformRuntimeContext, chat_id: str, pending: bool
    ) -> None:
        ...
