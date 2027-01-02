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
   canonical command, the state it applies to, the digest. The agent's own reason is quoted, and it is never
   part of what you approve: a list and the question put to you cut it at `reason_chars`, `show ID` has
   the whole of it, also for what a standing rule approved or ddflow accepted by itself.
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

A lane's open question (not a gated command) takes the same channels: `ddflow approvals question`
files it, and `ddflow wait --approval ID` returns the answer. See [question-relay.md](question-relay.md).

**A request never stops the work** (decision `D105d35364c`). An agent posts it at once in a plain
message with its id, digest, expiry and what waits for it, repeats it at the end of its turn while it
is open, and takes other work while it waits in the background; it opens a question dialog only when nothing
else is left to do. A subagent hands its request to its parent. How you answer in the chat depends
on what ddflow can read there: in Claude Code you type the line the message ends with, `approve ID DIGEST`
or `deny ID DIGEST` (for a question that is not an approval, `answer ID DIGEST CHOICE`); in Kilo and Codex
you answer in the question tool; from opencode and every other harness no chat answer is read, so you run
`ddflow approvals approve ID --digest DIGEST` in your own terminal, or for a question `ddflow approvals
answer ID --text ...`. A tier-3 act cannot be approved this way: you run the refused act yourself there
(`ddflow approvals show ID` names it). After a chat answer the agent runs `ddflow approvals attest ID`,
which records it. `answer` never decides an approval, and `approve` or `deny` never answers a question.
CHOICE stands for one of the options, or for your own words when there are none. A choice that is not
offered answers nothing, nor does the line sent back with the word CHOICE still in it, and `attest` says so.
In every harness a question can also be answered in the question tool or by that command. The wording is the
`approvals` prompt: `ddflow prompts show approvals` prints it, and a `[prompts]` override replaces it as
long as it keeps the route.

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

Each verb has a tier. **T1**: standing rules you switched on. **T2**: a person approves each instance
(L1, L2 or L3; the default for the generic acts above). **T3**: the approval system's own
configuration, command reviewers and credentials, which need L4. With no signer, T3 acts are
terminal-only, and over chat only if you opt in on this machine (`accept_chat_for_t3`, rated no
stronger than L2; `forbid_chat_for_t3` in any layer turns it off for good). `ddflow approvals log`
shows who asked, who answered, by which channel and level, what was spent and what looks wrong;
`ddflow approvals why ID` names who or what approved one request (operator, standing window, policy
rule, retry rule or none) with the evidence, marks standing-rule answers `automatic` (no person gave
them) and flags an approval whose proof does not hold as an anomaly;
`ddflow gate list --overrides` and `ddflow doctor` surface the same.

## Relaying to a control agent

A control agent posts the waiting requests in a plain message and keeps working; it puts them in a
question dialog only when nothing else is left to do. For that dialog `ddflow approvals relay` prints
every waiting request and question, in `AskUserQuestion` dialogs of at most four (`--limit`), each
question's text exactly the canonical text: those of running lanes first, then the oldest. Once the
person has written "ask me", the agent opens them one after the other and stops when one is
dismissed. At most 24,000 characters of dialogs are printed (always one dialog);
each request beyond that is named with its id and first words. `--hold ID=REASON` (repeatable) leaves
an approval out of this call and shows the person the reason. Questions that ended unanswered in the
last seven days and were not filed again are named. After the person answers, `ddflow approvals relay
--attest` attests each answered one from the transcript, tidies, and prints what still waits. The
tidy step withdraws, with the reason recorded, a request that an identical already-approved
command (a person's or a standing policy's) or an identical newer request made moot. It expires
an approval that waited longer than `[approvals].stale_after_s` (default six hours) only when the
lane that asked no longer runs, and names it: the lane must ask again. Age closes no question, and
a request whose answer was refused in the same call stays open. It never approves anything, and a
withdrawn request cannot be attested.

`ddflow approvals settle [ID...]` is the step after the answer: it attests each named (default:
every pending) request from the transcript, records the person's answer as their prompt
(`[ID] answer`, relayed by the caller), and prints one ready-to-send line per waiting agent
(`to AGENT: request ID answered by the operator: 'ANSWER'; spend it at once, usable for 1 h.`, the time left of the window recorded on the request, from `[approvals].use_ttl_s` when it was filed). It refuses a request that was not answered by a person, never approves anything, and an
answer already recorded (by an earlier settle) is messaged again but not recorded twice.

