# Provider API contract verification

Last checked: 2026-12-05

## Rubika Bot API v3 — official reference verified

Official introduction: https://rubika.ir/botapi
Official methods: https://rubika.ir/botapi/methods

Verified against the official Rubika reference:
- Requests use HTTPS POST at `https://botapi.rubika.ir/v3/{token}/{method}`.
- `getUpdates` accepts `offset_id` and `limit`; its response exposes `updates` and `next_offset_id`. The next request must pass the previous `next_offset_id` as `offset_id`.
- `sendMessage` accepts `chat_id`, `text`, `chat_keypad`, `chat_keypad_type`, and `inline_keypad`.
- Chat keypad buttons use `id`, `type`, and `button_text`; `chat_keypad_type` supports `New` for setting the keypad.
- `setCommands` accepts the `bot_commands` array.
- The official update example wraps a message in `update`, with `type: NewMessage`, `chat_id`, and `new_message`; message fields include `message_id`, `text`, `sender_type`, and `sender_id`.

Implementation cross-check in `platform_adapters.py` and `platform_transports.py`:
- Uses the v3 URL and POST JSON transport.
- Uses `offset_id` / `next_offset_id` as opaque strings.
- Reads the wrapped `update` envelope and filters non-user events.
- Translates shared reply keyboards to native `chat_keypad` rows and `button_text`.
- Uses `setCommands` with `bot_commands`.
- Keeps Rubika isolated from the Telegram/Bale HTTP adapter.

Automated adapter tests cover these mappings, including opaque cursor forwarding, keypad translation, and command registration. These are contract/unit tests with mocked transport; they do not prove a live bot token can receive and send successfully. A credential-backed private-chat smoke test remains mandatory.

## Bale — partially corroborated, live verification pending

Endpoint currently implemented: `https://tapi.bale.ai/bot{token}/{method}` with Telegram-compatible `ok` / `result` envelope and `getUpdates` / `sendMessage` methods. Public implementation references corroborate this pattern, but this review did not independently verify the complete current official Bale schema. Keep real-token private-chat smoke tests as a release blocker.

## Soroush Plus — authoritative contract still required

The existing Soroush adapter is deliberately retained behind the legacy request helper. Its normalizer accepts several historical response containers, but permissive parsing is not a substitute for a current authoritative contract. Obtain a current official schema or a sanitized real private inbound update before treating the provider contract as verified.

## Telegram — standard Bot API shape implemented; live credentials still required

Telegram uses the standard Bot API-compatible transport. Unit tests validate transport construction and response handling; production credentials and private-chat receive/send smoke tests have not been performed in this review.

## Release rule

Do not enable multi-platform production mode based solely on mocked tests or documentation. For every platform, verify: authentication, private inbound normalization, opaque/numeric cursor progression, duplicate suppression, private send, keypad behavior, command registration, restart recovery, and failure handling. Keep group/channel updates rejected.

