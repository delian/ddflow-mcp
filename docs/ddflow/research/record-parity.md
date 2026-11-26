# Record parity matrix (RP-record-parity-audit)

Rule r-record-parity: every record kind has the same capabilities through the one RecordKind engine. This note is the measured state; `ddflow/surfaces/record_parity.py` regenerates the table (`record_parity.render()`) and `tests/test_record_parity.py` fails on any unexempted gap or stale exemption.

Legend: yes = present in code today, `-` = gap, declined = the descriptor declines the verb with a reason. `correct` and `agent_permission` (the D-correction-permissions-2 route) are present exactly when `ddflow correct` (merged, REC-correct-surface) takes the kind (`core.handlers.record_update.CORRECTABLE`: event kinds, task, phase); the data kinds are not correctable yet (RP-gap-correct-data-kinds).

Capabilities, in column order: create, edit, append, filter, revise, supersede, correct, merge, split, delete, restore, history, search, recall, export (RAG), change_feed, context, mcp, agent_permission.

| kind | create | edit | append | filter | revise | supersede | correct | merge | split | delete | restore | history | search | recall | export | change_feed | context | mcp | agent_permission |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| rule | yes | yes | - | yes | yes | declined | - | declined | declined | yes | declined | declined | yes | - | - | - | - | yes | - |
| assumption | yes | yes | - | yes | yes | - | - | - | - | yes | - | yes | yes | yes | - | - | - | yes | - |
| attention | yes | yes | - | yes | yes | - | - | - | - | yes | - | yes | yes | yes | - | - | - | yes | - |
| attestation | yes | yes | - | yes | yes | - | - | - | - | yes | - | yes | yes | yes | - | - | - | yes | - |
| commlog | yes | yes | - | yes | yes | - | - | - | - | yes | - | yes | yes | yes | - | - | - | yes | - |
| constellation_member | yes | yes | - | yes | yes | - | - | - | - | yes | - | yes | yes | yes | - | - | - | yes | - |
| contract | yes | yes | - | yes | yes | - | - | - | - | yes | - | yes | yes | yes | - | - | - | yes | - |
| daemon | yes | yes | - | yes | declined | - | - | declined | declined | yes | - | yes | yes | yes | yes | yes | - | yes | - |
| evalfixture | yes | yes | - | yes | yes | - | - | - | - | yes | - | yes | yes | yes | - | - | - | yes | - |
| fitness | yes | yes | - | yes | yes | - | - | - | - | yes | - | yes | yes | yes | - | - | - | yes | - |
| proposal | yes | yes | - | yes | yes | - | - | - | - | declined | - | - | yes | yes | - | - | - | yes | - |
| requirement | yes | yes | - | yes | yes | - | - | - | - | yes | - | yes | yes | yes | - | - | - | yes | - |
| risk | yes | yes | - | yes | yes | - | - | - | - | yes | - | yes | yes | yes | - | - | - | yes | - |
| stakeholder | yes | yes | - | yes | yes | - | - | - | - | yes | - | yes | yes | yes | - | - | - | yes | - |
| vendor | yes | yes | - | yes | yes | - | - | - | - | yes | - | yes | yes | yes | - | - | - | yes | - |
| safeguard | yes | yes | - | yes | yes | - | - | - | - | yes | - | yes | yes | yes | - | - | - | yes | - |
| task | yes | yes | yes | yes | yes | - | yes | yes | yes | yes | - | - | yes | yes | - | - | - | yes | yes |
| phase | yes | yes | yes | yes | yes | - | yes | - | - | yes | - | - | yes | yes | - | - | - | yes | yes |
| bug | yes | - | - | yes | yes | - | yes | yes | - | yes | yes | - | yes | yes | - | - | - | yes | yes |
| decision | yes | - | - | yes | - | yes | yes | - | - | - | - | - | yes | yes | - | - | - | yes | yes |
| lesson | yes | - | - | yes | - | - | yes | - | - | - | - | - | yes | yes | - | - | - | yes | yes |
| memory | yes | - | - | yes | - | - | yes | - | - | yes | - | - | - | yes | - | - | - | yes | yes |
| research | yes | - | - | - | - | - | yes | - | - | - | - | - | yes | yes | - | - | - | yes | yes |
| session | yes | - | - | yes | - | - | yes | - | - | - | - | - | yes | yes | - | - | - | yes | yes |
| gate | - | - | - | yes | - | - | - | - | - | - | - | - | - | - | - | - | - | yes | - |
| job | yes | - | - | yes | - | - | - | - | - | yes | - | - | yes | - | - | - | - | yes | - |
| template | - | - | - | yes | - | - | - | - | - | - | - | - | - | - | - | - | - | - | - |
| lens | - | - | - | - | - | - | - | - | - | - | - | - | - | - | - | - | - | - | - |
| role | - | - | - | - | - | - | - | - | - | - | - | - | - | - | - | - | - | - | - |
| pack | - | - | - | - | - | - | - | - | - | - | - | - | - | - | - | - | - | - | - |
| doctype | - | - | - | - | - | - | - | - | - | - | - | - | - | - | - | - | - | - | - |
| schedule | - | - | - | - | - | - | - | - | - | - | - | - | yes | - | - | - | - | - | - |
| trigger | - | - | - | - | - | - | - | - | - | - | - | - | - | - | - | - | - | - | - |
| skill | - | - | - | - | - | - | - | - | - | - | - | - | yes | - | - | - | - | - | - |
| agent | - | - | - | - | - | - | - | - | - | - | - | - | yes | - | - | - | - | - | - |
| claim | - | - | - | - | - | - | - | - | - | - | - | - | - | - | - | - | - | - | - |

## Reading

- The shipped data RecordKinds share almost one gap set (rule, proposal and daemon differ, below), so each common gap is one engine task, not one per kind: the generic `record` surface offers only list show add edit remove search revise history (merge, split, supersede, restore exist in `api/record_lifecycle.py` but are not offered: RP-gap-surface-lifecycle-verbs); no append verb (RP-gap-append-verb). Daemon is the first kind to declare an ExportSpec and FeedSpec; the other kinds leave those to B-rc-rag-export and B-rc-changes, and no kind declares `applies` (B-rc-context, all open). Proposal also lacks history (RP-gap-proposal-history); `ddflow correct` does not take the data kinds (RP-gap-correct-data-kinds); rule keeps its own surface (B-rules-onto-record-surface).
- Kinds that are not RecordKinds yet (task, phase, bug, decision, lesson, memory, research, session, gate, job, template, lens, role, pack and the stored definition kinds doctype, schedule, trigger, skill, agent, claim) each have a hand-written subset. Their gap is one task each, RP-engine-<kind>: declare the kind and the capabilities follow from the engine. Template, lens, role and pack are config or prompt concepts today, with at most a list command.
- The agent permission route is the approval flow of `ddflow correct`. The `ddflow export` documents (BUGS.md, DECISIONS.md ...) are rendered views, not RAG chunks, so they do not count as export.
- Search reaches memory by recall only (not `ddflow search`), and job, schedule, skill and agent by search only (no recall).
