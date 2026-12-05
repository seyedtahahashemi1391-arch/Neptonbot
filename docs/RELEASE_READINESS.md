# NeptonBot v1 — release readiness

Last reviewed: 2026-12-05

## Product scope

- Private chats only across Telegram, Bale, Rubika, and Soroush Plus.
- Exactly one administrator: the project owner. Admin identity and state are isolated per platform.
- Shared AI core with independent platform adapters, queues, histories, cursors, and delivery state.
- Payments and subscription billing are outside v1.

## Current implementation

PR #66: https://github.com/seyedtahahashemi1391-arch/Neptonbot/pull/66

Latest code commit verified: `409699720124ac58892dd4f8a3790720011c018b` (PR #66 remains based on main commit `28bd4e782409acf2c76e3f7128aa49369e5d3465`).

Implemented in the PR:
- Independent Telegram, Bale, and Rubika runtime alongside the existing Soroush runtime.
- Opt-in multi-platform activation; production remains Soroush-only unless explicitly enabled.
- Independent provider selection, with the legacy single-provider selector retained.
- Platform-scoped durable inbox/outbox, deduplication, leases, retries, uncertain-delivery quarantine, and dead-letter handling.
- Fail-closed private-chat normalization and platform-scoped private reply validation.
- Provider startup requires both its own bot token and its owner/admin private-chat ID; Rubika admin IDs must use the private-chat `b0` form.
- Per-user/per-platform request throttling shared across Soroush and added platforms; default 10 requests per 60 seconds with bounded configuration.
- Owner-only status/diagnostics panel without a chat-content viewer.
- Test discovery repairs and PostgreSQL integration coverage.
- Runtime startup rollback: partial thread-start failures now stop and join already-started platform loops before propagating the error.

## Verification

- GitHub Actions run `47498596111` on code commit `409699720124ac58892dd4f8a3790720011c018b`: both required jobs completed successfully.
- Unit tests: 241 passed, including the partial-startup rollback regression test.
- PostgreSQL integration: passed, including inbox atomicity, worker lifecycle, quota, runtime lease, and concurrent worker coverage.
- Automated tests do not prove compatibility with live provider APIs or production readiness.

## Release blockers — do not bypass

1. Obtain and validate a sanitized real private inbound update from Soroush Plus, or an authoritative provider schema. Third-party client models are corroborating evidence, not an official contract.
2. Run credential-backed private-chat smoke tests for all four providers: receive, normalize, queue, reply, command registration, duplicate suppression, restart, and recovery.
3. Confirm provider cursor and message identifier behavior with real responses, especially Rubika's opaque cursor.
4. Verify the owner's private admin chat ID independently on each platform.
5. Verify quota behavior under realistic traffic and ensure rejected requests do not cause excessive outbound replies.
6. Implement and verify cancellation/suppression of an AI response already in progress. Current feedback `/cancel` does not prove in-flight AI cancellation.
7. Configure Render's health-check path to `/health`. The endpoint is liveness-only; it does not prove database or provider readiness.
8. Complete production-like backup/restore, alerting, and rollback tests.
9. Rubika's official Bot API v3 endpoint, `offset_id` / `next_offset_id` cursor, `sendMessage` keypad fields, `setCommands` payload, and inbound update envelope have been cross-checked against https://rubika.ir/botapi and https://rubika.ir/botapi/methods. The adapter mappings are covered by mocked tests. The remaining Rubika blocker is a real-token private-chat smoke test (receive, cursor advance, send, keypad, commands, restart/recovery). See `docs/PROVIDER_CONTRACTS.md`.

## Production checkpoint

- Render production service: `Neptonbot`, Free plan, one instance.
- Production branch: `main`; Auto Deploy is disabled.
- Latest observed live deploy: `32bd91f726d71f2558eff9fcd2c5a9d3a4bd31f7` (2026-12-01).
- Render's configured health-check path is currently empty.
- PR #66 is a draft and is not deployed.
- No production credentials, environment variables, database contents, or deployment settings were changed during this review.

Do not merge PR #66, configure provider secrets, or enable multi-platform activation until the blockers above are closed and a controlled rollout is explicitly approved. The current Render Free single-instance service is not high availability; no paid plan or additional infrastructure is assumed for v1.
