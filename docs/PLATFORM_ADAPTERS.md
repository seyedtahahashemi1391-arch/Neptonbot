# Platform adapter boundary

Nepton's shared core owns conversation history, durable inbox/outbox processing,
retry policy, runtime leasing, and worker scheduling. Provider adapters own only
provider-specific transport and payload translation.

## Current adapter

`SoroushPlusAdapter` is the first adapter. It is injected with the existing
`soroush_request` transport and `api_result_is_success` predicate. The active
runtime delegates Soroush command registration, message delivery, and raw update
fetching through this adapter. Raw updates intentionally continue through the
existing core parser and durable inbox path; this preserves reply-context
handling and the current persistent offset semantics.

## Delivery guarantees

The adapter does not implement retries. Transport exceptions retain their
existing Nepton exception types, and an explicit unsuccessful send result is
returned to the core so the existing `RetryableDeliveryError` policy remains
authoritative. Ambiguous delivery outcomes continue to be quarantined by the
existing outbox logic; adapters must never retry an uncertain send themselves.

## Adding another platform

A new adapter must implement the provider-neutral contract in
`platform_adapters.py`, normalize provider identities into a platform-scoped
conversation key, and supply provider-specific update cursor semantics. Before
enabling another platform, the database inbox/outbox keys and persistent polling
cursor must be namespaced by platform. Do not reuse Soroush update offsets or
chat IDs for another provider.

Rubika is not enabled by this change. Its API contract, update delivery model,
rate limits, and send-result semantics must be verified against current official
documentation before implementing or deploying a Rubika adapter.

## Validation

The repository's existing `NeptonBot CI` workflow is the authoritative check.
It installs the project requirements, runs the complete unit-test suite, and
runs PostgreSQL integration tests. This adapter change is covered by the same
suite; avoid adding a duplicate workflow that competes with the existing checks.

For a local focused run:

```bash
python -m unittest tests.test_platform_adapters -v
```


## Phase 19: contract hardening and Rubika research

### Provider-neutral contract

- Update cursors are opaque values: Soroush currently uses its existing integer
  offset, while Rubika documents `offset_id` and `next_offset_id` as strings.
  Never increment, parse, sort, or compare an opaque cursor in shared code.
- `platform_scoped_key(platform_id, raw_key)` creates separate durable identity
  keys for chat IDs, cursors, and deduplication identifiers. A production
  multi-platform database migration must use this helper consistently for
  inbox identity, conversation history, outbox identity, and cursor storage
  before a second adapter is activated.
- `validate_adapter` checks the minimum adapter contract before registration.
- Adapters do not retry sends. A send without an explicit provider receipt is
  not treated as confirmed delivery.

### Rubika Bot API v3 contract (official documentation reviewed 2026-11-29)

Official documentation: https://rubika.ir/botapi and
https://rubika.ir/botapi/methods

Verified details:

- API base URL: `https://botapi.rubika.ir/v3/{token}/{method}`; requests use
  HTTP POST.
- Polling: `getUpdates` accepts `offset_id` (string) and `limit`, and returns
  `updates` plus `next_offset_id` (string). The next cursor must be persisted
  exactly as returned; it is not a numeric update counter.
- Incoming message envelope: `update.type` identifies the event; a new message
  uses `update.chat_id` and `update.new_message.message_id/text`.
- Text sending: `sendMessage` accepts `chat_id`, `text`, optional
  `reply_to_message_id`, `chat_keypad`, `inline_keypad`, and
  `chat_keypad_type`; documented success output includes `message_id`.
- Commands: the documented method is `setCommands` with `bot_commands`.
- Webhooks: `updateBotEndpoints` configures endpoint URLs; the official guide
  says public HTTPS is required and warns that invalid endpoint responses can
  temporarily halt event delivery. Webhook mode is therefore not enabled here.

### Rubika adapter status

`RubikaAdapter` is implemented as an isolated, dependency-injected adapter and
covered by unit tests. It is not imported by `bot.py`, is not registered in the
production runtime, and cannot receive traffic until a separately reviewed
runtime integration and platform-scoped database migration are completed.

The official documentation does not specify numeric rate limits or a complete
error-response taxonomy. Those values are intentionally not guessed. The
adapter requires an injected success predicate, preserves transport exceptions,
and confirms `sendMessage` only when the documented `message_id` receipt is
present. Ambiguous outcomes remain the core outbox's responsibility.

### Remaining production gate

