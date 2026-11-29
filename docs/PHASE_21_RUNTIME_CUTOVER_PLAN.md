# Phase 21 — Runtime Storage Cutover Plan

## Status

Planning and verification only. This phase does not change production runtime reads or writes, does not mutate production data, and does not enable RLS.

The Soroush Plus legacy tables remain authoritative until every gate below is satisfied. Platform-scoped tables remain shadow copies.

## Verified current runtime shape

The current worker path in `bot.py` still uses the legacy tables:

- `db_enqueue_updates`: writes `message_queue`, `processed_updates`, and `bot_state.polling_offset` in one transaction.
- `db_claim_next_message` / `db_renew_lease`: claims and renews rows in `message_queue`; PostgreSQL uses `FOR UPDATE SKIP LOCKED`.
- `db_prepare_response_plan`: updates the queue row and inserts all response parts into `delivery_outbox` in the same transaction.
- `db_mark_delivery_sending`, `db_mark_delivery_sent`, `db_reset_delivery_pending`, and `db_mark_delivery_uncertain`: maintain the durable send state.
- `db_advance_response` and `db_finish_message`: advance the response cursor and commit history/feedback state before removing the queue row.
- `db_retry_message`, `db_dead_letter`, and `db_requeue_dead_letter`: manage retries and dead-letter transitions.
- `get_history`, `reset_history`, and feedback helpers still use the legacy history/feedback tables.

The platform-scoped schema is initialized and backfilled, but these live functions have not been switched to it.

## Non-negotiable delivery invariants

1. A polling cursor may advance only in the same transaction that durably stores every accepted update and its deduplication marker.
2. A worker claim must be scoped by platform and must preserve per-chat ordering within that platform.
3. Queue ownership/lease changes and response-plan persistence must be conditional on the current owner and expected state.
4. The response plan and every outbox part must be committed atomically.
5. Outbox state transitions are conditional:
   - `pending -> sending -> sent` only after a confirmed provider success.
   - A definite provider rejection may return `sending -> pending`.
   - An interrupted or ambiguous send becomes `uncertain`; it must never be automatically reset to `pending`.
6. A recovered `sending` row is ambiguous and must be quarantined as `uncertain`, never resent.
7. Queue completion, history mutation, feedback mutation, and queue deletion must remain one transaction.
8. Dead-letter replay is permitted only when no response part is sent, sending, or uncertain, and the replay operation itself is atomic and idempotent.
9. Every uniqueness/deduplication key must include `platform_id`; raw provider update IDs and cursors must not be coerced into a shared numeric namespace.
10. Platform identity must be carried explicitly through the adapter-to-core boundary. No implicit default to Soroush is allowed in generic storage methods.

## Cutover sequence

### 21A — Storage contract and transaction tests

- Define a narrow runtime storage interface around inbox persistence, queue claim/lease, response-plan/outbox, completion, retry, dead-letter, history, and feedback operations.
- Keep provider-specific HTTP and message normalization in adapters; keep platform IDs and opaque cursors in the runtime context.
- Add contract tests that run against SQLite and PostgreSQL for each operation and transaction boundary.
- Add concurrency tests for two workers claiming the same platform queue and for identical update IDs on two different platforms.
- Add fault-injection tests at each boundary: before commit, after commit, during provider send, after provider success but before receipt persistence, and during worker lease loss.
- This subphase must not route production traffic to the new storage implementation.

### 21B — Shadow-write validation

- Add opt-in, disabled-by-default shadow writes behind an explicit feature flag.
- Write legacy and platform-scoped state within a single database transaction wherever possible; do not make two independent commits and call them atomic.
- Compare affected-row counts and normalized row contents; emit only aggregate diagnostics without chat IDs or message content.
- Any write error, row-count mismatch, or transaction rollback must fail closed and leave legacy behavior authoritative.
- Do not shadow-send messages to the provider.

### 21C — Read-path canary

- Read-only compare the legacy and platform-scoped state for a bounded set of operations.
- Do not use shadow reads to make delivery decisions.
- Require zero parity drift across cursor, processed updates, history, feedback, queue, outbox, and dead letters over a defined observation window.
- Verify that the runtime database role can access the new tables through its direct database connection. RLS changes require a separate security review and are out of scope here.

### 21D — Controlled cutover

- Cut over one platform at a time, beginning with Soroush only.
- Use one explicit platform-scoped runtime lease to prevent two runtimes from processing the same platform concurrently.
- Stop polling and workers cleanly before switching the authoritative storage path.
- Verify schema, parity, no active queue claims, and no unresolved `sending` rows.
- Preserve all `uncertain` delivery records and open dead letters; they are not cutover blockers to be silently rewritten, but require an explicit operator disposition before any replay.
- Keep a tested rollback path that switches reads/writes back without losing updates committed after cutover. If that cannot be guaranteed, do not cut over.

### 21E — Post-cutover verification

- Confirm polling cursor continuity and deduplication under a controlled real-message test.
- Confirm response-plan/outbox atomicity, per-chat ordering, worker recovery, retry behavior, dead-letter behavior, and history/feedback persistence.
- Confirm exactly one active runtime lease for the platform.
- Keep the previous storage path available until the observation period passes and rollback is no longer required.

## Current blockers and cautions

- Production parity was previously measured as equal for all audited shadow sections, but parity alone does not prove equivalent locking, isolation, or crash-recovery semantics.
- Production contains 32 sent outbox rows and one `uncertain` outbox row; the uncertain row must remain quarantined.
- Production contains nine open dead letters. Eight have no associated outbox rows and a provider-unavailable error; one is associated with the uncertain outbox row. No automatic replay is authorized by this plan.
- The current PostgreSQL compatibility wrapper uses autocommit connections and explicit transaction boundaries. Every new storage operation must be tested against this exact behavior; do not assume SQLite transaction behavior is equivalent.
- The runtime's current global lease and platform-scoped lease are different concepts. The cutover must not accidentally allow a second runtime to poll Soroush.
- RLS is not enabled by this phase. Do not enable it until the actual runtime database role and policy design are reviewed.

## Acceptance criteria

- Contract and integration tests pass on SQLite and PostgreSQL.
- Fault-injection tests prove no cursor advance without durable inbox persistence.
- No test path can transition an ambiguous `sending` or `uncertain` delivery back to `pending`.
- Concurrency tests prove platform isolation and per-chat ordering.
- Shadow parity remains zero-drift during the observation window.
- A rollback procedure is exercised in tests before production cutover.
- Production remains on the legacy path until all criteria are met.

## Explicit non-goals

- No production database UPDATE/DELETE/INSERT or schema mutation.
- No RLS enablement or policy changes.
- No automatic replay of historical dead letters.
- No automatic resend of uncertain deliveries.
- No activation of Rubika, Telegram, Bale, or any second production adapter.
- No change to AI provider, prompts, model, or user-facing behavior.
