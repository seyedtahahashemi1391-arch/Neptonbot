"""Credential-gated HTTP transports for Telegram and Bale.

No request is made during import or construction. Callers must explicitly ask
for a configured transport; credentials are read from environment variables
and are never included in errors or logs.
"""
from __future__ import annotations

import os
import threading
from typing import Any, Mapping
from urllib.parse import quote

import requests

from platform_adapters import AdapterError


_PROVIDER_CONFIG = {
    "telegram": ("TELEGRAM_BOT_TOKEN", "https://api.telegram.org"),
    "bale": ("BALE_BOT_TOKEN", "https://tapi.bale.ai"),
}

RUBIKA_API_BASE_URL = "https://botapi.rubika.ir/v3"


class _SessionProvider:
    """Use one requests session per runtime thread unless a test session is injected."""

    def __init__(self, injected: Any = None) -> None:
        self._injected = injected
        self._local = threading.local()

    def get(self):
        if self._injected is not None:
            return self._injected
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            self._local.session = session
        return session


class BotAPIHTTPTransport:
    """Small POST-JSON transport compatible with Telegram/Bale Bot APIs."""

    def __init__(
        self,
        platform_id: str,
        token: str,
        base_url: str,
        *,
        session: Any = None,
        timeout: float = 35.0,
    ) -> None:
        if platform_id not in _PROVIDER_CONFIG:
            raise ValueError("Unsupported Bot API platform")
        if not isinstance(token, str) or not token.strip():
            raise ValueError("A non-empty bot token is required")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 1 <= timeout <= 60:
            raise ValueError("timeout must be between 1 and 60 seconds")
        self.platform_id = platform_id
        self._token = token.strip()
        self._base_url = base_url.rstrip("/")
        self._sessions = _SessionProvider(session)
        self._timeout = float(timeout)

    def __call__(self, method: str, payload: Mapping[str, Any]) -> Any:
        if not isinstance(method, str) or not method or "/" in method:
            raise ValueError("method must be a non-empty API method name")
        if not isinstance(payload, Mapping):
            raise TypeError("payload must be a mapping")
        # Tokens are path credentials. quote() prevents malformed URL paths;
        # the token is deliberately never copied into exception text.
        token = quote(self._token, safe=":")
        url = f"{self._base_url}/bot{token}/{method}"
        try:
            response = self._sessions.get().post(
                url,
                json=dict(payload),
                timeout=self._timeout,
            )
        except requests.RequestException as exc:
            raise AdapterError(
                f"{self.platform_id} transport request failed ({type(exc).__name__})"
            ) from exc
        try:
            data = response.json()
        except (ValueError, TypeError) as exc:
            raise AdapterError(
                f"{self.platform_id} returned a non-JSON response"
            ) from exc
        if not isinstance(data, Mapping):
            raise AdapterError(f"{self.platform_id} returned a non-object response")
        # Bot API errors (including rate limits) remain structured responses;
        # the platform adapter decides whether the operation was successful.
        return dict(data)


def create_bot_api_transport(
    platform_id: str,
    *,
    environ: Mapping[str, str] | None = None,
    session: Any = None,
    timeout: float = 35.0,
) -> BotAPIHTTPTransport:
    """Create an explicitly requested transport using its dedicated secret."""
    if platform_id not in _PROVIDER_CONFIG:
        raise ValueError("Only Telegram and Bale Bot API transports are supported")
    source = os.environ if environ is None else environ
    token_name, base_url = _PROVIDER_CONFIG[platform_id]
    token = source.get(token_name, "")
    if not isinstance(token, str) or not token.strip():
        raise AdapterError(f"Missing required environment variable: {token_name}")
    return BotAPIHTTPTransport(
        platform_id,
        token,
        base_url,
        session=session,
        timeout=timeout,
    )


def bot_api_success(response: Any) -> bool:
    """Telegram/Bale success predicate; malformed responses fail closed."""
    return isinstance(response, Mapping) and response.get("ok") is True


def create_registered_bot_api_adapter(
    registry: Any,
    platform_id: str,
    *,
    environ: Mapping[str, str] | None = None,
    session: Any = None,
    timeout: float = 35.0,
):
    """Create one explicitly requested Telegram/Bale adapter via the registry.

    This helper does not start polling. A caller must separately wire a
    platform-scoped worker and enable it after credentials and integration
    checks are complete.
    """
    transport = create_bot_api_transport(
        platform_id,
        environ=environ,
        session=session,
        timeout=timeout,
    )
    return registry.create(
        platform_id,
        request=transport,
        is_success=bot_api_success,
        timeout=25,
    )


class RubikaHTTPTransport:
    """Authenticated Rubika Bot API v3 JSON transport.

    The token is part of the provider-defined URL path and is never included
    in raised exception messages or logs. No request occurs at construction.
    """

    def __init__(
        self,
        token: str,
        *,
        session: Any = None,
        timeout: float = 25.0,
        base_url: str = RUBIKA_API_BASE_URL,
    ) -> None:
        if not isinstance(token, str) or not token.strip():
            raise ValueError("A non-empty Rubika bot token is required")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 1 <= timeout <= 60:
            raise ValueError("timeout must be between 1 and 60 seconds")
        if not isinstance(base_url, str) or not base_url.startswith("https://"):
            raise ValueError("Rubika API base URL must use HTTPS")
        self._token = token.strip()
        self._base_url = base_url.rstrip("/")
        self._session = session if session is not None else requests.Session()
        self._timeout = float(timeout)

    def __call__(self, method: str, payload: Mapping[str, Any]) -> Any:
        if not isinstance(method, str) or not method or "/" in method:
            raise ValueError("method must be a non-empty API method name")
        if not isinstance(payload, Mapping):
            raise TypeError("payload must be a mapping")
        url = f"{self._base_url}/{quote(self._token, safe='')}/{quote(method, safe='')}"
        try:
            response = self._session.post(
                url, json=dict(payload), timeout=self._timeout
            )
        except requests.RequestException as exc:
            raise AdapterError(
                f"rubika transport request failed ({type(exc).__name__})"
            ) from exc
        try:
            data = response.json()
        except (ValueError, TypeError) as exc:
            raise AdapterError("rubika returned a non-JSON response") from exc
        if not isinstance(data, Mapping):
            raise AdapterError("rubika returned a non-object response")
        return dict(data)


def rubika_api_success(response: Any) -> bool:
    """Rubika Bot API v3 success predicate."""
    return isinstance(response, Mapping) and response.get("status") == "OK"


def create_rubika_transport(
    *,
    environ: Mapping[str, str] | None = None,
    session: Any = None,
    timeout: float = 25.0,
) -> RubikaHTTPTransport:
    source = os.environ if environ is None else environ
    token = source.get("RUBIKA_BOT_TOKEN", "")
    if not isinstance(token, str) or not token.strip():
        raise AdapterError("Missing required environment variable: RUBIKA_BOT_TOKEN")
    return RubikaHTTPTransport(token, session=session, timeout=timeout)


def create_registered_rubika_adapter(
    registry: Any,
    *,
    environ: Mapping[str, str] | None = None,
    session: Any = None,
    timeout: float = 25.0,
):
    """Construct Rubika's independent v3 adapter; never starts polling."""
    from platform_adapters import RubikaAdapter

    transport = create_rubika_transport(
        environ=environ, session=session, timeout=timeout
    )
    return registry.create(
        "rubika",
        request=transport,
        is_success=rubika_api_success,
    )
