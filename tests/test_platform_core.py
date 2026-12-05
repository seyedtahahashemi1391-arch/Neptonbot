import unittest

from platform_core import NeptonPlatformCore


class NeptonPlatformCoreTests(unittest.TestCase):
    def setUp(self):
        self.ai_calls = []
        self.core = NeptonPlatformCore(
            ai_responder=lambda text, history, reply: self.ai_calls.append((text, history, reply)) or "پاسخ مدل",
            is_creator_question=lambda text: "سازنده" in text,
            creator_answer="من توسط نپتون ساخته شدم.",
            fixed_answer=lambda text: "پاسخ ثابت" if text == "سؤال ثابت" else None,
            command_handler=lambda text, chat: "نتیجهٔ جست‌وجو" if text.startswith("/search ") else None,
            start_message="شروع",
            help_message="راهنما",
        )

    def item(self, text, chat="user-1"):
        return {"platform_chat_id": chat, "message_text": text}

    def test_ai_receives_platform_scoped_history_not_global_lookup(self):
        history = [{"role": "user", "content": "قبلی"}]
        result = self.core.build(self.item("سؤال جدید"), history, admin_chat_id="admin-1", feedback_pending=False)
        self.assertEqual(self.ai_calls[0], ("سؤال جدید", history, None))
        self.assertEqual(result["history_user"], "سؤال جدید")
        self.assertEqual(result["history_assistant"], "پاسخ مدل")
        self.assertEqual(result["response_plan"][0]["chat_id"], "user-1")

    def test_live_command_handler_is_used_before_general_ai(self):
        result = self.core.build(
            self.item("/search فناوری"), [], admin_chat_id=None, feedback_pending=False
        )
        self.assertEqual(result["response_plan"][0]["text"], "نتیجهٔ جست‌وجو")
        self.assertEqual(self.ai_calls, [])

    def test_start_and_help_commands(self):
        start = self.core.build(self.item("/start"), [], admin_chat_id=None, feedback_pending=False)
        help_result = self.core.build(self.item("/help"), [], admin_chat_id=None, feedback_pending=False)
        self.assertEqual(start["response_plan"][0]["text"], "شروع")
        self.assertIsNotNone(start["response_plan"][0]["reply_markup"])
        self.assertEqual(help_result["response_plan"][0]["text"], "راهنما")

    def test_id_command_returns_only_the_requesting_private_chat_id(self):
        result = self.core.build(
            self.item("/id", "b0-private-user"), [],
            admin_chat_id=None, feedback_pending=False,
        )
        self.assertIn("b0-private-user", result["response_plan"][0]["text"])
        self.assertEqual(result["response_plan"][0]["chat_id"], "b0-private-user")
        self.assertEqual(self.ai_calls, [])

    def test_reset_clears_only_the_current_platform_chat(self):
        result = self.core.build(self.item("/reset"), [], admin_chat_id=None, feedback_pending=False)
        self.assertTrue(result["clear_history"])
        self.assertEqual(result["response_plan"][0]["chat_id"], "user-1")

    def test_feedback_is_delivered_only_to_platform_admin_and_user(self):
        result = self.core.build(
            self.item("این یک پیشنهاد است"), [],
            admin_chat_id="admin-telegram", feedback_pending=True,
        )
        self.assertEqual(
            [part["chat_id"] for part in result["response_plan"]],
            ["admin-telegram", "user-1"],
        )
        self.assertEqual(result["feedback_action"], "clear")

    def test_feedback_without_admin_does_not_send_elsewhere(self):
        result = self.core.build(
            self.item("پیشنهاد"), [], admin_chat_id=None, feedback_pending=True
        )
        self.assertEqual([p["chat_id"] for p in result["response_plan"]], ["user-1"])
        self.assertIn("فعال نشده", result["response_plan"][0]["text"])

    def test_admin_commands_are_platform_scoped(self):
        denied = self.core.build(
            self.item("/admin", "admin-telegram"), [],
            admin_chat_id="admin-rubika", feedback_pending=False,
        )
        allowed = self.core.build(
            self.item("/admin", "admin-rubika"), [],
            admin_chat_id="admin-rubika", feedback_pending=False,
        )
        self.assertIn("فقط برای مدیر", denied["response_plan"][0]["text"])
        self.assertIn("پنل مدیریت", allowed["response_plan"][0]["text"])
        buttons = allowed["response_plan"][0]["reply_markup"]["keyboard"]
        self.assertEqual(buttons, [
            [{"text": "📊 وضعیت پلتفرم"}],
            [{"text": "❔ راهنمای مدیریت"}],
        ])
        self.assertNotIn("متن پیام کاربران", allowed["response_plan"][0]["text"])

    def test_creator_and_fixed_answers_keep_required_wording(self):
        creator = self.core.build(self.item("سازنده‌ات کیه؟"), [], admin_chat_id=None, feedback_pending=False)
        fixed = self.core.build(self.item("سؤال ثابت"), [], admin_chat_id=None, feedback_pending=False)
        self.assertTrue(creator["response_plan"][0]["text"].startswith("من توسط نپتون ساخته شدم."))
        self.assertEqual(fixed["response_plan"][0]["text"], "پاسخ ثابت")

    def test_reply_context_envelope_is_parsed(self):
        result = self.core.build(
            self.item('__NEPTON_REPLY_CONTEXT__:{ "reply_context":"متن قبلی", "text":"سؤال" }'),
            [], admin_chat_id=None, feedback_pending=False,
        )
        self.assertEqual(self.ai_calls[0][0], "سؤال")
        self.assertEqual(self.ai_calls[0][2], "متن قبلی")

    def test_empty_message_has_no_delivery_plan(self):
        result = self.core.build(self.item("   "), [], admin_chat_id=None, feedback_pending=False)
        self.assertEqual(result["response_plan"], [])


if __name__ == "__main__":
    unittest.main()
