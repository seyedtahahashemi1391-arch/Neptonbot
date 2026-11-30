import sqlite3
import unittest
from contextlib import contextmanager

from platform_adapters import NormalizedMessage, UpdateBatch
from platform_poller import PlatformPoller, PlatformPollingError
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
            self.db, "bale", "other-owner", 100.0, 180.0
        ))
        adapter = FakeAdapter(UpdateBatch((), None))
        poller = PlatformPoller(
            platform_id="bale", adapter=adapter, db_factory=self.db_factory,
            owner_id="this-owner", clock=lambda: 101.0,
        )
        self.assertEqual(poller.poll_once(), 0)
        self.assertEqual(adapter.offsets, [])

    def test_poll_once_rejects_cross_platform_messages(self):
        adapter = FakeAdapter(UpdateBatch(
            messages=(NormalizedMessage("bale", 5, "chat-1", "wrong platform"),),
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
