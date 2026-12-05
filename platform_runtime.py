"""Opt-in supervised lifecycle for platform pollers and queue workers.

No threads start at import time. A host must explicitly construct and start
PlatformRuntimeManager after database initialization and an approved activation
gate. Polling and processing use short-lived database connections per cycle.
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from contextlib import AbstractContextManager
from typing import Any, Callable, Mapping

from platform_adapters import PlatformAdapter
from platform_poller import PlatformPoller
from platform_worker import PlatformWorker
from platform_storage import PLATFORM_WORKER_LEASE_SECONDS
from runtime_storage import PlatformInboxStorage, PlatformRuntimeContext

logger = logging.getLogger(__name__)

SUPPORTED_EXTERNAL_PLATFORMS = frozenset({"telegram", "bale", "rubika"})


def resolve_active_platforms(value: str | None) -> tuple[str, ...]:
    """Resolve a comma-separated set of independently enabled providers."""
    if value is None or not str(value).strip():
        return ()
    raw_parts = str(value).split(",")
    if any(not part.strip() for part in raw_parts):
        raise ValueError("NEPTON_ACTIVE_PLATFORMS contains an empty provider")
    selected = [part.strip().lower() for part in raw_parts]
    if len(set(selected)) != len(selected):
        raise ValueError("NEPTON_ACTIVE_PLATFORMS contains duplicate providers")
    unknown = set(selected) - SUPPORTED_EXTERNAL_PLATFORMS
    if unknown:
        raise ValueError("NEPTON_ACTIVE_PLATFORMS supports only telegram, bale, and rubika")
    # Stable ordering makes startup logs and tests deterministic.
    return tuple(name for name in ("telegram", "bale", "rubika") if name in selected)


def resolve_active_platform(value: str | None) -> str | None:
    """Backward-compatible resolver for legacy single-provider configuration."""
    selected = resolve_active_platforms(value)
    if len(selected) > 1:
        raise ValueError("NEPTON_ACTIVE_PLATFORM accepts exactly one provider")
    return selected[0] if selected else None


class PlatformRuntimeManager:
    def __init__(
        self,
        *,
        platforms: Mapping[str, Mapping[str, Any]],
        db_factory: Callable[[], AbstractContextManager[Any]],
        worker_count: int = 1,
        poll_idle_wait: float = 0.5,
        worker_idle_wait: float = 0.25,
        max_backoff: float = 30.0,
        poller_factory: Callable[..., Any] = PlatformPoller,
        worker_factory: Callable[..., Any] = PlatformWorker,
    ) -> None:
        if not isinstance(platforms, Mapping) or not platforms:
            raise ValueError("platforms must be a non-empty mapping")
        if not callable(db_factory):
            raise TypeError("db_factory must be callable")
        if isinstance(worker_count, bool) or not isinstance(worker_count, int) or not 1 <= worker_count <= 8:
            raise ValueError("worker_count must be between 1 and 8")
        for platform_id, config in platforms.items():
            PlatformRuntimeContext(platform_id)
            if not isinstance(config, Mapping):
                raise TypeError("each platform configuration must be a mapping")
            adapter = config.get("adapter")
            if getattr(adapter, "platform_id", None) != platform_id:
                raise ValueError("adapter platform_id must match its registry key")
            if not callable(config.get("plan_builder")):
                raise TypeError("each platform requires a callable plan_builder")
        for name, value in (
            ("poll_idle_wait", poll_idle_wait),
            ("worker_idle_wait", worker_idle_wait),
            ("max_backoff", max_backoff),
        ):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                raise ValueError(f"{name} must be positive")
        self.platforms = dict(platforms)
        self.db_factory = db_factory
        self.worker_count = worker_count
        self.poll_idle_wait = float(poll_idle_wait)
        self.worker_idle_wait = float(worker_idle_wait)
        self.max_backoff = float(max_backoff)
        self.poller_factory = poller_factory
        self.worker_factory = worker_factory
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self._threads: list[threading.Thread] = []
        self._pollers: dict[str, Any] = {}
        self._started = False
        self._errors: dict[str, str] = {}

    def start(self) -> bool:
        try:
            with self._lock:
                if any(thread.is_alive() for thread in self._threads):
                    return False
                self._started = False
                self._threads = []
                self._pollers = {}
                self._errors = {}
                self._stop.clear()
                for platform_id, config in self.platforms.items():
                    owner_id = f"platform-poller:{platform_id}:{uuid.uuid4().hex}"
                    poller = self.poller_factory(
                        platform_id=platform_id,
                        adapter=config["adapter"],
                        db_factory=self.db_factory,
                        owner_id=owner_id,
                    )
                    self._pollers[platform_id] = poller
                    thread = threading.Thread(
                        target=self._poll_loop,
                        args=(platform_id, poller),
                        name=f"Nepton-{platform_id}-poller",
                        daemon=True,
                    )
                    self._threads.append(thread)
                    thread.start()
                    for index in range(self.worker_count):
                        worker_thread = threading.Thread(
                            target=self._worker_loop,
                            args=(platform_id, config, index + 1),
                            name=f"Nepton-{platform_id}-worker-{index + 1}",
                            daemon=True,
                        )
                        self._threads.append(worker_thread)
                        worker_thread.start()
                self._started = True
                return True
        except BaseException:
            # A thread can fail to start after earlier platform loops are
            # already running. Stop and join every successfully started loop
            # before propagating the startup error; otherwise a failed startup
            # could leave orphan pollers/workers behind.
            self._stop.set()
            for thread in list(self._threads):
                if thread is threading.current_thread():
                    continue
                try:
                    thread.join(timeout=2.0)
                except Exception:
                    logger.warning("Failed to join partially started platform thread")
            with self._lock:
                self._started = any(thread.is_alive() for thread in self._threads)
            raise

    def _record_error(self, key: str, exc: BaseException) -> None:
        with self._lock:
            self._errors[key] = type(exc).__name__
        logger.warning("Platform runtime loop failed component=%s error_type=%s", key, type(exc).__name__)

    def _clear_error(self, key: str) -> None:
        with self._lock:
            self._errors.pop(key, None)

    def _poll_loop(self, platform_id: str, poller: Any) -> None:
        failures = 0
        key = f"{platform_id}:poller"
        while not self._stop.is_set():
            try:
                count = poller.poll_once()
                failures = 0
                self._clear_error(key)
                wait = self.poll_idle_wait if count else max(self.poll_idle_wait, 0.5)
            except Exception as exc:
                failures += 1
                self._record_error(key, exc)
                wait = min(2.0 ** min(failures - 1, 5), self.max_backoff)
            self._stop.wait(wait)
        try:
            poller.release()
        except Exception as exc:
            self._record_error(f"{platform_id}:lease-release", exc)

    def _worker_loop(self, platform_id: str, config: Mapping[str, Any], index: int) -> None:
        worker_id = f"{platform_id}:worker:{index}:{uuid.uuid4().hex}"
        key = f"{platform_id}:worker:{index}"
        failures = 0
        while not self._stop.is_set():
            try:
                context = PlatformRuntimeContext(platform_id)
                with self.db_factory() as db:
                    worker = self.worker_factory(
                        context=context,
                        adapter=config["adapter"],
                        storage=PlatformInboxStorage(db),
                        worker_id=worker_id,
                        plan_builder=config["plan_builder"],
                    )
                    outcome = worker.process_once()
                failures = 0
                self._clear_error(key)
                if outcome == "idle":
                    wait = self.worker_idle_wait
                elif outcome in {"retry", "uncertain", "blocked"}:
                    wait = min(1.0 if outcome == "retry" else 3.0, self.max_backoff)
                else:
                    wait = 0.01
            except Exception as exc:
                failures += 1
                self._record_error(key, exc)
                wait = min(2.0 ** min(failures - 1, 5), self.max_backoff)
            self._stop.wait(wait)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "started": self._started and any(thread.is_alive() for thread in self._threads),
                "stopping": self._stop.is_set(),
                "platforms": sorted(self.platforms),
                "threads_alive": sum(thread.is_alive() for thread in self._threads),
                "thread_count": len(self._threads),
                "errors": dict(self._errors),
            }

    def stop(self, timeout: float = 10.0) -> dict[str, Any]:
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout < 0:
            raise ValueError("timeout must be a non-negative number")
        self._stop.set()
        deadline = time.monotonic() + float(timeout)
        for thread in list(self._threads):
            if thread is threading.current_thread():
                continue
            thread.join(max(0.0, deadline - time.monotonic()))
        with self._lock:
            alive = any(
                thread.is_alive() and thread is not threading.current_thread()
                for thread in self._threads
            )
            # Do not permit a second set of pollers/workers while an old loop
            # is still blocked in a provider or database call.
            self._started = alive
            return self.snapshot()
