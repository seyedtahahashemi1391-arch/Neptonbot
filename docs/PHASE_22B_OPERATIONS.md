# Phase 22B platform integration notes

## Follow-up verification — 2026-11-30 11:48 UTC

- The latest PR head is `e1a84744f9d8c9cf1854a09b2750d53c5fc6bb47`. Its GitHub Actions run `46411825683` completed successfully: both `unit-tests` and `postgres-integration` concluded `success`.
- A user-triggered Soroush `/start` smoke test returned the expected Nepton welcome response. Render logs at 2026-11-30 11:45:07 UTC recorded `queue_total_ms=7092` and `queue_wait_ms=1512`, consistent with the user's reported 7-second end-to-end response. This confirms the private-chat command path worked for this sample; it does not prove group rejection.
- Code review reconfirmed that production `main`'s `extract_message()` accepts `channel_post` and extracts chat IDs without verifying a private-chat discriminator. The feature-branch Soroush normalizer rejects explicit group/channel types but still accepts unclassified chat metadata. Strict Soroush PV-only enforcement remains a release blocker until the actual Soroush update envelope is verified and tested fail-closed without breaking valid private updates.
- The user supplied rendered bot output, not the raw inbound update JSON. No raw update schema was inferred from the response text.
- No production code, runtime settings, credentials, or deployment were changed during this follow-up.

## Production verification checkpoint — 2026-11-30

This section records the independently checked repository and Render state.
It is an operational snapshot, not an activation approval.

- Production branch: `main`
- Production commit: `1aff33faad301f80e4bfc3cc7be5e2be8cfa69fc`
- Production application version: `3.3.24`
- Render service: `Neptonbot` (`srv-dbq4l0bl550s739icnog`)
- Latest Render deploy: `dep-dc6l0errjlhs73a63n4g`, status `live`
- Latest production GitHub Actions run: `46400615402`; Unit Tests and PostgreSQL Integration both succeeded.
- Render runtime logs after the 2026-11-30 10:31 UTC deployment show PostgreSQL initialization, three queue workers started, Soroush polling started, and no error-level entries in the queried post-deploy window.
- Render currently has no configured HTTP health-check path, although the application exposes `GET /health`.
- The selected Render workspace returned no Render-managed PostgreSQL instances. The database is therefore not identified as a Render-managed database by this check; do not infer its provider from the application log alone.

### Release and privacy gates

- Production remains Soroush-only. The multi-platform feature is isolated in draft PR #57 and has not been merged or deployed.
- PR #57 head at the time of this checkpoint: `66d83d9b995a869e83ce3a4d2e8b739ab123ca5c`; its latest CI run `46410044595` passed both Unit Tests and PostgreSQL Integration.
- The Soroush production parser on `main` does not currently enforce private-chat-only filtering. The PR branch now requires an explicit `private` chat type in the legacy Soroush `extract_message()` path and rejects group, supergroup, channel, channel-post, and unclassified envelopes; unit tests and PostgreSQL integration passed on commit `5f6d94e`. However, an authoritative Soroush Bot API update-schema reference or a captured sanitized private update has not yet been verified. Treat this as a fail-closed code change with a compatibility risk until the actual private update shape is confirmed. Do not merge/deploy this change to production before that verification and a post-change private `/start` smoke test.
- Telegram and Bale adapters on the PR branch reject group, channel, and unclassified chats. Rubika accepts only private `b0` chat identifiers.
- Historical Render error logs include database-cleanup failures, queue items moved to dead-letter storage, and at least one uncertain-delivery quarantine before the latest deploy. The post-deploy error query was empty, but current dead-letter counts and their causes still require a database-level audit.
- Live provider-backed tests have not been completed. Do not add provider tokens to source control or chat. Configure them only as encrypted host secrets when a controlled provider test is approved.
- The Rubika Bot API v3 transport remains provisional until its official request/response contract is independently verified and a real-token smoke test succeeds.

No production environment variables, provider credentials, deployment settings, or live runtime code were changed by this checkpoint.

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
