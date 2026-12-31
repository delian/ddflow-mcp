"""Away mode (P-away): what may happen without a person while the operator is away.

`plan` builds a window from the operator's words, `times` reads clock times in their
zone, `window` asks for it, records it and says whether it is in force, `digest` tells afterwards what
happened in it.

Ports and adapters: no new port. `digest` is pure; `api/reporting/digest_away` puts its parts together with
the operator queue and the section builders of `ddflow delta`, and reads through them. The event log is the existing store port (`EventLog`, folded by the
pure `core/handlers/away`), the clock is `adapters/clock` (the api layer reads it and passes ``now``;
`core.clock` where an approval is judged), time zones come from `services/schedule_spec`, and the chat
transcript is read by the approvals channel that owns it (`services/approvals/harness`, asked through
`question.unproven`). `api/away` and `surfaces/declared/away` only call down."""
