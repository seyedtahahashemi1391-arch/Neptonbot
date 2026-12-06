"""Platform-scoped queue worker used by the supervised opt-in runtime.

It provides the durable claim -> plan -> outbox -> receipt lifecycle while
keeping provider delivery behind the adapter contract. Production activation
remains gated by NEPTON_MULTI_PLATFORM_ENABLED and provider credentials.
"""
from __future__ import annotations

import json
import math
import time
from typing import Any, Callable, Mapping

from platform_adapters import PlatformAdapter
from platform_storage import PLATFORM_WORKER_LEASE_SECONDS
from runtime_storage import PlatformInboxStorage, PlatformRuntimeContext


class PlatformWorkerError(RuntimeError):
    """Raised when a platform worker cannot safely advance its queue item."""


def is_allowed_private_recipient(
    recipient: Any,
    originating_chat_id: str,
    admin_chat_id: str | None,
) -> bool:
    if isinstance(recipient, bool) or not isinstance(recipient, (str, int)):
        return False
    allowed = {str(originating_chat_id)}
    if admin_chat_id is not None and str(admin_chat_id):
        allowed.add(str(admin_chat_id))
    return bool(str(recipient)) and str(recipient) in allowed


def validate_private_response_plan(
    plan: Any,
    originating_chat_id: str,
    admin_chat_id: str | None,
) -> bool:
    """Allow replies only to the source private chat or this platform's admin.

    The admin identity is loaded from platform-scoped storage, so a feedback
    notification can reach the correct provider admin without permitting
    arbitrary cross-chat delivery.
    """
    if isinstance(plan, (str, bytes)) or not isinstance(plan, (list, tuple)):
        return False
    for part in plan:
        if not isinstance(part, Mapping):
            return False
        recipient = part.get("chat_id")
        if not is_allowed_private_recipient(recipient, originating_chat_id, admin_chat_id):
            return False
        if not isinstance(part.get("text"), str) or not part.get("text"):
            return False
    return True


