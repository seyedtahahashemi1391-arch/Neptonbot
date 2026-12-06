# Phase 22B platform integration notes

## Latest feature-branch verification — 2026-12-05

- Latest application-code checkpoint: `ece31e85490bfc8f7553e79d837c28ca047935d6`; GitHub Actions run `47533266591` completed successfully on this exact code checkpoint.
- Latest PR head: `7e765ce5d589409b2e0be33da59f5ad0d5c102b5`. The latest completed CI run `47533819690` passed both required jobs on the preceding head `e5e0568820b4e87ff9d644b1ea40156f141ddf92`; the four commits since the application-code checkpoint are documentation-only. No CI run has yet been confirmed for the current head.
- Both required CI jobs passed: `unit-tests` and `postgres-integration`.
- Regression coverage includes cancellation suppression during AI planning and the atomic boundary before provider delivery for Soroush, Telegram, and Rubika.
- Bale is removed from the v1 runtime, provider configuration, registry, and release documentation. Remaining Bale strings in tests are negative assertions proving unsupported providers are rejected.
- This is automated/mock and local PostgreSQL integration evidence. It does not replace credential-backed provider smoke tests or confirm the current Soroush inbound schema.
- PR #66 remains a draft and is not deployed. Production remains on the separate `main` branch. The Rubika owner chat ID was separately staged in Render with deployment disabled; no production code deployment or runtime activation occurred.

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
- Telegram adapters on the PR branch reject group, channel, and unclassified chats. Rubika accepts only private `b0` chat identifiers.
- Historical Render error logs include database-cleanup failures, queue items moved to dead-letter storage, and at least one uncertain-delivery quarantine before the latest deploy. The post-deploy error query was empty, but current dead-letter counts and their causes still require a database-level audit.
- Live provider-backed tests have not been completed. Do not add provider tokens to source control or chat. Configure them only as encrypted host secrets when a controlled provider test is approved.
- The Rubika Bot API v3 transport remains provisional until its official request/response contract is independently verified and a real-token smoke test succeeds.

No production environment variables, provider credentials, deployment settings, or live runtime code were changed by this checkpoint.

## Current safety boundary

The production runtime remains Soroush-only unless the explicit
`NEPTON_MULTI_PLATFORM_ENABLED=1` activation flag is set. The feature branch
contains a supervised opt-in Telegram/Rubika runtime, but it is not enabled by
default. Importing modules or constructing the registry does not send requests,
register commands, poll updates, or start workers.

Do not enable the activation flag until a controlled rollout is approved.
Platform-scoped inbox, history, feedback, admin identity, queue and outbox
storage are used by the opt-in workers. Soroush continues using its established
legacy runtime path; no Soroush cutover is performed by this branch.

## Telegram transport configuration

The feature branch includes a `PlatformPoller`, outbox-aware
`PlatformWorker`, exclusive per-platform runtime leases, a supervised
`PlatformRuntimeManager`, a provider-neutral `NeptonPlatformCore`, and an
isolated Rubika Bot API v3 HTTP transport.
The core consumes only the history passed by the platform worker and obtains
admin/feedback state using the same platform ID. The bot bridge reuses the
existing Nepton AI, fixed answers, creator answer, and supported command
services without querying Soroush conversation history for Telegram.
The supervisor owns poller/worker loops, bounded backoff, stop/join behavior,
and polling-lease release. The opt-in startup path registers provider commands
and starts only providers with configured tokens.

The Telegram transport factory reads only its own token environment variable:

- Telegram token: `TELEGRAM_BOT_TOKEN`
- Rubika Bot API v3 token: `RUBIKA_BOT_TOKEN`
- Telegram private admin chat ID: `TELEGRAM_ADMIN_CHAT_ID`
- Rubika private admin chat ID (must begin with `b0`): `RUBIKA_ADMIN_CHAT_ID`
- Global activation switch: `NEPTON_MULTI_PLATFORM_ENABLED=1`
- Independent provider selector: `NEPTON_ACTIVE_PLATFORMS=telegram,rubika`
- Legacy single-provider selector remains supported: `NEPTON_ACTIVE_PLATFORM=telegram`

Leave the activation switch unset (or set to `0`) to keep production
Soroush-only. When enabled, `NEPTON_ACTIVE_PLATFORMS` may select any comma-separated
combination of `telegram` and `rubika`; each provider is configured
and supervised independently. A missing token or provider initialization error
skips only that provider and does not prevent the others from starting.
For a cautious rollout, start with one provider, verify it, then add the next
provider to the list. The final configuration can run both external
providers concurrently alongside Soroush's existing legacy runtime.
Admin chat IDs are never claimed from the first incoming user. Telegram requires its owner ID before startup. Rubika may start without `RUBIKA_ADMIN_CHAT_ID` in a restricted bootstrap mode: `/id` replies only to the requesting private chat with that chat's own ID; admin-only commands and feedback forwarding remain disabled until the owner adds the returned `b0...` ID to `RUBIKA_ADMIN_CHAT_ID` and restarts the service.

Tokens must be configured as encrypted environment secrets in the hosting
provider. Never commit tokens, put them in source files, include them in logs,
or paste them into issue/PR text.

The default Telegram request timeout is 35 seconds to exceed its adapter's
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
   Telegram/Rubika credentials; verify inbound polling, reply delivery,
   admin feedback, reset, restart recovery, and duplicate suppression.
3. Validate provider-specific command-menu and reply-markup compatibility
   against live Telegram bots.
4. Independently verify the Rubika v3 endpoint, payloads, response envelopes,
   command registration and keypad compatibility against authoritative
   provider documentation, then run a real-token smoke test. Do not reuse the
   Telegram transport.
5. Perform controlled activation one provider at a time, in the agreed order:
   Soroush, Telegram, then Rubika. Merge/deploy only after explicit
   approval.

