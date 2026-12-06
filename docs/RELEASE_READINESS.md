# NeptonBot v1 — release readiness

Last reviewed: 2026-12-05

## Product scope

- Private chats only across Telegram, Rubika, and Soroush Plus.
- Exactly one administrator: the project owner. Admin identity and state are isolated per platform.
- Shared AI core with independent platform adapters, queues, histories, cursors, and delivery state.
- Payments and subscription billing are outside v1.

## Current implementation

PR #66: https://github.com/seyedtahahashemi1391-arch/Neptonbot/pull/66

Application-code checkpoint `ece31e85490bfc8f7553e79d837c28ca047935d6` was verified by GitHub Actions run `47533266591`: both `unit-tests` and `postgres-integration` completed successfully. This checkpoint includes the current multi-platform runtime and cancellation changes.

The preceding PR head `e5e0568820b4e87ff9d644b1ea40156f141ddf92` was verified by run `47533819690`; both required jobs passed. The current PR head is `7e765ce5d589409b2e0be33da59f5ad0d5c102b5`, which contains documentation-only commits after that successful run. A fresh CI run on the current head has not yet been confirmed.

Implemented in the PR:
- Independent Telegram and Rubika runtime alongside the existing Soroush runtime.
- Opt-in multi-platform activation; production remains Soroush-only unless explicitly enabled.
- Independent provider selection, with the legacy single-provider selector retained.
- Platform-scoped durable inbox/outbox, deduplication, leases, retries, uncertain-delivery quarantine, and dead-letter handling.
- Fail-closed private-chat normalization and platform-scoped private reply validation.
- Provider startup requires its own bot token. Telegram also requires its owner/admin private-chat ID; Rubika may start in restricted bootstrap mode without an admin ID, with `/id` returning only the requesting private chat's own identifier. Rubika admin IDs must use the private-chat `b0` form.
- Per-user/per-platform request throttling shared across Soroush and added platforms; default 10 requests per 60 seconds with bounded configuration.
- Owner-only status/diagnostics panel without a chat-content viewer.
- Durable `/cancel` suppression across Soroush, Telegram, and Rubika: the poller records cancellation against an active queue item; workers discard AI results and suppress unsent outbox parts. A provider send already in `sending` cannot be recalled, and the underlying AI request may finish in the background.
- Test discovery repairs and PostgreSQL integration coverage.
- Runtime startup rollback: partial thread-start failures now stop and join already-started platform loops before propagating the error.

## Verification

- GitHub Actions run `47533266591` on exact application-code checkpoint `ece31e85490bfc8f7553e79d837c28ca047935d6`: both `unit-tests` and `postgres-integration` completed successfully.
- The immediately preceding application-code validation run `47532049535` passed 246 unit tests and 30 PostgreSQL integration tests, including cancellation suppression during AI planning and at the atomic pre-send boundary.
- The latest run also passed AutoPilot syntax validation, dependency installation, PostgreSQL service initialization, and PostgreSQL integration execution.
- Automated tests do not prove compatibility with live provider APIs or production readiness.

## Release blockers — do not bypass

1. Obtain and validate a sanitized real private inbound update from Soroush Plus, or an authoritative provider schema. Third-party client models are corroborating evidence, not an official contract.
2. Run credential-backed private-chat smoke tests for all three v1 platforms: receive, normalize, queue, reply, command registration, duplicate suppression, restart, and recovery.
3. Confirm provider cursor and message identifier behavior with real responses, especially Rubika's opaque cursor.
4. Verify the owner's private admin chat ID independently on each platform.
5. Verify quota behavior under realistic traffic and ensure rejected requests do not cause excessive outbound replies.
6. Verify the new durable `/cancel` suppression path in credential-backed live smoke tests. The AI provider request itself may finish in the background, but its result is discarded; a provider send already marked `sending` cannot be recalled.
7. Configure Render's health-check path to `/health`. The endpoint is liveness-only; it does not prove database or provider readiness.
8. Complete production-like backup/restore, alerting, and rollback tests.
9. Rubika's official Bot API v3 endpoint, `offset_id` / `next_offset_id` cursor, `sendMessage` keypad fields, `setCommands` payload, and inbound update envelope have been cross-checked against the provider reference. Adapter mappings are covered by mocked tests; real-token private-chat smoke testing (receive, cursor advance, send, keypad, commands, restart/recovery) remains outstanding. The Rubika owner ID is staged in Render with deployment disabled, but has not been applied to the live process. See `docs/PROVIDER_CONTRACTS.md`.