class PlatformWorker:
    def __init__(
        self,
        *,
        context: PlatformRuntimeContext,
        adapter: PlatformAdapter,
        storage: PlatformInboxStorage,
        worker_id: str,
        plan_builder: Callable[[Mapping[str, Any], list[Mapping[str, Any]]], Mapping[str, Any]],
        clock: Callable[[], float] = time.time,
        retry_delay: float = 30.0,
    ) -> None:
        if not isinstance(context, PlatformRuntimeContext):
            raise TypeError("context must be a PlatformRuntimeContext")
        if getattr(adapter, "platform_id", None) != context.platform_id:
            raise ValueError("adapter platform_id does not match worker context")
        if not isinstance(worker_id, str) or not worker_id or len(worker_id) > 256:
            raise ValueError("worker_id must contain 1..256 characters")
        if not callable(plan_builder):
            raise TypeError("plan_builder must be callable")
        if (
            isinstance(retry_delay, bool)
            or not isinstance(retry_delay, (int, float))
            or not math.isfinite(float(retry_delay))
            or float(retry_delay) <= 0
        ):
            raise ValueError("retry_delay must be a positive finite number")
        self.context = context
        self.adapter = adapter
        self.storage = storage
        self.worker_id = worker_id
        self.plan_builder = plan_builder
        self.clock = clock
        self.retry_delay = float(retry_delay)

    def _finish_cancelled(self, queue_id: str) -> bool:
        if not self.storage.is_cancel_requested(self.context, queue_id):
            return False
        cancelled = self.storage.cancel_item(
            self.context, queue_id, self.worker_id
        )
        if cancelled:
            # A persisted response plan needs the normal atomic completion path
            # to remove its queue claim and cancellation marker without history.
            self.storage.complete_item(
                self.context, queue_id, self.worker_id
            )
        return cancelled

    def process_once(self) -> str:
        """Process at most one queue item; return idle/sent/retry/uncertain."""
        now = float(self.clock())
        item = self.storage.claim_next(self.context, self.worker_id, now)
        if item is None:
            return "idle"
        queue_id = str(item["platform_queue_id"])
        chat_id = str(item["platform_chat_id"])

        if item.get("response_plan") is None:
            history = list(self.storage.get_history(self.context, chat_id, 40))
            try:
                result = self.plan_builder(item, history)
            except Exception as exc:
                if self._finish_cancelled(queue_id):
                    return "cancelled"
                self.storage.retry_item(
                    self.context, queue_id, self.worker_id,
                    float(self.clock()) + self.retry_delay,
                    f"response planner failed: {type(exc).__name__}",
                )
                return "retry"
            if self._finish_cancelled(queue_id):
                return "cancelled"
            plan = result.get("response_plan") if isinstance(result, Mapping) else None
            admin_chat_id = self.storage.get_admin_chat_id(self.context)
            invalid_plan = (
                not isinstance(result, Mapping)
                or not validate_private_response_plan(plan, chat_id, admin_chat_id)
            )
            if invalid_plan:
                self.storage.move_to_dead_letter(
                    self.context, queue_id, self.worker_id,
                    "invalid response plan or recipient outside originating private chat",
                )
                return "blocked"
            lease_until = float(self.clock()) + PLATFORM_WORKER_LEASE_SECONDS
            saved = self.storage.persist_response_plan(
                self.context,
                queue_id,
                self.worker_id,
                plan,
                lease_until,
                history_user=result.get("history_user"),
                history_assistant=result.get("history_assistant"),
                clear_history=result.get("clear_history", False),
                feedback_action=result.get("feedback_action"),
            )
            if not saved:
                if self._finish_cancelled(queue_id):
                    return "cancelled"
                raise PlatformWorkerError("claim lost before response plan was persisted")
            response_plan = list(plan)
            response_index = 0
        else:
            try:
                response_plan = json.loads(item["response_plan"])
            except (TypeError, ValueError) as exc:
                raise PlatformWorkerError("stored response plan is invalid") from exc
            if not isinstance(response_plan, list):
                self.storage.move_to_dead_letter(
                    self.context, queue_id, self.worker_id,
                    "stored response plan is not a list",
                )
                return "blocked"
            admin_chat_id = self.storage.get_admin_chat_id(self.context)
            if not validate_private_response_plan(
                response_plan, chat_id, admin_chat_id
            ):
                self.storage.move_to_dead_letter(
                    self.context, queue_id, self.worker_id,
                    "stored response plan targets a different chat",
                )
                return "blocked"
            response_index = int(item.get("response_index") or 0)

        while response_index < len(response_plan):
            if self._finish_cancelled(queue_id):
                return "cancelled"
            lease_until = float(self.clock()) + PLATFORM_WORKER_LEASE_SECONDS
            if not self.storage.renew_claim(
                self.context, queue_id, self.worker_id, lease_until
            ):
                raise PlatformWorkerError("claim lease was lost before delivery")
            receipt = self.storage.get_delivery(
                self.context, queue_id, response_index
            )
            if receipt is None:
                raise PlatformWorkerError("response plan has no matching outbox receipt")
            if not is_allowed_private_recipient(
                receipt.get("platform_chat_id"), chat_id, admin_chat_id
            ):
                self.storage.move_to_dead_letter(
                    self.context, queue_id, self.worker_id,
                    "outbox recipient is neither the originating chat nor this platform's admin",
                )
                return "blocked"
            status = receipt.get("status")
            if status == "sent":
                if not self.storage.advance_response(
                    self.context, queue_id, self.worker_id, response_index
                ):
                    raise PlatformWorkerError("could not advance past sent receipt")
                response_index += 1
                continue
            if status == "uncertain":
                self.storage.move_to_dead_letter(
                    self.context, queue_id, self.worker_id,
                    "delivery outcome uncertain; manual reconciliation required",
                )
                return "uncertain"
            if status != "pending":
                raise PlatformWorkerError(
                    f"outbox receipt is not deliverable (status={status!r})"
                )
            if not self.storage.transition_delivery(
                self.context, queue_id, response_index, "pending", "sending"
            ):
                if self._finish_cancelled(queue_id):
                    return "cancelled"
                raise PlatformWorkerError("outbox receipt claim was lost")

            try:
                delivered = self.adapter.send_message(
                    str(receipt["platform_chat_id"]),
                    str(receipt["message_text"]),
                    json.loads(receipt["reply_markup"])
                    if receipt.get("reply_markup") else None,
                )
            except Exception as exc:
                self.storage.transition_delivery(
                    self.context, queue_id, response_index,
                    "sending", "uncertain", type(exc).__name__,
                )
                self.storage.move_to_dead_letter(
                    self.context, queue_id, self.worker_id,
                    "provider call raised; delivery outcome is ambiguous",
                )
                return "uncertain"

            if delivered is not True:
                self.storage.transition_delivery(
                    self.context, queue_id, response_index,
                    "sending", "pending", "provider explicitly rejected delivery",
                )
                # A retry is safe only when no earlier part has been delivered.
                # Otherwise leave the claimed item to expire; the next worker
                # resumes at response_index and will not replay sent parts.
                any_sent = any(
                    self.storage.get_delivery(self.context, queue_id, index).get("status") == "sent"
                    for index in range(response_index)
                )
                if not any_sent:
                    self.storage.retry_item(
                        self.context, queue_id, self.worker_id,
                        float(self.clock()) + self.retry_delay,
                        "provider explicitly rejected delivery",
                    )
                return "retry"

            if not self.storage.transition_delivery(
                self.context, queue_id, response_index, "sending", "sent"
            ):
                # Provider accepted the message but receipt persistence failed:
                # never retry automatically; quarantine the ambiguous outcome.
                self.storage.move_to_dead_letter(
                    self.context, queue_id, self.worker_id,
                    "provider accepted delivery but sent receipt could not be committed",
                )
                return "uncertain"
            if not self.storage.advance_response(
                self.context, queue_id, self.worker_id, response_index
            ):
                raise PlatformWorkerError("could not advance after sent receipt")
            response_index += 1

        if not self.storage.complete_item(self.context, queue_id, self.worker_id):
            raise PlatformWorkerError("could not atomically complete delivered item")
        return "sent"
