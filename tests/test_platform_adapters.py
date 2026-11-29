import unittest

from platform_adapters import AdapterError, SoroushPlusAdapter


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

        with self.assertRaises(AdapterError):
            adapter.send_message("55", "hello")

    def test_register_commands_uses_provider_method(self):
        adapter, transport = self.make_adapter([{"ok": True}])
        commands = [{"command": "start", "description": "شروع"}]

        self.assertTrue(adapter.register_commands(commands))
        self.assertEqual(transport.calls[0], ("setMyCommands", {"commands": commands}))


if __name__ == "__main__":
    unittest.main()
