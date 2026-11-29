# Phase 21A — Runtime storage contract

## Scope

This slice defines the provider-neutral runtime storage boundary and tests the
transaction primitive required for inbox persistence. It is not connected to
`bot.py`; production reads and writes remain on the existing Soroush legacy
path.

## Contract

`runtime_storage.py` defines:

- `PlatformRuntimeContext`: explicit, validated platform identity passed from
  the provider adapter into shared storage.
- `PlatformRuntimeStorage`: a structural Protocol for inbox persistence,
  ordered queue claims, worker leases, atomic response-plan/outbox creation,
  compare-and-set delivery transitions, completion, retry, dead-letter,
  history, and feedback operations.

Every implementation must scope every operation by platform identity. Cursor
values remain opaque strings. Multi-record writes must be atomic. An ambiguous
delivery must never be transitioned back to retryable pending state.

The Protocol is intentionally not wired into the live runtime and has no
production implementation in this phase.

## Transaction boundary

`platform_storage.platform_transaction(db)` provides an explicit transaction
scope for platform storage operations. It commits on success, rolls back on
any exception (including cancellation-like BaseException subclasses), and
rejects nested use rather than taking ownership of a caller's transaction.

The helper works with the repository's SQLite connection and its PostgreSQL
DB-API compatibility wrapper, both of which expose transaction state and
commit/rollback methods.

## Tests

Run:

```bash
python -m unittest tests.test_runtime_storage_contract tests.test_platform_storage -v
```

The focused contract tests cover:

- normalized and explicit platform identity;
- structural Protocol conformance;
- platform-scoped deduplication and opaque cursor persistence in one commit;
- rollback proving the cursor cannot advance if inbox persistence fails;
- rejection of nested transaction ownership.

The existing CI PostgreSQL integration job remains required. These focused
SQLite tests do not claim to prove PostgreSQL locking or concurrency behavior.

## Not covered yet

- PostgreSQL concurrent claims and `SKIP LOCKED` behavior under competing
  workers;
- fault injection after provider success but before receipt persistence;
- atomic response-plan plus outbox creation through the new contract;
- queue completion/history/feedback transaction parity;
- production shadow writes or runtime cutover.

Those are subsequent Phase 21A tasks. No production data, schema, RLS policy,
provider traffic, or delivery status is changed by this slice.