The platform core currently supports start/help, reset, admin-only status,
feedback/cancel (including durable suppression of a response being generated), creator/fixed answers, AI replies with platform-scoped history,
and live search/weather/market commands. The weather interaction is currently
single-command (`/weather CITY`) rather than the old multi-turn city prompt.

Rubika uses its own authenticated Bot API v3 transport and adapter. The
adapter accepts only private `b0` chat identifiers, maps `StartedBot` to
`/start`, and translates shared reply keyboards to native chat keypads.
The endpoint and response contract were cross-checked against the published
Bot API v3 reference. Mocked tests cover the adapter mappings, but a real-token
private-chat smoke test is still mandatory before activation. Rubika must never reuse the Telegram transport.


## Current release checkpoint — 2026-12-05 (PR #66)

- GitHub Actions run `47533266591` on exact application-code checkpoint `ece31e85490bfc8f7553e79d837c28ca047935d6`: Unit Tests and PostgreSQL Integration both passed.
- Unit tests: 246 passed, including Soroush, Telegram, and Rubika cancellation-suppression regressions at AI-planning and pre-send boundaries. PostgreSQL integration: 30 passed, including Soroush cancellation on PostgreSQL.
- Reliability review fixed partial-startup cleanup in `PlatformRuntimeManager.start()`: an error starting a later thread now signals shutdown and joins already-started loops before propagating the error.
- The implementation includes platform-scoped runtime, per-platform request quotas, owner-only diagnostics, and repaired test discovery. It remains a draft and is not production code.
- Render production remains on `main`, Auto Deploy disabled. Latest observed live deploy: `32bd91f726d71f2558eff9fcd2c5a9d3a4bd31f7` (2026-12-01). On 2026-12-05, `RUBIKA_ADMIN_CHAT_ID` was staged in Render with deployment disabled; no code deployment or database change was made.
- Render service `Neptonbot` is Free with one instance. Its health-check path is empty although `GET /health` exists. The available Render connection did not expose a supported service-settings update action, so this remains an infrastructure task.
- The queried 2026-12-04 to 2026-12-05 log window contained transient polling warnings and an Open-Meteo fallback warning, with no ERROR-level entries returned. This bounded query does not establish that no errors occurred outside the window.
- Provider-backed tests, authoritative Soroush private-update contract, real owner chat IDs, backup/restore, alerting, and rollback remain release blockers. `/cancel` is detected during inbox persistence and suppresses an active response before delivery on all three platforms; if a provider send has already started, its outcome cannot be recalled. The AI API call itself may finish in the background, but its result is discarded.

Do not merge PR #66 or enable `NEPTON_MULTI_PLATFORM_ENABLED=1` until provider-backed and operational blockers are closed. CI success is necessary but not sufficient for production activation.


## Database backend verification — 2026-12-05

- Render service logs from the 2026-12-01 production boot explicitly report `PostgreSQL runtime lease acquired` and `PostgreSQL database initialized`. This confirms the live service selected its PostgreSQL backend; it is not falling back to local SQLite in that observed boot.
- The Render workspace query returned no Render-managed Postgres instances. Therefore the database is not represented as a managed Postgres resource in this Render workspace; its external provider/ownership is not inferred from logs alone. The code accepts `DATABASE_URL`, including PostgreSQL-compatible pooler URLs.
- No database rows, schema, credentials, or environment variables were read or changed during this verification.


## Render environment audit — 2026-12-05

- Confirmed environment-variable keys include `RUBIKA_ADMIN_CHAT_ID`; the value is staged with deployment disabled and will not affect the running process until an approved deploy.
- `NEPTON_MULTI_PLATFORM_ENABLED` and `NEPTON_ACTIVE_PLATFORMS` are absent. Keep multi-platform activation disabled; Soroush remains on the legacy runtime.
- No secret values were read. No merge or deploy was performed.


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

- Scheduled AutoPilot run `47644932338` on post-PR-67 main completed with failure. Credential detection and syntax validation passed; the model response ended with `finish_reason=length` at the previous 2,500-token completion limit, returning incomplete JSON. No patch was applied and no PR was created by that run.
- PR #68 raised the bounded completion budget to 6,000 and changed context assembly to stop before adding an oversized source file rather than truncating it. Its exact head `6296da072125ec2caa3a0791fe6988a5ef1d6242` passed CI run `47645583439`: both `unit-tests` and `postgres-integration` succeeded, including AutoPilot syntax validation.
- PR #68 was squash-merged into `main` as `8ddfcd2eab6843a1e18b6d892e2a46cb6c28650c`. This is a maintenance-agent fix only; no production bot runtime, provider credentials, Render configuration, or deployment was changed.
- The next scheduled AutoPilot run on the new main commit must still complete successfully before the automation is considered operational. A green PR CI run does not prove that the external Cloudflare AI request will complete successfully.


## Temporary PostgreSQL staging resource — 2026-12-06 11:50 UTC

- Created a separate Render PostgreSQL 18 instance, `neptonbot-staging-db`, on the Free plan in Frankfurt (`dpg-dcaknhojo6nc73bnqup0-a`). Render reports an expiry date of 2027-01-05; this is temporary test infrastructure, not a durable production database.
- The database is isolated from production. The MCP SQL query path cannot connect while the database IP allowlist is empty; do not open public access merely to make the MCP query work. The app should use the internal connection URL from the Render Dashboard because the staging web service is in the same region.
- The connection URL is not exposed by the read-only Render metadata tool. The staging service remains suspended and its `DATABASE_URL` has not been changed. A workspace owner must add the database's internal URL as the staging service's `DATABASE_URL` secret in the Render Dashboard before resuming staging.
- No production database, credentials, or deployment were changed.