## Production checkpoint

- Render production service: `Neptonbot`, Free plan, one instance.
- Production branch: `main`; Auto Deploy is disabled.
- Latest observed live deploy: `32bd91f726d71f2558eff9fcd2c5a9d3a4bd31f7` (2026-12-01).
- Render's configured health-check path is currently empty.
- A read-only audit confirms `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ADMIN_CHAT_ID`, `RUBIKA_BOT_TOKEN`, and `RUBIKA_ADMIN_CHAT_ID` are present. The Rubika owner ID was staged with deployment disabled on 2026-12-05; it takes effect only after a separately approved deployment. Secret values were not accessed.
- `NEPTON_MULTI_PLATFORM_ENABLED` and `NEPTON_ACTIVE_PLATFORMS` are absent from Render, so the added Telegram/Rubika runtime remains disabled. This is intentional until live smoke tests and other release blockers are complete.
- PR #66 is a draft and is not deployed.
- No secret values or database contents were accessed. `RUBIKA_ADMIN_CHAT_ID` was the only environment-variable change; it was staged with deployment disabled.

Do not merge PR #66, configure provider secrets, or enable multi-platform activation until the blockers above are closed and a controlled rollout is explicitly approved. The current Render Free single-instance service is not high availability; no paid plan or additional infrastructure is assumed for v1.


## Verification checkpoint — 2026-12-06 (supersedes earlier CI snapshots)

- Current PR #66 head: `654d7df96433876f765092983bdbe36a6a2d57a4`.
- GitHub Actions run `47639889652` completed successfully on that exact PR head. Both `unit-tests` and `postgres-integration` jobs passed. This is the latest verified CI result for the PR head at this checkpoint.
- PR #67 was squash-merged into `main` as `03b5dbaaec26551a201198e6bd01f9f828cdbdad`. Main CI run `47640742496` completed successfully; both required jobs passed.
- The feature branch has now been synchronized with the current `main` commit `03b5dbaaec26551a201198e6bd01f9f828cdbdad` using merge commit `d1b4216804436a14944060e3b57299e0802f4d81`; GitHub comparison now reports zero commits behind. The PR remains Draft and requires a fresh CI run on the synchronized head.
- AutoPilot's last scheduled run before the PR #67 fix was run `47639927224` at 2026-12-06 10:43 UTC. Its credential check and Python syntax validation passed, but the generated patch failed `git apply --check` because of trailing whitespace and a hunk mismatch in `tests/test_bot.py`. The corrective AutoPilot changes are now on `main`; no scheduled run on the post-merge commit has yet been observed. Do not mark AutoPilot operational until that run completes successfully.
- Render production remains on commit `32bd91f726d71f2558eff9fcd2c5a9d3a4bd31f7` from 2026-12-01. Auto Deploy is disabled. No deployment, runtime activation, database change, or secret-value read occurred during this checkpoint.
- The Render service still has no configured health-check path. Multi-platform activation variables remain absent; production remains on its existing runtime.
- Release blockers remain: credential-backed private-chat receive/send/restart tests for Telegram, Rubika, and Soroush Plus; authoritative Soroush inbound schema; live Rubika cursor/send/keypad validation; live `/cancel` delivery-boundary verification; Render health-check configuration; and backup/restore, alerting, and rollback drills.


## Follow-up verification — 2026-12-06 11:05 UTC

- After synchronizing with `main`, the code head `ceda784e7a6729606a337401048bd8591969764e` passed GitHub Actions run `47641784396`: both `unit-tests` and `postgres-integration` completed successfully.
- The branch now has zero commits behind `main`; the sync merge commit is `d1b4216804436a14944060e3b57299e0802f4d81`.
- This confirms CI only. No live provider tests were run, and PR #66 remains Draft pending the release blockers listed above.


## Staging verification — 2026-12-06 11:36 UTC