## Your no ends the matter

When you deny a request, or revoke an approval, no standing rule, no retry count, no away window
and no automatic baseline-red acceptance answers that act again: the same command, item and target
(a gate inside a list of gates counts), whatever state of the tree the next request is of. An
older approval of it that was not spent yet is refused too. It lasts until you approve a later
request of the same act; the agent may still file one, and is told you said no.

## Standing rules (off by default, but one)

`[approvals].policy` lists rules you switch on. One ships on: `skip_exhausted_rounds_triaged`
(next section). None of them does anything until you open the standing window: choose
`Approve <id> + standing window (24h)` when you answer a request of a routine command in chat. The
window ends `standing_window_s` after that choice (the choice sets it to 24 hours). The option
itself says what every agent may then do without asking you, and the way out:
`ddflow config --set approvals.policy '[]'` at your terminal, with `--local` when this machine's own
settings hold the list. When the environment holds it, no settings command beats it: set
`DDFLOW_APPROVALS_POLICY='[]'` there, and do not just remove it, which uncovers the list the choice
wrote. (`approvals revoke` works only until the approval is used.) Automatic approvals never open or
extend it, and `doctor`, `approvals log` and the brief say when an open window ends and how many
approvals it gave.
Each rule is capped (`policy_max_uses` per item and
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
`review_delta_triaged` is the rule for one more review: see
[its section](#one-more-delta-review-off-by-default).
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
`doctor`. It works inside the same standing window as the other rules. The window choice is not offered on a pins request itself: make it on a request of another routine command. Keep at least one of those (such as `complete.force`) in `standing_verbs`: with only `pins.regenerate` there, no request ever offers the choice, so the window cannot be opened.

**While you are away.** An [away window](away.md) arms a few of these rules from a start to an end you
choose, up to 72 hours or night after night, with one answer in chat. It needs no request of a routine
command to answer first, and it does not change `policy`.

## The round-cap review skip (on by default)

`skip_exhausted_rounds_triaged` (decision D-skip-at-round-cap-default) lets an agent skip a FAILED
review gate without asking you, only when ddflow verifies every condition from its own records:

- the gate's review rounds used equal `[review].max_rounds` (a positive cap; a round past the cap
  was your extension and stays yours to settle);
- the newest failure on record is a review round that numbered its findings (a hand-recorded
  failure after it stays yours), every failed round's findings can be read back, and no
  finding of any round is left untriaged;
- every confirmed finding is fixed or filed. Fixed: a later delta round did not raise it again,
  or a clause of its triage probe opens with `fixed in <sha>` (any word before it, such as
  `not yet`, makes it prose, never a claim) and the probe names a test node, the commit is new on the item (its base does not have it), the test is a
  collectable definition (not a comment, a string, a nested helper or a shadowed one) at the head the item's
  `policy_test_gate` (default `unit_tests`) last passed at, and that head contains the commit.
  Filed: the probe names a live bug or task (a finished task or a closed bug tracks nothing);
- no confirmed finding of a severity in `policy_unfixed_severities` (default high and critical) is
  left unfixed: filing is not enough for those (a finding counts at the worst severity any round
  gave it);
- the skip is a plain skip (recorded `skipped`, never a hand-recorded pass or unavailable) and gives
  a reason.

Any condition that fails leaves the request for you. It works only inside a standing window you opened, at most
`policy_max_uses` times per item and gate, is recorded as `policy:skip_exhausted_rounds_triaged`, and
notifies you in `approvals log` and `doctor`.

Every automatic review skip, by this rule, `skip_after_unavailable` or the retry threshold, files
the findings it left open: one bug per confirmed finding nobody fixed or filed (tagged
`review-finding:<digest>`), one task per group of untriaged findings (tagged
`review-untriaged:<key>`), each linked to the gate's `gskip-...` re-run task and never filed twice.
Your own skip files nothing.

So an agent cannot reach the cap sooner, an agent's config edit that lowers `[review].max_rounds`
(0 is unlimited, the highest budget) or changes any `[approvals]` setting needs your approval;
raising the cap and the tightening directions (`accept_harness = false`, `forbid_chat_for_t3 = true`)
stay free. A project or machine layer that already sets `policy` keeps exactly its own list (lists
replace, see above): add `skip_exhausted_rounds_triaged` to it to opt in, or set `policy = []` to
turn every rule off.

## One more delta review (off by default)

When a gate's `[review].max_rounds` are used up, every further round asks you (`review.force`), also
one that would only look at the fix of the last finding. `review_delta_triaged` lets an agent run that
one round without you: `ddflow review <id> --gate <gate> --delta --force --reason "..."`. It grants a
review, never a pass: the reviewer's verdict is what the gate records. The rule is consulted only when
that command runs without `--approval`: `--approval request` always asks you, so an agent runs it plain
first and adds `--approval request` only when that is refused. ddflow checks every condition
itself, and the agent's reason and the text of its triage probes count for nothing:

- the gate's review rounds are used up;
- every finding of every earlier round has a verdict, and no failure recorded by hand is unanswered;
- for every confirmed finding, a delta round already cleared it or a commit of the item, made after the
  last round that raised it, changed the file it cites, to other content than that round saw. Not a
  merge, not an uncommitted edit;
- the round is a delta from the gate's last review, which covered its whole diff. Never the first
  round, a full one, a combined one, or one with `--base`, `--commit`, `--branch` or `--chunk`;
- every reviewer that may answer is of another model family than the author.

It works only inside a window you opened, at most `policy_review_delta_rounds` times per item and gate
(default 1, 0 for never) and never more than `policy_max_uses`. A round no reviewer replied to counts
too. Each use is recorded as `policy:review_delta_triaged` and notifies you in `approvals log` and
`doctor`. Otherwise you are asked as before, and the refusal says which condition did not hold.

Two limits to know before you switch it on:

- **"Fixed" means the file changed, not that the defect is gone.** ddflow cannot tell whether a commit
  fixes a finding, so any change by the item to the cited file counts. The granted review judges it.
- **Who the author is rests on a declaration.** The author's family is `[agent].family`, or without it
  the model the agent named at `session start`. An agent that names a wrong model could make a reviewer
  of its own family look like another's. Set `[agent].family` to take the agent's word out of it.

Switch it on with two settings: add `review_delta_triaged` to `policy` and `review.force` to
`standing_verbs` (each list replaces the one above it, so name everything you want). An agent's edit
of either, or of the cap, needs your approval. The window choice says what the rule allows once both
are set; making the choice does not switch the rule on.

## Limits, stated plainly

- **Same user, same host.** The event log is a file the agent's user can write. On one uid an agent
  can forge a terminal answer: it reaches L1 and no higher. ddflow refuses what needs more (T3,
  anything above L1), refuses answers with no recorded source, and never lets a later or duplicate
  event reopen a spent approval. The same-uid L1 forgery is visible, not impossible.
- **Chat approvals (L3) are forgeable** by an agent that holds the connector or `gh` token, and L2
  transcripts are writable by the agent's own user. They suit a solo operator who accepts that.
- **T3 is rated L1 on a single-uid host** until a signer is pinned outside the repository; doctor
  says "no approval signer pinned". Signing is deferred; no key work is done in this phase.
- **Who is a person.** A call is an agent's when it carries a marker (`--agent`, `DDFLOW_AGENT`,
  `CLAUDECODE`), comes over MCP, gives `--approval`, or runs below a process whose environment has
  `DDFLOW_AGENT` or `CLAUDECODE` (so `env -i` or `unset` does not make an agent a person). The limit:
  this reads `/proc` (no check without it), a process detached from the agent's tree is not seen,
  and a harness that sets neither variable is not seen. A terminal whose own parents carry a marker
  (a `tmux` server an agent started, say) is refused too: the refusal names the variable and the
  pid. `[agent].require_operator_token` closes what is left.
- **An agent that relays "the operator agreed" is not an approval.** Only a recorded answer is.
- Nothing here leaves the machine: no approval is sent to a service unless you configure a sink.

## Where to look

`ddflow approvals --help`, `ddflow prompts show approvals` (the route text agents read; edit a copy in
`.ddflow/prompts/approvals.md`), `[approvals]` in `ddflow config --explain`, and the adversarial tests
in `tests/test_approvals_e2e.py` and `tests/test_approvals_adversarial.py`.
