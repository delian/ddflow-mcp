# Local session and lane messages

Register a control inbox with `ddflow --json session start --mailbox`. Share the
returned `address` with the sender. A recognized harness process owns its
mailbox. A headless registration returns a private `mailbox_token` once. Supply
that value in `DDFLOW_SESSION_MAILBOX_TOKEN` to the recipient's local CLI, MCP
server, or hook process. Keep it out of messages and shared logs.

A lane finds its live address in `ddflow session inbox` from its leased
worktree using its claimed agent identity. A lane with a recorded controller
must also run under that controller instance. Share the full `lane:…@…`
address. A controller or lane can send to either address kind. If a caller
owns more than one address, select the sending address with `--as-address`.

```sh
ddflow session message --to "$recipient_address" --text "The report is ready" --key report-ready
ddflow session inbox
ddflow session receipt "$message_id"
ddflow session ack "$message_id"
```

Over MCP, use the `ddflow_session` actions `start`, `message`, and `inbox`.
Pass `receipt_id` to `inbox` to look up a receipt. Add `ack: true` to
acknowledge it. Both surfaces use the same checkout-local authorization. The full MCP profile or direct tool help lists
advanced options for retries, lifetime, decision references, live notifications,
and literal legacy targets. The session family accepts those options too.
Where supported, a SessionStart hook can pick up
pending messages for its verified caller. Headless sessions without hook
output can poll `session inbox` directly.

The sender and the current recipient can look up a receipt. Its status is
`queued` after acceptance, `available` after pickup, and `acknowledged`
after the recipient explicitly acknowledges it. A stale recipient epoch
or elapsed lifetime changes an unacknowledged receipt to `expired`.
Verified requests refused at admission return `refused`. Retry the same
request with the same key to get its original receipt while it is
retained. Changing the request under that key is refused.

Inbox messages are fenced data. Use `--item` or `--decision` to refer to a
stored queue item or accepted decision. Manage any assignment change
through the existing authorized queue action. Message delivery and receipt
acknowledgement leave assignments untouched.

The mailbox uses the project’s `lease.inbox_max_chars`, `inbox_max_pending`,
`inbox_ttl_s`, and `inbox_retain_s` settings. `--ttl-s` overrides the
default for one message. `lease.inbox_max_receipts` bounds the combined
number of messages and retained receipts per checkout. At that limit a send
is refused without allocating another receipt. Register a new mailbox when
restarting a headless controller. Close its previous ddflow session to retire
the previous address immediately. Adopted or reclaimed lanes get a different
address.

`--live` requests a best-effort notification after enqueue. When configured,
the existing command wake sink receives the route and receipt ID.
Other transports report `unsupported` and the message remains available
through the mailbox. A wake sink’s acceptance leaves the receipt queued until
pickup. Messages travel within one local checkout and its linked worktrees.

Agent-addressed messages continue to use their existing local inbox, with
pickup through wait, watch, heartbeat, and brief. Use `--legacy-agent` when
the literal agent ID starts with `session:` or `lane:`.
