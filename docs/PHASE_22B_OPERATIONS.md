# Phase 22B platform integration notes

## Current safety boundary

The production runtime remains Soroush-only. The Registry and HTTP transport
helpers are opt-in factories: importing them or constructing the registry does
not send requests, register commands, poll updates, or start workers.

Do not set Telegram/Bale credentials in production until a platform-scoped
poller, queue worker, delivery path, and end-to-end tests have been reviewed.
The existing platform storage primitives are additive shadow infrastructure;
they are not yet the authoritative runtime path for these platforms.

## Telegram and Bale transport configuration

The isolated feature branch now also includes an opt-in `PlatformPoller` and
exclusive per-platform runtime lease primitives. They persist normalized inbox
messages and the provider cursor atomically, and refuse to commit after losing
the lease. They are not imported by the production bot and do not start a
polling thread.

The explicit transport factory reads only these environment variables:

- Telegram: `TELEGRAM_BOT_TOKEN`
- Bale: `BALE_BOT_TOKEN`

Tokens must be configured as encrypted environment secrets in the hosting
provider. Never commit tokens, put them in source files, include them in logs,
or paste them into issue/PR text.

The default request timeout is 35 seconds to exceed the adapters' default
25-second long-poll timeout. Bot API error envelopes are returned as structured
responses; they are not silently treated as success.

## Test commands

```bash
python -m unittest tests.test_platform_registry tests.test_platform_transports -v
python -m unittest discover -s tests -v
PYTHONPATH=. python tests/postgres_integration.py
```

## Remaining before activation

1. Build a platform-aware core context so history, feedback, admin identity,
   deduplication, and queue keys include the platform ID.
2. Connect normalized inbound updates to the platform inbox transaction and
   opaque provider cursor without advancing the cursor before commit.
3. Add platform-scoped poller/worker lifecycle and lease ownership.
4. Route every outbound response through the matching platform adapter and
   durable outbox; preserve uncertain-delivery quarantine.
5. Audit shadow/legacy state, run full unit and PostgreSQL CI, and perform
   controlled end-to-end tests with real provider credentials.
6. Only then enable one provider at a time, in the agreed order: Soroush,
   Bale and Telegram, then Rubika.

Rubika uses a different API contract and requires its own authenticated
transport and provider-specific tests. It must not be enabled by reusing the
Telegram/Bale transport.
