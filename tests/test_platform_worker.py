import unittest

from platform_worker import is_allowed_private_recipient, validate_private_response_plan


class PrivateResponsePlanValidationTests(unittest.TestCase):
    def test_allows_originating_private_chat(self):
        self.assertTrue(validate_private_response_plan(
            [{"chat_id": "user-1", "text": "پاسخ"}],
            "user-1",
            "admin-1",
        ))

    def test_allows_platform_scoped_admin_for_feedback_delivery(self):
        self.assertTrue(validate_private_response_plan(
            [
                {"chat_id": "admin-1", "text": "بازخورد جدید"},
                {"chat_id": "user-1", "text": "بازخورد ارسال شد"},
            ],
            "user-1",
            "admin-1",
        ))

    def test_outbox_allows_only_originating_chat_or_scoped_admin(self):
        self.assertTrue(is_allowed_private_recipient("admin-1", "user-1", "admin-1"))
        self.assertTrue(is_allowed_private_recipient("user-1", "user-1", "admin-1"))
        self.assertFalse(is_allowed_private_recipient("admin-telegram", "user-1", "admin-rubika"))
        self.assertFalse(is_allowed_private_recipient(True, "user-1", "admin-1"))

    def test_rejects_other_private_chat(self):
        self.assertFalse(validate_private_response_plan(
            [{"chat_id": "other-user", "text": "نباید ارسال شود"}],
            "user-1",
            "admin-1",
        ))

    def test_rejects_admin_from_another_platform_when_not_configured(self):
        self.assertFalse(validate_private_response_plan(
            [{"chat_id": "admin-telegram", "text": "بازخورد"}],
            "user-1",
            None,
        ))

    def test_rejects_invalid_or_empty_parts(self):
        invalid_plans = (
            "not-a-plan",
            [{"chat_id": "user-1", "text": ""}],
            [{"chat_id": True, "text": "invalid"}],
            [{"chat_id": "user-1"}],
            [None],
        )
        for plan in invalid_plans:
            with self.subTest(plan=plan):
                self.assertFalse(validate_private_response_plan(
                    plan, "user-1", "admin-1"
                ))

    def test_empty_plan_is_valid(self):
        self.assertTrue(validate_private_response_plan([], "user-1", None))


if __name__ == "__main__":
    unittest.main()
