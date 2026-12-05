import threading
import unittest
from unittest import mock
from contextlib import contextmanager

from platform_runtime import PlatformRuntimeManager, resolve_active_platform, resolve_active_platforms


class FakeAdapter:
    platform_id = "telegram"


class FakePoller:
    def __init__(self, **kwargs):
        self.entered = threading.Event()
        self.released = False

    def poll_once(self):
        self.entered.set()
        return 0

    def release(self):
        self.released = True
        return True


class FakeWorker:
    def __init__(self, **kwargs):
        pass

    def process_once(self):
        return "idle"


class ActivePlatformResolutionTests(unittest.TestCase):
    def test_requires_exactly_one_supported_provider(self):
        self.assertIsNone(resolve_active_platform(None))
        self.assertIsNone(resolve_active_platform(" "))
        self.assertEqual(resolve_active_platform(" BALE "), "bale")
        self.assertEqual(resolve_active_platform("Telegram"), "telegram")
        self.assertEqual(resolve_active_platform("rubika"), "rubika")
        self.assertEqual(resolve_active_platforms("telegram,bale"), ("telegram", "bale"))
        self.assertEqual(resolve_active_platforms("RUBIKA, telegram"), ("telegram", "rubika"))
        self.assertEqual(resolve_active_platforms(None), ())
        with self.assertRaises(ValueError):
            resolve_active_platform("telegram,bale")
        with self.assertRaises(ValueError):
            resolve_active_platforms("telegram,,bale")
        with self.assertRaises(ValueError):
            resolve_active_platforms("telegram,telegram")
        with self.assertRaises(ValueError):
            resolve_active_platform("soroush")


class PlatformRuntimeManagerTests(unittest.TestCase):
    @contextmanager
    def db_factory(self):
        yield object()

    def test_supervisor_starts_and_stops_without_leaking_threads_or_lease(self):
        pollers = []

        def poller_factory(**kwargs):
            poller = FakePoller(**kwargs)
            pollers.append(poller)
            return poller

        manager = PlatformRuntimeManager(
            platforms={
                "telegram": {
                    "adapter": FakeAdapter(),
                    "plan_builder": lambda item, history: {},
                }
            },
            db_factory=self.db_factory,
            poller_factory=poller_factory,
            worker_factory=FakeWorker,
            poll_idle_wait=0.01,
            worker_idle_wait=0.01,
        )
        self.assertTrue(manager.start())
        self.assertFalse(manager.start())
        self.assertTrue(pollers[0].entered.wait(1))
        snapshot = manager.stop(2)
        self.assertFalse(snapshot["started"])
        self.assertEqual(snapshot["threads_alive"], 0)
        self.assertTrue(pollers[0].released)

    def test_does_not_restart_while_a_provider_call_is_still_blocked(self):
        entered = threading.Event()
        release = threading.Event()

        class BlockingPoller(FakePoller):
            def poll_once(self):
                entered.set()
                release.wait(2)
                return 0

        manager = PlatformRuntimeManager(
            platforms={
                "telegram": {
                    "adapter": FakeAdapter(),
                    "plan_builder": lambda item, history: {},
                }
            },
            db_factory=self.db_factory,
            poller_factory=BlockingPoller,
            worker_factory=FakeWorker,
            poll_idle_wait=0.01,
        )
        self.assertTrue(manager.start())
        self.assertTrue(entered.wait(1))
        stopped = manager.stop(0)
        self.assertGreater(stopped["threads_alive"], 0)
        self.assertFalse(manager.start())
        release.set()
        for thread in manager._threads:
            thread.join(1)
        self.assertTrue(manager.start())
        manager.stop(1)


    def test_partial_start_failure_stops_and_joins_started_threads(self):
        pollers = []
        real_thread = threading.Thread
        start_count = {"value": 0}

        class FailingThread:
            def __init__(self, *args, **kwargs):
                self._thread = real_thread(*args, **kwargs)

            def start(self):
                start_count["value"] += 1
                if start_count["value"] == 2:
                    raise RuntimeError("simulated thread start failure")
                self._thread.start()

            def join(self, timeout=None):
                return self._thread.join(timeout)

            def is_alive(self):
                return self._thread.is_alive()

        def poller_factory(**kwargs):
            poller = FakePoller(**kwargs)
            pollers.append(poller)
            return poller

        manager = PlatformRuntimeManager(
            platforms={
                "telegram": {
                    "adapter": FakeAdapter(),
                    "plan_builder": lambda item, history: {},
                }
            },
            db_factory=self.db_factory,
            poller_factory=poller_factory,
            worker_factory=FakeWorker,
            poll_idle_wait=0.01,
        )
        with mock.patch("platform_runtime.threading.Thread", FailingThread):
            with self.assertRaisesRegex(RuntimeError, "simulated thread start failure"):
                manager.start()

        self.assertTrue(manager._stop.is_set())
        self.assertEqual(manager.snapshot()["threads_alive"], 0)
        self.assertTrue(pollers[0].released)

    def test_rejects_adapter_platform_mismatch(self):
        with self.assertRaises(ValueError):
            PlatformRuntimeManager(
                platforms={
                    "bale": {
                        "adapter": FakeAdapter(),
                        "plan_builder": lambda item, history: {},
                    }
                },
                db_factory=self.db_factory,
                worker_factory=FakeWorker,
            )


if __name__ == "__main__":
    unittest.main()
