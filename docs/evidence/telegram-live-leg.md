# Telegram live leg: `telegram-adapter-live` (issue #86)

**Date:** 2026-12-05
**Commit under test:** `dd0943a1dac6c4889b280c7b45a92547dcb1d5a1` (main at branch point) + the #86 working tree
**Result:** pass. One real Telegram message went out through Hermes to the operator's direct chat. It was deduplicated after a restart, and a non-allowlisted chat was refused and recorded.

## What ran

The leg drove the production code: `NotificationService` (the durable outbox), `HermesTelegramTransport` (`hermes send --to telegram:<id> --file - --quiet`, body on stdin) and the `format.approval_message` / `format.fan_out` pair the live driver uses for an `awaiting-approval` request.

- **Store:** a throwaway `IntakeStore` in a temp directory, never the factory's state directory.
- **Config:** an out-of-tree effective config. Its `authorization.telegram_chats` held only the operator's direct chat. This repo's `.factory-kit.yml` was **not** changed: it keeps `telegram_chats: []` (deny-all), and editing it would change the policy digest and lapse pending approvals.
- **Message:** an approval-format message clearly marked `[live-leg test]`, with a synthetic request id (`apr-livetest86`). No real approval request existed.

Chat ids and names are deliberately left out of this record.

## Observed

| Step | Outcome |
|---|---|
| `fan_out` to the one allowlisted chat | `delivered`; `hermes send` exit 0 in 3.3 s; one `notification_delivered` event |
| A new `NotificationService` over the same database (a restart), same request | `deduplicated`; no second transport call |
| `notify` to a chat not on the allowlist | `denied` / `unauthorized-destination`, `recorded: true`; one `notification-denied` alert row; no transport call, no outbox row |
| Outbox counts afterwards | `pending 0, delivered 1, failed 0` |
| Message size | 665 characters (cap 3,900; Telegram's limit is 4,096) |

The message as it went out:

```text
Ready to approve: luongnv89/factory-kit PR #0 - [live-leg test] Telegram transport check (#86) - no action needed
https://github.com/luongnv89/factory-kit/issues/86
Live-leg test of the factory-kit Telegram transport for #86.
No approval request exists; nothing to approve.
Head: dd0943a1dac6c4889b280c7b45a92547dcb1d5a1
Required checks: test=success
Preview: no preview
Review: approved; open findings: 0
Expires: n/a (test)
Approve: python3 -m factory_kit.run approve --repo <checkout> --request apr-livetest86
Reject: python3 -m factory_kit.run reject --repo <checkout> --request apr-livetest86
Approve or reject from the operator CLI; chat replies are not read.
```

## Scope

This clears the **outbound** message leg: a real chat receives the factory's notification under a numeric allowlist. Approving from Telegram (the inbound leg) is a separate, allowlisted feature and is not part of this recipe. The operator CLI stays the approval channel.

## Reproduce

1. Find your direct chat id with `hermes send --list telegram`.
2. Run the same calls against a temp store with that id as the only allowlisted chat: `NotificationService(store, HermesTelegramTransport(), configs={repo_id: effective})`, then `format.fan_out(..., kind="approval-requested", key=<request id>, severity="info", body=format.approval_message(...))`.
3. Expect `delivered` once, then `deduplicated` from a fresh service over the same database.

The fixture-level proof of the same properties is `tests/notifications/test_telegram.py` and the `TelegramDriverWorld` cases in `tests/run/test_driver.py`.
