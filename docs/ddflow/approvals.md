# Approving an agent's gated command, remotely

An agent working in this project is refused some commands: the ones that override a safety check
(`gate skip` over a failed review, a forced `complete`, a forced `claim`, `approve partial`, trusting
a reviewer, and the like). You, the operator, can let the agent run one of them without sitting at
the host: you approve **that exact command**, once, and the agent re-runs it. This page is how, what
each way of approving proves, and where it is weaker than it looks. The design and the answers behind
it: [decisions/remote-approvals.md](decisions/remote-approvals.md),
[research/remote-approvals.md](research/remote-approvals.md).

## The flow

1. The agent runs the command and is refused. The refusal files a request (`[approvals].auto_request`,
   on by default), prints its id and names the route. An agent can also file one with
   `ddflow approvals request` (MCP: `ddflow_session action=ask`) or re-run with `--approval request`.
2. You see it. `ddflow approvals list` (also `pending`, `show ID`) prints what ddflow rendered: the
   canonical command, the state it applies to, the digest. The agent's own reason is quoted and cut
   (`reason_chars`); it is never part of what you approve.
3. You approve. At a terminal, over ssh included:
   `ddflow approvals approve ID --digest XXXXXXXX`, typing the first characters of the digest
   (`min_digest_chars`, default 8) so you cannot approve a request you did not read. Or in the agent's
   chat, below.
4. The agent re-runs the command with `--approval ID` (`ddflow wait --approval ID` blocks until you
   have answered). ddflow recomputes the digest from the current state and spends the approval.

An approval is bound to the verb, the item, the target, the arguments and the state of the gate or
item at request time. It is spent once (`uses`), expires if unanswered after `[agent].ask_ttl_s`
(24 hours) and if unspent after `use_ttl_s` (1 hour). A changed command, a changed state, another
verb, a denied, withdrawn, expired, revoked or already spent approval is refused, and the refusal
spends nothing. A successor agent may spend a predecessor's unspent approval: the digest binds the
action, not the actor. Take one back with `ddflow approvals revoke ID` while it is unspent.

Because spending is not bound to an identity, a lane whose `DDFLOW_AGENT` is unset or differs
from the one that asked is not the reason an approval was refused. `ddflow approvals show ID`
prints `requested by:` (the identity the request was filed under), and a refusal of an approval
filed by another identity says `requested by X, presented as Y` and that the identity is not the
cause. What IS identity-bound is the standing `pins_regenerate` rule: it answers only the agent
holding exactly one live lease, so under any other identity it steps aside and a request for a
person is filed; that refusal now says so and names the fix (`export DDFLOW_AGENT=<the agent
holding your item's lease>`, or `ddflow identify`; `ddflow lanes` shows who holds what). Request
dedupe and `approvals withdraw` are per requester too.

**No agent can approve for you.** `approve`, `deny`, `answer` and `revoke` are refused under any agent
identity, there is no MCP tool for them, and an agent that appends an answer to the event log by hand
approves nothing beyond what the Limits section says.

## Levels: what an answer proves

| Level | Channel | What it shows |
|---|---|---|
| L1 | terminal or ssh `approvals approve` | a person at a shell, by the log's word |
| L2 | the agent's chat: you answer the `AskUserQuestion` the agent shows (`approvals ask ID`) or type `approve ID DIGEST`; the agent then runs `approvals attest ID` | the harness's transcript holds an answer; ddflow reads the transcript, never the agent's word |
| L3 | a one-time code over a sink, or a named GitHub login's review | the person got a message only they could read |
| L4 | an SSH signature over the canonical payload (`RA-channel-signed`, deferred until you provide a key) | a key ddflow never holds |

For a partial-window approval, the spender derives eligibility from the named item and its
current baseline-red acceptance record. Auto-red acceptance must still be allowed by current
configuration; ordinary approvals and `complete.force` keep their existing rules. `window_eligible`
is retained as diagnostic context, not as authorization. It does not mean a window was chosen or opened.
Ordinary explicit-person approvals keep their normal path when no window was opened or claimed.
Forged flags, a copied approval row, or
a cleared witness bit cannot override person-only or unavailable gate state. Terminal approvals
still follow their normal explicit-person path.

