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
    next_offset: int | str | None


class PlatformAdapter(Protocol):
    """Minimal contract consumed by the Nepton shared core."""

    platform_id: str
    capabilities: AdapterCapabilities

    def fetch_raw_updates(self, offset: int | str | None = None) -> Any: ...
    def fetch_updates(self, offset: int | str | None = None) -> UpdateBatch: ...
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
        if update.get("channel_post") is not None:
            return None
        message: Any = (
            update.get("message")
            or update.get("edited_message")
            or update.get("new_message")
            or update
        )
        if not isinstance(message, dict):
            return None
        chat_meta = message.get("chat")
        if isinstance(chat_meta, Mapping):
            chat_type = chat_meta.get("type")
            # A missing type may use the explicit legacy fallback, but an
            # explicit group/channel type must never be overridden by it.
            if chat_type is None:
                chat_type = message.get("chat_type")
        else:
            chat_type = message.get("chat_type")
        if not isinstance(chat_type, str) or chat_type.strip().lower() != "private":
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



def platform_scoped_key(platform_id: str, raw_key: str) -> str:
    """Build an unambiguous platform-scoped key for chats, cursors, or dedupe IDs."""
    if not isinstance(platform_id, str) or not platform_id.strip():
        raise ValueError("platform_id must be a non-empty string")
    if not isinstance(raw_key, str) or not raw_key:
        raise ValueError("raw_key must be a non-empty string")
    platform = platform_id.strip().lower()
    return f"{len(platform)}:{platform}:{raw_key}"


def validate_adapter(adapter: Any) -> None:
    """Fail fast when an adapter does not satisfy the shared runtime contract."""
    platform_id = getattr(adapter, "platform_id", None)
    capabilities = getattr(adapter, "capabilities", None)
    if not isinstance(platform_id, str) or not platform_id.strip():
        raise AdapterError("Adapter platform_id must be a non-empty string")
    if not isinstance(capabilities, AdapterCapabilities):
        raise AdapterError("Adapter capabilities must be AdapterCapabilities")
    for method_name in ("fetch_raw_updates", "fetch_updates", "send_message", "register_commands"):
        if not callable(getattr(adapter, method_name, None)):
            raise AdapterError(f"Adapter is missing required method: {method_name}")


