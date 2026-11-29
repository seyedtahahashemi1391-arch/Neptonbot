"""Provider adapter boundary for NeptonBot.

This module is deliberately independent from bot.py and external SDKs. Adapters
translate provider-specific payloads into a small, stable core contract.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping, Protocol, Sequence


class AdapterError(RuntimeError):
    """A provider adapter could not complete an operation."""


@dataclass(frozen=True)
class AdapterCapabilities:
    supports_polling: bool = True
    supports_commands: bool = False
    supports_reply_markup: bool = False
    supports_message_editing: bool = False


@dataclass(frozen=True)
class NormalizedMessage:
    platform: str
    update_id: int | str | None
    chat_id: str
    text: str


@dataclass(frozen=True)
class UpdateBatch:
    messages: tuple[NormalizedMessage, ...]
    next_offset: int | None


class PlatformAdapter(Protocol):
    """Minimal contract consumed by the Nepton shared core."""

    platform_id: str
    capabilities: AdapterCapabilities

    def fetch_raw_updates(self, offset: int | None = None) -> Any: ...
    def fetch_updates(self, offset: int | None = None) -> UpdateBatch: ...
    def send_message(self, chat_id: str, text: str, reply_markup: Any = None) -> bool: ...
    def register_commands(self, commands: Sequence[Mapping[str, str]]) -> bool: ...


class SoroushPlusAdapter:
    """Soroush Plus Bot API adapter using an injected transport function.

    The transport signature matches Nepton's existing soroush_request(method,
    payload) helper. Keeping it injected avoids importing bot.py and prevents
    circular dependencies while allowing incremental migration.
    """

    platform_id = "soroush"
    capabilities = AdapterCapabilities(
        supports_polling=True,
        supports_commands=True,
        supports_reply_markup=True,
        supports_message_editing=False,
    )

    def __init__(
        self,
        request: Callable[[str, Mapping[str, Any]], Any],
        is_success: Callable[[Any], bool],
    ) -> None:
        if not callable(request) or not callable(is_success):
            raise TypeError("request and is_success must be callable")
        self._request = request
        self._is_success = is_success

    @staticmethod
    def _updates_from_response(data: Any) -> list[dict[str, Any]]:
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        if not isinstance(data, dict) or data.get("ok") is False or data.get("success") is False:
            raise AdapterError("Soroush returned an invalid getUpdates response")
        for key in ("result", "updates", "data"):
            value = data.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
            if isinstance(value, dict):
                for nested_key in ("updates", "messages", "result"):
                    nested = value.get(nested_key)
                    if isinstance(nested, list):
                        return [item for item in nested if isinstance(item, dict)]
        raise AdapterError("Soroush getUpdates response has no update container")

    @staticmethod
    def _identifier(value: Any) -> int | str | None:
        if isinstance(value, bool) or value is None:
            return None
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.strip():
            candidate = value.strip()
            return int(candidate) if candidate.isdigit() else candidate
        return None

    @classmethod
    def _update_id(cls, update: Mapping[str, Any]) -> int | str | None:
        for key in ("update_id", "updateId", "id"):
            value = cls._identifier(update.get(key))
            if value is not None:
                return value
        return None

    @classmethod
    def normalize_update(cls, update: Mapping[str, Any]) -> NormalizedMessage | None:
        message: Any = (
            update.get("message")
            or update.get("edited_message")
            or update.get("new_message")
            or update.get("channel_post")
            or update
        )
        if not isinstance(message, dict):
            return None

        text = message.get("text")
        if text is None:
            text = message.get("body", message.get("message_text"))
        if text is None:
            return None

        chat = message.get("chat")
        chat_id = chat.get("id") if isinstance(chat, dict) else None
        if chat_id is None:
            chat_id = message.get("chat_id")
        if chat_id is None:
            return None

        return NormalizedMessage(
            platform=cls.platform_id,
            update_id=cls._update_id(update),
            chat_id=str(chat_id),
            text=text if isinstance(text, str) else str(text),
        )

    def fetch_raw_updates(self, offset: int | None = None) -> Any:
        """Return the provider envelope unchanged for legacy-safe core parsing."""
        payload = {"offset": offset} if offset is not None else {}
        return self._request("getUpdates", payload)

    def fetch_updates(self, offset: int | None = None) -> UpdateBatch:
        data = self.fetch_raw_updates(offset)
        updates = self._updates_from_response(data)
        normalized = tuple(
            message
            for update in updates
            if (message := self.normalize_update(update)) is not None
        )
        numeric_ids = [
            message.update_id
            for message in normalized
            if isinstance(message.update_id, int) and not isinstance(message.update_id, bool)
        ]
        all_ids = [
            self._update_id(update)
            for update in updates
        ]
        numeric_ids.extend(
            value for value in all_ids
            if isinstance(value, int) and not isinstance(value, bool)
        )
        next_offset = max(numeric_ids) + 1 if numeric_ids else None
        return UpdateBatch(messages=normalized, next_offset=next_offset)

    def send_message(self, chat_id: str, text: str, reply_markup: Any = None) -> bool:
        if not isinstance(text, str) or not text:
            raise ValueError("Refusing to send an empty message")
        payload: dict[str, Any] = {"chat_id": str(chat_id), "text": text}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        result = self._request("sendMessage", payload)
        return bool(self._is_success(result))

    def register_commands(self, commands: Sequence[Mapping[str, str]]) -> bool:
        result = self._request("setMyCommands", {"commands": list(commands)})
        return bool(self._is_success(result))