Before enabling Rubika, complete and test the database migration for
platform-scoped inbox/outbox/history/cursors, add independent runtime leasing
and polling ownership per platform, verify live API behavior with a dedicated
Rubika test bot, and test retry/uncertain-delivery behavior. None of those
production switches are changed by this PR.


## Phase 20A: platform-scoped durable state foundation

The first storage slice adds three additive tables:

- `platform_polling_state`: one opaque cursor per platform.
- `platform_processed_updates`: deduplication identifiers scoped by platform.
- `platform_runtime_leases`: a future per-platform ownership lease.

Initialization idempotently copies the existing Soroush polling cursor and
processed update IDs into the new tables. The cursor is preserved as text;
provider cursors must be treated as opaque values.

This slice deliberately does **not** switch production polling, workers, queue,
history, feedback, or outbox reads/writes to these tables. It also does not
activate a second runtime lease. The existing Soroush path remains authoritative
until all chat identity and durable delivery tables can be migrated together
without changing retry or uncertain-delivery semantics.

Focused tests:

```bash
python -m unittest tests.test_platform_storage -v
```

## Phase 20B: platform-scoped chat state foundation

The next additive slice introduces shadow storage for chat-scoped state:

- `platform_conversation_history` stores history under the composite platform
  and provider chat identity. Each legacy history row receives a stable
  `legacy:{id}` entry key, so repeated initialization does not duplicate it.
- `platform_feedback_pending` scopes pending feedback sessions by platform
  and provider chat ID.
- `platform_chat_key(platform_id, chat_id)` creates an unambiguous,
  length-prefixed key for consumers that require one scalar identity.

Initialization backfills the existing Soroush history and feedback state
idempotently. SQLite unit tests and PostgreSQL integration coverage validate
the migration and cross-platform isolation.

This remains a shadow migration: live history, feedback, queue, outbox,
dead-letter, and runtime lease operations still use their existing tables.
No runtime reads or writes are switched, and no second platform is enabled.
The queue/outbox migration must be designed as one transactionally safe unit
with explicit handling for delivery receipts and uncertain sends before
production activation.


## Phase 20C: platform-scoped durable delivery shadow storage

This slice adds `platform_message_queue`, `platform_delivery_outbox`, and
`platform_dead_letters`. Queue rows preserve retry state, worker leases,
response plans, and chat ordering. Outbox rows preserve each response part and
its exact state, including `sending` and `uncertain`. Dead letters preserve
references to original and replacement queue IDs.

Soroush rows are copied during database initialization after legacy tables
exist. Mutable queue, receipt, and dead-letter snapshots are refreshed
idempotently on startup. Provider identifiers are text and namespaced by
platform; raw chat IDs are unchanged.

This is still a shadow migration. Live workers continue using legacy tables.
No worker reads or writes the new tables, no provider is activated, and no
delivery state is rewritten. In particular, `sending` and `uncertain`
receipts are copied verbatim and never converted into retryable pending sends.
Runtime cutover remains a separate gate requiring coherent migration of
polling cursors, deduplication, queue, outbox, dead letters, history, feedback,
and runtime ownership, with rollback and reconciliation.


## Phase 20D: read-only delivery reconciliation gate

`audit_platform_delivery_storage(db, platform_id="soroush")` compares the
legacy queue, outbox, and dead-letter rows with their platform-scoped shadow
copies. It reports per-table legacy/shadow counts, missing rows, unexpected
shadow rows, and field-level mismatches. It is read-only and does not repair,
retry, or otherwise mutate delivery state.

A successful audit is necessary but not sufficient for runtime cutover. It
must be run while writes are quiesced or under a consistent database snapshot;
otherwise concurrent queue transitions can create transient differences.
The audit deliberately treats all receipt statuses as data, including
`sending` and `uncertain`. No runtime routing is changed in this phase.


## Phase 20E: full-state cutover preflight

`audit_platform_state_storage(db, platform_id="soroush")` extends the
delivery reconciliation gate with read-only checks for the polling cursor,
processed-update deduplication, conversation history, and feedback state.
It also reports whether the legacy runtime is quiescent enough for a later
cutover review.

The caller must run the audit inside a consistent read transaction. The
function never repairs rows, changes delivery states, enables RLS, or switches
runtime reads/writes. A clean parity result is not sufficient by itself:
pending/processing queue rows, `sending`/`uncertain` receipts, and open dead
letters are reported as explicit cutover blockers requiring drain or manual
reconciliation. In particular, an uncertain delivery is never converted to
pending or retried by this audit.

This phase adds a safety gate only. It does not activate Rubika or change the
production Soroush runtime.
