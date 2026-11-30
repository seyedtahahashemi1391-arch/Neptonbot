import unittest

from platform_adapters import (
    AdapterError, AdapterCapabilities, BaleAdapter, RubikaAdapter,
    SoroushPlusAdapter, TelegramAdapter, platform_scoped_key, validate_adapter,
)


class FakeTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, payload):
        self.calls.append((method, dict(payload)))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class SoroushPlusAdapterTests(unittest.TestCase):
    def make_adapter(self, responses):
        transport = FakeTransport(responses)
        adapter = SoroushPlusAdapter(transport, lambda result: isinstance(result, dict) and result.get("ok") is True)
        return adapter, transport

    def test_fetch_updates_normalizes_messages_and_advances_offset(self):
        adapter, transport = self.make_adapter([{
            "ok": True,
            "result": [
                {"update_id": 41, "message": {"chat": {"id": 9001}, "text": "سلام"}},
                {"update_id": 42, "message": {"chat_id": 9002, "body": "درود"}},
                {"update_id": 43, "message": {"chat": {"id": 9003}}},
            ],
        }])

        batch = adapter.fetch_updates(offset=40)

        self.assertEqual(len(batch.messages), 2)
        self.assertEqual(batch.messages[0].platform, "soroush")
        self.assertEqual(batch.messages[0].chat_id, "9001")
        self.assertEqual(batch.messages[0].text, "سلام")
        self.assertEqual(batch.next_offset, 44)
        self.assertEqual(transport.calls, [("getUpdates", {"offset": 40})])

    def test_soroush_adapter_drops_explicit_group_and_channel_updates(self):
        adapter, _ = self.make_adapter([{
            "ok": True,
            "result": [
                {"update_id": 1, "message": {"chat": {"id": "g1", "type": "group"}, "text": "ignore"}},
                {"update_id": 2, "channel_post": {"chat": {"id": "c1", "type": "channel"}, "text": "ignore"}},
                {"update_id": 3, "message": {"chat": {"id": "p1", "type": "private"}, "text": "keep"}},
            ],
        }])
        batch = adapter.fetch_updates()
        self.assertEqual([message.chat_id for message in batch.messages], ["p1"])
        self.assertEqual(batch.next_offset, 4)

    def test_fetch_updates_accepts_nested_provider_envelope(self):
        adapter, _ = self.make_adapter([{"ok": True, "data": {"updates": [
            {"updateId": "7", "new_message": {"chat_id": 12, "message_text": "hello"}}
        ]}}])

        batch = adapter.fetch_updates()

        self.assertEqual(batch.messages[0].update_id, 7)
        self.assertEqual(batch.next_offset, 8)

    def test_fetch_updates_rejects_malformed_response(self):
        adapter, _ = self.make_adapter([{"ok": True, "unexpected": []}])

        with self.assertRaises(AdapterError):
            adapter.fetch_updates()

    def test_send_message_preserves_optional_markup(self):
        adapter, transport = self.make_adapter([{"ok": True}])

        self.assertTrue(adapter.send_message("55", "hello", {"inline_keyboard": []}))
        self.assertEqual(transport.calls[0], (
            "sendMessage",
            {"chat_id": "55", "text": "hello", "reply_markup": {"inline_keyboard": []}},
        ))

    def test_send_message_rejects_empty_text_and_unconfirmed_delivery(self):
        adapter, _ = self.make_adapter([{"ok": False}])

        with self.assertRaises(ValueError):
            adapter.send_message("55", "")

        self.assertFalse(adapter.send_message("55", "hello"))

    def test_register_commands_uses_provider_method(self):
        adapter, transport = self.make_adapter([{"ok": True}])
        commands = [{"command": "start", "description": "شروع"}]

        self.assertTrue(adapter.register_commands(commands))
        self.assertEqual(transport.calls[0], ("setMyCommands", {"commands": commands}))


