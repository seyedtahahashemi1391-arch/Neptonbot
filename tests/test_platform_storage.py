import sqlite3
import unittest

from platform_storage import (
    get_platform_cursor,
    initialize_platform_storage,
    mark_platform_update_processed,
    set_platform_cursor,
)


class PlatformStorageTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("CREATE TABLE bot_state (key TEXT PRIMARY KEY, value TEXT)")
        self.db.execute(
            "CREATE TABLE processed_updates (update_id INTEGER PRIMARY KEY, processed_at REAL NOT NULL)"
        )

    def tearDown(self):
        self.db.close()

    def test_initialization_is_idempotent_and_preserves_legacy_soroush_cursor(self):
        self.db.execute(
            "INSERT INTO bot_state(key, value) VALUES('polling_offset', '123')"
        )
        self.db.execute(
            "INSERT INTO processed_updates(update_id, processed_at) VALUES(9, 10.5)"
        )
        initialize_platform_storage(self.db)
        initialize_platform_storage(self.db)
        self.assertEqual(get_platform_cursor(self.db, "soroush"), "123")
        row = self.db.execute(
            "SELECT update_id FROM platform_processed_updates WHERE platform_id='soroush'"
        ).fetchone()
        self.assertEqual(row["update_id"], "9")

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

    def test_rejects_invalid_platform_and_cursor_values(self):
        initialize_platform_storage(self.db)
        with self.assertRaises(ValueError):
            get_platform_cursor(self.db, "Soroush")
        with self.assertRaises(ValueError):
            set_platform_cursor(self.db, "rubika", 123, 1)


if __name__ == "__main__":
    unittest.main()
