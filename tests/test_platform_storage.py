import sqlite3
import unittest

from platform_storage import (
    get_platform_cursor,
    consume_platform_request_limit,
    get_platform_admin_chat_id,
    acquire_platform_runtime_lease,
    renew_platform_runtime_lease,
    release_platform_runtime_lease,
    initialize_platform_storage,
    is_platform_feedback_pending,
    mark_platform_update_processed,
    persist_platform_inbox_batch,
    platform_chat_key,
    set_platform_cursor,
    set_platform_admin_chat_id,
    set_platform_feedback_pending,
    initialize_platform_delivery_storage,
    audit_platform_delivery_storage,
    audit_platform_state_storage,
    mirror_soroush_inbox_batch_in_transaction,
)


class PlatformStorageTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("CREATE TABLE bot_state (key TEXT PRIMARY KEY, value TEXT)")
        self.db.execute(
            "CREATE TABLE processed_updates (update_id INTEGER PRIMARY KEY, processed_at REAL NOT NULL)"
        )
        self.db.execute("""
            CREATE TABLE conversation_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at REAL NOT NULL
            )
        """)
        self.db.execute(
            "CREATE TABLE feedback_pending (chat_id TEXT PRIMARY KEY)"
        )

        self.db.executescript("""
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
                response_index INTEGER NOT NULL, chat_id TEXT NOT NULL, message_text TEXT NOT NULL,
                reply_markup TEXT, status TEXT NOT NULL DEFAULT 'pending',
                attempts INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL,
                updated_at REAL NOT NULL, last_error TEXT, UNIQUE(queue_id, response_index)
            );
            CREATE TABLE dead_letters (
                id INTEGER PRIMARY KEY AUTOINCREMENT, original_queue_id INTEGER,
                update_id INTEGER, chat_id TEXT NOT NULL, message_text TEXT NOT NULL,
                response_plan TEXT, response_index INTEGER NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL, last_error TEXT, failed_at REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'open', requeued_at REAL, requeued_queue_id INTEGER
            );
        """)
    
    def tearDown(self):
        self.db.close()

    def test_initialization_is_idempotent_and_preserves_legacy_soroush_state(self):
        self.db.execute(
            "INSERT INTO bot_state(key, value) VALUES('polling_offset', '123')"
        )
        self.db.execute(
            "INSERT INTO processed_updates(update_id, processed_at) VALUES(9, 10.5)"
        )
        self.db.execute("""
            INSERT INTO conversation_history(chat_id, role, content, created_at)
            VALUES('42', 'user', 'hello', 11.5)
        """)
        self.db.execute("INSERT INTO feedback_pending(chat_id) VALUES('42')")
        initialize_platform_storage(self.db)
        initialize_platform_storage(self.db)

        self.assertEqual(get_platform_cursor(self.db, "soroush"), "123")
        processed = self.db.execute("""
            SELECT update_id FROM platform_processed_updates
            WHERE platform_id='soroush'
        """).fetchone()
        self.assertEqual(processed["update_id"], "9")

        history = self.db.execute("""
            SELECT platform_id, platform_chat_id, entry_id, role, content
            FROM platform_conversation_history
        """).fetchall()
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["platform_id"], "soroush")
        self.assertEqual(history[0]["platform_chat_id"], "42")
        self.assertEqual(history[0]["entry_id"], "legacy:1")
        self.assertEqual(history[0]["content"], "hello")
        self.assertTrue(is_platform_feedback_pending(self.db, "soroush", "42"))


    def test_admin_identity_is_platform_scoped_and_legacy_soroush_is_backfilled(self):
        self.db.execute(
            "INSERT INTO bot_state(key, value) VALUES('admin_chat_id', 'soroush-admin')"
        )
        initialize_platform_storage(self.db)
        self.assertEqual(get_platform_admin_chat_id(self.db, "soroush"), "soroush-admin")
        self.assertIsNone(get_platform_admin_chat_id(self.db, "telegram"))
        self.assertTrue(set_platform_admin_chat_id(self.db, "telegram", "telegram-admin"))
        self.assertEqual(get_platform_admin_chat_id(self.db, "telegram"), "telegram-admin")
        initialize_platform_storage(self.db)
        self.assertEqual(get_platform_admin_chat_id(self.db, "telegram"), "telegram-admin")
        self.assertEqual(get_platform_admin_chat_id(self.db, "soroush"), "soroush-admin")
        self.assertTrue(set_platform_admin_chat_id(self.db, "telegram", None))
        self.assertIsNone(get_platform_admin_chat_id(self.db, "telegram"))

    def test_legacy_platform_inbox_mirror_is_atomic_and_preserves_queue_ids(self):
        initialize_platform_storage(self.db)
        initialize_platform_delivery_storage(self.db)
        self.db.commit()
        self.db.execute("BEGIN")
        self.db.execute("""
            INSERT INTO processed_updates(update_id, processed_at) VALUES(101, 10.0)
        """)
        cur=self.db.execute("""
            INSERT INTO message_queue(update_id,chat_id,message_text,queued_at)
            VALUES(101,'chat-101','hello',10.0)
        """)
        queue_id=cur.lastrowid
        self.db.execute("""
            INSERT INTO bot_state(key,value) VALUES('polling_offset','102')
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """)
        mirror_soroush_inbox_batch_in_transaction(
            self.db, [(101,10.0)], [(queue_id,101,'chat-101','hello',10.0)],
            "102", 11.0,
        )
        self.db.commit()
        row=self.db.execute("""
            SELECT platform_queue_id,update_id,platform_chat_id,message_text
            FROM platform_message_queue WHERE platform_id='soroush'
        """).fetchone()
        self.assertEqual(
            (row["platform_queue_id"],row["update_id"],row["platform_chat_id"],row["message_text"]),
            (str(queue_id),"101","chat-101","hello"),
        )
        self.assertEqual(get_platform_cursor(self.db,"soroush"),"102")

    def test_legacy_platform_inbox_mirror_requires_outer_transaction(self):
        initialize_platform_storage(self.db)
        initialize_platform_delivery_storage(self.db)
        self.db.commit()
        with self.assertRaises(RuntimeError):
            mirror_soroush_inbox_batch_in_transaction(
                self.db, [], [], "opaque-next", 1.0,
            )

    def test_legacy_platform_inbox_mirror_failure_rolls_back_both_sides(self):
        initialize_platform_storage(self.db)
        initialize_platform_delivery_storage(self.db)
        self.db.commit()
        self.db.execute("BEGIN")
        self.db.execute("INSERT INTO processed_updates(update_id,processed_at) VALUES(202,20)")
        cur=self.db.execute("""
            INSERT INTO message_queue(update_id,chat_id,message_text,queued_at)
            VALUES(202,'chat-202','hello',20)
        """)
        self.db.execute("INSERT INTO bot_state(key,value) VALUES('polling_offset','203')")
        with self.assertRaises(ValueError):
            mirror_soroush_inbox_batch_in_transaction(
                self.db, [(202,20)], [(cur.lastrowid,202,'chat-202',object(),20)],
                "203", 21,
            )
        self.db.rollback()
        self.assertIsNone(get_platform_cursor(self.db,"soroush"))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM processed_updates").fetchone()[0],0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM message_queue").fetchone()[0],0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM platform_message_queue").fetchone()[0],0)


    def test_platform_runtime_lease_is_exclusive_renewable_and_owner_scoped(self):
        initialize_platform_storage(self.db)
        self.db.commit()
        self.assertTrue(acquire_platform_runtime_lease(
            self.db, "telegram", "worker-a", 100.0, 60.0
        ))
        self.assertFalse(acquire_platform_runtime_lease(
            self.db, "telegram", "worker-b", 110.0, 60.0
        ))
        self.assertFalse(renew_platform_runtime_lease(
            self.db, "telegram", "worker-b", 120.0, 60.0
        ))
        self.assertTrue(renew_platform_runtime_lease(
            self.db, "telegram", "worker-a", 120.0, 60.0
        ))
        self.assertFalse(release_platform_runtime_lease(
            self.db, "telegram", "worker-b", 121.0
        ))
        self.assertFalse(acquire_platform_runtime_lease(
            self.db, "telegram", "worker-b", 179.0, 60.0
        ))
        self.assertTrue(release_platform_runtime_lease(
            self.db, "telegram", "worker-a", 180.0
        ))
        self.assertTrue(acquire_platform_runtime_lease(
            self.db, "telegram", "worker-b", 181.0, 60.0
        ))

    def test_platform_runtime_lease_expires_and_isolated_by_platform(self):
        initialize_platform_storage(self.db)
        self.db.commit()
        self.assertTrue(acquire_platform_runtime_lease(
            self.db, "rubika", "owner-a", 10.0, 5.0
        ))
        self.assertTrue(acquire_platform_runtime_lease(
            self.db, "telegram", "owner-b", 11.0, 5.0
        ))
        self.assertTrue(acquire_platform_runtime_lease(
            self.db, "rubika", "owner-c", 15.0, 5.0
        ))

    def test_platform_runtime_lease_rejects_invalid_inputs(self):
        initialize_platform_storage(self.db)
        self.db.commit()
        for args in [
            ("Telegram", "owner", 1.0, 10.0),
            ("telegram", "", 1.0, 10.0),
            ("telegram", "owner", float("nan"), 10.0),
            ("telegram", "owner", 1.0, 0.0),
        ]:
            with self.subTest(args=args):
                with self.assertRaises(ValueError):
                    acquire_platform_runtime_lease(self.db, *args)

    def test_opaque_cursors_are_kept_separate_per_platform(self):
        initialize_platform_storage(self.db)
        set_platform_cursor(self.db, "soroush", "125", 1)
        set_platform_cursor(self.db, "rubika", "opaque:cursor/next", 2)
        self.assertEqual(get_platform_cursor(self.db, "soroush"), "125")
        self.assertEqual(get_platform_cursor(self.db, "rubika"), "opaque:cursor/next")

    def test_processed_update_deduplication_is_platform_scoped(self):
        initialize_platform_storage(self.db)
        self.assertTrue(mark_platform_update_processed(self.db, "soroush", "42", 1))
        self.assertFalse(mark_platform_update_processed(self.db, "soroush", "42", 2))
        self.assertTrue(mark_platform_update_processed(self.db, "rubika", "42", 3))


    def test_inbox_batch_and_cursor_commit_atomically_with_deduplication(self):
        initialize_platform_storage(self.db)
        self.db.commit()
        inserted = persist_platform_inbox_batch(
            self.db, "rubika",
            [("u-1", 1.0), ("u-2", 2.0), ("u-1", 3.0)],
            "opaque/next?cursor=2", 4.0,
        )
        self.assertEqual(inserted, 2)
        self.assertEqual(get_platform_cursor(self.db, "rubika"), "opaque/next?cursor=2")
        self.assertFalse(mark_platform_update_processed(self.db, "rubika", "u-1", 5.0))
        self.assertTrue(mark_platform_update_processed(self.db, "soroush", "u-1", 5.0))

    def test_inbox_batch_failure_rolls_back_all_updates_and_cursor(self):
        initialize_platform_storage(self.db)
        self.db.commit()
        with self.assertRaises(ValueError):
            persist_platform_inbox_batch(
                self.db, "soroush",
                [("valid-first", 1.0), (True, 2.0)],
                "must-not-advance", 3.0,
            )
        self.assertIsNone(get_platform_cursor(self.db, "soroush"))
        count = self.db.execute(
            "SELECT COUNT(*) AS n FROM platform_processed_updates "
            "WHERE platform_id='soroush'"
        ).fetchone()["n"]
        self.assertEqual(count, 0)

    def test_chat_keys_are_unambiguous_and_platform_scoped(self):
        self.assertEqual(platform_chat_key("soroush", "42"), "soroush:2:42")
        self.assertNotEqual(
            platform_chat_key("soroush", "42"),
            platform_chat_key("rubika", "42"),
        )
        self.assertNotEqual(
            platform_chat_key("soroush", "1:2"),
            platform_chat_key("soroush", "12"),
        )

    def test_feedback_state_is_scoped_and_can_be_cleared(self):
        initialize_platform_storage(self.db)
        set_platform_feedback_pending(self.db, "soroush", "42", True)
        self.assertTrue(is_platform_feedback_pending(self.db, "soroush", "42"))
        self.assertFalse(is_platform_feedback_pending(self.db, "rubika", "42"))
        set_platform_feedback_pending(self.db, "soroush", "42", False)
        self.assertFalse(is_platform_feedback_pending(self.db, "soroush", "42"))

    def test_rejects_invalid_platform_and_cursor_values(self):
        initialize_platform_storage(self.db)
        with self.assertRaises(ValueError):
            get_platform_cursor(self.db, "Soroush")
        with self.assertRaises(ValueError):
            set_platform_cursor(self.db, "rubika", 123, 1)
        with self.assertRaises(ValueError):
            platform_chat_key("rubika", "")
        

    def test_delivery_storage_preserves_uncertain_state_and_relationships(self):
        self.db.execute("""
            INSERT INTO message_queue(id, update_id, chat_id, message_text, queued_at,
                attempts, status, retry_at, response_index, lease_until, clear_history)
            VALUES(7, 101, '42', 'hello', 1, 2, 'processing', 0, 1, 99, 0)
        """)
        self.db.execute("""
            INSERT INTO delivery_outbox(queue_id, response_index, chat_id, message_text,
                status, attempts, created_at, updated_at, last_error)
            VALUES(7, 1, '42', 'reply', 'uncertain', 1, 2, 3, 'timeout')
        """)
        self.db.execute("""
            INSERT INTO dead_letters(id, original_queue_id, update_id, chat_id, message_text,
                response_index, attempts, last_error, failed_at)
            VALUES(9, 7, 101, '42', 'hello', 1, 3, 'ambiguous', 4)
        """)
        initialize_platform_delivery_storage(self.db)
        initialize_platform_delivery_storage(self.db)
        receipt = self.db.execute("""
            SELECT status, last_error FROM platform_delivery_outbox
            WHERE platform_id='soroush' AND platform_queue_id='7' AND response_index=1
        """).fetchone()
        self.assertEqual((receipt["status"], receipt["last_error"]), ("uncertain", "timeout"))
        dead = self.db.execute("""
            SELECT original_platform_queue_id FROM platform_dead_letters
            WHERE platform_id='soroush' AND platform_dead_letter_id='9'
        """).fetchone()
        self.assertEqual(dead["original_platform_queue_id"], "7")
        self.db.execute("UPDATE delivery_outbox SET status='sent' WHERE queue_id=7 AND response_index=1")
        initialize_platform_delivery_storage(self.db)
        self.assertEqual(self.db.execute("""
            SELECT status FROM platform_delivery_outbox
            WHERE platform_id='soroush' AND platform_queue_id='7' AND response_index=1
        """).fetchone()["status"], "sent")
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) AS n FROM platform_delivery_outbox"
        ).fetchone()["n"], 1)


    def test_delivery_storage_audit_detects_and_clears_drift(self):
        self.db.execute("""
            INSERT INTO message_queue(id, update_id, chat_id, message_text, queued_at,
                attempts, status, retry_at, response_index, lease_until, clear_history)
            VALUES(17, 202, 'audit-chat', 'audit payload', 10, 0, 'pending', 0, 0, 0, 0)
        """)
        self.db.execute("""
            INSERT INTO delivery_outbox(queue_id, response_index, chat_id, message_text,
                status, attempts, created_at, updated_at)
            VALUES(17, 0, 'audit-chat', 'reply', 'uncertain', 1, 11, 12)
        """)
        self.db.execute("""
            INSERT INTO dead_letters(id, original_queue_id, update_id, chat_id,
                message_text, attempts, failed_at)
            VALUES(27, 17, 202, 'audit-chat', 'audit payload', 2, 13)
        """)
        initialize_platform_delivery_storage(self.db)
        report = audit_platform_delivery_storage(self.db)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["tables"]["outbox"]["shadow_count"], 1)
        self.db.execute("""
            UPDATE platform_delivery_outbox SET status='pending'
            WHERE platform_id='soroush' AND platform_queue_id='17' AND response_index=0
        """)
        drift = audit_platform_delivery_storage(self.db)
        self.assertFalse(drift["ok"])
        self.assertEqual(drift["tables"]["outbox"]["mismatched"], 1)
        self.db.execute("""
            UPDATE platform_delivery_outbox SET status='uncertain'
            WHERE platform_id='soroush' AND platform_queue_id='17' AND response_index=0
        """)
        self.assertTrue(audit_platform_delivery_storage(self.db)["ok"])


    def test_full_state_preflight_detects_parity_and_blocks_ambiguous_delivery(self):
        self.db.execute("INSERT INTO bot_state(key, value) VALUES('polling_offset', '123')")
        self.db.execute("INSERT INTO processed_updates(update_id, processed_at) VALUES(9, 10.5)")
        self.db.execute("""
            INSERT INTO conversation_history(chat_id, role, content, created_at)
            VALUES('42', 'user', 'hello', 11.5)
        """)
        self.db.execute("INSERT INTO feedback_pending(chat_id) VALUES('42')")
        self.db.execute("""
            INSERT INTO message_queue(id, update_id, chat_id, message_text, queued_at,
                status, retry_at)
            VALUES(7, 101, '42', 'queued', 12, 'pending', 0)
        """)
        self.db.execute("""
            INSERT INTO delivery_outbox(queue_id, response_index, chat_id, message_text,
                status, attempts, created_at, updated_at, last_error)
            VALUES(7, 0, '42', 'reply', 'uncertain', 1, 13, 14, 'timeout')
        """)
        self.db.execute("""
            INSERT INTO dead_letters(id, original_queue_id, update_id, chat_id,
                message_text, attempts, failed_at)
            VALUES(9, 7, 101, '42', 'failed', 2, 15)
        """)
        initialize_platform_storage(self.db)
        initialize_platform_delivery_storage(self.db)

        report = audit_platform_state_storage(self.db)
        self.assertTrue(report["ok"], report)
        self.assertFalse(report["cutover_safe"])
        self.assertIn("queue_not_drained", report["blockers"])
        self.assertIn("ambiguous_delivery_requires_manual_reconciliation", report["blockers"])
        self.assertIn("open_dead_letters_require_review", report["blockers"])
        self.assertEqual(report["state"]["runtime_quiescence"]["ambiguous_outbox_rows"], 1)

    def test_full_state_preflight_detects_history_and_feedback_drift(self):
        initialize_platform_storage(self.db)
        initialize_platform_delivery_storage(self.db)
        self.db.execute("""
            INSERT INTO conversation_history(chat_id, role, content, created_at)
            VALUES('42', 'user', 'hello', 11.5)
        """)
        self.db.execute("""
            INSERT INTO platform_conversation_history(
                platform_id, platform_chat_id, entry_id, role, content, created_at
            ) VALUES('soroush', 'wrong-chat', 'legacy:1', 'user', 'changed', 11.5)
        """)
        report = audit_platform_state_storage(self.db)
        self.assertFalse(report["ok"])
        self.assertIn("conversation_history_mismatch", report["blockers"])




    def test_inbox_batch_enqueues_only_new_message_updates_atomically(self):
        from platform_storage import initialize_platform_delivery_storage
        initialize_platform_storage(self.db)
        initialize_platform_delivery_storage(self.db)
        self.db.commit()
        inserted = persist_platform_inbox_batch(
            self.db, "rubika",
            [
                ("msg-1", 10.0, "chat-A", "hello"),
                ("event-2", 11.0),
                ("msg-1", 12.0, "chat-A", "duplicate"),
            ],
            "opaque/messages/next", 13.0,
        )
        self.assertEqual(inserted, 2)
        queue = self.db.execute("""
            SELECT platform_queue_id, platform_chat_id, message_text, status
            FROM platform_message_queue
            WHERE platform_id='rubika'
        """).fetchall()
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue[0]["platform_queue_id"], "msg-1")
        self.assertEqual(queue[0]["platform_chat_id"], "chat-A")
        self.assertEqual(queue[0]["message_text"], "hello")
        self.assertEqual(queue[0]["status"], "pending")

    def test_inbox_message_queue_failure_rolls_back_dedup_and_cursor(self):
        from platform_storage import initialize_platform_delivery_storage
        initialize_platform_storage(self.db)
        initialize_platform_delivery_storage(self.db)
        self.db.commit()
        with self.assertRaises(ValueError):
            persist_platform_inbox_batch(
                self.db, "rubika",
                [("valid-message", 10.0, "chat-A", "hello"),
                 ("bad-message", 11.0, "chat-B", object())],
                "must-not-advance", 12.0,
            )
        self.assertIsNone(get_platform_cursor(self.db, "rubika"))
        self.assertEqual(self.db.execute("""
            SELECT COUNT(*) AS n FROM platform_processed_updates
            WHERE platform_id='rubika'
        """).fetchone()["n"], 0)
        self.assertEqual(self.db.execute("""
            SELECT COUNT(*) AS n FROM platform_message_queue
            WHERE platform_id='rubika'
        """).fetchone()["n"], 0)


    def test_platform_request_limit_is_scoped_idempotent_and_resets(self):
        initialize_platform_storage(self.db)
        self.db.commit()
        self.assertEqual(
            consume_platform_request_limit(self.db, "telegram", "chat-1", "q1", 100.0, 2, 60),
            "allowed",
        )
        self.assertEqual(
            consume_platform_request_limit(self.db, "telegram", "chat-1", "q2", 101.0, 2, 60),
            "allowed",
        )
        self.assertEqual(
            consume_platform_request_limit(self.db, "telegram", "chat-1", "q3", 102.0, 2, 60),
            "notice",
        )
        self.assertEqual(
            consume_platform_request_limit(self.db, "telegram", "chat-1", "q3", 103.0, 2, 60),
            "notice",
        )
        self.assertEqual(
            consume_platform_request_limit(self.db, "telegram", "chat-1", "q4", 104.0, 2, 60),
            "silent",
        )
        self.assertEqual(
            consume_platform_request_limit(self.db, "telegram", "chat-1", "q4", 105.0, 2, 60),
            "silent",
        )
        self.assertEqual(
            consume_platform_request_limit(self.db, "rubika", "chat-1", "q1", 105.0, 2, 60),
            "allowed",
        )
        self.assertEqual(
            consume_platform_request_limit(self.db, "telegram", "chat-1", "q5", 160.0, 2, 60),
            "allowed",
        )

    def test_platform_request_limit_rejects_invalid_values(self):
        initialize_platform_storage(self.db)
        self.db.commit()
        for args in (
            ("telegram", "chat", "q", float("nan"), 2, 60),
            ("telegram", "chat", "q", 1.0, 0, 60),
            ("telegram", "chat", "q", 1.0, 2, 0),
        ):
            with self.subTest(args=args):
                with self.assertRaises(ValueError):
                    consume_platform_request_limit(self.db, *args)


if __name__ == "__main__":
    unittest.main()
