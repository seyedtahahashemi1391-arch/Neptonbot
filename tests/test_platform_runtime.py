import threading
import unittest
from contextlib import contextmanager

from platform_runtime import PlatformRuntimeManager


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
