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
