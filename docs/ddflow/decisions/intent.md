# Durable intent: the operator's eleven answers (INT-decide)

Decision records: `D-intent-Q1` .. `D-intent-Q11`, each recorded `--by operator`
with the answered question behind it. Phase: `P-intent`.

The questions come from the intent research (notes R509fb64424, Rafbd344f82,
R8c56189679; section 5.11 of the research report, which is kept in the
git-ignored local layer and is not part of this repository). The operator
answered all eleven on 2026-12-16 through ddflow questions. Every answer below
is quoted from the question record, not paraphrased.

## The answers

| # | Question id | The operator's answer (verbatim) | Against the recommendation |
| --- | --- | --- | --- |
| Q1 | Q6c20ac41b1 | "Agent may change everything, including why and outcome, with evidence" | DIFFERS |
| Q2 | Q9392138af8 | "Require a recorded verdict before the research gate passes" | as recommended |
| Q3 | Qaa813fa202 | "No: only a recorded verdict counts" | as recommended |
| Q4 | Qa696512c53 | "Thin goal record now; key results and the rest stay in P-goals" | as recommended |
| Q5 | Q5fcaebc706 | "Turn both on; I write the Vision, an agent drafts it for my approval" | as recommended |
| Q6 | Q1caf417c01 | "Allowed as documentation; agents may quote the relevant slice" | as recommended |
| Q7 | Q6a959973e1 | "Raise the ceiling for dedicated parameters" | DIFFERS |
| Q8 | Qd46d45759d | "Tasks: why, outcome, acceptance. Phases: outcome. Fix tasks take the bug as their why; gate-skip follow-ups exempt" | as recommended |
| Q9 | Q2d1496185a | "One pass over the whole queue now" | DIFFERS |
| Q10 | Q8cc1dfa55b | "Run it after the Kilo stress test, as one lane" | as recommended |
| Q11 | Q2267c95dec | "First wave now in one lane slot beside the hybrid work; the rest after the stress test" | as recommended |

## What each answer means

**Q1, who may change what at claim.** An agent that claims an item and finds its
intent out of date may record any verdict (valid, corrected, extended, split,
obsolete) and may edit every intent field, why and outcome included. Every such
change carries recorded evidence. The recommendation was narrower: a change of
why or outcome, and obsolete, would have been proposals for the operator. That
proposal path is dropped from INT-verdict and INT-claim-settle. The change is
still an event, so the history and the cross-family review show it.

**Q2, strength when stale.** This project: `[intent].on_stale = require`. The
shipped default stays `note`.

**Q3, does an edit count as a review.** This project:
`[freshness].edit_is_review = false`. Old `fresh:` tags stay valid. The shipped
default stays true.

**Q4, goals now or later.** B-goal-model becomes a thin slice: a `goal` data
kind descriptor on the record family, no new tool, no evaluators. INT-direction
takes the direction line. Key results, evaluators, principles, proposals and
discovery stay in P-goals.

**Q5, generated ROADMAP and STATUS.** Both are turned on for this repository.
The Vision section is the operator's text: an agent may draft it, and it is
published only with his approval.

**Q6, the generated module map.** A map generated from the code into
ARCHITECTURE.md (MT-arch-map) is documentation and is allowed, and an agent's
context slice may quote the part that bears on its item. This amends "keep no
repo map" (D-memory-types-answers-2026-11-25, D-gap-answers): that rule now
covers a hand-kept or stored map only.

**Q7, the session-start ceiling.** The intent features may add dedicated MCP
parameters, and the ceiling of D-start-cost-ceiling-33800-2026-11-24 is to be
raised. The new number is not decided by this answer. See "Open after these
answers".

**Q8, required fields.** This project: `[intent].require` lists why, outcome
and acceptance for a new task and outcome for a new phase. A fix task takes its
bug as its why. A gate-skip follow-up is exempt. The shipped default stays
empty.

**Q9, backfill.** INT-backfill becomes one pass over every open task and phase,
not a lazy backfill at phase start and claim. The pass is bounded and resumable
and produces proposals in per-phase batches. It can run only once INT-fields
and INT-verdict exist.

**Q10, the overdue roadmap review.** Not run now. It runs after the Kilo stress
test, in one lane.

**Q11, where P-intent sits.** Wave 0 runs now in one lane slot beside the
hybrid-agent work. Everything else in P-intent waits until the stress test has
run. The standing order of 2026-12-03 is unchanged for the other lane slots.