- Created an isolated Render Free web service, `neptonbot-staging`, in Frankfurt, pinned to PR #66 branch `feature/phase-22b-current-main` at commit `c74fb41ab1b12e6dcdbfe9529b1bf68c107627c2`. Its URL is https://neptonbot-staging.onrender.com. Auto Deploy is disabled.
- Both staging builds completed successfully and the service became Live; Render recorded successful `HEAD /` and `GET /` responses (HTTP 200). This verifies dependency installation, import, Gunicorn startup, and basic HTTP liveness only.
- The staging service was configured with synthetic, invalid provider credentials and a local SQLite database. With `NEPTON_MULTI_PLATFORM_ENABLED=1` and `NEPTON_ACTIVE_PLATFORMS=telegram,rubika`, logs confirmed `Multi-platform runtime started platforms=rubika,telegram`. Telegram/Rubika polling failed as expected with the synthetic credentials; no real provider account was accessed.
- Platform worker loops also logged `OperationalError` while using the staging SQLite fallback. The connector logs expose only the exception type, so the precise SQLite cause is not established. This is not evidence of a production PostgreSQL failure; it is an unresolved staging-runtime finding that must be investigated before release.
- The staging service was suspended after the bounded test to stop polling with synthetic credentials. It can be resumed for credential-backed tests after secure staging credentials and an isolated PostgreSQL database are configured.
- Production Render service was not changed, no production deployment occurred, no real secret values were read or copied, and PR #66 remains Draft. No live receive/send, cursor, restart, or cancellation test has passed.


## Follow-up verification — 2026-12-06 11:39 UTC

- Latest PR #66 docs-only head `5aa899b7a3dbb7f0c9517af8b42b54ab303563ed` passed GitHub Actions run `47644840380`: `unit-tests` and `postgres-integration` both completed successfully.
- No application-code files changed after the previously verified code head `ceda784e7a6729606a337401048bd8591969764e`; this run also confirms the documentation-only updates do not break the required CI jobs.
- This is CI evidence only. The isolated staging runtime findings and all credential-backed release blockers remain open.


## AutoPilot follow-up — 2026-12-06 11:47 UTC

- Scheduled run `47644932338` on the post-PR-67 main commit failed only in the autonomous-maintenance step. Credential detection and agent syntax validation passed. Cloudflare AI returned a truncated response with `finish_reason=length` under the old 2,500 completion-token cap; the agent stopped safely without applying a patch.
- PR #68 raised the bounded completion-token budget to 6,000 and made source-context assembly omit an entire file when it would exceed the context budget, rather than supplying a truncated file. CI run `47645583439` passed both `unit-tests` and `postgres-integration` on exact head `6296da072125ec2caa3a0791fe6988a5ef1d6242`.
- PR #68 was squash-merged to main as `8ddfcd2eab6843a1e18b6d892e2a46cb6c28650c`. This updates only AutoPilot maintenance tooling and its test; it does not deploy or activate the NeptonBot runtime.
- AutoPilot remains pending operational verification until a scheduled run on the new main commit completes successfully. The green CI result verifies tests, not the live Cloudflare AI integration.
- The multi-platform PR remains Draft. Production remains on the existing Soroush Plus deployment; Telegram/Rubika live validation, Soroush inbound-schema confirmation, isolated PostgreSQL staging, and operational recovery drills are still blockers.


## Temporary staging database — 2026-12-06 11:50 UTC

- Created isolated Render PostgreSQL 18 instance `neptonbot-staging-db` (`dpg-dcaknhojo6nc73bnqup0-a`) in Frankfurt on the Free plan. Render reports that it expires on 2027-01-05; use only for temporary staging validation, not durable production data.
- The staging web service remains suspended. Its `DATABASE_URL` has not been modified because the Render metadata connector does not expose the database connection URL. The workspace owner must copy the internal connection URL from the database's Render Dashboard page and add it as the staging service's `DATABASE_URL` secret.
- The database IP allowlist is empty. The MCP SQL query endpoint cannot connect from its external network; do not broaden public access to work around this. The staging service is in the same Frankfurt region and should use Render's internal database URL.
- Production database and service configuration remain unchanged.
