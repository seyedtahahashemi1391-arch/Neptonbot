import unittest

from platform_registry import (
    PlatformAdapterRegistry,
    PlatformRegistryError,
    build_default_registry,
    create_configured_adapter,
)


class FakeTransport:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def __call__(self, method, payload):
        self.calls.append((method, dict(payload)))
        return self.response


class PlatformAdapterRegistryTests(unittest.TestCase):
    @staticmethod
    def success(response):
        return isinstance(response, dict) and response.get("ok") is True

    def test_default_registry_lists_supported_platforms_without_network_calls(self):
        registry = build_default_registry()
        self.assertEqual(
            registry.registered_platforms(),
            ("bale", "rubika", "soroush", "telegram"),
        )

    def test_create_builds_only_the_explicitly_requested_adapter(self):
        registry = build_default_registry()
        transport = FakeTransport({"ok": True, "result": []})
        adapter = create_configured_adapter(
            registry,
            " TELEGRAM ",
            {"request": transport, "is_success": self.success},
        )
        self.assertEqual(adapter.platform_id, "telegram")
        self.assertEqual(transport.calls, [])

    def test_created_adapter_uses_only_its_injected_transport(self):
        registry = build_default_registry()
        transport = FakeTransport({"ok": True, "result": {"message_id": 7}})
        adapter = create_configured_adapter(
            registry,
            "bale",
            {"request": transport, "is_success": self.success},
        )
        self.assertTrue(adapter.send_message("chat-1", "hello"))
        self.assertEqual(
            transport.calls,
            [("sendMessage", {"chat_id": "chat-1", "text": "hello"})],
        )

    def test_unknown_platform_is_rejected(self):
        registry = build_default_registry()
        with self.assertRaises(PlatformRegistryError):
            registry.create("unknown", request=lambda *_: {}, is_success=self.success)

    def test_duplicate_registration_is_rejected(self):
        registry = PlatformAdapterRegistry()
        factory = lambda: object()
        registry.register("example", factory)
        with self.assertRaises(PlatformRegistryError):
            registry.register("EXAMPLE", factory)

    def test_factory_must_return_adapter_for_requested_platform(self):
        registry = PlatformAdapterRegistry()
        defaults = build_default_registry()
        registry.register(
            "telegram",
            lambda request, is_success: defaults.create(
                "bale", request=request, is_success=is_success
            ),
        )
        with self.assertRaises(PlatformRegistryError):
            registry.create(
                "telegram",
                request=FakeTransport({"ok": True}),
                is_success=self.success,
            )

    def test_each_platform_requires_explicit_transport_and_success_predicate(self):
        with self.assertRaises(PlatformRegistryError):
            create_configured_adapter(build_default_registry(), "telegram", {})


if __name__ == "__main__":
    unittest.main()