## Tasks amended

Each amendment is an appended paragraph; the original body is kept.

| Task | Answer | Amendment |
| --- | --- | --- |
| INT-verdict | Q1, Q7 | The claiming agent may record every verdict, obsolete included, and a change of why or outcome, with evidence; no proposal path. A dedicated verb and parameters are allowed once the ceiling is raised. |
| INT-claim-settle | Q1 | The "files a proposal, releases the lease" clause is dropped; an obsolete verdict with evidence lets the agent close the item through the normal route. |
| INT-fields | Q7, Q8 | Dedicated MCP parameters are allowed once the ceiling is raised; the required set for this project is recorded. |
| INT-docs | Q7 | "Session-start cost unchanged" becomes "within the ceiling the operator sets". |
| INT-backfill | Q9 | A whole-queue pass in per-phase batches, bounded and resumable. |
| INT-slice | Q6 | May quote the relevant slice of the generated module map, within the pack budget. |
| INT-origin | second research report, bug Bd2e0ceb292 | "`auto` prompts never count" is withdrawn: operator-typed prompts are recorded `auto=true`. A prompt counts by its origin class; needs fix-Bd2e0ceb292. |
| P-intent | Q7 | "No new always-listed MCP tool or parameter" is narrowed to "no new always-listed MCP tool". |

## Pending actions of INT-decide

| Action | State | Note |
| --- | --- | --- |
| A1 B-goal-model as the thin slice (Q4) | done | Body rewritten (the old one is in the item's history), priority 20, closes Be8f29c637a. |
| A2 B-goal-inject hand-over (Q4) | done | Parts (1) and (2) go to INT-direction; it keeps the ROADMAP Goals region and the doctor count. |
| A3 B-am-operator-qa hand-over | done | The item-to-prompt link goes to INT-origin; it keeps questions and answers. |
| A4 MT-docs-path-rot covers help templates | done | Scope extended. |
| A5 config for Q2, Q3, Q8 | left | The knobs do not exist until INT-claim-settle, INT-verdict and INT-fields land, and a config edit of this repository needs the operator's approval. |
| A6 select `export roadmap` and `export status` (Q5) | left | A config edit of this repository; needs the operator's approval. |
| A7 run the overdue roadmap review (Q10) | left | After the Kilo stress test, as one lane. |
| A8 order of P-intent (Q11) | done | Wave-0 tasks carry the tag `intent-wave0`; the others carry `after-stress-test`. |
| A9 re-scope of the long-idle goal and spec phases | left | For the full roadmap review. |

Wave 0 (may run now): INT-decide, INT-written-at, INT-origin, fix-Bc1a9604023,
RR-auto-trigger, RM-stale-task-sweep, MT-docs-path-rot.

## Open after these answers

**The ceiling number (Q7).** Measured on a fresh adopted project at
`[mcp].tools = all`, on main at 0b0e040e19: 33,796 of 33,800 tokens, so 4 are
free. A dedicated parameter costs 85 to 134 bytes of schema (21 to 34 tokens)
on each tool that lists it, and the intent fields would be listed on three
tools (task add, phase add, update). From draft schema text, not from final
code:

| What gets dedicated parameters | Estimated tokens |
| --- | --- |
| why, outcome, acceptance | about 217 |
| all seven intent fields | about 542 |
| a re-validation tool (id, verdict, reason, evidence, sha, checked) | about 221 |

The operator is asked for the number through question Qb92dd37b70 (filed
2026-12-16 on INT-fields; not answered when this document was written). The
options offered: 34,300 (why, outcome, acceptance and a re-validation tool;
recommended), 34,650 (all seven fields and the tool), 34,050 (the three fields
only). Until he names it the ceiling
stays 33,800, and no task may raise it or land a parameter that breaks the
budget test.

**How a backfill batch is approved (Q9).** A whole-queue pass over about 3,000
open tasks in about 175 open phases needs an approval shape that does not ask
thousands of single questions. The shape is the operator's choice and is asked
as question Q94ba46b47c (filed 2026-12-16 on INT-backfill; not answered when
this document was written). The options offered: one question per phase batch
with "apply all", "apply all except listed ids" or "reject" (recommended, and
the shape INT-backfill states as proposed); agents apply each batch after a
cross-family review and the operator gets a per-phase summary; a sample of a
few phases is approved and one approval covers the rest. INT-backfill does not
build the approval step before the answer.
