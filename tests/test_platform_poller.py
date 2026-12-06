import sqlite3
import unittest
from contextlib import contextmanager

from platform_adapters import NormalizedMessage, UpdateBatch
from platform_poller import PlatformPoller, PlatformPollingError
from platform_worker import PlatformWorker
from runtime_storage import PlatformInboxStorage, PlatformRuntimeContext
from platform_storage import (
    acquire_platform_runtime_lease,
    get_platform_cursor,
    initialize_platform_delivery_storage,
    initialize_platform_storage,
)


class FakeAdapter:
    def __init__(self, batch):
        self.batch = batch
        self.offsets = []

    def fetch_updates(self, offset=None):
        self.offsets.append(offset)
        return self.batch


class PlatformPollerTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE bot_state (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE processed_updates (
                update_id INTEGER PRIMARY KEY, processed_at REAL NOT NULL
            );
            CREATE TABLE conversation_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL,
                role TEXT NOT NULL, content TEXT NOT NULL, created_at REAL NOT NULL
            );
            CREATE TABLE feedback_pending (chat_id TEXT PRIMARY KEY);
            CREATE TABLE message_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT, update_id INTEGER,
                chat_id TEXT NOT NULL, message_text TEXT NOT NULL, queued_at REAL NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'pending',
                retry_at REAL NOT NULL DEFAULT 0, last_error TEXT, response_plan TEXT,
                response_index INTEGER NOT NULL DEFAULT 0, lease_until REAL NOT NULL DEFAULT 0,
                locked_by TEXT, history_user TEXT, history_assistant TEXT,
                clear_history INTEGER NOT NULL DEFAULT 0, feedback_action TEXT
            );
            CREATE TABLE delivery_outbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT, queue_id INTEGER NOT NULL,
                response_index INTEGER NOT NULL, chat_id TEXT NOT NULL,
                message_text TEXT NOT NULL, reply_markup TEXT,
                status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL, updated_at REAL NOT NULL, last_error TEXT,
                UNIQUE(queue_id, response_index)
            );
            CREATE TABLE dead_letters (
                id INTEGER PRIMARY KEY AUTOINCREMENT, original_queue_id INTEGER,
                update_id INTEGER, chat_id TEXT NOT NULL, message_text TEXT NOT NULL,
                response_plan TEXT, response_index INTEGER NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL, last_error TEXT, failed_at REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'open', requeued_at REAL, requeued_queue_id INTEGER
            );
        """)
        initialize_platform_storage(self.db)
        initialize_platform_delivery_storage(self.db)
        self.db.commit()

    def tearDown(self):
        self.db.close()

    @contextmanager
    def db_factory(self):
        yield self.db

    def _enqueue_platform_message(self, platform_id="telegram", queue_id="10"):
        self.db.execute("""
            INSERT INTO platform_message_queue(
                platform_id, platform_queue_id, update_id, platform_chat_id,
                message_text, queued_at, status, retry_at
            ) VALUES(?, ?, ?, ?, ?, ?, 'pending', 0)
        """, (platform_id, queue_id, queue_id, "private-chat", "hello", 1.0))
        self.db.commit()

    def test_platform_worker_delivers_outbox_and_commits_history(self):
        class DeliveryAdapter:
            platform_id = "telegram"
            def __init__(self):
                self.sent = []
            def send_message(self, chat_id, text, reply_markup=None):
                self.sent.append((chat_id, text, reply_markup))
                return True

        self._enqueue_platform_message()
        adapter = DeliveryAdapter()
        worker = PlatformWorker(
            context=PlatformRuntimeContext("telegram"),
            adapter=adapter,
            storage=PlatformInboxStorage(self.db),
            worker_id="worker-1",
            plan_builder=lambda item, history: {
                "response_plan": [{"chat_id": item["platform_chat_id"], "text": "hello back"}],
                "history_user": item["message_text"],
                "history_assistant": "hello back",
            },
        )
        self.assertEqual(worker.process_once(), "sent")
        self.assertEqual(adapter.sent, [("private-chat", "hello back", None)])
        history = self.db.execute("""
            SELECT role, content FROM platform_conversation_history
            WHERE platform_id='telegram' AND platform_chat_id='private-chat'
            ORDER BY created_at, entry_id
        """).fetchall()
        self.assertEqual([(row["role"], row["content"]) for row in history],
                         [("user", "hello"), ("assistant", "hello back")])
        self.assertEqual(self.db.execute("""
            SELECT COUNT(*) AS n FROM platform_message_queue
            WHERE platform_id='telegram'
        """).fetchone()["n"], 0)

    def test_platform_worker_delivers_feedback_to_only_its_scoped_admin(self):
        class DeliveryAdapter:
            platform_id = "telegram"
            def __init__(self):
                self.sent = []
            def send_message(self, chat_id, text, reply_markup=None):
                self.sent.append((chat_id, text))
                return True

        self._enqueue_platform_message()
        storage = PlatformInboxStorage(self.db)
        context = PlatformRuntimeContext("telegram")
        storage.set_admin_chat_id(context, "telegram-admin")
        adapter = DeliveryAdapter()
        worker = PlatformWorker(
            context=context,
            adapter=adapter,
            storage=storage,
            worker_id="worker-admin-feedback",
            plan_builder=lambda item, history: {
                "response_plan": [
                    {"chat_id": "telegram-admin", "text": "feedback from private-chat"},
                    {"chat_id": item["platform_chat_id"], "text": "feedback received"},
                ],
                "feedback_action": "clear",
            },
        )
        self.assertEqual(worker.process_once(), "sent")
        self.assertEqual(adapter.sent, [
            ("telegram-admin", "feedback from private-chat"),
            ("private-chat", "feedback received"),
        ])
        self.assertEqual(self.db.execute("""
            SELECT COUNT(*) AS n FROM platform_delivery_outbox
            WHERE platform_id='telegram' AND status='sent'
        """).fetchone()["n"], 2)

    def test_platform_worker_quarantines_ambiguous_provider_exception(self):
        class FailingAdapter:
            platform_id = "telegram"
            def send_message(self, chat_id, text, reply_markup=None):
                raise TimeoutError("network timeout")

        self._enqueue_platform_message()
        worker = PlatformWorker(
            context=PlatformRuntimeContext("telegram"),
            adapter=FailingAdapter(),
            storage=PlatformInboxStorage(self.db),
            worker_id="worker-2",
            plan_builder=lambda item, history: {
                "response_plan": [{"chat_id": item["platform_chat_id"], "text": "reply"}]
            },
        )
        self.assertEqual(worker.process_once(), "uncertain")
        receipt = self.db.execute("""
            SELECT status FROM platform_delivery_outbox
            WHERE platform_id='telegram' AND platform_queue_id='10'
        """).fetchone()
        self.assertEqual(receipt["status"], "uncertain")
        dead = self.db.execute("""
            SELECT status FROM platform_dead_letters
            WHERE platform_id='telegram' AND original_platform_queue_id='10'
        """).fetchone()
        self.assertEqual(dead["status"], "open")
        self.assertEqual(self.db.execute("""
            SELECT COUNT(*) AS n FROM platform_message_queue
            WHERE platform_id='telegram'
        """).fetchone()["n"], 0)

    def test_platform_worker_quarantines_plan_targeting_another_chat(self):
        class DeliveryAdapter:
            platform_id = "telegram"
            def send_message(self, chat_id, text, reply_markup=None):
                raise AssertionError("cross-chat delivery must never be attempted")

        self._enqueue_platform_message()
        worker = PlatformWorker(
            context=PlatformRuntimeContext("telegram"),
            adapter=DeliveryAdapter(),
            storage=PlatformInboxStorage(self.db),
            worker_id="worker-private-only",
            plan_builder=lambda item, history: {
                "response_plan": [{"chat_id": "some-other-chat", "text": "not allowed"}]
            },
        )
        self.assertEqual(worker.process_once(), "blocked")
        self.assertEqual(self.db.execute("""
            SELECT COUNT(*) AS n FROM platform_delivery_outbox
            WHERE platform_id='telegram'
        """).fetchone()["n"], 0)
        dead = self.db.execute("""
            SELECT last_error FROM platform_dead_letters
            WHERE platform_id='telegram'
        """).fetchone()
        self.assertIn("originating private chat", dead["last_error"])

    def test_platform_worker_rejects_adapter_from_another_platform(self):
        class WrongAdapter:
            platform_id = "rubika"
        with self.assertRaisesRegex(ValueError, "does not match"):
            PlatformWorker(
                context=PlatformRuntimeContext("telegram"),
                adapter=WrongAdapter(),
                storage=PlatformInboxStorage(self.db),
                worker_id="worker-3",
                plan_builder=lambda item, history: {},
            )

    def test_cancel_during_ai_planning_suppresses_response_and_keeps_cancel_command(self):
        self._enqueue_platform_message()
        context = PlatformRuntimeContext("telegram")
        storage = PlatformInboxStorage(self.db)

        class DeliveryAdapter:
            platform_id = "telegram"
            def __init__(self):
                self.sent = []
            def send_message(self, chat_id, text, reply_markup=None):
                self.sent.append((chat_id, text))
                return True

        adapter = DeliveryAdapter()

        def plan_builder(item, history):
            # Simulate the poller receiving /cancel while the AI responder is running.
            storage.persist_inbox_batch(
                context,
                [{
                    "update_id": "cancel-update",
                    "processed_at": 2.0,
                    "chat_id": item["platform_chat_id"],
                    "message_text": "/cancel",
                }],
                "cursor-after-cancel",
            )
            return {
                "response_plan": [{
                    "chat_id": item["platform_chat_id"],
                    "text": "this response must be suppressed",
                }],
                "history_user": item["message_text"],
                "history_assistant": "this response must be suppressed",
            }

        worker = PlatformWorker(
            context=context,
            adapter=adapter,
            storage=storage,
            worker_id="worker-cancel",
            plan_builder=plan_builder,
        )
        self.assertEqual(worker.process_once(), "cancelled")
        self.assertEqual(adapter.sent, [])
        rows = self.db.execute("""
            SELECT platform_queue_id, message_text, status
            FROM platform_message_queue
            WHERE platform_id='telegram'
            ORDER BY platform_queue_id
        """).fetchall()
        self.assertEqual(
            [(row["platform_queue_id"], row["message_text"], row["status"]) for row in rows],
            [("cancel-update", "/cancel", "pending")],
        )
        self.assertEqual(self.db.execute("""
            SELECT COUNT(*) AS n FROM platform_delivery_outbox
            WHERE platform_id='telegram' AND platform_queue_id='10'
        """).fetchone()["n"], 0)

    def test_cancel_between_plan_persistence_and_send_claim_blocks_provider_call(self):
        self._enqueue_platform_message()
        context = PlatformRuntimeContext("telegram")
        storage = PlatformInboxStorage(self.db)

        class DeliveryAdapter:
            platform_id = "telegram"
            def __init__(self):
                self.sent = []
            def send_message(self, chat_id, text, reply_markup=None):
                self.sent.append((chat_id, text))
                return True

        adapter = DeliveryAdapter()
        original_get_delivery = storage.get_delivery

        def get_delivery_then_cancel(ctx, queue_id, response_index):
            receipt = original_get_delivery(ctx, queue_id, response_index)
            storage.persist_inbox_batch(
                ctx,
                [{
                    "update_id": "cancel-at-send-boundary",
                    "processed_at": 3.0,
                    "chat_id": "private-chat",
                    "message_text": "/cancel",
                }],
                "cursor-after-boundary-cancel",
            )
            return receipt

        storage.get_delivery = get_delivery_then_cancel
        worker = PlatformWorker(
            context=context,
            adapter=adapter,
            storage=storage,
            worker_id="worker-cancel-boundary",
            plan_builder=lambda item, history: {
                "response_plan": [{
                    "chat_id": item["platform_chat_id"],
                    "text": "must not be sent",
                }]
            },
        )
        self.assertEqual(worker.process_once(), "cancelled")
        self.assertEqual(adapter.sent, [])
        receipt_count = self.db.execute("""
            SELECT COUNT(*) AS n FROM platform_delivery_outbox
            WHERE platform_id='telegram' AND platform_queue_id='10'
        """).fetchone()["n"]
        self.assertEqual(receipt_count, 1)
        receipt = self.db.execute("""
            SELECT status FROM platform_delivery_outbox
            WHERE platform_id='telegram' AND platform_queue_id='10'
        """).fetchone()
        self.assertEqual(receipt["status"], "cancelled")

        self.assertEqual(self.db.execute("""
            SELECT COUNT(*) AS n FROM platform_message_queue
            WHERE platform_id='telegram' AND platform_queue_id='10'
        """).fetchone()["n"], 0)
        self.assertEqual(self.db.execute("""
            SELECT COUNT(*) AS n FROM platform_cancel_requests
            WHERE platform_id='telegram' AND platform_queue_id='10'
        """).fetchone()["n"], 0)

    def test_poll_once_persists_platform_scoped_inbox_and_cursor(self):
        adapter = FakeAdapter(UpdateBatch(
            messages=(NormalizedMessage("telegram", 10, "chat-1", "hello"),),
            next_offset=11,
        ))
        times = iter((100.0, 101.0))
        poller = PlatformPoller(
            platform_id="telegram", adapter=adapter, db_factory=self.db_factory,
            owner_id="telegram-runtime-a", clock=lambda: next(times),
        )
        self.assertEqual(poller.poll_once(), 1)
        self.assertEqual(adapter.offsets, [None])
        self.assertEqual(get_platform_cursor(self.db, "telegram"), "11")
        row = self.db.execute("""
            SELECT platform_id, platform_queue_id, platform_chat_id, message_text
            FROM platform_message_queue
        """).fetchone()
        self.assertEqual(
            tuple(row), ("telegram", "10", "chat-1", "hello")
        )

    def test_poll_once_does_not_fetch_without_platform_lease(self):
        self.assertTrue(acquire_platform_runtime_lease(
            self.db, "rubika", "other-owner", 100.0, 180.0
        ))
        adapter = FakeAdapter(UpdateBatch((), None))
        poller = PlatformPoller(
            platform_id="rubika", adapter=adapter, db_factory=self.db_factory,
            owner_id="this-owner", clock=lambda: 101.0,
        )
        self.assertEqual(poller.poll_once(), 0)
        self.assertEqual(adapter.offsets, [])

    def test_poll_once_rejects_cross_platform_messages(self):
        adapter = FakeAdapter(UpdateBatch(
            messages=(NormalizedMessage("rubika", 5, "chat-1", "wrong platform"),),
            next_offset=6,
        ))
        times = iter((100.0, 101.0))
        poller = PlatformPoller(
            platform_id="telegram", adapter=adapter, db_factory=self.db_factory,
            owner_id="telegram-runtime-a", clock=lambda: next(times),
        )
        with self.assertRaisesRegex(PlatformPollingError, "cross-platform"):
            poller.poll_once()
        self.assertIsNone(get_platform_cursor(self.db, "telegram"))


if __name__ == "__main__":
    unittest.main()