class RubikaAdapter:
    """Rubika Bot API v3 adapter.

    The transport is injected as request(method, payload), and the caller must
    provide an API-specific success predicate. No retries are performed here:
    transport exceptions and ambiguous send outcomes remain the core's concern.
    """

    platform_id = "rubika"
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
        limit: int = 100,
    ) -> None:
        if not callable(request) or not callable(is_success):
            raise TypeError("request and is_success must be callable")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("limit must be an integer between 1 and 100")
        self._request = request
        self._is_success = is_success
        self._limit = limit

    @staticmethod
    def _data(response: Any) -> Mapping[str, Any]:
        if not isinstance(response, Mapping):
            raise AdapterError("Rubika returned a non-object response")
        for key in ("data", "result"):
            nested = response.get(key)
            if isinstance(nested, Mapping):
                return nested
        return response

    def fetch_raw_updates(self, offset: int | str | None = None) -> Any:
        payload: dict[str, Any] = {"limit": self._limit}
        if offset is not None:
            if not isinstance(offset, str) or not offset:
                raise ValueError("Rubika offset_id must be a non-empty string")
            payload["offset_id"] = offset
        return self._request("getUpdates", payload)

    @staticmethod
    def _normalize_update(update: Mapping[str, Any]) -> NormalizedMessage | None:
        envelope = update.get("update")
        if isinstance(envelope, Mapping):
            update = envelope

        event_type = update.get("type")
        chat_id = update.get("chat_id")
        # Rubika private bot conversations use b0 chat GUIDs. Reject unknown
        # and group-like identifiers rather than accidentally accepting them.
        if not isinstance(chat_id, str) or not chat_id.startswith("b0"):
            return None

        update_id = update.get("update_id")
        message = update.get("new_message")
        if event_type == "StartedBot":
            if update_id is None:
                return None
            return NormalizedMessage(
                platform=RubikaAdapter.platform_id,
                update_id=str(update_id),
                chat_id=chat_id,
                text="/start",
            )

        if event_type not in {None, "NewMessage"} or not isinstance(message, Mapping):
            return None
        if message.get("sender_type") != "User":
            return None
        text = message.get("text")
        if not isinstance(text, str) or not text:
            return None
        message_id = message.get("message_id")
        if message_id is None:
            message_id = update_id
        if message_id is None:
            return None
        return NormalizedMessage(
            platform=RubikaAdapter.platform_id,
            update_id=str(message_id),
            chat_id=chat_id,
            text=text,
        )

    def fetch_updates(self, offset: int | str | None = None) -> UpdateBatch:
        response = self.fetch_raw_updates(offset)
        if not self._is_success(response):
            raise AdapterError("Rubika getUpdates did not return a confirmed success")
        data = self._data(response)
        updates = data.get("updates")
        next_offset = data.get("next_offset_id")
        if not isinstance(updates, list):
            raise AdapterError("Rubika getUpdates response has no updates list")
        if updates and (not isinstance(next_offset, str) or not next_offset):
            raise AdapterError("Rubika getUpdates response is missing next_offset_id")
        if next_offset is not None and (not isinstance(next_offset, str) or not next_offset):
            raise AdapterError("Rubika next_offset_id must be a non-empty string")
        normalized = tuple(
            message
            for update in updates
            if isinstance(update, Mapping)
            and (message := self._normalize_update(update)) is not None
        )
        return UpdateBatch(messages=normalized, next_offset=next_offset)

    def send_message(self, chat_id: str, text: str, reply_markup: Any = None) -> bool:
        if not isinstance(chat_id, str) or not chat_id.startswith("b0"):
            raise ValueError("Rubika delivery is restricted to private b0 chat identifiers")
        if not isinstance(text, str) or not text:
            raise ValueError("Refusing to send an empty message")
        payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if reply_markup is not None:
            if not isinstance(reply_markup, Mapping):
                raise ValueError("Rubika reply_markup must be a mapping")
            if "keyboard" in reply_markup:
                rows = reply_markup.get("keyboard")
                if not isinstance(rows, list):
                    raise ValueError("Shared keyboard rows must be a list")
                native_rows = []
                for row_index, row in enumerate(rows):
                    if not isinstance(row, list) or not row:
                        raise ValueError("Each shared keyboard row must be a non-empty list")
                    buttons = []
                    for button_index, button in enumerate(row):
                        if not isinstance(button, Mapping) or not isinstance(button.get("text"), str):
                            raise ValueError("Shared keyboard buttons require text")
                        buttons.append({
                            "id": f"nepton-{row_index}-{button_index}",
                            "type": "Simple",
                            "button_text": button["text"],
                        })
                    native_rows.append({"buttons": buttons})
                payload["chat_keypad"] = {
                    "rows": native_rows,
                    "resize_keyboard": bool(reply_markup.get("resize_keyboard", True)),
                    "one_time_keyboard": bool(reply_markup.get("one_time_keyboard", False)),
                }
                payload["chat_keypad_type"] = "New"
            else:
                allowed = {"inline_keypad", "chat_keypad", "chat_keypad_type", "reply_to_message_id"}
                if not set(reply_markup).issubset(allowed):
                    raise ValueError("Unsupported Rubika reply_markup field")
                payload.update(reply_markup)
        response = self._request("sendMessage", payload)
        if not self._is_success(response):
            return False
        message_id = self._data(response).get("message_id")
        return (
            isinstance(message_id, (str, int))
            and not isinstance(message_id, bool)
            and bool(str(message_id))
        )

    def register_commands(self, commands: Sequence[Mapping[str, str]]) -> bool:
        response = self._request("setCommands", {"bot_commands": [dict(item) for item in commands]})
        return bool(self._is_success(response))