class TelegramCompatibleAdapterTests(unittest.TestCase):
    @staticmethod
    def success(response):
        return isinstance(response, dict) and response.get("ok") is True

    def make_adapter(self, adapter_type, responses):
        transport = FakeTransport(responses)
        return adapter_type(transport, self.success), transport

    def test_telegram_fetch_normalizes_messages_and_advances_over_non_message_events(self):
        adapter, transport = self.make_adapter(TelegramAdapter, [{
            "ok": True,
            "result": [
                {"update_id": 70, "message": {"chat": {"id": 123, "type": "private"}, "text": "hello"}},
                {"update_id": 71, "callback_query": {"id": "cb-1"}},
                {"update_id": 72, "edited_message": {"chat": {"id": 123, "type": "private"}, "text": "edited"}},
            ],
        }])
        batch = adapter.fetch_updates(69)
        self.assertEqual([m.text for m in batch.messages], ["hello", "edited"])
        self.assertEqual([m.platform for m in batch.messages], ["telegram", "telegram"])
        self.assertEqual(batch.next_offset, 73)
        self.assertEqual(transport.calls, [
            ("getUpdates", {"limit": 100, "timeout": 25, "offset": 69})
        ])

    def test_bale_uses_compatible_methods_and_its_own_platform_identity(self):
        adapter, transport = self.make_adapter(BaleAdapter, [
            {"ok": True, "result": [
                {"update_id": 8, "message": {"chat": {"id": "b-1", "type": "private"}, "text": "سلام"}}
            ]},
            {"ok": True, "result": {"message_id": 99}},
            {"ok": True, "result": True},
        ])
        self.assertEqual(adapter.base_url, "https://tapi.bale.ai")
        batch = adapter.fetch_updates()
        self.assertEqual(batch.messages[0].platform, "bale")
        self.assertEqual(batch.next_offset, 9)
        self.assertTrue(adapter.send_message("b-1", "پاسخ", {"inline_keyboard": []}))
        self.assertTrue(adapter.register_commands([
            {"command": "start", "description": "شروع"}
        ]))
        self.assertEqual(transport.calls[1], ("sendMessage", {
            "chat_id": "b-1", "text": "پاسخ", "reply_markup": {"inline_keyboard": []}
        }))
        self.assertEqual(transport.calls[2], ("setMyCommands", {
            "commands": [{"command": "start", "description": "شروع"}]
        }))

    def test_telegram_and_bale_ignore_non_private_and_unclassified_chats(self):
        for adapter_type in (TelegramAdapter, BaleAdapter):
            adapter, _ = self.make_adapter(adapter_type, [{
                "ok": True,
                "result": [
                    {"update_id": 1, "message": {"chat": {"id": "group-1", "type": "group"}, "text": "ignore"}},
                    {"update_id": 2, "message": {"chat": {"id": "channel-1", "type": "channel"}, "text": "ignore"}},
                    {"update_id": 3, "message": {"chat": {"id": "unknown"}, "text": "ignore"}},
                    {"update_id": 4, "message": {"chat": {"id": "private-1", "type": "private"}, "text": "keep"}},
                ],
            }])
            batch = adapter.fetch_updates()
            self.assertEqual([message.text for message in batch.messages], ["keep"])
            self.assertEqual([message.chat_id for message in batch.messages], ["private-1"])
            self.assertEqual(batch.next_offset, 5)

    def test_adapter_rejects_bad_offsets_and_unconfirmed_results(self):
        adapter, _ = self.make_adapter(TelegramAdapter, [
            {"ok": False, "description": "bad token"}
        ])
        with self.assertRaises(ValueError):
            adapter.fetch_raw_updates("not-an-integer")
        with self.assertRaises(AdapterError):
            adapter.fetch_updates()

    def test_send_requires_confirmed_message_receipt(self):
        adapter, _ = self.make_adapter(TelegramAdapter, [
            {"ok": True, "result": {}},
            {"ok": False},
        ])
        self.assertFalse(adapter.send_message("123", "hello"))
        self.assertFalse(adapter.send_message("123", "hello"))

    def test_adapter_contracts_and_command_validation(self):
        adapter, _ = self.make_adapter(BaleAdapter, [{"ok": True, "result": True}])
        validate_adapter(adapter)
        with self.assertRaises(ValueError):
            adapter.register_commands([{"command": "start"}])


