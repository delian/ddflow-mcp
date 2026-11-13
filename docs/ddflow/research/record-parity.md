# Record parity matrix (RP-record-parity-audit)

Rule r-record-parity: every record kind has the same capabilities through the one RecordKind engine. This note is the measured state; `ddflow/surfaces/record_parity.py` regenerates the table (`record_parity.render()`) and `tests/test_record_parity.py` fails on any unexempted gap or stale exemption.

Legend: yes = present in code today, `-` = gap, declined = the descriptor declines the verb with a reason, pending = `correct` and `agent_permission` (the D-correction-permissions-2 route) both arrive with `ddflow correct` (REC-correct-surface, not merged yet): reported, never failed in either state, so that lane does not have to touch this list. If that task is abandoned, remove PENDING in record_parity.py and the two become ordinary gaps.

Capabilities, in column order: create, edit, append, filter, revise, supersede, correct, merge, split, delete, restore, history, search, recall, export (RAG), change_feed, context, mcp, agent_permission.

| kind | create | edit | append | filter | revise | supersede | correct | merge | split | delete | restore | history | search | recall | export | change_feed | context | mcp | agent_permission |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| rule | yes | yes | - | yes | yes | declined | pending | declined | declined | yes | declined | declined | yes | - | - | - | - | yes | pending |
| assumption | yes | yes | - | yes | yes | - | pending | - | - | yes | - | yes | yes | yes | - | - | - | yes | pending |
| attention | yes | yes | - | yes | yes | - | pending | - | - | yes | - | yes | yes | yes | - | - | - | yes | pending |
| attestation | yes | yes | - | yes | yes | - | pending | - | - | yes | - | yes | yes | yes | - | - | - | yes | pending |
| commlog | yes | yes | - | yes | yes | - | pending | - | - | yes | - | yes | yes | yes | - | - | - | yes | pending |
| contract | yes | yes | - | yes | yes | - | pending | - | - | yes | - | yes | yes | yes | - | - | - | yes | pending |
| evalfixture | yes | yes | - | yes | yes | - | pending | - | - | yes | - | yes | yes | yes | - | - | - | yes | pending |
| fitness | yes | yes | - | yes | yes | - | pending | - | - | yes | - | yes | yes | yes | - | - | - | yes | pending |
| proposal | yes | yes | - | yes | yes | - | pending | - | - | declined | - | - | yes | yes | - | - | - | yes | pending |
| requirement | yes | yes | - | yes | yes | - | pending | - | - | yes | - | yes | yes | yes | - | - | - | yes | pending |
| risk | yes | yes | - | yes | yes | - | pending | - | - | yes | - | yes | yes | yes | - | - | - | yes | pending |
| stakeholder | yes | yes | - | yes | yes | - | pending | - | - | yes | - | yes | yes | yes | - | - | - | yes | pending |
| vendor | yes | yes | - | yes | yes | - | pending | - | - | yes | - | yes | yes | yes | - | - | - | yes | pending |
| task | yes | yes | yes | yes | yes | - | pending | yes | yes | yes | - | - | yes | yes | - | - | - | yes | pending |
| phase | yes | yes | yes | yes | yes | - | pending | - | - | yes | - | - | yes | yes | - | - | - | yes | pending |
| bug | yes | - | - | yes | yes | - | pending | yes | - | yes | yes | - | yes | yes | - | - | - | yes | pending |
| decision | yes | - | - | yes | - | yes | pending | - | - | - | - | - | yes | yes | - | - | - | yes | pending |
| lesson | yes | - | - | yes | - | - | pending | - | - | - | - | - | yes | yes | - | - | - | yes | pending |
| memory | yes | - | - | yes | - | - | pending | - | - | yes | - | - | - | yes | - | - | - | yes | pending |
| research | yes | - | - | - | - | - | pending | - | - | - | - | - | yes | yes | - | - | - | yes | pending |
| session | yes | - | - | yes | - | - | pending | - | - | - | - | - | yes | yes | - | - | - | yes | pending |
| gate | - | - | - | yes | - | - | pending | - | - | - | - | - | - | - | - | - | - | yes | pending |
| job | yes | - | - | yes | - | - | pending | - | - | yes | - | - | yes | - | - | - | - | yes | pending |
| template | - | - | - | yes | - | - | pending | - | - | - | - | - | - | - | - | - | - | - | pending |
| lens | - | - | - | - | - | - | pending | - | - | - | - | - | - | - | - | - | - | - | pending |
| role | - | - | - | - | - | - | pending | - | - | - | - | - | - | - | - | - | - | - | pending |
| pack | - | - | - | - | - | - | pending | - | - | - | - | - | - | - | - | - | - | - | pending |
| doctype | - | - | - | - | - | - | pending | - | - | - | - | - | - | - | - | - | - | - | pending |
| schedule | - | - | - | - | - | - | pending | - | - | - | - | - | yes | - | - | - | - | - | pending |
| trigger | - | - | - | - | - | - | pending | - | - | - | - | - | - | - | - | - | - | - | pending |
| skill | - | - | - | - | - | - | pending | - | - | - | - | - | yes | - | - | - | - | - | pending |
| agent | - | - | - | - | - | - | pending | - | - | - | - | - | yes | - | - | - | - | - | pending |
| claim | - | - | - | - | - | - | pending | - | - | - | - | - | - | - | - | - | - | - | pending |

## Reading

- The 13 declared RecordKinds (rule, assumption ... vendor) share almost one gap set (rule and proposal differ, below), so each common gap is one engine task, not 13: the generic `record` surface offers only list show add edit remove search revise history (merge, split, supersede, restore exist in `api/record_lifecycle.py` but are not offered: RP-gap-surface-lifecycle-verbs); no append verb (RP-gap-append-verb); no ExportSpec, FeedSpec or `applies` is declared by any kind (B-rc-rag-export, B-rc-changes, B-rc-context, all open). Proposal also lacks history (RP-gap-proposal-history); rule keeps its own surface (B-rules-onto-record-surface).
- Kinds that are not RecordKinds yet (task, phase, bug, decision, lesson, memory, research, session, gate, job, template, lens, role, pack and the stored definition kinds doctype, schedule, trigger, skill, agent, claim) each have a hand-written subset. Their gap is one task each, RP-engine-<kind>: declare the kind and the capabilities follow from the engine. Template, lens, role and pack are config or prompt concepts today, with at most a list command.
- The agent permission route is measured as present exactly when `ddflow correct` exists. The `ddflow export` documents (BUGS.md, DECISIONS.md ...) are rendered views, not RAG chunks, so they do not count as export.
- Search reaches memory by recall only (not `ddflow search`), and job, schedule, skill and agent by search only (no recall).
