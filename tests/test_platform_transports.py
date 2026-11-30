import unittest

from platform_adapters import AdapterError
from platform_transports import (
    BotAPIHTTPTransport,
    bot_api_success,
    create_bot_api_transport,
    create_registered_bot_api_adapter,
)


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload


class FakeSession:
    def __init__(self, response=None, error=None):
        self.response = response or FakeResponse({"ok": True, "result": {"message_id": 1}})
        self.error = error
        self.calls = []

    def post(self, url, json, timeout):
        self.calls.append((url, json, timeout))
        if self.error:
            raise self.error
        return self.response


class PlatformTransportTests(unittest.TestCase):
    def test_transport_uses_provider_specific_endpoint_and_injected_session(self):
        session = FakeSession()
        transport = create_bot_api_transport(
            "telegram",
            environ={"TELEGRAM_BOT_TOKEN": "123:secret"},
            session=session,
        )
        result = transport("sendMessage", {"chat_id": "c1", "text": "hello"})
        self.assertTrue(bot_api_success(result))
        self.assertEqual(
            session.calls,
            [(
                "https://api.telegram.org/bot123:secret/sendMessage",
                {"chat_id": "c1", "text": "hello"},
                35.0,
            )],
        )

    def test_bale_uses_its_own_secret_and_endpoint(self):
        session = FakeSession()
        transport = create_bot_api_transport(
            "bale",
            environ={"BALE_BOT_TOKEN": "bale-secret"},
            session=session,
        )
        transport("getUpdates", {"limit": 10})
        self.assertEqual(
            session.calls[0][0],
            "https://tapi.bale.ai/botbale-secret/getUpdates",
        )

    def test_missing_secret_fails_closed(self):
        with self.assertRaisesRegex(AdapterError, "TELEGRAM_BOT_TOKEN"):
            create_bot_api_transport("telegram", environ={})

    def test_unsupported_provider_is_rejected(self):
        with self.assertRaises(ValueError):
            create_bot_api_transport("rubika", environ={})

    def test_provider_error_is_not_misreported_as_success(self):
        self.assertFalse(bot_api_success({"ok": False, "error_code": 429}))
        self.assertFalse(bot_api_success({"result": []}))

    def test_non_json_response_fails_closed(self):
        class BadResponse:
            def json(self):
                raise ValueError("not json")

        transport = BotAPIHTTPTransport(
            "telegram", "token", "https://api.telegram.org",
            session=FakeSession(response=BadResponse()),
        )
        with self.assertRaisesRegex(AdapterError, "non-JSON"):
            transport("getUpdates", {})

    def test_secret_is_not_exposed_in_transport_errors(self):
        import requests

        session = FakeSession(error=requests.Timeout("sensitive token text"))
        transport = BotAPIHTTPTransport(
            "telegram", "top-secret", "https://api.telegram.org", session=session
        )
        with self.assertRaises(AdapterError) as caught:
            transport("getUpdates", {})
        self.assertNotIn("top-secret", str(caught.exception))
        self.assertNotIn("sensitive token text", str(caught.exception))

    def test_registered_adapter_factory_requires_explicit_platform_and_secret(self):
        from platform_registry import build_default_registry

        session = FakeSession()
        adapter = create_registered_bot_api_adapter(
            build_default_registry(),
            "bale",
            environ={"BALE_BOT_TOKEN": "bale-secret"},
            session=session,
        )
        self.assertEqual(adapter.platform_id, "bale")
        self.assertEqual(session.calls, [])


if __name__ == "__main__":
    unittest.main()