class _TelegramCompatibleAdapter:
    """Shared HTTP contract for Telegram Bot API-compatible providers."""

    platform_id = ""
    base_url = ""
    capabilities = AdapterCapabilities(
        supports_polling=True,
        supports_commands=True,
        supports_reply_markup=True,
        supports_message_editing=False,
    )

    def __init__(self, request, is_success, limit=100, timeout=25):
        if not callable(request) or not callable(is_success):
            raise TypeError("request and is_success must be callable")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("limit must be an integer between 1 and 100")
        if isinstance(timeout, bool) or not isinstance(timeout, int) or not 0 <= timeout <= 50:
            raise ValueError("timeout must be an integer between 0 and 50")
        self._request = request
        self._is_success = is_success
        self._limit = limit
        self._timeout = timeout

    @staticmethod
    def _normalize_update(update, platform_id):
        message = update.get("message") or update.get("edited_message") or update.get("channel_post")
        if not isinstance(message, Mapping):
            return None
        chat = message.get("chat")
        # Nepton is private-chat-only. Require an explicit provider chat type;
        # unknown/missing types fail closed rather than accidentally accepting
        # group, channel, or otherwise unclassified updates.
        if not isinstance(chat, Mapping) or chat.get("type") != "private":
            return None
        chat_id = chat.get("id")
        text = message.get("text")
        if not isinstance(text, str) or not isinstance(chat_id, (str, int)) or not str(chat_id):
            return None
        return NormalizedMessage(
            platform=platform_id,
            update_id=update["update_id"],
            chat_id=str(chat_id),
            text=text,
        )

    def fetch_raw_updates(self, offset=None):
        if offset is not None and (
            isinstance(offset, bool) or not isinstance(offset, int) or offset < 0
        ):
            raise ValueError("offset must be a non-negative integer")
        payload = {"limit": self._limit, "timeout": self._timeout}
        if offset is not None:
            payload["offset"] = offset
        return self._request("getUpdates", payload)

    def fetch_updates(self, offset=None):
        response = self.fetch_raw_updates(offset)
        if not self._is_success(response) or not isinstance(response, Mapping):
            raise AdapterError(f"{self.platform_id} getUpdates did not return confirmed success")
        updates = response.get("result")
        if not isinstance(updates, list):
            raise AdapterError("Provider getUpdates result must be a list")
        normalized = []
        update_ids = []
        for update in updates:
            if not isinstance(update, Mapping):
                raise AdapterError("Provider update item must be an object")
            update_id = update.get("update_id")
            if isinstance(update_id, bool) or not isinstance(update_id, int) or update_id < 0:
                raise AdapterError("Provider update is missing a valid numeric update_id")
            update_ids.append(update_id)
            message = self._normalize_update(update, self.platform_id)
            if message is not None:
                normalized.append(message)
        return UpdateBatch(
            messages=tuple(normalized),
            next_offset=max(update_ids) + 1 if update_ids else None,
        )

    def send_message(self, chat_id, text, reply_markup=None):
        if isinstance(chat_id, bool) or not isinstance(chat_id, (str, int)) or not str(chat_id):
            raise ValueError("chat_id must be a non-empty string or integer")
        if not isinstance(text, str) or not text:
            raise ValueError("Refusing to send an empty message")
        payload = {"chat_id": str(chat_id), "text": text}
        if reply_markup is not None:
            if not isinstance(reply_markup, Mapping):
                raise ValueError("reply_markup must be an object")
            payload["reply_markup"] = dict(reply_markup)
        response = self._request("sendMessage", payload)
        if not self._is_success(response) or not isinstance(response, Mapping):
            return False
        result = response.get("result")
        return isinstance(result, Mapping) and isinstance(result.get("message_id"), int)

    def register_commands(self, commands):
        if isinstance(commands, (str, bytes)) or not isinstance(commands, Sequence):
            raise ValueError("commands must be a sequence")
        normalized = []
        for item in commands:
            if not isinstance(item, Mapping):
                raise ValueError("each command must be an object")
            command, description = item.get("command"), item.get("description")
            if not isinstance(command, str) or not command or not isinstance(description, str) or not description:
                raise ValueError("each command requires non-empty command and description")
            normalized.append({"command": command, "description": description})
        response = self._request("setMyCommands", {"commands": normalized})
        return bool(self._is_success(response))


class TelegramAdapter(_TelegramCompatibleAdapter):
    """Telegram Bot API adapter using an injected authenticated transport."""

    platform_id = "telegram"
    base_url = "https://api.telegram.org"


class BaleAdapter(_TelegramCompatibleAdapter):
    """Bale Bot API adapter; its core HTTP envelope is Telegram-compatible."""

    platform_id = "bale"
    base_url = "https://tapi.bale.ai"

