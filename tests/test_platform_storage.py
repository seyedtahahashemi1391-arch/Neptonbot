import sqlite3
import unittest

from platform_storage import (
    get_platform_cursor,
    initialize_platform_storage,
    is_platform_feedback_pending,
    mark_platform_update_processed,
    platform_chat_key,
    set_platform_cursor,
    set_platform_feedback_pending,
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
        
if __name__ == "__main__":
    unittest.main()
