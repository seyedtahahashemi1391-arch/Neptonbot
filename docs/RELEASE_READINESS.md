# NeptonBot v1 — release readiness

Last reviewed: 2026-12-05

## Product scope

- Private chats only across Telegram, Bale, Rubika, and Soroush Plus.
- One administrator: the project owner. Admin state is scoped per platform.
- Shared AI core with independent platform adapters, queues, histories, cursors, and delivery state.
- Payments and subscription billing are not part of v1.

## Current implementation branch

PR #64: https://github.com/seyedtahahashemi1391-arch/Neptonbot/pull/64

The branch contains:
- Independent Telegram, Bale, and Rubika runtime activation alongside the existing Soroush runtime.
- Opt-in activation via `NEPTON_MULTI_PLATFORM_ENABLED=1`.
- Multi-provider selection via `NEPTON_ACTIVE_PLATFORMS=telegram,bale,rubika`; the legacy single-provider selector remains supported.
- Platform-scoped durable inbox/outbox, deduplication, leases, retry handling, and dead-letter quarantine.
- Private-chat fail-closed filters and restricted delivery to the originating private chat or that platform's configured administrator.
- A selected provider is not started unless both its bot token and owner/admin private-chat ID are configured; Rubika admin IDs must use the private-chat `b0` form.
- Per-user, per-platform request throttling across Soroush and the added platforms. Defaults: 10 requests per 60 seconds. Optional overrides: `NEPTON_PLATFORM_RATE_LIMIT_PER_MINUTE` (1–120) and `NEPTON_PLATFORM_RATE_LIMIT_WINDOW_SECONDS` (10–3600). The first rejection in a window receives a notice; subsequent rejected messages are silently dropped. Start/help/cancel/feedback/reset/admin controls and an active feedback reply are exempt.
- Test discovery repairs: tests previously located after `unittest.main()` in three files are now discoverable by CI.

## Verification checkpoint

At commit `b12169be93e5430febf456ef04f919211ffdf6ff`:
- Unit Tests: 240 tests passed.
- PostgreSQL Integration: passed, including a PostgreSQL-backed quota scope/idempotency/window-reset test.
- PR CI run: `47497026896`, both required jobs successful.

This verification includes the shared quota on the legacy Soroush path and the added platforms, quota transaction isolation, fail-closed owner/admin configuration, and owner-only runtime diagnostics.

Automated tests do not replace provider-backed integration tests.

## Release blockers

1. Obtain and validate a sanitized real private inbound update from Soroush Plus, or an authoritative provider schema. The `chat.type=private` model found in third-party client implementations is corroborating evidence only, not an official provider contract.
2. Run credential-backed private-chat smoke tests for all four providers: receive, normalize, queue, reply, command registration, and restart/recovery.
3. Confirm provider-specific update cursor and message identifier behavior with real responses, especially Rubika's opaque `next_offset_id`.
4. Verify the configured owner/admin chat ID independently on each platform.
5. Verify the complete usage-limit behavior and ensure rejected requests do not create excessive outbound replies.
6. Implement and verify cancellation of an in-flight AI response. Current `/cancel` handling cancels feedback flow; it does not yet prove interruption/suppression of an already-running AI request.
7. Configure Render's health-check path to `/health`. The endpoint exists and is a liveness-only probe, but the current Render service has an empty `healthCheckPath`; it does not verify database or provider readiness.
8. Complete operational checks for backups and restore, alerts, and rollback under the actual production configuration.

The currently observed Render service is on the Free plan with one instance. This is not a multi-instance high-availability deployment; scaling or plan changes are intentionally not performed here.

## Production safety checkpoint

- Render Auto-Deploy remains disabled.
- PR #66 remains unmerged; the production service has not been deployed with it.
- No production credentials, environment variables, database schema, or data have been changed in this work. The branch adds idempotent creation of `platform_request_limits`; it will be applied only after a separately approved deployment.
- The last observed live Render deployment is commit `32bd91f726d71f2558eff9fcd2c5a9d3a4bd31f7`.
- Do not enable multi-platform activation until the provider-backed release blockers above are closed.

A green CI run means the tested code paths passed in CI; it does not establish production readiness or guarantee uninterrupted service.