Each verb has a tier.
 **T1**: standing rules you switched on. **T2**: a person approves each instance
(L1, L2 or L3; the default for the generic acts above). **T3**: the approval system's own
configuration, command reviewers and credentials, which need L4. With no signer, T3 acts are
terminal-only, and over chat only if you opt in on this machine (`accept_chat_for_t3`, rated no
stronger than L2; `forbid_chat_for_t3` in any layer turns it off for good). `ddflow approvals log`
shows who asked, who answered, by which channel and level, what was spent and what looks wrong;
`ddflow approvals why ID` names who or what approved one request (operator, standing window, policy
rule, retry rule or none) with the evidence, marks standing-rule answers `automatic` (no person gave
them) and flags an approval whose proof does not hold as an anomaly;
`ddflow gate list --overrides` and `ddflow doctor` surface the same.

## Standing rules (off by default)

`[approvals].policy` lists rules you switch on. Each is capped (`policy_max_uses` per item and
target), bounded by the standing window (`standing_window_s`, at most 24 hours, over
`standing_verbs`), recorded as `policy:<rule>` and never as you, and reported in `approvals log` and
`doctor`. They cover T2 only: a rule is never applied to a verb that needs more than L1.
`pins_regenerate` is the one rule for a command, not a gate: an agent's `ddflow pins regenerate
--only <recipe>` is approved once per recipe and work item, for the recipes in
`policy_pin_recipes` only (default readme-knobs, default-toml, golden-snapshots, result-schemas: the
generated files). It needs three things from you, in the machine-local layer
(`.ddflow/local/config.toml`): `policy` listing `pins_regenerate`, `standing_verbs` listing
`pins.regenerate` (it is not in the default list), and a recipe whose files all sit inside
`[lease].shared_globs`. A recipe not on the list, a bare `pins regenerate` (every recipe), a recipe
whose definition in the agent's tree differs from the primary checkout's, an agent that does not
hold exactly one live work item, `--approval request` and a second use all ask you as before.
`auto_approve_after_retries` answers the next filing after N refused ones and notifies you. Relayed
consent (an agent's `--yes --reason "the operator said so"`) still works for a few operations until
you list them in `require_approval`; each use is warned about.

**A list in a lower layer REPLACES the list above it; it does not add to it.** A machine-local
`policy = ["pins_regenerate"]` over a project file that lists four rules turns those four OFF.
Name every rule you want, in the layer you set it, for example:

```toml
[approvals]
policy = ["complete_unavailable", "claim_unavailable", "skip_after_unavailable", "accept_baseline_red", "pins_regenerate"]
standing_verbs = ["complete.force", "claim.force", "gate.skip.failed_review", "approve.partial", "pins.regenerate"]
```

`standing_verbs` replaces its list the same way. An id no rule is registered for (`pins_regenerate`
on a ddflow older than this one) is accepted by the config load and does nothing: no rule runs for it
and nothing is refused or warned.

Switch it on, once (a prompt to your agent, which runs these; as an agent it files a `config.set`
approval for you): "let agents regenerate the generated pin files without asking me". That is
`ddflow config --local --set approvals.policy '["pins_regenerate"]'` and
`ddflow config --local --set approvals.standing_verbs '["complete.force","claim.force","gate.skip.failed_review","approve.partial","pins.regenerate"]'`
(over MCP: `ddflow_configure` with the same key and value); change the list with
`approvals.policy_pin_recipes`. Each use is `policy:pins_regenerate` in `ddflow approvals log` and
`doctor`. The rule has a standing window of its own (`standing_window_s`, opened by its first use and extended by each later one): its uses never open or extend the window of `complete.force` and the other rules, and the window choice in a chat answer is not offered for it.

### Configuring the in-question window choice

A generic in-question window choice is configurable; its displayed duration is not a fixed
product preference. `[approvals].window_choice_s` is the duration in seconds (default 86400,
24 hours, bounded by the standing-window cap). `[approvals].window_choice_policy` is the
standing-rule list placed into `approvals.policy` when a verified, eligible person chooses that
option. Its default retains `complete_unavailable`, `claim_unavailable`,
`skip_after_unavailable`, and `accept_baseline_red`. To omit `accept_baseline_red`, choose a
list without it rather than relying on the primary `policy` list to override the choice.

For example, choose a seven-hour window whose rules cover only unavailable completion:

```toml
[approvals]
window_choice_s = 25200
window_choice_policy = ["complete_unavailable"]
```

Use `ddflow config --local --set approvals.window_choice_s 25200` and
`ddflow config --local --set approvals.window_choice_policy '["complete_unavailable"]'`
(or `ddflow_configure` over MCP). An agent's own `config.set` remains an operator approval.
The choice writes the configured seconds and rule list only after a verified choice; it never
makes a raw window flag or a stale policy state authorize a person-only gate. A previously chosen
bounded window label remains a valid choice if the duration or policy display configuration is
later changed. The duration in the transcript is parsed as a bounded token, not mistaken for an
authority to extend the window or to override its live gate eligibility.

## Harness transcript and storage evidence

A harness-declared proof requires both a recognized operation and an owned, usable storage path. A matching tool name, filename, or harness-name prefix alone never proves evidence. Declared transcript roots are resolved normally; explicit operator `transcript_dirs` remain the compatibility fallback. An unresolvable root and its sentinel must not become a native owner. Ordinary transcript paths inside a valid root keep their existing behavior, including supported aliases.

Regular-file reads validate containment and descriptor identity through the bounded `adapters.fs` path, with nonblocking opens. Metadata such as a file generation, or a copied `opened_window` / `window_eligible` flag, is diagnostic rather than an ownership or an authorization claim. A read confined to an empty root set is refused. The legacy caller-selected-file case uses only the resolved file's parent and does not itself confer a harness owner.

Session SQLite rows are matched by decoded JSON semantics, including escaped ask markers. One malformed row does not hide a valid sibling, and malformed timestamps or structures do not become empty proof. SQLite support is probed from the actual 16-byte signature, not a filename suffix. The session store's `part.time_created` format is epoch milliseconds, converted consistently at row-selection boundaries.

A native tool-call ID binds one question set and its accepted reply. Reusing that ID for another call or a new verdict revokes its prior acceptance instead of allowing stale evidence to authorize the new question. Missing call/tool IDs are never coalesced through the string `"None"`. A reserved native-operation proof from an unrelated channel cannot authorize ordinary transcript evidence. Restrictive layers require an actual Boolean `forbid_chat_for_t3`: a malformed value, table, or unreadable/dangling symlink-parent path fails closed, while an ordinary absent or non-regular entry preserves the existing absence behavior.

## Limits, stated plainly

- **Same user, same host.** The event log is a file the agent's user can write. On one uid an agent
  can forge a terminal answer: it reaches L1 and no higher. ddflow refuses what needs more (T3,
  anything above L1), refuses answers with no recorded source, and never lets a later or duplicate
  event reopen a spent approval. The same-uid L1 forgery is visible, not impossible.
- **Chat approvals (L3) are forgeable** by an agent that holds the connector or `gh` token, and L2
  transcripts are writable by the agent's own user. They suit a solo operator who accepts that.
- **T3 is rated L1 on a single-uid host** until a signer is pinned outside the repository; doctor
  says "no approval signer pinned". Signing is deferred; no key work is done in this phase.
- **An agent that relays "the operator agreed" is not an approval.** Only a recorded answer is.
- Nothing here leaves the machine: no approval is sent to a service unless you configure a sink.

## Where to look

`ddflow approvals --help`, `ddflow prompts show approvals` (the route text agents read; edit a copy in
`.ddflow/prompts/approvals.md`), `[approvals]` in `ddflow config --explain`, and the adversarial tests
in `tests/test_approvals_e2e.py` and `tests/test_approvals_adversarial.py`.
