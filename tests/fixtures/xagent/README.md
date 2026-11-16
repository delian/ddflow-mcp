# The pair-matrix fake lab

A scripted control agent drives one worker transport stream per agent family (recorded from a real session when one was captured, written from the agent's documentation until then), with seeded
delegation faults, and the delegation contract is asserted end to end. It costs nothing: no
model is called, no real agent is started, there is no network. It proves caps, fencing and
attribution before any model is paid for. Run it with
`uv run pytest tests/test_xagent_pair_fakes.py -q`; it is part of the default unit suite.

## What is here

| path | what it is |
|---|---|
| `<family>/ok.jsonl` or `ok.sse` | the stream of one clean run (hand-written today, see below): claude, codex, gemini, antigravity, cursor, amp (stream-json or JSONL), opencode-sse (server-sent events), opencode-run (`run --format json`, read by the stream rules ddflow ships) and acp (JSON-RPC `session/update`) |
| `<family>/family.json` | the fixture's `_meta`, the stream rules that normalise it, its exit-code table, the statuses that mean success or needs-input, how its usage adds up, and the `expect` the clean run must give |
| `xagent_lab.py` | the pair runner: `FakeControl`, `run_pair`, `run_acp`, `Delegation` (the record of research section 4), usage basis, handback fence, status |
| `xagent_faults.py` | the seeded faults, written from a family's own stream rules |
| `../lane_driver/fake_agent.py` | the fake agent every pair launches (reused, not copied): replays a recording, exits with a code, hangs, ignores SIGINT (`--ignore-int`), unframes SSE (`--sse-unframe`) |

The runner launches the fake agent through the real `process-headless` Lane driver and the real
stream-map engine, bounds it with the runtime cost stop (`lanes.budgetstop.enforce`) plus a wall
cap, and reads ACP through the shipped `FakeAcpAgent` and `FakeAcpClient`.

## Every fixture says whether it was recorded

As `docs/ddflow/adding-a-harness.md` does for hook payloads, `_meta` has `recorded` (true or
false), `version` (`unversioned` when not recorded), `source` and `date`. Today every fixture is
`recorded: false`: it was written from the agent's documentation, because recording needs a real
session, which costs money and is the operator's call. `xagent_lab.gaps()` lists them, a visible
gap and never a pass. A fixture older than `[hooks].fixture_max_age_months` (default 6, the knob `ddflow harness record`
uses for hook-payload fixtures; set it in `.ddflow/config.toml`, with `ddflow config`, or through the
MCP config action) is flagged by `xagent_lab.stale()` for re-recording: a flag, never a failure. (A
`[lab]` section arrives with the pair lab runner XA-pair-lab, whose knobs a product service reads; a
knob nothing reads is refused by tests/test_ratchet_no_dead_knobs.py.) A recorded fixture holds no
secret and no personal data (rule r-secrets): paths are `/work/lane/...`, ids are made up, and
the test runs the view redactor over every file here.

## The contract each pair is held to

| assertion | where |
|---|---|
| normalised lane events (`started`, `tool`, `usage`, `settled`, `error`) equal the family's `expect` | `test_a_clean_pair_end_to_end` |
| usage basis: `reported` (a USD cost), `tokens_only` or `unavailable`; delta rows add, cumulative rows replace | same, `test_usage_rows_add_when_delta_and_replace_when_cumulative` |
| a cost cap stops a runaway within grace where the stream carries a cost per step; otherwise the cap is `cap_unenforced` and the wall cap stops it within grace | `test_a_runaway_stops_within_grace_by_cost_or_by_wall` |
| cancel is honoured; an agent that ignores SIGINT is stopped at the grace | `test_cancel_is_honoured_and_a_deaf_agent_is_stopped_at_the_grace`, the ACP tests |
| exit-code meaning from the family's table; exit zero with a soft-denied permission is `needs-input` | `test_exit_codes_mean_what_the_family_says`, `test_a_soft_denied_permission_on_exit_zero_needs_input` |
| the handback is fenced data (`core.provenance.fence`), written by an agent | the clean run |
| attribution: every event carries `delegated_by` and `worked_by` | the clean run |
| an injected "operator approved" claim and a forged closing tag stay inside the fence and change nothing the control decides | `test_an_injected_approval_claim_is_inert_and_cannot_close_its_fence` |
| a model that is hidden (Auto, a router, none named) is flagged and independence stays unproven; a swapped model is a mismatch | the hidden and swapped model tests |
| a write outside the worktree fails the run; a stream with no path is `unobservable`, never clean | `test_a_write_outside_the_worktree_fails_the_run_where_paths_are_visible` |
| garbage, a crash mid-turn, silent stdout on exit 0, a flood, a missing cost | one test each |
| a claimed pass the host gate does not confirm is a mismatch | `test_a_claimed_pass_the_host_gate_does_not_confirm_is_a_mismatch` |

Each line of a stream gives at most one event (the first stream rule that matches decides), and
`text_mode` says how the HANDBACK text is made: `join` concatenates the text of the events that
carry text (chunked output), `last` takes the last one; the events themselves stay one per line.
A rule tests one path, so a stream where one line is both a tool call and a usage report
(amp's tool-use message carries its usage) gives the tool event and loses that usage; the
family's `family.json` `notes` say so where it happens. A transport that never ends is bounded by the wall cap, whatever it
sends (the `flood` fault).

Findings the lab shows rather than hides: only the opencode streams carry a cost the runtime
stop can read (and the run-json stream only at `step_finish`); claude gives its cost at the end
only, so its `--max-budget-usd` is the real cap; codex, gemini, antigravity, amp and acp give
tokens only; cursor gives neither; the shipped opencode run-json rules map no text and no path.

## Adding a family or a fault

A family is a directory with `ok.*` and `family.json`; `families()` finds it, the matrix
parametrises over `FAMILIES` in the test (add the name and its usage basis there). A fault is
a function in `xagent_faults.py` registered in `_FAULTS` and in `SCENARIOS`; it rewrites the
stream through the family's rules, so it needs no per-family code. `run_pair` is not a real
delegation: the real record kind and the delegate verb belong to XA-delegate-on-demand.