if __name__ == "__main__":
    unittest.main()



class RubikaAdapterTests(unittest.TestCase):
    @staticmethod
    def success(response):
        return isinstance(response, dict) and response.get("status") == "OK"

    def make_adapter(self, responses):
        transport = FakeTransport(responses)
        return RubikaAdapter(transport, self.success), transport

    def test_polling_uses_string_cursor_and_provider_limit(self):
        adapter, transport = self.make_adapter([{
            "status": "OK",
            "data": {
                "updates": [{
                    "type": "NewMessage",
                    "chat_id": "chat-guid",
                    "new_message": {"message_id": "msg-7", "text": "سلام"},
                }],
                "next_offset_id": "cursor-next",
            },
        }])
        batch = adapter.fetch_updates("cursor-prev")
        self.assertEqual(batch.messages[0].platform, "rubika")
        self.assertEqual(batch.messages[0].chat_id, "chat-guid")
        self.assertEqual(batch.messages[0].update_id, "msg-7")
        self.assertEqual(batch.next_offset, "cursor-next")
        self.assertEqual(transport.calls, [("getUpdates", {"limit": 100, "offset_id": "cursor-prev"})])

    def test_polling_accepts_top_level_update_envelope_and_skips_non_messages(self):
        adapter, _ = self.make_adapter([{
            "status": "OK",
            "updates": [
                {"type": "NewMessage", "chat_id": "c1", "new_message": {"message_id": "m1", "text": "hello"}},
                {"type": "OtherEvent", "chat_id": "c2"},
            ],
            "next_offset_id": "cursor-2",
        }])
        batch = adapter.fetch_updates()
        self.assertEqual(len(batch.messages), 1)
        self.assertEqual(batch.messages[0].text, "hello")

    def test_polling_rejects_unconfirmed_or_malformed_response(self):
        adapter, _ = self.make_adapter([{"status": "ERROR"}])
        with self.assertRaises(AdapterError):
            adapter.fetch_updates()
        adapter, _ = self.make_adapter([{"status": "OK", "data": {"updates": []}}])
        self.assertIsNone(adapter.fetch_updates().next_offset)

    def test_send_message_uses_rubika_native_markup_and_requires_message_id(self):
        adapter, transport = self.make_adapter([{
            "status": "OK", "data": {"message_id": "sent-1"}
        }])
        markup = {"inline_keypad": {"rows": []}, "reply_to_message_id": "incoming-1"}
        self.assertTrue(adapter.send_message("chat-1", "hello", markup))
        self.assertEqual(transport.calls[0], (
            "sendMessage",
            {"chat_id": "chat-1", "text": "hello", **markup},
        ))

    def test_send_message_does_not_confirm_missing_receipt_or_retry(self):
        adapter, _ = self.make_adapter([{"status": "OK", "data": {}}])
        self.assertFalse(adapter.send_message("chat-1", "hello"))

    def test_set_commands_uses_rubika_method_and_parameter(self):
        adapter, transport = self.make_adapter([{"status": "OK"}])
        commands = [{"command": "start", "description": "شروع"}]
        self.assertTrue(adapter.register_commands(commands))
        self.assertEqual(transport.calls[0], ("setCommands", {"bot_commands": commands}))

    def test_cursor_validation_and_adapter_contract(self):
        adapter, _ = self.make_adapter([{"status": "OK", "data": {"updates": [], "next_offset_id": "c"}}])
        validate_adapter(adapter)
        with self.assertRaises(ValueError):
            adapter.fetch_raw_updates(12)
        with self.assertRaises(AdapterError):
            validate_adapter(object())

    def test_platform_scoped_keys_do_not_collide_between_platforms(self):
        self.assertEqual(platform_scoped_key("Soroush", "123"), "7:soroush:123")
        self.assertNotEqual(
            platform_scoped_key("soroush", "123"),
            platform_scoped_key("rubika", "123"),
        )
        with self.assertRaises(ValueError):
            platform_scoped_key("", "123")


