"""PostgreSQL integration smoke tests for the production database adapter.

This file is run in a dedicated CI job against an ephemeral PostgreSQL service.
It is intentionally not named test_*.py because the regular unit suite forces
SQLite mode for its isolated fixtures.
"""
import json
import os
import time
import unittest
import uuid
from unittest.mock import patch

os.environ.setdefault("BOT_TOKEN", "ci-test-token")
os.environ.setdefault("CLOUDFLARE_ACCOUNT_ID", "ci-test-account")
os.environ.setdefault("CLOUDFLARE_API_TOKEN", "ci-test-token")
os.environ.setdefault("NEPTON_DISABLE_AUTOSTART", "1")
os.environ.setdefault("NEPTON_AI_MODE", "rules")
os.environ.setdefault("SENTRY_DSN", "")

import bot


class PostgreSQLIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not bot.USE_POSTGRES:
            raise RuntimeError("PostgreSQL integration tests require DATABASE_URL")
        bot.init_database()
        bot.init_database()  # migrations must be safe to repeat
        cls.suffix = uuid.uuid4().hex[:12]

    def setUp(self):
        # The CI database is shared by methods in this test class. Clear
        # message-related legacy and shadow fixtures before every test so
        # platform-only adapter fixtures cannot leak into live-path recovery.
        with bot.db_connect() as db:
            for table in (
                "message_queue",
                "delivery_outbox",
                "processed_updates",
                "dead_letters",
                "conversation_history",
                "feedback_pending",
                "platform_message_queue",
                "platform_delivery_outbox",
                "platform_processed_updates",
                "platform_dead_letters",
                "platform_conversation_history",
                "platform_feedback_pending",
                "platform_request_limits",
                "platform_polling_state",
                "platform_cancel_requests",
                "platform_runtime_leases",
                "bot_state",
            ):
                db.execute(f"DELETE FROM {table}")

    def _chat_id(self, label):
        return f"pg-ci-{self.suffix}-{label}"

    def _update_id(self):
        return int(time.time() * 1000) + int(uuid.uuid4().hex[:4], 16)

    def test_admin_identity_round_trip_uses_persistent_state(self):
        admin_chat = self._chat_id("admin")
        self.assertTrue(bot.db_set_admin_chat_id(admin_chat))
        bot.load_persistent_runtime_state()
        self.assertEqual(bot.get_admin_chat_id(), admin_chat)

    def test_a_queue_outbox_and_completion_lifecycle(self):
        chat_id = self._chat_id("outbox")
        update_id = self._update_id()
        self.assertTrue(
            bot.db_enqueue_updates(
                [(update_id, chat_id, "postgres integration message")],
                update_id + 1,
            )
        )

        item = bot.db_claim_next_message("postgres-ci-worker")
        self.assertIsNotNone(item)
        self.assertEqual(item["chat_id"], chat_id)

        response_plan = [{"chat_id": chat_id, "text": "postgres integration reply"}]
        self.assertTrue(
            bot.db_prepare_response_plan(
                item["id"],
                "postgres-ci-worker",
                response_plan,
                history_user="postgres integration message",
                history_assistant="postgres integration reply",
            )
        )
        receipt = bot.db_get_delivery_state(item["id"], 0)
        self.assertEqual(receipt["status"], "pending")
        self.assertTrue(bot.db_mark_delivery_sending(item["id"], 0))
        self.assertTrue(bot.db_mark_delivery_sent(item["id"], 0))
        self.assertTrue(bot.db_advance_response(item["id"], "postgres-ci-worker", 0))
        self.assertTrue(bot.db_finish_message(item["id"], "postgres-ci-worker"))

        self.assertEqual(bot.db_get_delivery_state(item["id"], 0)["status"], "sent")
        stats = bot.db_queue_stats()
        self.assertGreaterEqual(stats["outbox_sent"], 1)
        self.assertEqual(stats["outbox_pending"], 0)
        self.assertEqual(stats["processing_messages"], 0)
        history = bot.get_history(chat_id)
        self.assertEqual([entry["role"] for entry in history], ["user", "assistant"])
        self.assertEqual(bot.db_get_offset(), update_id + 1)


    def test_soroush_cancel_suppresses_ai_response_on_postgres(self):
        chat_id = self._chat_id("cancel")
        update_id = self._update_id()
        self.assertTrue(bot.db_enqueue_updates(
            [(update_id, chat_id, "question while AI is running")], None
        ))
        item = bot.db_claim_next_message("postgres-cancel-worker")
        self.assertIsNotNone(item)
        bot._runtime_lease_lost.clear()

        def planner_with_cancel(owner_chat_id, message_text):
            self.assertTrue(bot.db_enqueue_updates(
                [(self._update_id(), owner_chat_id, "/cancel")], None
            ))
            return {
                "responses": [(owner_chat_id, "this answer must be suppressed")],
                "history_user": message_text,
                "history_assistant": "this answer must be suppressed",
                "clear_history": False,
                "feedback_action": None,
            }

        with patch.object(bot, "_platform_rate_limit_decision", return_value="allowed"), patch.object(
            bot, "build_response_plan", side_effect=planner_with_cancel
        ), patch.object(bot, "send_one_message") as send:
            bot._process_claimed_item_impl(item, "postgres-cancel-worker")

        send.assert_not_called()
        with bot.db_connect() as db:
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) AS n FROM message_queue WHERE id=?",
                    (item["id"],),
                ).fetchone()["n"],
                0,
            )
            self.assertEqual(
                db.execute("""
                    SELECT COUNT(*) AS n FROM platform_cancel_requests
                    WHERE platform_id='soroush'
                """).fetchone()["n"],
                0,
            )
            cancel_item = db.execute("""
                SELECT message_text, status FROM message_queue
                WHERE chat_id=? ORDER BY id DESC LIMIT 1
            """, (chat_id,)).fetchone()
            self.assertEqual((cancel_item["message_text"], cancel_item["status"]), ("/cancel", "pending"))

    def test_postgres_workers_claim_distinct_messages_concurrently(self):
        from concurrent.futures import ThreadPoolExecutor

        updates = []
        expected_chats = set()
        for index in range(8):
            chat_id = self._chat_id(f"parallel-{index}")
            expected_chats.add(chat_id)
            updates.append((self._update_id(), chat_id, f"parallel message {index}"))

        self.assertTrue(bot.db_enqueue_updates(updates, max(row[0] for row in updates) + 1))
        claimed = []
        try:
            with ThreadPoolExecutor(max_workers=8) as executor:
                futures = [
                    executor.submit(bot.db_claim_next_message, f"postgres-parallel-{index}")
                    for index in range(8)
                ]
                claimed = [future.result(timeout=20) for future in futures]

            self.assertTrue(all(item is not None for item in claimed))
            self.assertEqual(len({item["id"] for item in claimed}), 8)
            self.assertEqual({item["chat_id"] for item in claimed}, expected_chats)
            self.assertTrue(all(item["status"] == "pending" for item in claimed))
        finally:
            ids = [item["id"] for item in claimed if item is not None]
            if ids:
                with bot.db_connect() as db:
                    db.execute(
                        "DELETE FROM message_queue WHERE id IN (" +
                        ",".join("?" for _ in ids) + ")",
                        tuple(ids),
                    )

    def test_dead_letter_can_be_requeued_without_losing_record(self):
        chat_id = self._chat_id("deadletter")
        update_id = self._update_id()
        self.assertTrue(
            bot.db_enqueue_updates(
                [(update_id, chat_id, "dead-letter integration message")],
                update_id + 1,
            )
        )
        item = bot.db_claim_next_message("postgres-ci-dead-worker")
        self.assertIsNotNone(item)
        self.assertTrue(
            bot.db_prepare_response_plan(
                item["id"],
                "postgres-ci-dead-worker",
                [{"chat_id": chat_id, "text": "unsent pending outbox reply"}],
                history_user="dead-letter integration message",
                history_assistant="unsent pending outbox reply",
            )
        )
        bot.db_dead_letter(item["id"], "postgres-ci-dead-worker", "integration test")

        matches = [
            entry for entry in bot.db_list_dead_letters(20)
            if entry["chat_id"] == chat_id
        ]
        self.assertEqual(len(matches), 1)
        dead_letter_id = matches[0]["id"]

        result = bot.db_requeue_dead_letter(dead_letter_id)
        self.assertTrue(result["ok"], result)
        with bot.db_connect() as db:
            orphaned_outbox = db.execute(
                "SELECT COUNT(*) AS n FROM delivery_outbox WHERE queue_id = ?",
                (item["id"],),
            ).fetchone()["n"]
        self.assertEqual(orphaned_outbox, 0)
        self.assertEqual(
            bot.db_requeue_dead_letter(dead_letter_id)["reason"],
            "not_found",
        )

        with bot.db_connect() as db:
            queued = db.execute(
                "SELECT chat_id, message_text, status, update_id "
                "FROM message_queue WHERE id = ?",
                (result["queue_id"],),
            ).fetchone()
        self.assertEqual(queued["chat_id"], chat_id)
        self.assertEqual(queued["message_text"], "dead-letter integration message")
        self.assertEqual(queued["status"], "pending")
        self.assertIsNone(queued["update_id"])

        # Keep this test isolated: the requeued item is verified above, but
        # must not be claimed by the queue/outbox lifecycle test.
        with bot.db_connect() as db:
            db.execute("DELETE FROM message_queue WHERE id = ?", (result["queue_id"],))


    def test_restart_recovery_quarantines_only_in_flight_delivery(self):
        chat_id = self._chat_id("restart-recovery")
        update_id = self._update_id()
        self.assertTrue(
            bot.db_enqueue_updates(
                [(update_id, chat_id, "restart recovery message")],
                update_id + 1,
            )
        )
        item = bot.db_claim_next_message("postgres-restart-worker")
        self.assertIsNotNone(item)
        plan = [
            {"chat_id": chat_id, "text": "already sent"},
            {"chat_id": chat_id, "text": "interrupted send"},
            {"chat_id": chat_id, "text": "not yet attempted"},
        ]
        self.assertTrue(
            bot.db_prepare_response_plan(
                item["id"],
                "postgres-restart-worker",
                plan,
                history_user="restart recovery message",
                history_assistant="restart recovery reply",
            )
        )

        self.assertTrue(bot.db_mark_delivery_sending(item["id"], 0))
        self.assertTrue(bot.db_mark_delivery_sent(item["id"], 0))
        self.assertTrue(
            bot.db_advance_response(item["id"], "postgres-restart-worker", 0)
        )
        self.assertTrue(bot.db_mark_delivery_sending(item["id"], 1))

        # Simulate process restart after an external send began but before its
        # outcome was durably recorded. Recovery must not blindly resend it.
        bot.db_recover_interrupted_jobs()

        with bot.db_connect() as db:
            queue_row = db.execute(
                "SELECT status, response_index, locked_by, lease_until "
                "FROM message_queue WHERE id = ?",
                (item["id"],),
            ).fetchone()
        self.assertEqual(queue_row["status"], "pending")
        self.assertEqual(queue_row["response_index"], 1)
        self.assertIsNone(queue_row["locked_by"])
        self.assertEqual(queue_row["lease_until"], 0)

        self.assertEqual(bot.db_get_delivery_state(item["id"], 0)["status"], "sent")
        self.assertEqual(bot.db_get_delivery_state(item["id"], 1)["status"], "uncertain")
        self.assertEqual(bot.db_get_delivery_state(item["id"], 2)["status"], "pending")

        with bot.db_connect() as db:
            shadow_queue = db.execute("""
                SELECT status, response_index, locked_by, lease_until
                FROM platform_message_queue
                WHERE platform_id='soroush' AND platform_queue_id=?
            """, (str(item["id"]),)).fetchone()
            shadow_receipts = db.execute("""
                SELECT response_index, status FROM platform_delivery_outbox
                WHERE platform_id='soroush' AND platform_queue_id=?
                ORDER BY response_index
            """, (str(item["id"]),)).fetchall()
        self.assertEqual(shadow_queue["status"], "pending")
        self.assertEqual(shadow_queue["response_index"], 1)
        self.assertIsNone(shadow_queue["locked_by"])
        self.assertEqual(shadow_queue["lease_until"], 0)
        self.assertEqual(
            [(row["response_index"], row["status"]) for row in shadow_receipts],
            [(0, "sent"), (1, "uncertain"), (2, "pending")],
        )

        with bot.db_connect() as db:
            db.execute(
                "DELETE FROM platform_delivery_outbox WHERE platform_id='soroush' AND platform_queue_id=?",
                (str(item["id"]),),
            )
            db.execute(
                "DELETE FROM platform_message_queue WHERE platform_id='soroush' AND platform_queue_id=?",
                (str(item["id"]),),
            )
            db.execute("DELETE FROM delivery_outbox WHERE queue_id = ?", (item["id"],))
            db.execute("DELETE FROM message_queue WHERE id = ?", (item["id"],))


    def test_runtime_lease_blocks_active_owner_and_recovers_expired_owner(self):
        previous_owner = bot._runtime_owner_id
        previous_acquired = bot._runtime_lock_acquired
        test_owner = f"postgres-lease-test-{self.suffix}"
        bot._runtime_owner_id = test_owner
        bot._runtime_lock_acquired = False
        try:
            # The production acquisition path owns creation of this table.
            self.assertTrue(bot.acquire_runtime_lock())
            now = time.time()
            with bot.db_connect() as db:
                db.execute("""
                    INSERT INTO nepton_runtime_leases(
                        lock_name, owner_id, lease_until, updated_at
                    ) VALUES('primary', ?, ?, ?)
                    ON CONFLICT(lock_name) DO UPDATE SET
                        owner_id = excluded.owner_id,
                        lease_until = excluded.lease_until,
                        updated_at = excluded.updated_at
                """, ("another-active-owner", now + 300, now))

            self.assertFalse(bot.acquire_runtime_lock())
            self.assertFalse(bot._runtime_lock_acquired)

            with bot.db_connect() as db:
                db.execute("""
                    UPDATE nepton_runtime_leases
                    SET lease_until = ?, updated_at = ?
                    WHERE lock_name = 'primary'
                """, (time.time() - 10, time.time()))

            self.assertTrue(bot.acquire_runtime_lock())
            self.assertTrue(bot._runtime_lock_acquired)
            self.assertTrue(bot._renew_runtime_lock())

            # A stale process must not delete a lease now owned by another node.
            with bot.db_connect() as db:
                db.execute("""
                    UPDATE nepton_runtime_leases
                    SET owner_id = ?, lease_until = ?
                    WHERE lock_name = 'primary'
                """, ("replacement-owner", time.time() + 300))

            # Once another owner takes over, this stale process must not renew.
            self.assertFalse(bot._renew_runtime_lock())

            bot._release_runtime_lock()
            with bot.db_connect() as db:
                row = db.execute("""
                    SELECT owner_id FROM nepton_runtime_leases
                    WHERE lock_name = 'primary'
                """).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row["owner_id"], "replacement-owner")
        finally:
            bot._release_runtime_lock()
            with bot.db_connect() as db:
                db.execute(
                    "DELETE FROM nepton_runtime_leases WHERE lock_name = 'primary' "
                    "AND owner_id IN (?, ?)",
                    (test_owner, "replacement-owner"),
                )
            bot._runtime_owner_id = previous_owner
            bot._runtime_lock_acquired = previous_acquired



    def test_concrete_platform_inbox_adapter_on_postgres(self):
        from platform_storage import get_platform_cursor
        from runtime_storage import PlatformInboxStorage, PlatformRuntimeContext

        platform_id = f"adapter{self.suffix[:8]}"
        context = PlatformRuntimeContext(platform_id)
        with bot.db_connect() as db:
            storage = PlatformInboxStorage(db)
            self.assertTrue(storage.persist_inbox_batch(
                context,
                [
                    {"update_id": "adapter-update-A", "processed_at": 20.0},
                    {"update_id": "adapter-update-B", "processed_at": 21.0},
                    {"update_id": "adapter-update-A", "processed_at": 22.0},
                ],
                "provider/adapter/cursor-B",
            ))
            self.assertEqual(get_platform_cursor(db, platform_id), "provider/adapter/cursor-B")
            with self.assertRaises(ValueError):
                storage.persist_inbox_batch(
                    context,
                    [
                        {"update_id": "adapter-update-C", "processed_at": 23.0},
                        {"update_id": True, "processed_at": 24.0},
                    ],
                    "must-not-advance",
                )
            self.assertEqual(get_platform_cursor(db, platform_id), "provider/adapter/cursor-B")
            count = db.execute(
                "SELECT COUNT(*) AS n FROM platform_processed_updates WHERE platform_id = ?",
                (platform_id,),
            ).fetchone()["n"]
            self.assertEqual(count, 2)
            db.execute("DELETE FROM platform_processed_updates WHERE platform_id = ?", (platform_id,))
            db.execute("DELETE FROM platform_polling_state WHERE platform_id = ?", (platform_id,))



    def test_platform_request_limit_is_scoped_idempotent_and_resets_on_postgres(self):
        chat_id = self._chat_id("request-limit")
        with bot.db_connect() as db:
            self.assertEqual(
                bot.consume_platform_request_limit(
                    db, "telegram", chat_id, "q1", 100.0, 2, 60
                ),
                "allowed",
            )
        with bot.db_connect() as db:
            self.assertEqual(
                bot.consume_platform_request_limit(
                    db, "telegram", chat_id, "q2", 101.0, 2, 60
                ),
                "allowed",
            )
        with bot.db_connect() as db:
            self.assertEqual(
                bot.consume_platform_request_limit(
                    db, "telegram", chat_id, "q3", 102.0, 2, 60
                ),
                "notice",
            )
        with bot.db_connect() as db:
            self.assertEqual(
                bot.consume_platform_request_limit(
                    db, "telegram", chat_id, "q3", 103.0, 2, 60
                ),
                "notice",
            )
        with bot.db_connect() as db:
            self.assertEqual(
                bot.consume_platform_request_limit(
                    db, "telegram", chat_id, "q4", 104.0, 2, 60
                ),
                "silent",
            )
        with bot.db_connect() as db:
            self.assertEqual(
                bot.consume_platform_request_limit(
                    db, "rubika", chat_id, "q1", 105.0, 2, 60
                ),
                "allowed",
            )
        with bot.db_connect() as db:
            self.assertEqual(
                bot.consume_platform_request_limit(
                    db, "telegram", chat_id, "q5", 160.0, 2, 60
                ),
                "allowed",
            )

    def test_platform_admin_identity_isolated_on_postgres(self):
        from runtime_storage import PlatformInboxStorage, PlatformRuntimeContext

        platform_id = f"pgadmin{self.suffix[:8]}"
        context = PlatformRuntimeContext(platform_id)
        admin_chat = self._chat_id("platform-admin")
        with bot.db_connect() as db:
            storage = PlatformInboxStorage(db)
            self.assertTrue(storage.set_admin_chat_id(context, admin_chat))
            self.assertEqual(storage.get_admin_chat_id(context), admin_chat)
            self.assertIsNone(
                storage.get_admin_chat_id(PlatformRuntimeContext("soroush"))
                if platform_id != "soroush" else None
            )
            self.assertTrue(storage.set_admin_chat_id(context, None))
            self.assertIsNone(storage.get_admin_chat_id(context))

    def test_platform_worker_outbox_lifecycle_on_postgres(self):
        from platform_worker import PlatformWorker
        from runtime_storage import PlatformInboxStorage, PlatformRuntimeContext

        platform_id = f"pgworker{self.suffix[:8]}"
        chat_id = self._chat_id("platform-worker")
        queue_id = f"worker-{self.suffix}"
        context = PlatformRuntimeContext(platform_id)

        class DeliveryAdapter:
            def __init__(self):
                self.platform_id = platform_id
                self.sent = []

            def send_message(self, target_chat, text, reply_markup=None):
                self.sent.append((target_chat, text, reply_markup))
                return True

        adapter = DeliveryAdapter()
        with bot.db_connect() as db:
            db.execute("""
                INSERT INTO platform_message_queue(
                    platform_id, platform_queue_id, update_id, platform_chat_id,
                    message_text, queued_at, status, retry_at
                ) VALUES(?, ?, ?, ?, ?, ?, 'pending', 0)
            """, (platform_id, queue_id, queue_id, chat_id, "question", time.time()))
            db.commit()
            worker = PlatformWorker(
                context=context,
                adapter=adapter,
                storage=PlatformInboxStorage(db),
                worker_id=f"worker-{self.suffix}",
                plan_builder=lambda item, history: {
                    "response_plan": [{"chat_id": item["platform_chat_id"], "text": "answer"}],
                    "history_user": item["message_text"],
                    "history_assistant": "answer",
                },
            )
            self.assertEqual(worker.process_once(), "sent")
            self.assertEqual(adapter.sent, [(chat_id, "answer", None)])
            self.assertEqual(db.execute("""
                SELECT COUNT(*) AS n FROM platform_message_queue
                WHERE platform_id = ? AND platform_queue_id = ?
            """, (platform_id, queue_id)).fetchone()["n"], 0)
            self.assertEqual(db.execute("""
                SELECT status FROM platform_delivery_outbox
                WHERE platform_id = ? AND platform_queue_id = ? AND response_index = 0
            """, (platform_id, queue_id)).fetchone()["status"], "sent")
            history = db.execute("""
                SELECT role, content FROM platform_conversation_history
                WHERE platform_id = ? AND platform_chat_id = ?
                ORDER BY created_at, entry_id
            """, (platform_id, chat_id)).fetchall()
            self.assertEqual([(row["role"], row["content"]) for row in history],
                             [("user", "question"), ("assistant", "answer")])
            db.execute("DELETE FROM platform_delivery_outbox WHERE platform_id = ?", (platform_id,))
            db.execute("DELETE FROM platform_conversation_history WHERE platform_id = ?", (platform_id,))
            db.commit()

    def test_platform_inbox_batch_enqueues_messages_on_postgres(self):
        from platform_storage import get_platform_cursor, initialize_platform_delivery_storage, persist_platform_inbox_batch

        platform_id = f"inq{self.suffix[:8]}"
        with bot.db_connect() as db:
            initialize_platform_delivery_storage(db)
            db.commit()
            inserted = persist_platform_inbox_batch(
                db, platform_id,
                [("msg-1", 10.0, self._chat_id("inbox-a"), "hello"),
                 ("event-2", 11.0)],
                "provider/messages/cursor", 12.0,            )
            self.assertEqual(inserted, 2)
            self.assertEqual(get_platform_cursor(db, platform_id), "provider/messages/cursor")
            row = db.execute("""
                SELECT platform_queue_id, message_text, status
                FROM platform_message_queue
                WHERE platform_id = ? AND platform_queue_id = 'msg-1'
            """, (platform_id,)).fetchone()
            self.assertEqual((row["platform_queue_id"], row["message_text"], row["status"]), ("msg-1", "hello", "pending"))
            with self.assertRaises(ValueError):
                persist_platform_inbox_batch(
                    db, platform_id, [("bad", 13.0, "chat", object())],
                    "must-not-advance", 14.0,
                )
            self.assertEqual(get_platform_cursor(db, platform_id), "provider/messages/cursor")
            db.execute("DELETE FROM platform_message_queue WHERE platform_id = ?", (platform_id,))
            db.execute("DELETE FROM platform_processed_updates WHERE platform_id = ?", (platform_id,))
            db.execute("DELETE FROM platform_polling_state WHERE platform_id = ?", (platform_id,))



    def test_legacy_platform_inbox_mirror_is_atomic_on_postgres(self):
        from platform_storage import (
            get_platform_cursor, initialize_platform_delivery_storage,
            initialize_platform_storage, mirror_soroush_inbox_batch_in_transaction,
        )
        with bot.db_connect() as db:
            initialize_platform_storage(db)
            initialize_platform_delivery_storage(db)
            db.commit()
            db.execute("BEGIN")
            update_id = int(time.time() * 1000) % 2000000000
            db.execute("INSERT INTO processed_updates(update_id,processed_at) VALUES(?,?)",(update_id,10.0))
            cur=db.execute("""
                INSERT INTO message_queue(update_id,chat_id,message_text,queued_at)
                VALUES(?,?,?,?) RETURNING id
            """,(update_id,self._chat_id("dual-write"),"hello",10.0))
            queue_id=cur.fetchone()["id"]
            db.execute("""
                INSERT INTO bot_state(key,value) VALUES('polling_offset',?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value
            """,(str(update_id+1),))
            mirror_soroush_inbox_batch_in_transaction(
                db, [(update_id,10.0)],
                [(queue_id,update_id,self._chat_id("dual-write"),"hello",10.0)],
                str(update_id+1), 11.0,
            )
            db.commit()
            row=db.execute("""
                SELECT platform_queue_id,update_id,message_text
                FROM platform_message_queue
                WHERE platform_id='soroush' AND platform_queue_id=?
            """,(str(queue_id),)).fetchone()
            self.assertEqual((row["platform_queue_id"],row["update_id"],row["message_text"]),
                             (str(queue_id),str(update_id),"hello"))
            self.assertEqual(get_platform_cursor(db,"soroush"),str(update_id+1))
            db.execute("DELETE FROM platform_message_queue WHERE platform_id='soroush' AND platform_queue_id=?",(str(queue_id),))
            db.execute("DELETE FROM platform_processed_updates WHERE platform_id='soroush' AND update_id=?",(str(update_id),))
            db.execute("DELETE FROM message_queue WHERE id=?",(queue_id,))
            db.execute("DELETE FROM processed_updates WHERE update_id=?",(update_id,))
            db.execute("DELETE FROM bot_state WHERE key='polling_offset' AND value=?",(str(update_id+1),))
            # Initialization may have mirrored legacy queue fixtures created by
            # earlier tests. Remove only shadow rows with no remaining legacy row.
            db.execute("""
                DELETE FROM platform_message_queue
                WHERE platform_id='soroush'
                  AND platform_queue_id NOT IN (
                      SELECT CAST(id AS TEXT) FROM message_queue
                  )
            """)

    def test_platform_inbox_batch_is_atomic_on_postgres(self):
        from platform_storage import (
            get_platform_cursor,
            persist_platform_inbox_batch,
        )

        platform_id = f"ci{self.suffix[:8]}"
        with bot.db_connect() as db:
            inserted = persist_platform_inbox_batch(
                db, platform_id,
                [("opaque-update-A", 10.0), ("opaque-update-B", 11.0)],
                "provider/opaque?cursor=B", 12.0,
            )
            self.assertEqual(inserted, 2)
            self.assertEqual(
                get_platform_cursor(db, platform_id),
                "provider/opaque?cursor=B",
            )

            with self.assertRaises(ValueError):
                persist_platform_inbox_batch(
                    db, platform_id,
                    [("opaque-update-C", 13.0), (True, 14.0)],
                    "cursor-must-not-advance", 15.0,
                )

            self.assertEqual(
                get_platform_cursor(db, platform_id),
                "provider/opaque?cursor=B",
            )
            count = db.execute(
                "SELECT COUNT(*) AS n FROM platform_processed_updates "
                "WHERE platform_id = ?",
                (platform_id,),
            ).fetchone()["n"]
            self.assertEqual(count, 2)
            db.execute(
                "DELETE FROM platform_processed_updates WHERE platform_id = ?",
                (platform_id,),
            )
            db.execute(
                "DELETE FROM platform_polling_state WHERE platform_id = ?",
                (platform_id,),
            )

    def test_platform_scoped_chat_storage_is_idempotent_on_postgres(self):
        from platform_storage import (
            initialize_platform_storage,
            is_platform_feedback_pending,
            set_platform_feedback_pending,
        )

        chat_id = self._chat_id("platform-storage")
        with bot.db_connect() as db:
            db.execute("""
                INSERT INTO conversation_history(chat_id, role, content, created_at)
                VALUES(?, 'user', 'platform storage integration', ?)
            """, (chat_id, time.time()))
            db.execute(
                "INSERT INTO feedback_pending(chat_id) VALUES(?) ON CONFLICT(chat_id) DO NOTHING",
                (chat_id,),
            )
            initialize_platform_storage(db)
            initialize_platform_storage(db)

            rows = db.execute("""
                SELECT platform_chat_id, role, content
                FROM platform_conversation_history
                WHERE platform_id = 'soroush' AND platform_chat_id = ?
            """, (chat_id,)).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["content"], "platform storage integration")
            self.assertTrue(is_platform_feedback_pending(db, "soroush", chat_id))
            self.assertFalse(is_platform_feedback_pending(db, "rubika", chat_id))
            set_platform_feedback_pending(db, "rubika", chat_id, True)
            self.assertTrue(is_platform_feedback_pending(db, "rubika", chat_id))



    def test_platform_delivery_shadow_migration_preserves_uncertain_receipt(self):
        from platform_storage import initialize_platform_delivery_storage
        chat_id = self._chat_id("platform-delivery")
        now = time.time()
        with bot.db_connect() as db:
            queue = db.execute("""
                INSERT INTO message_queue(update_id, chat_id, message_text, queued_at,
                    attempts, status, retry_at, response_index, lease_until, clear_history)
                VALUES(?, ?, 'delivery migration', ?, 2, 'processing', 0, 1, ?, 0)
                RETURNING id
            """, (self._update_id(), chat_id, now, now + 60)).fetchone()
            qid = queue["id"]
            db.execute("""
                INSERT INTO delivery_outbox(queue_id, response_index, chat_id, message_text,
                    status, attempts, created_at, updated_at, last_error)
                VALUES(?, 1, ?, 'reply', 'uncertain', 1, ?, ?, 'provider timeout')
            """, (qid, chat_id, now, now))
            dead = db.execute("""
                INSERT INTO dead_letters(original_queue_id, update_id, chat_id, message_text,
                    response_index, attempts, last_error, failed_at)
                VALUES(?, ?, ?, 'delivery migration', 1, 3, 'ambiguous', ?)
                RETURNING id
            """, (qid, self._update_id(), chat_id, now)).fetchone()
            initialize_platform_delivery_storage(db)
            initialize_platform_delivery_storage(db)
            receipt = db.execute("""
                SELECT status, last_error FROM platform_delivery_outbox
                WHERE platform_id='soroush' AND platform_queue_id=? AND response_index=1
            """, (str(qid),)).fetchone()
            self.assertEqual((receipt["status"], receipt["last_error"]),
                             ("uncertain", "provider timeout"))
            dead_row = db.execute("""
                SELECT original_platform_queue_id FROM platform_dead_letters
                WHERE platform_id='soroush' AND platform_dead_letter_id=?
            """, (str(dead["id"]),)).fetchone()
            self.assertEqual(dead_row["original_platform_queue_id"], str(qid))


    def test_platform_delivery_audit_matches_postgres_shadow_rows(self):
        from platform_storage import (
            initialize_platform_delivery_storage,
            audit_platform_delivery_storage,
        )
        with bot.db_connect() as db:
            initialize_platform_delivery_storage(db)
            report = audit_platform_delivery_storage(db, "soroush")
            self.assertTrue(report["ok"], report)

    def test_platform_transaction_commits_and_rolls_back_as_one_unit(self):
        from platform_storage import (
            get_platform_cursor,
            initialize_platform_storage,
            mark_platform_update_processed,
            platform_transaction,
            set_platform_cursor,
        )

        platform_id = f"ci{self.suffix[:8]}"
        with bot.db_connect() as db:
            initialize_platform_storage(db)
            with platform_transaction(db):
                self.assertTrue(
                    mark_platform_update_processed(
                        db, platform_id, "opaque-update-1", time.time()
                    )
                )
                set_platform_cursor(
                    db, platform_id, "opaque/cursor?after=1", time.time()
                )

            self.assertEqual(
                get_platform_cursor(db, platform_id), "opaque/cursor?after=1"
            )

            with self.assertRaisesRegex(RuntimeError, "simulated PostgreSQL failure"):
                with platform_transaction(db):
                    mark_platform_update_processed(
                        db, platform_id, "opaque-update-2", time.time()
                    )
                    set_platform_cursor(
                        db, platform_id, "opaque/cursor?after=2", time.time()
                    )
                    raise RuntimeError("simulated PostgreSQL failure")

            self.assertEqual(
                get_platform_cursor(db, platform_id), "opaque/cursor?after=1"
            )
            count = db.execute(
                "SELECT COUNT(*) AS n FROM platform_processed_updates "
                "WHERE platform_id = ?",
                (platform_id,),
            ).fetchone()["n"]
            self.assertEqual(count, 1)

            with self.assertRaisesRegex(RuntimeError, "nested transactions"):
                with platform_transaction(db):
                    with platform_transaction(db):
                        self.fail("nested transaction body must not execute")

            self.assertFalse(db.in_transaction)
            db.execute(
                "DELETE FROM platform_processed_updates WHERE platform_id = ?",
                (platform_id,),
            )
            db.execute(
                "DELETE FROM platform_polling_state WHERE platform_id = ?",
                (platform_id,),
            )




    def test_platform_response_advancement_on_postgres(self):
        import json
        from runtime_storage import PlatformInboxStorage, PlatformRuntimeContext

        platform_id = f"adv{self.suffix[:8]}"
        context = PlatformRuntimeContext(platform_id)
        chat_id = self._chat_id("advance-chat")
        with bot.db_connect() as db:
            storage = PlatformInboxStorage(db)
            db.execute("""
                INSERT INTO platform_message_queue(
                    platform_id,platform_queue_id,platform_chat_id,message_text,
                    queued_at,status,locked_by,response_plan,response_index
                ) VALUES(?, 'advance-1', ?, 'source', ?, 'processing','worker-1', ?, 0)
            """,(platform_id,chat_id,time.time(),json.dumps([
                {"chat_id":chat_id,"text":"first"},
                {"chat_id":chat_id,"text":"second"},
            ])))
            db.execute("""
                INSERT INTO platform_delivery_outbox(
                    platform_id,platform_queue_id,response_index,platform_chat_id,
                    message_text,status,created_at,updated_at
                ) VALUES(?, 'advance-1',0,?,'first','pending',1,1)
            """,(platform_id,chat_id))
            db.commit()
            self.assertFalse(storage.advance_response(context,"advance-1","worker-1",0))
            db.execute("""
                UPDATE platform_delivery_outbox SET status='sent'
                WHERE platform_id=? AND platform_queue_id='advance-1' AND response_index=0
            """,(platform_id,))
            db.commit()
            self.assertTrue(storage.advance_response(context,"advance-1","worker-1",0))
            self.assertFalse(storage.advance_response(context,"advance-1","worker-1",0))
            row=db.execute("""
                SELECT response_index FROM platform_message_queue
                WHERE platform_id=? AND platform_queue_id='advance-1'
            """,(platform_id,)).fetchone()
            self.assertEqual(row["response_index"],1)
            db.execute("DELETE FROM platform_delivery_outbox WHERE platform_id=?",(platform_id,))
            db.execute("DELETE FROM platform_message_queue WHERE platform_id=?",(platform_id,))

    def test_platform_item_lifecycle_on_postgres(self):
        import json
        from runtime_storage import PlatformInboxStorage, PlatformRuntimeContext
        from platform_storage import is_platform_feedback_pending

        platform_id = f"life{self.suffix[:7]}"
        context = PlatformRuntimeContext(platform_id)
        chat_id = self._chat_id("lifecycle-chat")
        with bot.db_connect() as db:
            storage = PlatformInboxStorage(db)
            db.execute("""
                INSERT INTO platform_message_queue(
                    platform_id,platform_queue_id,platform_chat_id,message_text,queued_at,
                    status,locked_by,response_plan,response_index,history_user,
                    history_assistant,feedback_action
                ) VALUES(?, 'complete-1', ?, 'hello', ?, 'processing', 'worker-1', ?, 1,
                         'question', 'answer', 'set')
            """,(platform_id,chat_id,time.time(),json.dumps([{"chat_id":chat_id,"text":"reply"}])))
            db.execute("""
                INSERT INTO platform_delivery_outbox(
                    platform_id,platform_queue_id,response_index,platform_chat_id,
                    message_text,status,created_at,updated_at
                ) VALUES(?, 'complete-1',0,?,'reply','sent',1,2)
            """,(platform_id,chat_id))
            db.commit()
            self.assertTrue(storage.complete_item(context,"complete-1","worker-1"))
            self.assertEqual(storage.get_history(context,chat_id,10),[
                {"role":"user","content":"question"},
                {"role":"assistant","content":"answer"},
            ])
            self.assertTrue(is_platform_feedback_pending(db,platform_id,chat_id))
            db.execute("""
                INSERT INTO platform_message_queue(
                    platform_id,platform_queue_id,platform_chat_id,message_text,queued_at,status,locked_by
                ) VALUES(?, 'retry-1', ?, 'retry message', ?, 'processing','worker-1')
            """,(platform_id,chat_id,time.time()))
            db.commit()
            self.assertTrue(storage.retry_item(context,"retry-1","worker-1",time.time()+30,"retry"))
            moved_claim=storage.claim_next(context,"worker-2",time.time()+31)
            self.assertEqual(moved_claim["platform_queue_id"],"retry-1")
            db.commit()
            moved=storage.move_to_dead_letter(context,"retry-1","worker-2","terminal")
            self.assertEqual(moved["platform_dead_letter_id"],"queue:retry-1")
            count=db.execute("SELECT COUNT(*) AS n FROM platform_dead_letters WHERE platform_id=?",(platform_id,)).fetchone()["n"]
            self.assertEqual(count,1)
            db.execute("DELETE FROM platform_delivery_outbox WHERE platform_id=?",(platform_id,))
            db.execute("DELETE FROM platform_dead_letters WHERE platform_id=?",(platform_id,))
            db.execute("DELETE FROM platform_feedback_pending WHERE platform_id=?",(platform_id,))
            db.execute("DELETE FROM platform_conversation_history WHERE platform_id=?",(platform_id,))

    def test_platform_claim_next_preserves_chat_order_on_postgres(self):
        from runtime_storage import PlatformInboxStorage, PlatformRuntimeContext

        platform_id = f"claim{self.suffix[:7]}"
        context = PlatformRuntimeContext(platform_id)
        now = time.time()
        chat_a = self._chat_id("claim-fifo-a")
        chat_b = self._chat_id("claim-fifo-b")
        with bot.db_connect() as db:
            storage = PlatformInboxStorage(db)
            db.executemany("""
                INSERT INTO platform_message_queue(
                    platform_id, platform_queue_id, update_id, platform_chat_id,
                    message_text, queued_at, attempts, status, retry_at,
                    response_index, lease_until, locked_by, clear_history
                ) VALUES(?, ?, NULL, ?, 'source', ?, 0, 'pending', 0, 0, 0, NULL, 0)
            """, [
                (platform_id, "10", chat_a, now, ),
                (platform_id, "2", chat_a, now, ),
                (platform_id, "3", chat_b, now + 1, ),
            ])
            db.commit()
            first = storage.claim_next(context, "worker-1", now + 2)
            self.assertEqual(first["platform_queue_id"], "2")
            second = storage.claim_next(context, "worker-2", now + 3)
            self.assertEqual(second["platform_queue_id"], "3")
            third = storage.claim_next(context, "worker-3", now + 4)
            self.assertIsNone(third)
            db.execute("""
                DELETE FROM platform_message_queue
                WHERE platform_id = ? AND platform_queue_id = '2'
            """, (platform_id,))
            db.commit()
            fourth = storage.claim_next(context, "worker-4", now + 5)
            self.assertEqual(fourth["platform_queue_id"], "10")
            db.execute("""
                DELETE FROM platform_message_queue WHERE platform_id = ?
            """, (platform_id,))



    def test_platform_runtime_lease_is_exclusive_and_owner_scoped_on_postgres(self):
        from platform_storage import (
            acquire_platform_runtime_lease,
            renew_platform_runtime_lease,
            release_platform_runtime_lease,
        )

        platform_id = f"runtime{self.suffix[:6]}"
        now = time.time()
        with bot.db_connect() as db:
            self.assertTrue(acquire_platform_runtime_lease(
                db, platform_id, "runtime-owner-a", now, 60.0
            ))
            self.assertFalse(acquire_platform_runtime_lease(
                db, platform_id, "runtime-owner-b", now + 1, 60.0
            ))
            self.assertFalse(renew_platform_runtime_lease(
                db, platform_id, "runtime-owner-b", now + 2, 60.0
            ))
            self.assertTrue(renew_platform_runtime_lease(
                db, platform_id, "runtime-owner-a", now + 2, 60.0
            ))
            self.assertFalse(release_platform_runtime_lease(
                db, platform_id, "runtime-owner-b", now + 3
            ))
            self.assertTrue(release_platform_runtime_lease(
                db, platform_id, "runtime-owner-a", now + 3
            ))
            self.assertTrue(acquire_platform_runtime_lease(
                db, platform_id, "runtime-owner-b", now + 4, 60.0
            ))
            db.execute(
                "DELETE FROM platform_runtime_leases WHERE platform_id = ?",
                (platform_id,),
            )

    def test_platform_claim_renewal_adapter_on_postgres(self):
        from runtime_storage import PlatformInboxStorage, PlatformRuntimeContext

        platform_id = f"lease{self.suffix[:7]}"
        queue_id = f"q-{self.suffix}"
        chat_id = self._chat_id("claim-renewal")
        context = PlatformRuntimeContext(platform_id)
        now = time.time()
        with bot.db_connect() as db:
            storage = PlatformInboxStorage(db)
            db.execute("""
                INSERT INTO platform_message_queue(
                    platform_id, platform_queue_id, update_id, platform_chat_id,
                    message_text, queued_at, attempts, status, retry_at,
                    response_index, lease_until, locked_by, clear_history
                ) VALUES(?, ?, NULL, ?, 'source', ?, 0, 'processing', 0, 0, ?, 'worker-1', 0)
            """, (platform_id, queue_id, chat_id, now, now + 30))
            db.commit()
            self.assertTrue(storage.renew_claim(
                context, queue_id, "worker-1", now + 120
            ))
            row = db.execute("""
                SELECT lease_until FROM platform_message_queue
                WHERE platform_id = ? AND platform_queue_id = ?
            """, (platform_id, queue_id)).fetchone()
            self.assertEqual(row["lease_until"], now + 120)
            db.commit()
            self.assertFalse(storage.renew_claim(
                context, queue_id, "stale-worker", now + 180
            ))
            db.execute("""
                DELETE FROM platform_message_queue
                WHERE platform_id = ? AND platform_queue_id = ?
            """, (platform_id, queue_id))


    def test_platform_response_plan_adapter_atomic_on_postgres(self):
        import json
        from runtime_storage import PlatformInboxStorage, PlatformRuntimeContext

        platform_id = f"plan{self.suffix[:8]}"
        queue_id = f"q-{self.suffix}"
        chat_id = self._chat_id("response-plan")
        context = PlatformRuntimeContext(platform_id)
        now = time.time()
        with bot.db_connect() as db:
            storage = PlatformInboxStorage(db)
            db.execute("""
                INSERT INTO platform_message_queue(
                    platform_id, platform_queue_id, update_id, platform_chat_id,
                    message_text, queued_at, attempts, status, retry_at,
                    response_index, lease_until, locked_by, clear_history
                ) VALUES(?, ?, NULL, ?, 'source', ?, 0, 'processing', 0, 0, ?, 'worker-1', 0)
            """, (platform_id, queue_id, chat_id, now, now + 60))
            db.commit()
            plan = [
                {"chat_id": chat_id, "text": "reply one", "reply_markup": {"keyboard": []}},
                {"chat_id": chat_id, "text": "reply two"},
            ]
            self.assertTrue(storage.persist_response_plan(
                context, queue_id, "worker-1", plan, now + 120,
                history_user="question", history_assistant="answer",
                feedback_action="set",
            ))
            queue = db.execute("""
                SELECT response_plan, response_index, lease_until
                FROM platform_message_queue
                WHERE platform_id = ? AND platform_queue_id = ?
            """, (platform_id, queue_id)).fetchone()
            self.assertEqual(json.loads(queue["response_plan"]), plan)
            self.assertEqual(queue["response_index"], 0)
            self.assertEqual(queue["lease_until"], now + 120)
            rows = db.execute("""
                SELECT response_index, status, message_text
                FROM platform_delivery_outbox
                WHERE platform_id = ? AND platform_queue_id = ?
                ORDER BY response_index
            """, (platform_id, queue_id)).fetchall()
            self.assertEqual(len(rows), 2)
            self.assertEqual([row["status"] for row in rows], ["pending", "pending"])
            self.assertEqual(rows[1]["message_text"], "reply two")
            db.commit()
            self.assertFalse(storage.persist_response_plan(
                context, queue_id, "worker-1",
                [{"chat_id": chat_id, "text": "replacement"}], now + 180,
            ))
            db.execute(
                "DELETE FROM platform_delivery_outbox WHERE platform_id = ? AND platform_queue_id = ?",
                (platform_id, queue_id),
            )
            db.execute(
                "DELETE FROM platform_message_queue WHERE platform_id = ? AND platform_queue_id = ?",
                (platform_id, queue_id),
            )


    def test_platform_delivery_adapter_cas_and_uncertain_quarantine_on_postgres(self):
        from runtime_storage import PlatformInboxStorage, PlatformRuntimeContext

        platform_id = f"deliv{self.suffix[:7]}"
        queue_id = f"q-{self.suffix}"
        chat_id = self._chat_id("delivery-adapter")
        context = PlatformRuntimeContext(platform_id)
        now = time.time()
        with bot.db_connect() as db:
            storage = PlatformInboxStorage(db)
            db.execute("""
                INSERT INTO platform_delivery_outbox(
                    platform_id, platform_queue_id, response_index, platform_chat_id,
                    message_text, status, attempts, created_at, updated_at
                ) VALUES(?, ?, 0, ?, 'reply', 'pending', 0, ?, ?)
            """, (platform_id, queue_id, chat_id, now, now))
            self.assertTrue(storage.transition_delivery(
                context, queue_id, 0, "pending", "sending"
            ))
            receipt = storage.get_delivery(context, queue_id, 0)
            self.assertEqual(receipt["status"], "sending")
            self.assertEqual(receipt["attempts"], 1)
            self.assertTrue(storage.transition_delivery(
                context, queue_id, 0, "sending", "uncertain", "provider timeout"
            ))
            with self.assertRaisesRegex(ValueError, "uncertain deliveries"):
                storage.transition_delivery(
                    context, queue_id, 0, "uncertain", "pending"
                )
            self.assertEqual(
                storage.get_delivery(context, queue_id, 0)["status"], "uncertain"
            )
            self.assertFalse(storage.transition_delivery(
                context, queue_id, 0, "sending", "sent"
            ))
            db.execute("""
                DELETE FROM platform_delivery_outbox
                WHERE platform_id = ? AND platform_queue_id = ?
            """, (platform_id, queue_id))


    def test_platform_history_and_feedback_adapter_on_postgres(self):
        from platform_storage import (
            get_platform_history,
            is_platform_feedback_pending,
        )
        from runtime_storage import PlatformInboxStorage, PlatformRuntimeContext

        platform_id = f"hist{self.suffix[:8]}"
        chat_id = self._chat_id("history-adapter")
        context = PlatformRuntimeContext(platform_id)
        with bot.db_connect() as db:
            storage = PlatformInboxStorage(db)
            db.executemany("""
                INSERT INTO platform_conversation_history(
                    platform_id, platform_chat_id, entry_id, role, content, created_at
                ) VALUES(?, ?, ?, ?, ?, ?)
            """, [
                (platform_id, chat_id, "entry-1", "user", "first", 1.0),
                (platform_id, chat_id, "entry-2", "assistant", "second", 2.0),
                ("other-platform", chat_id, "entry-3", "user", "isolated", 3.0),
            ])
            self.assertEqual(
                storage.get_history(context, chat_id, 1),
                [{"role": "assistant", "content": "second"}],
            )
            storage.set_feedback_pending(context, chat_id, True)
            self.assertTrue(is_platform_feedback_pending(db, platform_id, chat_id))
            self.assertFalse(is_platform_feedback_pending(db, "soroush", chat_id))
            storage.set_feedback_pending(context, chat_id, False)
            self.assertFalse(is_platform_feedback_pending(db, platform_id, chat_id))
            db.execute(
                "DELETE FROM platform_conversation_history WHERE platform_id = ?",
                (platform_id,),
            )
            db.execute(
                "DELETE FROM platform_feedback_pending WHERE platform_id = ?",
                (platform_id,),
            )


    def test_live_response_plan_dual_write_on_postgres(self):
        from platform_storage import (
            initialize_platform_delivery_storage, initialize_platform_storage,
            mirror_soroush_inbox_batch_in_transaction,
        )
        with bot.db_connect() as db:
            initialize_platform_storage(db)
            initialize_platform_delivery_storage(db)
            db.commit()
            db.execute("BEGIN")
            update_id = int(time.time() * 1000) % 2000000000
            chat_id = self._chat_id("response-plan-dual")
            db.execute(
                "INSERT INTO processed_updates(update_id,processed_at) VALUES(?,?)",
                (update_id, time.time()),
            )
            cur = db.execute("""
                INSERT INTO message_queue(update_id,chat_id,message_text,queued_at)
                VALUES(?,?,?,?) RETURNING id
            """, (update_id, chat_id, "question", time.time()))
            queue_id = cur.fetchone()["id"]
            mirror_soroush_inbox_batch_in_transaction(
                db, [(update_id, time.time())],
                [(queue_id, update_id, chat_id, "question", time.time())],
                None, time.time(),
            )
            db.execute("""
                UPDATE message_queue SET status='processing', locked_by='pg-response-worker'
                WHERE id=?
            """, (queue_id,))
            db.execute("""
                UPDATE platform_message_queue
                SET status='processing', locked_by='pg-response-worker'
                WHERE platform_id='soroush' AND platform_queue_id=?
            """, (str(queue_id),))
            db.commit()

        plan = [
            {"chat_id": chat_id, "text": "first"},
            {"chat_id": chat_id, "text": "second"},
        ]
        self.assertTrue(bot.db_prepare_response_plan(
            queue_id, "pg-response-worker", plan,
            history_user="question", history_assistant="answer",
        ))
        with bot.db_connect() as db:
            shadow = db.execute("""
                SELECT response_plan, response_index
                FROM platform_message_queue
                WHERE platform_id='soroush' AND platform_queue_id=?
            """, (str(queue_id),)).fetchone()
            self.assertEqual(json.loads(shadow["response_plan"]), plan)
            self.assertEqual(shadow["response_index"], 0)
            count = db.execute("""
                SELECT COUNT(*) AS n FROM platform_delivery_outbox
                WHERE platform_id='soroush' AND platform_queue_id=?
            """, (str(queue_id),)).fetchone()["n"]
            self.assertEqual(count, 2)
            db.execute("DELETE FROM platform_delivery_outbox WHERE platform_id='soroush' AND platform_queue_id=?", (str(queue_id),))
            db.execute("DELETE FROM delivery_outbox WHERE queue_id=?", (queue_id,))
            db.execute("DELETE FROM platform_message_queue WHERE platform_id='soroush' AND platform_queue_id=?", (str(queue_id),))
            db.execute("DELETE FROM message_queue WHERE id=?", (queue_id,))
            db.execute("DELETE FROM platform_processed_updates WHERE platform_id='soroush' AND update_id=?", (str(update_id),))
            db.execute("DELETE FROM processed_updates WHERE update_id=?", (update_id,))
            # Initialization may have imported outbox fixtures that earlier
            # tests later removed from the legacy table. Restore exact parity.
            db.execute("""
                DELETE FROM platform_delivery_outbox
                WHERE platform_id='soroush'
                  AND NOT EXISTS (
                      SELECT 1 FROM delivery_outbox l
                      WHERE CAST(l.queue_id AS TEXT)=platform_delivery_outbox.platform_queue_id
                        AND l.response_index=platform_delivery_outbox.response_index
                  )
            """)



    def test_live_delivery_transition_dual_write_on_postgres(self):
        from platform_storage import (
            initialize_platform_delivery_storage, initialize_platform_storage,
            mirror_soroush_inbox_batch_in_transaction,
        )
        with bot.db_connect() as db:
            initialize_platform_storage(db)
            initialize_platform_delivery_storage(db)
            db.commit()
            db.execute("BEGIN")
            update_id = int(time.time() * 1000) % 2000000000
            chat_id = self._chat_id("delivery-transition-dual")
            db.execute(
                "INSERT INTO processed_updates(update_id,processed_at) VALUES(?,?)",
                (update_id, time.time()),
            )
            cur = db.execute("""
                INSERT INTO message_queue(update_id,chat_id,message_text,queued_at)
                VALUES(?,?,?,?) RETURNING id
            """, (update_id, chat_id, "question", time.time()))
            queue_id = cur.fetchone()["id"]
            mirror_soroush_inbox_batch_in_transaction(
                db, [(update_id, time.time())],
                [(queue_id, update_id, chat_id, "question", time.time())],
                None, time.time(),
            )
            db.execute("""
                UPDATE message_queue SET status='processing', locked_by='pg-delivery-worker'
                WHERE id=?
            """, (queue_id,))
            db.execute("""
                UPDATE platform_message_queue SET status='processing', locked_by='pg-delivery-worker'
                WHERE platform_id='soroush' AND platform_queue_id=?
            """, (str(queue_id),))
            db.commit()

        self.assertTrue(bot.db_prepare_response_plan(
            queue_id, "pg-delivery-worker",
            [{"chat_id": chat_id, "text": "answer"}],
            history_user="question", history_assistant="answer",
        ))
        self.assertTrue(bot.db_mark_delivery_sending(queue_id, 0))
        self.assertTrue(bot.db_mark_delivery_sent(queue_id, 0))
        self.assertTrue(bot.db_advance_response(queue_id, "pg-delivery-worker", 0))
        with bot.db_connect() as db:
            shadow = db.execute("""
                SELECT status, attempts FROM platform_delivery_outbox
                WHERE platform_id='soroush' AND platform_queue_id=? AND response_index=0
            """, (str(queue_id),)).fetchone()
            self.assertEqual((shadow["status"], shadow["attempts"]), ("sent", 1))
            self.assertEqual(
                db.execute("""
                    SELECT response_index FROM platform_message_queue
                    WHERE platform_id='soroush' AND platform_queue_id=?
                """, (str(queue_id),)).fetchone()["response_index"], 1
            )
            db.execute("DELETE FROM platform_delivery_outbox WHERE platform_id='soroush' AND platform_queue_id=?", (str(queue_id),))
            db.execute("DELETE FROM delivery_outbox WHERE queue_id=?", (queue_id,))
            db.execute("DELETE FROM platform_message_queue WHERE platform_id='soroush' AND platform_queue_id=?", (str(queue_id),))
            db.execute("DELETE FROM message_queue WHERE id=?", (queue_id,))
            db.execute("DELETE FROM platform_processed_updates WHERE platform_id='soroush' AND update_id=?", (str(update_id),))
            db.execute("DELETE FROM processed_updates WHERE update_id=?", (update_id,))
            db.execute("""
                DELETE FROM platform_delivery_outbox
                WHERE platform_id='soroush'
                  AND NOT EXISTS (
                      SELECT 1 FROM delivery_outbox l
                      WHERE CAST(l.queue_id AS TEXT)=platform_delivery_outbox.platform_queue_id
                        AND l.response_index=platform_delivery_outbox.response_index
                  )
            """)



    def test_live_item_lifecycle_dual_write_on_postgres(self):
        from platform_storage import (
            initialize_platform_delivery_storage, initialize_platform_storage,
            mirror_soroush_inbox_batch_in_transaction,
        )
        with bot.db_connect() as db:
            initialize_platform_storage(db)
            initialize_platform_delivery_storage(db)
            db.commit()

        def create_processing_item(suffix, worker_id):
            update_id = int(time.time() * 1000) % 2000000000
            chat_id = self._chat_id(suffix)
            with bot.db_connect() as db:
                db.execute("BEGIN")
                db.execute(
                    "INSERT INTO processed_updates(update_id,processed_at) VALUES(?,?)",
                    (update_id, time.time()),
                )
                cur = db.execute("""
                    INSERT INTO message_queue(update_id,chat_id,message_text,queued_at)
                    VALUES(?,?,?,?) RETURNING id
                """, (update_id, chat_id, "question", time.time()))
                queue_id = cur.fetchone()["id"]
                mirror_soroush_inbox_batch_in_transaction(
                    db, [(update_id, time.time())],
                    [(queue_id, update_id, chat_id, "question", time.time())],
                    None, time.time(),
                )
                db.execute("""
                    UPDATE message_queue SET status='processing', locked_by=?
                    WHERE id=?
                """, (worker_id, queue_id))
                db.execute("""
                    UPDATE platform_message_queue SET status='processing', locked_by=?
                    WHERE platform_id='soroush' AND platform_queue_id=?
                """, (worker_id, str(queue_id)))
                db.commit()
            return queue_id, update_id, chat_id

        complete_worker = "pg-complete-worker"
        complete_id, complete_update, complete_chat = create_processing_item(
            "lifecycle-complete", complete_worker
        )
        self.assertTrue(bot.db_prepare_response_plan(
            complete_id, complete_worker,
            [{"chat_id": complete_chat, "text": "answer"}],
            history_user="question", history_assistant="answer",
            feedback_action="set",
        ))
        self.assertTrue(bot.db_mark_delivery_sending(complete_id, 0))
        self.assertTrue(bot.db_mark_delivery_sent(complete_id, 0))
        self.assertTrue(bot.db_advance_response(complete_id, complete_worker, 0))
        self.assertTrue(bot.db_finish_message(complete_id, complete_worker))

        retry_worker = "pg-retry-worker"
        retry_id, retry_update, retry_chat = create_processing_item(
            "lifecycle-retry", retry_worker
        )
        self.assertTrue(bot.db_retry_message(
            retry_id, retry_worker, 2, "temporary", retry_after=1
        ))
        with bot.db_connect() as db:
            retry_shadow = db.execute("""
                SELECT status, attempts, last_error, locked_by
                FROM platform_message_queue
                WHERE platform_id='soroush' AND platform_queue_id=?
            """, (str(retry_id),)).fetchone()
            self.assertEqual(
                (retry_shadow["status"], retry_shadow["attempts"],
                 retry_shadow["last_error"], retry_shadow["locked_by"]),
                ("pending", 2, "temporary", None),
            )

        dead_worker = "pg-dead-worker"
        dead_id, dead_update, dead_chat = create_processing_item(
            "lifecycle-dead", dead_worker
        )
        self.assertIsNotNone(bot.db_dead_letter(dead_id, dead_worker, "permanent failure"))
        with bot.db_connect() as db:
            legacy_dead = db.execute(
                "SELECT id, status FROM dead_letters WHERE original_queue_id=?",
                (dead_id,),
            ).fetchone()
            shadow_dead = db.execute("""
                SELECT platform_dead_letter_id, status
                FROM platform_dead_letters
                WHERE platform_id='soroush' AND original_platform_queue_id=?
            """, (str(dead_id),)).fetchone()
            self.assertEqual(
                (str(legacy_dead["id"]), legacy_dead["status"]),
                (shadow_dead["platform_dead_letter_id"], shadow_dead["status"]),
            )

            db.execute("DELETE FROM platform_conversation_history WHERE platform_id='soroush' AND platform_chat_id=?", (complete_chat,))
            db.execute("DELETE FROM conversation_history WHERE chat_id=?", (complete_chat,))
            db.execute("DELETE FROM platform_feedback_pending WHERE platform_id='soroush' AND platform_chat_id=?", (complete_chat,))
            db.execute("DELETE FROM feedback_pending WHERE chat_id=?", (complete_chat,))
            db.execute("DELETE FROM platform_delivery_outbox WHERE platform_id='soroush' AND platform_queue_id=?", (str(complete_id),))
            db.execute("DELETE FROM delivery_outbox WHERE queue_id=?", (complete_id,))
            db.execute("DELETE FROM platform_message_queue WHERE platform_id='soroush' AND platform_queue_id IN (?, ?)", (str(retry_id), str(dead_id)))
            db.execute("DELETE FROM message_queue WHERE id IN (?, ?)", (retry_id, dead_id))
            db.execute("DELETE FROM platform_dead_letters WHERE platform_id='soroush' AND platform_dead_letter_id=?", (str(legacy_dead["id"]),))
            db.execute("DELETE FROM dead_letters WHERE id=?", (legacy_dead["id"],))
            for update_id in (complete_update, retry_update, dead_update):
                db.execute("DELETE FROM platform_processed_updates WHERE platform_id='soroush' AND update_id=?", (str(update_id),))
                db.execute("DELETE FROM processed_updates WHERE update_id=?", (update_id,))
            db.execute("""
                DELETE FROM platform_message_queue
                WHERE platform_id='soroush'
                  AND platform_queue_id NOT IN (SELECT CAST(id AS TEXT) FROM message_queue)
            """)
            db.execute("""
                DELETE FROM platform_delivery_outbox
                WHERE platform_id='soroush'
                  AND NOT EXISTS (
                      SELECT 1 FROM delivery_outbox l
                      WHERE CAST(l.queue_id AS TEXT)=platform_delivery_outbox.platform_queue_id
                        AND l.response_index=platform_delivery_outbox.response_index
                  )
            """)
            db.execute("""
                DELETE FROM platform_dead_letters
                WHERE platform_id='soroush'
                  AND NOT EXISTS (
                      SELECT 1 FROM dead_letters l
                      WHERE CAST(l.id AS TEXT)=platform_dead_letters.platform_dead_letter_id
                  )
            """)



    def test_dead_letter_requeue_dual_write_on_postgres(self):
        from platform_storage import (
            initialize_platform_delivery_storage, initialize_platform_storage,
            mirror_soroush_inbox_batch_in_transaction,
        )
        with bot.db_connect() as db:
            initialize_platform_storage(db)
            initialize_platform_delivery_storage(db)
            db.commit()
            db.execute("BEGIN")
            update_id = int(time.time() * 1000) % 2000000000
            chat_id = self._chat_id("dead-requeue-dual")
            db.execute(
                "INSERT INTO processed_updates(update_id,processed_at) VALUES(?,?)",
                (update_id, time.time()),
            )
            cur = db.execute("""
                INSERT INTO message_queue(update_id,chat_id,message_text,queued_at)
                VALUES(?,?,?,?) RETURNING id
            """, (update_id, chat_id, "retry me", time.time()))
            queue_id = cur.fetchone()["id"]
            mirror_soroush_inbox_batch_in_transaction(
                db, [(update_id, time.time())],
                [(queue_id, update_id, chat_id, "retry me", time.time())],
                None, time.time(),
            )
            db.execute("""
                UPDATE message_queue SET status='processing', locked_by='pg-dead-requeue-worker'
                WHERE id=?
            """, (queue_id,))
            db.execute("""
                UPDATE platform_message_queue SET status='processing', locked_by='pg-dead-requeue-worker'
                WHERE platform_id='soroush' AND platform_queue_id=?
            """, (str(queue_id),))
            db.commit()

        self.assertIsNotNone(bot.db_dead_letter(
            queue_id, "pg-dead-requeue-worker", "temporary processing failure"
        ))
        with bot.db_connect() as db:
            dead = db.execute(
                "SELECT id FROM dead_letters WHERE original_queue_id=?",
                (queue_id,),
            ).fetchone()
            dead_id = dead["id"]
        result = bot.db_requeue_dead_letter(dead_id)
        self.assertTrue(result["ok"], result)
        with bot.db_connect() as db:
            shadow_queue = db.execute("""
                SELECT platform_queue_id, status, platform_chat_id, message_text
                FROM platform_message_queue
                WHERE platform_id='soroush' AND platform_queue_id=?
            """, (str(result["queue_id"]),)).fetchone()
            shadow_dead = db.execute("""
                SELECT status, requeued_platform_queue_id
                FROM platform_dead_letters
                WHERE platform_id='soroush' AND platform_dead_letter_id=?
            """, (str(dead_id),)).fetchone()
            self.assertEqual(
                (shadow_queue["platform_queue_id"], shadow_queue["status"],
                 shadow_queue["platform_chat_id"], shadow_queue["message_text"]),
                (str(result["queue_id"]), "pending", chat_id, "retry me"),
            )
            self.assertEqual(
                (shadow_dead["status"], shadow_dead["requeued_platform_queue_id"]),
                ("requeued", str(result["queue_id"])),
            )
            db.execute("DELETE FROM platform_message_queue WHERE platform_id='soroush' AND platform_queue_id=?", (str(result["queue_id"]),))
            db.execute("DELETE FROM message_queue WHERE id=?", (result["queue_id"],))
            db.execute("DELETE FROM platform_dead_letters WHERE platform_id='soroush' AND platform_dead_letter_id=?", (str(dead_id),))
            db.execute("DELETE FROM dead_letters WHERE id=?", (dead_id,))
            db.execute("DELETE FROM platform_processed_updates WHERE platform_id='soroush' AND update_id=?", (str(update_id),))
            db.execute("DELETE FROM processed_updates WHERE update_id=?", (update_id,))
            db.execute("""
                DELETE FROM platform_message_queue
                WHERE platform_id='soroush'
                  AND platform_queue_id NOT IN (SELECT CAST(id AS TEXT) FROM message_queue)
            """)


if __name__ == "__main__":
    unittest.main(verbosity=2)