"""Explicit, opt-in registry for Nepton platform adapters.

The registry constructs adapters only when a caller supplies a transport and
success predicate. Importing this module never starts polling or sends traffic.
"""
from __future__ import annotations

from threading import RLock
from typing import Any, Callable, Mapping

from platform_adapters import (
    BaleAdapter,
    PlatformAdapter,
    RubikaAdapter,
    SoroushPlusAdapter,
    TelegramAdapter,
    validate_adapter,
)


AdapterFactory = Callable[..., PlatformAdapter]


class PlatformRegistryError(ValueError):
    """Raised when a platform cannot be registered or constructed."""


class PlatformAdapterRegistry:
    """Thread-safe factory registry with explicit platform selection."""

    def __init__(self) -> None:
        self._factories: dict[str, AdapterFactory] = {}
        self._lock = RLock()

    @staticmethod
    def _normalize_platform_id(platform_id: str) -> str:
        if not isinstance(platform_id, str) or not platform_id.strip():
            raise PlatformRegistryError("platform_id must be a non-empty string")
        return platform_id.strip().lower()

    def register(self, platform_id: str, factory: AdapterFactory) -> None:
        key = self._normalize_platform_id(platform_id)
        if not callable(factory):
            raise TypeError("factory must be callable")
        with self._lock:
            if key in self._factories:
                raise PlatformRegistryError(f"platform is already registered: {key}")
            self._factories[key] = factory

    def create(self, platform_id: str, **factory_kwargs: Any) -> PlatformAdapter:
        key = self._normalize_platform_id(platform_id)
        with self._lock:
            factory = self._factories.get(key)
        if factory is None:
            raise PlatformRegistryError(f"platform is not registered: {key}")

        adapter = factory(**factory_kwargs)
        validate_adapter(adapter)
        actual = self._normalize_platform_id(adapter.platform_id)
        if actual != key:
            raise PlatformRegistryError(
                f"factory for {key} returned adapter for {actual}"
            )
        return adapter

    def registered_platforms(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._factories))


def build_default_registry() -> PlatformAdapterRegistry:
    """Return factories for supported adapters without creating or activating them.

    Credentials and provider-specific transports must be injected at create()
    time. No platform is polled merely because it appears in this registry.
    """
    registry = PlatformAdapterRegistry()
    registry.register(
        "soroush",
        lambda request, is_success: SoroushPlusAdapter(request, is_success),
    )
    registry.register(
        "telegram",
        lambda request, is_success, **options: TelegramAdapter(
            request, is_success, **options
        ),
    )
    registry.register(
        "bale",
        lambda request, is_success, **options: BaleAdapter(
            request, is_success, **options
        ),
    )
    registry.register(
        "rubika",
        lambda request, is_success, **options: RubikaAdapter(
            request, is_success, **options
        ),
    )
    return registry


def create_configured_adapter(
    registry: PlatformAdapterRegistry,
    platform_id: str,
    transport_config: Mapping[str, Any],
) -> PlatformAdapter:
    """Construct one explicitly configured adapter from injected dependencies."""
    if not isinstance(transport_config, Mapping):
        raise TypeError("transport_config must be a mapping")
    config = dict(transport_config)
    request = config.pop("request", None)
    is_success = config.pop("is_success", None)
    if not callable(request) or not callable(is_success):
        raise PlatformRegistryError(
            "each platform requires its own callable request and is_success"
        )
    return registry.create(
        platform_id, request=request, is_success=is_success, **config
    )
