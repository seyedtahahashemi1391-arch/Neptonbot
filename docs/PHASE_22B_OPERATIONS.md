# Phase 22B platform integration notes

## Current safety boundary

The production runtime remains Soroush-only unless the explicit
`NEPTON_MULTI_PLATFORM_ENABLED=1` activation flag is set. The feature branch
contains a supervised opt-in Telegram/Bale/Rubika runtime, but it is not enabled by
default. Importing modules or constructing the registry does not send requests,
register commands, poll updates, or start workers.

Do not enable the activation flag until a controlled rollout is approved.
Platform-scoped inbox, history, feedback, admin identity, queue and outbox
storage are used by the opt-in workers. Soroush continues using its established
legacy runtime path; no Soroush cutover is performed by this branch.

## Telegram and Bale transport configuration

The feature branch includes a `PlatformPoller`, outbox-aware
`PlatformWorker`, exclusive per-platform runtime leases, a supervised
`PlatformRuntimeManager`, a provider-neutral `NeptonPlatformCore`, and an
isolated Rubika Bot API v3 HTTP transport.
The core consumes only the history passed by the platform worker and obtains
admin/feedback state using the same platform ID. The bot bridge reuses the
existing Nepton AI, fixed answers, creator answer, and supported command
services without querying Soroush conversation history for Telegram/Bale.
The supervisor owns poller/worker loops, bounded backoff, stop/join behavior,
and polling-lease release. The opt-in startup path registers provider commands
and starts only providers with configured tokens.

The explicit transport factory reads only these environment variables:

- Telegram token: `TELEGRAM_BOT_TOKEN`
- Bale token: `BALE_BOT_TOKEN`
- Rubika Bot API v3 token: `RUBIKA_BOT_TOKEN`
- Telegram private admin chat ID: `TELEGRAM_ADMIN_CHAT_ID`
- Bale private admin chat ID: `BALE_ADMIN_CHAT_ID`
- Rubika private admin chat ID (must begin with `b0`): `RUBIKA_ADMIN_CHAT_ID`
- Global activation switch: `NEPTON_MULTI_PLATFORM_ENABLED=1`
- Exactly one external provider selector: `NEPTON_ACTIVE_PLATFORM=bale` (or
  `telegram` or `rubika`)

Leave the activation switch unset (or set to `0`) to keep production
Soroush-only. Even when the global switch is enabled, no external provider
starts unless `NEPTON_ACTIVE_PLATFORM` selects exactly one of `bale`,
`telegram`, or `rubika`. This prevents accidental simultaneous activation.
Roll out in this order: Bale, then Telegram, then Rubika, testing and observing
each provider before changing the selector. Soroush remains on its legacy path.
Admin chat IDs must be configured out-of-band; there is no
first-user-wins admin claiming mechanism. If no admin ID is configured for a
platform, its admin-only commands and feedback forwarding remain unavailable.

Tokens must be configured as encrypted environment secrets in the hosting
provider. Never commit tokens, put them in source files, include them in logs,
or paste them into issue/PR text.

The default Telegram/Bale request timeout is 35 seconds to exceed their adapters'
25-second long-poll timeout. Rubika uses its own 25-second HTTP timeout. Bot API error envelopes are returned as structured
responses; they are not silently treated as success.

## Test commands

```bash
python -m unittest tests.test_platform_registry tests.test_platform_transports -v
python -m unittest discover -s tests -v
PYTHONPATH=. python tests/postgres_integration.py
```

## Remaining before activation

1. Confirm all current GitHub Actions Unit Tests and PostgreSQL Integration
   jobs are green on the latest feature-branch commit.
2. Run provider-backed end-to-end tests with private test chats and real
   Telegram/Bale/Rubika credentials; verify inbound polling, reply delivery,
   admin feedback, reset, restart recovery, and duplicate suppression.
3. Validate provider-specific command-menu and reply-markup compatibility
   against live Telegram and Bale bots.
4. Independently verify the Rubika v3 endpoint, payloads, response envelopes,
   command registration and keypad compatibility against authoritative
   provider documentation, then run a real-token smoke test. Do not reuse the
   Telegram/Bale transport.
5. Perform controlled activation one provider at a time, in the agreed order:
   Soroush, Bale and Telegram, then Rubika. Merge/deploy only after explicit
   approval.

The platform core currently supports start/help, reset, admin-only status,
feedback/cancel, creator/fixed answers, AI replies with platform-scoped history,
and live search/weather/market commands. The weather interaction is currently
single-command (`/weather CITY`) rather than the old multi-turn city prompt.

Rubika uses its own authenticated Bot API v3 transport and adapter. The
adapter accepts only private `b0` chat identifiers, maps `StartedBot` to
`/start`, and translates shared reply keyboards to native chat keypads.
The endpoint and response contract are based on the published Bot API v3
conventions; because the official reference was not independently reachable
during implementation, a real-token smoke test is still mandatory before
activation. Rubika must never reuse the Telegram/Bale transport.
