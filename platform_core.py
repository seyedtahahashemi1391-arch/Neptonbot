"""Platform-neutral Nepton response planning with injected application services.

This module deliberately has no network, database, or bot.py imports. The
runtime supplies scoped history/admin/feedback state and the existing Nepton
AI/fixed-answer functions, keeping provider identity out of the shared core.
"""
from __future__ import annotations

import json
from typing import Any, Callable, Mapping, Sequence


class NeptonPlatformCore:
    def __init__(
        self,
        *,
        ai_responder: Callable[[str, Sequence[Mapping[str, str]], str | None], str],
        is_creator_question: Callable[[str], bool],
        creator_answer: str,
        fixed_answer: Callable[[str], str | None],
        start_message: str,
        help_message: str,
        command_handler: Callable[[str, str], str | None] | None = None,
        max_message_length: int = 3500,
        reply_context_prefix: str = "__NEPTON_REPLY_CONTEXT__:",
    ) -> None:
        if not callable(ai_responder) or not callable(is_creator_question) or not callable(fixed_answer):
            raise TypeError("core callbacks must be callable")
        if isinstance(max_message_length, bool) or not isinstance(max_message_length, int) or max_message_length < 1:
            raise ValueError("max_message_length must be a positive integer")
        self.ai_responder = ai_responder
        self.is_creator_question = is_creator_question
        self.creator_answer = creator_answer
        self.fixed_answer = fixed_answer
        if command_handler is not None and not callable(command_handler):
            raise TypeError("command_handler must be callable or None")
        self.command_handler = command_handler
        self.start_message = start_message
        self.help_message = help_message
        self.max_message_length = max_message_length
        self.reply_context_prefix = reply_context_prefix

    @staticmethod
    def _part(chat_id: str, text: str, reply_markup: Any = None) -> dict[str, Any]:
        part: dict[str, Any] = {"chat_id": str(chat_id), "text": text}
        if reply_markup is not None:
            part["reply_markup"] = reply_markup
        return part

    def build(
        self,
        item: Mapping[str, Any],
        history: Sequence[Mapping[str, str]],
        *,
        admin_chat_id: str | None,
        feedback_pending: bool,
    ) -> dict[str, Any]:
        chat_id = str(item.get("platform_chat_id", ""))
        raw_text = item.get("message_text")
        if not chat_id or not isinstance(raw_text, str):
            raise ValueError("queue item requires a private chat id and text")

        reply_context = None
        text = raw_text
        if text.startswith(self.reply_context_prefix):
            try:
                payload = json.loads(text[len(self.reply_context_prefix):])
                if isinstance(payload, dict):
                    reply_context = payload.get("reply_context")
                    text = payload.get("text", "")
            except (TypeError, ValueError):
                text = text[len(self.reply_context_prefix):]
        text = text.strip()
        base = {
            "response_plan": [],
            "history_user": None,
            "history_assistant": None,
            "clear_history": False,
            "feedback_action": None,
        }
        if not text:
            return base

        command = text.split(maxsplit=1)[0].split("@", 1)[0].lower()
        normalized = " ".join(text.casefold().split())
        if command == "/id":
            base["response_plan"] = [self._part(chat_id, f"شناسهٔ گفت‌وگوی خصوصی شما:\n{chat_id}")]
            return base
        if command in {"/start", "/help"}:
            message = self.start_message if command == "/start" else self.help_message
            markup = None
            if command == "/start":
                markup = {
                    "keyboard": [
                        [{"text": "🌦 هواشناسی"}, {"text": "💰 قیمت بازار"}],
                        [{"text": "💡 ارسال نظر"}, {"text": "❔ راهنما"}],
                    ],
                    "resize_keyboard": True,
                    "one_time_keyboard": False,
                }
            base["response_plan"] = [self._part(chat_id, message, markup)]
            return base
        if command == "/reset":
            base["response_plan"] = [self._part(chat_id, "حافظه گفت‌وگوی شما پاک شد.")]
            base["clear_history"] = True
            base["feedback_action"] = "clear"
            return base
        if command in {"/admin", "/deadletters", "/deadletter_retry"}:
            if admin_chat_id is None or chat_id != str(admin_chat_id):
                message = "این دستور فقط برای مدیر همین پلتفرم فعال است."
                base["response_plan"] = [self._part(chat_id, message)]
            else:
                message = (
                    "🛠 پنل مدیریت نپتون\\n"
                    "از دکمه‌های زیر برای مشاهدهٔ وضعیت عملیاتی استفاده کن.\\n"
                    "محتوای گفت‌وگوها و پیام‌های کاربران در این پنل نمایش داده نمی‌شود."
                )
                markup = {
                    "keyboard": [
                        [{"text": "📊 وضعیت پلتفرم"}],
                        [{"text": "❔ راهنمای مدیریت"}],
                    ],
                    "resize_keyboard": True,
                    "one_time_keyboard": False,
                }
                base["response_plan"] = [self._part(chat_id, message, markup)]
            return base

        if self.command_handler is not None:
            command_answer = self.command_handler(text, chat_id)
            if command_answer is not None:
                if not isinstance(command_answer, str) or not command_answer:
                    raise ValueError("command_handler must return non-empty text or None")
                base["response_plan"] = [self._part(chat_id, command_answer)]
                return base

        feedback_trigger = command == "/feedback" or normalized in {"ارسال نظر", "💡 ارسال نظر"}
        if command == "/cancel":
            if feedback_pending:
                message = "ارسال نظر لغو شد."
                base["feedback_action"] = "clear"
            else:
                message = (
                    "درخواست لغو بررسی شد. اگر پاسخ هنوز در حال تولید بود، ارسال آن متوقف می‌شود؛ "
                    "پیامی که قبلاً به سرویس پیام‌رسان تحویل شده باشد قابل بازگردانی نیست."
                )
            base["response_plan"] = [self._part(chat_id, message)]
            return base
        if feedback_trigger:
            base["response_plan"] = [self._part(
                chat_id, "متن نظر یا پیشنهادت را در پیام بعدی بفرست.\nبرای لغو، /cancel را ارسال کن."
            )]
            base["feedback_action"] = "set"
            return base
        if feedback_pending:
            if len(text) > self.max_message_length:
                base["response_plan"] = [self._part(
                    chat_id, f"متن نظر طولانی است. حداکثر {self.max_message_length} نویسه مجاز است."
                )]
                return base
            if admin_chat_id is None:
                base["response_plan"] = [self._part(
                    chat_id, "صندوق پیشنهادها برای مدیر این پلتفرم فعال نشده است."
                )]
                return base
            base["response_plan"] = [
                self._part(str(admin_chat_id), f"نظر یا پیشنهاد جدید\nشناسهٔ فرستنده: {chat_id}\n\n{text}"),
                self._part(chat_id, "نظر تو برای مدیر ارسال شد. ممنون از بازخوردت."),
            ]
            base["feedback_action"] = "clear"
            return base

        if self.is_creator_question(text):
            answer = self.creator_answer
        else:
            answer = self.fixed_answer(text)
        if answer is not None:
            base["response_plan"] = [self._part(chat_id, answer)]
            base["history_user"] = text
            base["history_assistant"] = answer
            return base

        bounded = text[:self.max_message_length]
        answer = self.ai_responder(bounded, list(history), reply_context)
        if not isinstance(answer, str) or not answer:
            raise ValueError("AI responder returned an empty or non-text answer")
        base["response_plan"] = [self._part(
            chat_id, f"✦ NEPTON · پاسخ هوشمند\n━━━━━━━━━━━━━━━━━━\n{answer}"
        )]
        base["history_user"] = bounded
        base["history_assistant"] = answer
        return base
