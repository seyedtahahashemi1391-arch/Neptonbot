import sqlite3
import unittest

from platform_storage import (
    get_platform_cursor,
    mark_platform_update_processed,
    platform_transaction,
    set_platform_cursor,
)
from runtime_storage import (
    PlatformInboxStorage,
    PlatformRuntimeContext,
    PlatformRuntimeStorage,
)


class _MinimalStorage:
    """Structural sample proving the Protocol can be implemented without inheritance."""

    def persist_inbox_batch(self, context, updates, next_cursor):
        return True

    def claim_next(self, context, worker_id, now):
        return None

    def renew_claim(self, context, queue_id, worker_id, lease_until):
        return True

    def persist_response_plan(
        self, context, queue_id, worker_id, response_plan, lease_until,
        history_user=None, history_assistant=None, clear_history=False,
        feedback_action=None,
    ):
        return True

    def get_delivery(self, context, queue_id, response_index):
        return None

    def transition_delivery(
        self, context, queue_id, response_index, expected_status,
        new_status, reason=None,
    ):
        return True

    def advance_response(self, context, queue_id, worker_id, response_index):
        return True

    def complete_item(self, context, queue_id, worker_id):
        return True

    def retry_item(self, context, queue_id, worker_id, retry_at, reason):
        return True

    def move_to_dead_letter(self, context, queue_id, worker_id, reason):
        return None

    def get_history(self, context, chat_id, limit):
        return []

    def consume_request_limit(
        self, context, chat_id, queue_id, now, max_requests, window_seconds
    ):
        return "allowed"

    def set_feedback_pending(self, context, chat_id, pending):
        return None

    def get_admin_chat_id(self, context):
        return None

    def is_cancel_requested(self, context, queue_id):
        return False

    def cancel_item(self, context, queue_id, worker_id):
        return False

    def set_admin_chat_id(self, context, chat_id):
        return True


class RuntimeStorageContractTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("""
            CREATE TABLE platform_polling_state (
                platform_id TEXT PRIMARY KEY, cursor TEXT, updated_at REAL NOT NULL
            )
        """)
        self.db.execute("""
            CREATE TABLE platform_processed_updates (
                platform_id TEXT NOT NULL, update_id TEXT NOT NULL,
                processed_at REAL NOT NULL, PRIMARY KEY(platform_id, update_id)
            )
        """)

    def tearDown(self):
        self.db.close()

    def test_platform_context_requires_explicit_normalized_identity(self):
        self.assertEqual(PlatformRuntimeContext("soroush").platform_id, "soroush")
        self.assertEqual(PlatformRuntimeContext("rubika").platform_id, "rubika")
        for invalid in ("", "Soroush", "soroush plus", "soroush:1", None):
            with self.subTest(platform_id=invalid):
                with self.assertRaises(ValueError):
                    PlatformRuntimeContext(invalid)

    def test_storage_protocol_is_structural(self):
        self.assertIsInstance(_MinimalStorage(), PlatformRuntimeStorage)

    def test_inbox_deduplication_and_cursor_commit_atomically(self):
        context = PlatformRuntimeContext("rubika")
        with platform_transaction(self.db):
            inserted = mark_platform_update_processed(
                self.db, context.platform_id, "provider-update-A9", 10.0
            )
            set_platform_cursor(
                self.db, context.platform_id, "opaque/next?cursor=A9", 10.0
            )
        self.assertTrue(inserted)
        self.assertEqual(
            get_platform_cursor(self.db, "rubika"), "opaque/next?cursor=A9"
        )
        self.assertEqual(
            self.db.execute("""
                SELECT COUNT(*) AS n FROM platform_processed_updates
                WHERE platform_id='rubika' AND update_id='provider-update-A9'
            """).fetchone()["n"],
            1,
        )

    def test_cursor_does_not_advance_when_inbox_transaction_rolls_back(self):
        with self.assertRaisesRegex(RuntimeError, "simulated persistence failure"):
            with platform_transaction(self.db):
                mark_platform_update_processed(
                    self.db, "soroush", "501", 11.0
                )
                set_platform_cursor(self.db, "soroush", "502", 11.0)
                raise RuntimeError("simulated persistence failure")

        self.assertIsNone(get_platform_cursor(self.db, "soroush"))
        self.assertEqual(
            self.db.execute(
                "SELECT COUNT(*) AS n FROM platform_processed_updates"
            ).fetchone()["n"],
            0,
        )

    def test_nested_transaction_is_rejected_without_stealing_outer_ownership(self):
        self.db.execute("BEGIN")
        try:
            with self.assertRaisesRegex(RuntimeError, "nested transactions"):
                with platform_transaction(self.db):
                    self.fail("nested transaction body must not execute")
            self.assertTrue(self.db.in_transaction)
            self.db.rollback()
        finally:
            if self.db.in_transaction:
                self.db.rollback()





class PlatformInboxAdapterTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("""
            CREATE TABLE platform_polling_state (
                platform_id TEXT PRIMARY KEY, cursor TEXT, updated_at REAL NOT NULL
            )
        """)
        self.db.execute("""
            CREATE TABLE platform_processed_updates (
                platform_id TEXT NOT NULL, update_id TEXT NOT NULL,
                processed_at REAL NOT NULL, PRIMARY KEY(platform_id, update_id)
            )
        """)
        self.db.execute("""
            CREATE TABLE platform_conversation_history (
                platform_id TEXT NOT NULL, platform_chat_id TEXT NOT NULL,
                entry_id TEXT NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL,
                created_at REAL NOT NULL, PRIMARY KEY(platform_id, entry_id)
            )
        """)
        self.db.execute("""
            CREATE TABLE platform_feedback_pending (
                platform_id TEXT NOT NULL, platform_chat_id TEXT NOT NULL,
                PRIMARY KEY(platform_id, platform_chat_id)
            )
        """)
        self.db.execute("""
            CREATE TABLE platform_cancel_requests (
                platform_id TEXT NOT NULL, platform_queue_id TEXT NOT NULL,
                requested_at REAL NOT NULL,
                PRIMARY KEY(platform_id, platform_queue_id)
            )
        """)
        self.db.execute("""
            CREATE TABLE platform_admin_identity (
                platform_id TEXT PRIMARY KEY, platform_chat_id TEXT NOT NULL
            )
        """)
        self.db.execute("""
            CREATE TABLE platform_message_queue (
                platform_id TEXT NOT NULL, platform_queue_id TEXT NOT NULL,
                update_id TEXT, platform_chat_id TEXT NOT NULL DEFAULT 'chat',
                message_text TEXT NOT NULL DEFAULT 'message',
                queued_at REAL NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL, retry_at REAL NOT NULL DEFAULT 0, last_error TEXT,
                locked_by TEXT, response_plan TEXT,
                response_index INTEGER NOT NULL DEFAULT 0, history_user TEXT,
                history_assistant TEXT, clear_history INTEGER NOT NULL DEFAULT 0,
                feedback_action TEXT, lease_until REAL NOT NULL DEFAULT 0,
                PRIMARY KEY(platform_id, platform_queue_id)
            )
        """)
        self.db.execute("""
            CREATE TABLE platform_delivery_outbox (
                platform_id TEXT NOT NULL, platform_queue_id TEXT NOT NULL,
                response_index INTEGER NOT NULL, platform_chat_id TEXT NOT NULL,
                message_text TEXT NOT NULL, reply_markup TEXT,
                status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL, updated_at REAL NOT NULL, last_error TEXT,
                PRIMARY KEY(platform_id, platform_queue_id, response_index)
            )
        """)
        self.db.execute("""
            CREATE TABLE platform_dead_letters (
                platform_id TEXT NOT NULL, platform_dead_letter_id TEXT NOT NULL,
                original_platform_queue_id TEXT, update_id TEXT,
                platform_chat_id TEXT NOT NULL, message_text TEXT NOT NULL,
                response_plan TEXT, response_index INTEGER NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL, last_error TEXT, failed_at REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'open', requeued_at REAL,
                requeued_platform_queue_id TEXT,
                PRIMARY KEY(platform_id, platform_dead_letter_id)
            )
        """)
        self.storage = PlatformInboxStorage(self.db)
        self.context = PlatformRuntimeContext("rubika")

    def tearDown(self):
        self.db.close()

    def test_adapter_commits_deduplicated_updates_and_cursor(self):
        from platform_storage import get_platform_cursor

        result = self.storage.persist_inbox_batch(
            self.context,
            [
                {"update_id": "u-1", "processed_at": 1.0},
                {"update_id": "u-2", "processed_at": 2.0},
                {"update_id": "u-1", "processed_at": 3.0},
            ],
            "opaque/provider/cursor-2",
        )
        self.assertTrue(result)
        self.assertEqual(get_platform_cursor(self.db, "rubika"), "opaque/provider/cursor-2")
        count = self.db.execute(
            "SELECT COUNT(*) AS n FROM platform_processed_updates WHERE platform_id='rubika'"
        ).fetchone()["n"]
        self.assertEqual(count, 2)

    def test_invalid_batch_rolls_back_all_rows_and_cursor(self):
        from platform_storage import get_platform_cursor

        with self.assertRaisesRegex(ValueError, "update_id"):
            self.storage.persist_inbox_batch(
                self.context,
                [
                    {"update_id": "valid", "processed_at": 1.0},
                    {"update_id": True, "processed_at": 2.0},
                ],
                "must-not-commit",
            )
        self.assertIsNone(get_platform_cursor(self.db, "rubika"))
        count = self.db.execute(
            "SELECT COUNT(*) AS n FROM platform_processed_updates WHERE platform_id='rubika'"
        ).fetchone()["n"]
        self.assertEqual(count, 0)

    def test_adapter_rejects_non_finite_timestamps(self):
        with self.assertRaisesRegex(ValueError, "finite"):
            self.storage.persist_inbox_batch(
                self.context, [{"update_id": "u", "processed_at": float("nan")}], "cursor"
            )


    def test_platform_history_is_scoped_limited_and_chronological(self):
        from platform_storage import get_platform_history

        self.db.executemany("""
            INSERT INTO platform_conversation_history(
                platform_id, platform_chat_id, entry_id, role, content, created_at
            ) VALUES(?, ?, ?, ?, ?, ?)
        """, [
            ("rubika", "chat-1", "e1", "user", "first", 1.0),
            ("rubika", "chat-1", "e2", "assistant", "second", 2.0),
            ("rubika", "chat-1", "e3", "user", "third", 3.0),
            ("soroush", "chat-1", "e4", "user", "other platform", 4.0),
            ("rubika", "chat-2", "e5", "user", "other chat", 5.0),
        ])
        self.assertEqual(
            self.storage.get_history(self.context, "chat-1", 2),
            [
                {"role": "assistant", "content": "second"},
                {"role": "user", "content": "third"},
            ],
        )
        self.assertEqual(
            get_platform_history(self.db, "soroush", "chat-1", 10),
            [{"role": "user", "content": "other platform"}],
        )

    def test_platform_feedback_state_is_scoped_and_idempotent(self):
        from platform_storage import is_platform_feedback_pending

        self.storage.set_feedback_pending(self.context, "chat-1", True)
        self.storage.set_feedback_pending(self.context, "chat-1", True)
        self.assertTrue(is_platform_feedback_pending(self.db, "rubika", "chat-1"))
        self.assertFalse(is_platform_feedback_pending(self.db, "soroush", "chat-1"))
        self.storage.set_feedback_pending(self.context, "chat-1", False)
        self.assertFalse(is_platform_feedback_pending(self.db, "rubika", "chat-1"))

    def test_platform_admin_identity_is_scoped_and_validated(self):
        self.assertTrue(self.storage.set_admin_chat_id(self.context, "admin-rubika"))
        self.assertEqual(self.storage.get_admin_chat_id(self.context), "admin-rubika")
        self.assertIsNone(self.storage.get_admin_chat_id(PlatformRuntimeContext("soroush")))
        self.assertTrue(self.storage.set_admin_chat_id(self.context, None))
        self.assertIsNone(self.storage.get_admin_chat_id(self.context))

    def test_platform_history_rejects_invalid_limit(self):
        for limit in (0, -1, True, 1.5):
            with self.subTest(limit=limit):
                with self.assertRaises(ValueError):
                    self.storage.get_history(self.context, "chat-1", limit)


    def test_delivery_adapter_compare_and_set_and_uncertain_quarantine(self):
        self.db.execute("""
            INSERT INTO platform_delivery_outbox(
                platform_id, platform_queue_id, response_index, platform_chat_id,
                message_text, status, attempts, created_at, updated_at
            ) VALUES('rubika', 'q-1', 0, 'chat-1', 'reply', 'pending', 0, 1, 1)
        """)
        self.assertTrue(self.storage.transition_delivery(
            self.context, "q-1", 0, "pending", "sending"
        ))
        sending = self.storage.get_delivery(self.context, "q-1", 0)
        self.assertEqual(sending["status"], "sending")
        self.assertEqual(sending["attempts"], 1)
        self.assertFalse(self.storage.transition_delivery(
            self.context, "q-1", 0, "pending", "sending"
        ))
        self.assertTrue(self.storage.transition_delivery(
            self.context, "q-1", 0, "sending", "uncertain", "provider timeout"
        ))
        uncertain = self.storage.get_delivery(self.context, "q-1", 0)
        self.assertEqual(uncertain["status"], "uncertain")
        self.assertEqual(uncertain["last_error"], "provider timeout")
        with self.assertRaisesRegex(ValueError, "uncertain deliveries"):
            self.storage.transition_delivery(
                self.context, "q-1", 0, "uncertain", "pending", "retry"
            )
        self.assertEqual(
            self.storage.get_delivery(self.context, "q-1", 0)["status"],
            "uncertain",
        )

    def test_delivery_adapter_only_allows_definite_retry_from_sending(self):
        self.db.executemany("""
            INSERT INTO platform_delivery_outbox(
                platform_id, platform_queue_id, response_index, platform_chat_id,
                message_text, status, attempts, created_at, updated_at
            ) VALUES(?, ?, 0, 'chat', 'reply', ?, 1, 1, 1)
        """, [
            ("rubika", "q-safe", "sending"),
            ("soroush", "q-other-platform", "pending"),
        ])
        self.assertTrue(self.storage.transition_delivery(
            self.context, "q-safe", 0, "sending", "pending", "definite rejection"
        ))
        self.assertEqual(
            self.storage.get_delivery(self.context, "q-safe", 0)["last_error"],
            "definite rejection",
        )
        self.assertIsNone(self.storage.get_delivery(self.context, "q-other-platform", 0))
        with self.assertRaises(ValueError):
            self.storage.transition_delivery(
                self.context, "q-safe", 0, "pending", "sent"
            )

    def test_delivery_adapter_validates_identity_and_index(self):
        with self.assertRaises(ValueError):
            self.storage.get_delivery(self.context, "q", -1)
        with self.assertRaises(ValueError):
            self.storage.transition_delivery(self.context, "q", True, "pending", "sending")


    def test_response_plan_persists_atomically_for_current_worker(self):
        import json
        self.db.execute("""
            INSERT INTO platform_message_queue(
                platform_id, platform_queue_id, status, locked_by
            ) VALUES('rubika', 'q-plan', 'processing', 'worker-1')
        """)
        self.db.commit()
        plan = [
            {"chat_id": "chat-1", "text": "first", "reply_markup": {"keyboard": []}},
            {"chat_id": 42, "text": "second"},
        ]
        lease_until = 123456.0
        self.assertTrue(self.storage.persist_response_plan(
            self.context, "q-plan", "worker-1", plan, lease_until,
            history_user="question", history_assistant="answer",
            clear_history=True, feedback_action="set",
        ))
        queue = self.db.execute("""
            SELECT response_plan, response_index, history_user, history_assistant,
                   clear_history, feedback_action, lease_until
            FROM platform_message_queue
            WHERE platform_id='rubika' AND platform_queue_id='q-plan'
        """).fetchone()
        self.assertEqual(json.loads(queue["response_plan"]), plan)
        self.assertEqual(queue["response_index"], 0)
        self.assertEqual(queue["history_user"], "question")
        self.assertEqual(queue["history_assistant"], "answer")
        self.assertEqual(queue["clear_history"], 1)
        self.assertEqual(queue["feedback_action"], "set")
        self.assertEqual(queue["lease_until"], lease_until)
        rows = self.db.execute("""
            SELECT response_index, platform_chat_id, message_text, reply_markup, status
            FROM platform_delivery_outbox
            WHERE platform_id='rubika' AND platform_queue_id='q-plan'
            ORDER BY response_index
        """).fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["platform_chat_id"], "chat-1")
        self.assertEqual(rows[0]["status"], "pending")
        self.assertEqual(json.loads(rows[0]["reply_markup"]), {"keyboard": []})
        self.assertEqual(rows[1]["platform_chat_id"], "42")
        # A second plan cannot overwrite an existing plan or reset receipts.
        self.assertFalse(self.storage.persist_response_plan(
            self.context, "q-plan", "worker-1",
            [{"chat_id": "chat-1", "text": "replacement"}], lease_until + 1,
        ))
        self.assertEqual(
            self.storage.get_delivery(self.context, "q-plan", 0)["message_text"],
            "first",
        )

    def test_response_plan_rejects_stale_worker_and_invalid_input_without_writes(self):
        self.db.executemany("""
            INSERT INTO platform_message_queue(
                platform_id, platform_queue_id, status, locked_by
            ) VALUES('rubika', ?, 'processing', ?)
        """, [("q-stale", "worker-current"), ("q-invalid", "worker-1")])
        self.db.commit()
        self.assertFalse(self.storage.persist_response_plan(
            self.context, "q-stale", "worker-old",
            [{"chat_id": "chat", "text": "no"}], 123.0,
        ))
        with self.assertRaisesRegex(ValueError, "chat_id"):
            self.storage.persist_response_plan(
                self.context, "q-invalid", "worker-1",
                [{"chat_id": "", "text": "invalid"}], 123.0,
            )
        row = self.db.execute("""
            SELECT response_plan FROM platform_message_queue
            WHERE platform_id='rubika' AND platform_queue_id='q-invalid'
        """).fetchone()
        self.assertIsNone(row["response_plan"])
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) AS n FROM platform_delivery_outbox").fetchone()["n"],
            0,
        )

    def test_response_plan_rejects_invalid_markup_and_feedback_action(self):
        self.db.execute("""
            INSERT INTO platform_message_queue(
                platform_id, platform_queue_id, status, locked_by
            ) VALUES('rubika', 'q-invalid-markup', 'processing', 'worker-1')
        """)
        self.db.commit()
        with self.assertRaisesRegex(ValueError, "reply_markup"):
            self.storage.persist_response_plan(
                self.context, "q-invalid-markup", "worker-1",
                [{"chat_id": "chat", "text": "hello", "reply_markup": object()}],
                123.0,
            )
        with self.assertRaisesRegex(ValueError, "feedback_action"):
            self.storage.persist_response_plan(
                self.context, "q-invalid-markup", "worker-1",
                [{"chat_id": "chat", "text": "hello"}], 123.0,
                feedback_action="delete",
            )


    def test_claim_renewal_requires_current_worker_and_processing_state(self):
        import time
        now = time.time()
        self.db.execute("""
            INSERT INTO platform_message_queue(
                platform_id, platform_queue_id, status, locked_by, lease_until
            ) VALUES('rubika', 'q-lease', 'processing', 'worker-1', ?)
        """, (now + 10,))
        self.db.commit()
        self.assertTrue(self.storage.renew_claim(
            self.context, "q-lease", "worker-1", now + 120
        ))
        row = self.db.execute("""
            SELECT lease_until FROM platform_message_queue
            WHERE platform_id='rubika' AND platform_queue_id='q-lease'
        """).fetchone()
        self.assertEqual(row["lease_until"], now + 120)
        self.db.commit()
        self.assertFalse(self.storage.renew_claim(
            self.context, "q-lease", "worker-old", now + 180
        ))
        self.assertFalse(self.storage.renew_claim(
            PlatformRuntimeContext("soroush"), "q-lease", "worker-1", now + 180
        ))

    def test_claim_renewal_rejects_non_future_or_invalid_lease(self):
        import time
        now = time.time()
        for value in (True, float("inf"), float("nan"), now - 1):
            with self.subTest(lease_until=value):
                with self.assertRaises(ValueError):
                    self.storage.renew_claim(
                        self.context, "q-missing", "worker-1", value
                    )


    def test_claim_next_preserves_per_chat_fifo_and_returns_claimed_lease(self):
        rows = [
            ("rubika", "10", "chat-a", 1.0, "pending", 0.0),
            ("rubika", "2", "chat-a", 1.0, "pending", 0.0),
            ("rubika", "3", "chat-b", 1.0, "pending", 0.0),
            ("soroush", "1", "chat-x", 1.0, "pending", 0.0),
        ]
        self.db.executemany("""
            INSERT INTO platform_message_queue(
                platform_id, platform_queue_id, platform_chat_id, queued_at,
                status, retry_at
            ) VALUES(?, ?, ?, ?, ?, ?)
        """, rows)
        self.db.commit()
        first = self.storage.claim_next(self.context, "worker-1", 100.0)
        self.assertEqual(first["platform_queue_id"], "2")
        self.assertEqual(first["status"], "processing")
        self.assertEqual(first["locked_by"], "worker-1")
        self.assertEqual(first["lease_until"], 700.0)
        self.db.commit()
        second = self.storage.claim_next(self.context, "worker-2", 101.0)
        self.assertEqual(second["platform_queue_id"], "3")
        self.db.commit()
        third = self.storage.claim_next(self.context, "worker-3", 102.0)
        self.assertIsNone(third)
        # Later same-chat item remains blocked until its predecessor is gone.
        self.db.execute("""
            DELETE FROM platform_message_queue
            WHERE platform_id='rubika' AND platform_queue_id='2'
        """)
        self.db.commit()
        fourth = self.storage.claim_next(self.context, "worker-4", 103.0)
        self.assertEqual(fourth["platform_queue_id"], "10")

    def test_claim_next_respects_retry_time_and_recovers_expired_claim(self):
        self.db.executemany("""
            INSERT INTO platform_message_queue(
                platform_id, platform_queue_id, platform_chat_id, queued_at,
                status, retry_at, locked_by, lease_until
            ) VALUES('rubika', ?, ?, ?, ?, ?, ?, ?)
        """, [
            ("retry", "chat-retry", 1.0, "pending", 150.0, None, 0.0),
            ("expired", "chat-expired", 2.0, "processing", 0.0, "old-worker", 50.0),
        ])
        self.db.commit()
        claimed = self.storage.claim_next(self.context, "worker-new", 100.0)
        self.assertEqual(claimed["platform_queue_id"], "expired")
        row = self.db.execute("""
            SELECT status, locked_by, lease_until FROM platform_message_queue
            WHERE platform_id='rubika' AND platform_queue_id='expired'
        """).fetchone()
        self.assertEqual(row["status"], "processing")
        self.assertEqual(row["locked_by"], "worker-new")
        self.assertEqual(row["lease_until"], 700.0)
        self.db.commit()
        self.assertIsNone(self.storage.claim_next(self.context, "worker-next", 101.0))

    def test_claim_next_validates_worker_and_timestamp(self):
        for worker_id, now in (("", 100.0), ("worker", float("nan")), ("worker", True)):
            with self.subTest(worker_id=worker_id, now=now):
                with self.assertRaises(ValueError):
                    self.storage.claim_next(self.context, worker_id, now)


    def test_complete_item_commits_history_feedback_and_deletion_atomically(self):
        import json
        self.db.execute("""
            INSERT INTO platform_message_queue(
                platform_id, platform_queue_id, platform_chat_id, message_text,
                status, locked_by, response_plan, response_index, history_user,
                history_assistant, feedback_action
            ) VALUES('rubika', 'q-done', 'chat-1', 'hello', 'processing',
                     'worker-1', ?, 1, 'question', 'answer', 'set')
        """, (json.dumps([{"chat_id":"chat-1","text":"reply"}]),))
        self.db.execute("""
            INSERT INTO platform_delivery_outbox(
                platform_id, platform_queue_id, response_index, platform_chat_id,
                message_text, status, created_at, updated_at
            ) VALUES('rubika','q-done',0,'chat-1','reply','sent',1,2)
        """)
        self.db.commit()
        self.assertTrue(self.storage.complete_item(self.context, "q-done", "worker-1"))
        self.db.commit()
        self.assertEqual(self.db.execute("SELECT COUNT(*) n FROM platform_message_queue").fetchone()["n"],0)
        history=self.db.execute("""
            SELECT role,content FROM platform_conversation_history
            WHERE platform_id='rubika' AND platform_chat_id='chat-1'
            ORDER BY created_at,entry_id
        """).fetchall()
        self.assertEqual([(x["role"],x["content"]) for x in history],[("user","question"),("assistant","answer")])
        self.assertEqual(self.db.execute("""
            SELECT COUNT(*) n FROM platform_feedback_pending
            WHERE platform_id='rubika' AND platform_chat_id='chat-1'
        """).fetchone()["n"],1)

    def test_complete_item_refuses_unsent_or_unowned_work(self):
        import json
        self.db.execute("""
            INSERT INTO platform_message_queue(
                platform_id,platform_queue_id,platform_chat_id,status,locked_by,
                response_plan,response_index
            ) VALUES('rubika','q-incomplete','chat','processing','worker-1',?,1)
        """,(json.dumps([{"chat_id":"chat","text":"x"}]),))
        self.db.commit()
        self.assertFalse(self.storage.complete_item(self.context,"q-incomplete","worker-1"))
        self.assertFalse(self.storage.complete_item(self.context,"q-incomplete","worker-old"))
        self.assertEqual(self.db.execute("SELECT COUNT(*) n FROM platform_message_queue").fetchone()["n"],1)

    def test_retry_refuses_any_possibly_delivered_receipt(self):
        self.db.execute("""
            INSERT INTO platform_message_queue(platform_id,platform_queue_id,status,locked_by)
            VALUES('rubika','q-retry','processing','worker-1')
        """)
        self.db.execute("""
            INSERT INTO platform_delivery_outbox(
                platform_id,platform_queue_id,response_index,platform_chat_id,
                message_text,status,created_at,updated_at
            ) VALUES('rubika','q-retry',0,'chat','x','sent',1,1)
        """)
        self.db.commit()
        self.assertFalse(self.storage.retry_item(self.context,"q-retry","worker-1",200,"temporary"))
        row=self.db.execute("SELECT status,locked_by FROM platform_message_queue WHERE platform_queue_id='q-retry'").fetchone()
        self.assertEqual((row["status"],row["locked_by"]),("processing","worker-1"))

    def test_retry_releases_owned_item_when_no_delivery_started(self):
        self.db.execute("""
            INSERT INTO platform_message_queue(platform_id,platform_queue_id,status,locked_by)
            VALUES('rubika','q-retry-safe','processing','worker-1')
        """)
        self.db.commit()
        self.assertTrue(self.storage.retry_item(self.context,"q-retry-safe","worker-1",200,"temporary"))
        row=self.db.execute("SELECT status,locked_by,retry_at,attempts,last_error FROM platform_message_queue WHERE platform_queue_id='q-retry-safe'").fetchone()
        self.assertEqual((row["status"],row["locked_by"],row["retry_at"],row["attempts"],row["last_error"]),("pending",None,200.0,1,"temporary"))

    def test_dead_letter_preserves_plan_and_does_not_rewrite_delivery_receipt(self):
        import json
        self.db.execute("""
            INSERT INTO platform_message_queue(
                platform_id,platform_queue_id,update_id,platform_chat_id,message_text,
                status,locked_by,response_plan,response_index,attempts
            ) VALUES('rubika','q-dead','u1','chat','hello','processing','worker-1',?,1,2)
        """,(json.dumps([{"chat_id":"chat","text":"part"}]),))
        self.db.execute("""
            INSERT INTO platform_delivery_outbox(
                platform_id,platform_queue_id,response_index,platform_chat_id,
                message_text,status,created_at,updated_at
            ) VALUES('rubika','q-dead',0,'chat','part','uncertain',1,2)
        """)
        self.db.commit()
        moved=self.storage.move_to_dead_letter(self.context,"q-dead","worker-1","provider outcome unknown")
        self.assertEqual(moved["platform_dead_letter_id"],"queue:q-dead")
        dead=self.db.execute("SELECT * FROM platform_dead_letters WHERE platform_id='rubika'").fetchone()
        self.assertEqual(dead["response_index"],1)
        self.assertEqual(dead["attempts"],3)
        self.assertEqual(dead["last_error"],"provider outcome unknown")
        self.assertEqual(self.db.execute("SELECT COUNT(*) n FROM platform_message_queue").fetchone()["n"],0)
        self.assertEqual(self.db.execute("SELECT status FROM platform_delivery_outbox WHERE platform_queue_id='q-dead'").fetchone()["status"],"uncertain")

    def test_expired_sending_receipt_is_quarantined_not_reclaimed(self):
        self.db.execute("""
            INSERT INTO platform_message_queue(
                platform_id,platform_queue_id,platform_chat_id,queued_at,status,
                locked_by,lease_until
            ) VALUES('rubika','q-expired-send','chat',1,'processing','old-worker',10)
        """)
        self.db.execute("""
            INSERT INTO platform_delivery_outbox(
                platform_id,platform_queue_id,response_index,platform_chat_id,
                message_text,status,created_at,updated_at
            ) VALUES('rubika','q-expired-send',0,'chat','possibly sent','sending',1,1)
        """)
        self.db.commit()
        self.assertIsNone(self.storage.claim_next(self.context,"worker-new",100))
        queue=self.db.execute("SELECT status,locked_by,last_error FROM platform_message_queue WHERE platform_queue_id='q-expired-send'").fetchone()
        receipt=self.db.execute("SELECT status FROM platform_delivery_outbox WHERE platform_queue_id='q-expired-send'").fetchone()
        self.assertEqual(queue["status"],"blocked")
        self.assertIsNone(queue["locked_by"])
        self.assertEqual(receipt["status"],"uncertain")


    def test_advance_response_requires_sent_receipt_and_current_worker(self):
        import json
        self.db.execute("""
            INSERT INTO platform_message_queue(
                platform_id,platform_queue_id,platform_chat_id,queued_at,status,
                locked_by,response_plan,response_index
            ) VALUES('rubika','q-advance','chat',1,'processing','worker-1',?,0)
        """,(json.dumps([
            {"chat_id":"chat","text":"one"},
            {"chat_id":"chat","text":"two"},
        ]),))
        self.db.execute("""
            INSERT INTO platform_delivery_outbox(
                platform_id,platform_queue_id,response_index,platform_chat_id,
                message_text,status,created_at,updated_at
            ) VALUES('rubika','q-advance',0,'chat','one','pending',1,1)
        """)
        self.db.commit()
        self.assertFalse(self.storage.advance_response(self.context,"q-advance","worker-1",0))
        self.assertFalse(self.storage.advance_response(self.context,"q-advance","worker-old",0))
        self.db.execute("""
            UPDATE platform_delivery_outbox SET status='sent'
            WHERE platform_id='rubika' AND platform_queue_id='q-advance' AND response_index=0
        """)
        self.db.commit()
        self.assertTrue(self.storage.advance_response(self.context,"q-advance","worker-1",0))
        row=self.db.execute("""
            SELECT response_index FROM platform_message_queue
            WHERE platform_id='rubika' AND platform_queue_id='q-advance'
        """).fetchone()
        self.assertEqual(row["response_index"],1)
        self.assertFalse(self.storage.advance_response(self.context,"q-advance","worker-1",0))
        self.assertFalse(self.storage.advance_response(self.context,"q-advance","worker-1",1))

    def test_advance_response_is_platform_scoped_and_validates_index(self):
        import json
        self.db.execute("""
            INSERT INTO platform_message_queue(
                platform_id,platform_queue_id,platform_chat_id,queued_at,status,
                locked_by,response_plan,response_index
            ) VALUES('rubika','q-advance-scope','chat',1,'processing','worker-1',?,0)
        """,(json.dumps([{"chat_id":"chat","text":"one"}]),))
        self.db.execute("""
            INSERT INTO platform_delivery_outbox(
                platform_id,platform_queue_id,response_index,platform_chat_id,
                message_text,status,created_at,updated_at
            ) VALUES('rubika','q-advance-scope',0,'chat','one','sent',1,1)
        """)
        self.db.commit()
        self.assertFalse(self.storage.advance_response(
            PlatformRuntimeContext("soroush"),"q-advance-scope","worker-1",0
        ))
        with self.assertRaises(ValueError):
            self.storage.advance_response(self.context,"q-advance-scope","worker-1",True)


    def test_adapter_enqueues_platform_message_updates(self):
        from platform_storage import get_platform_cursor
        self.storage.persist_inbox_batch(
            self.context,
            [
                {"update_id":"message-1","processed_at":10.0,
                 "chat_id":"chat-1","message_text":"hello"},
                {"update_id":"event-2","processed_at":11.0},
            ],
            "provider-cursor-3",
        )
        row=self.db.execute("""
            SELECT platform_queue_id,platform_chat_id,message_text,status
            FROM platform_message_queue
            WHERE platform_id='rubika'
        """).fetchone()
        self.assertEqual(
            (row["platform_queue_id"],row["platform_chat_id"],row["message_text"],row["status"]),
            ("message-1","chat-1","hello","pending"),
        )
        self.assertEqual(get_platform_cursor(self.db,"rubika"),"provider-cursor-3")


if __name__ == "__main__":
    unittest.main()
