# Record parity matrix (RP-record-parity-audit)

Rule r-record-parity: every record kind has the same capabilities through the one RecordKind engine. This note is the measured state; `ddflow/api/records/parity.py` regenerates the table (`parity.render()`) and `tests/test_record_parity.py` fails on any unexempted gap or stale exemption.

Legend: yes = present in code today, `-` = gap, declined = the descriptor declines the verb with a reason, pending = `ddflow correct` (REC-correct-surface, lane-rec-surface, not merged: treated as present once it lands, never failed either way).

Capabilities, in column order: create, edit, append, filter, revise, supersede, correct, merge, split, delete, restore, history, search, recall, export (RAG), change_feed, context, mcp.

| kind | create | edit | append | filter | revise | supersede | correct | merge | split | delete | restore | history | search | recall | export | change_feed | context | mcp |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| rule | yes | yes | - | yes | yes | declined | pending | declined | declined | yes | declined | declined | yes | - | - | - | - | yes |
| assumption | yes | yes | - | yes | yes | - | pending | - | - | yes | - | yes | yes | yes | - | - | - | yes |
| attention | yes | yes | - | yes | yes | - | pending | - | - | yes | - | yes | yes | yes | - | - | - | yes |
| attestation | yes | yes | - | yes | yes | - | pending | - | - | yes | - | yes | yes | yes | - | - | - | yes |
| commlog | yes | yes | - | yes | yes | - | pending | - | - | yes | - | yes | yes | yes | - | - | - | yes |
| contract | yes | yes | - | yes | yes | - | pending | - | - | yes | - | yes | yes | yes | - | - | - | yes |
| evalfixture | yes | yes | - | yes | yes | - | pending | - | - | yes | - | yes | yes | yes | - | - | - | yes |
| fitness | yes | yes | - | yes | yes | - | pending | - | - | yes | - | yes | yes | yes | - | - | - | yes |
| proposal | yes | yes | - | yes | yes | - | pending | - | - | declined | - | - | yes | yes | - | - | - | yes |
| requirement | yes | yes | - | yes | yes | - | pending | - | - | yes | - | yes | yes | yes | - | - | - | yes |
| risk | yes | yes | - | yes | yes | - | pending | - | - | yes | - | yes | yes | yes | - | - | - | yes |
| stakeholder | yes | yes | - | yes | yes | - | pending | - | - | yes | - | yes | yes | yes | - | - | - | yes |
| vendor | yes | yes | - | yes | yes | - | pending | - | - | yes | - | yes | yes | yes | - | - | - | yes |
| task | yes | yes | yes | yes | yes | - | pending | yes | yes | yes | - | - | yes | yes | - | - | - | yes |
| phase | yes | yes | yes | yes | yes | - | pending | - | - | yes | - | - | yes | yes | - | - | - | yes |
| bug | yes | - | - | yes | yes | - | pending | yes | - | yes | yes | - | yes | yes | - | - | - | yes |
| decision | yes | - | - | yes | - | yes | pending | - | - | - | - | - | yes | yes | - | - | - | yes |
| lesson | yes | - | - | yes | - | - | pending | - | - | - | - | - | yes | yes | - | - | - | yes |
| memory | yes | - | - | yes | - | - | pending | - | - | yes | - | - | - | yes | - | - | - | yes |
| research | yes | - | - | - | - | - | pending | - | - | - | - | - | yes | yes | - | - | - | yes |
| session | yes | - | - | yes | - | - | pending | - | - | - | - | - | yes | yes | - | - | - | yes |
| gate | - | - | - | yes | - | - | pending | - | - | - | - | - | - | - | - | - | - | yes |
| job | yes | - | - | yes | - | - | pending | - | - | yes | - | - | yes | - | - | - | - | yes |
| template | - | - | - | yes | - | - | pending | - | - | - | - | - | - | - | - | - | - | - |
| lens | - | - | - | - | - | - | pending | - | - | - | - | - | - | - | - | - | - | - |
| role | - | - | - | - | - | - | pending | - | - | - | - | - | - | - | - | - | - | - |
| pack | - | - | - | - | - | - | pending | - | - | - | - | - | - | - | - | - | - | - |
| doctype | - | - | - | - | - | - | pending | - | - | - | - | - | - | - | - | - | - | - |
| schedule | - | - | - | - | - | - | pending | - | - | - | - | - | yes | - | - | - | - | - |
| trigger | - | - | - | - | - | - | pending | - | - | - | - | - | - | - | - | - | - | - |
| skill | - | - | - | - | - | - | pending | - | - | - | - | - | yes | - | - | - | - | - |
| agent | - | - | - | - | - | - | pending | - | - | - | - | - | yes | - | - | - | - | - |
| claim | - | - | - | - | - | - | pending | - | - | - | - | - | - | - | - | - | - | - |

## Reading

- The 13 declared RecordKinds (rule, assumption ... vendor) share one gap set, so each gap is one engine task, not 13: the generic `record` surface offers only list show add edit remove search revise history (merge, split, supersede, restore exist in `api/record_lifecycle.py` but are not offered: RP-gap-surface-lifecycle-verbs); no append verb (RP-gap-append-verb); no ExportSpec, FeedSpec or `applies` is declared by any kind (B-rc-rag-export, B-rc-changes, B-rc-context, all open). Proposal also lacks history (RP-gap-proposal-history); rule keeps its own surface (B-rules-onto-record-surface).
- Kinds that are not RecordKinds yet (task, phase, bug, decision, lesson, memory, research, session, gate, job, template, lens, role, pack and the stored definition kinds doctype, schedule, trigger, skill, agent, claim) each have a hand-written subset. Their gap is one task each, RP-engine-<kind>: declare the kind and the capabilities follow from the engine. Template, lens, role and pack are config or prompt concepts today, with at most a list command.
- Not measured: the agent permission route (D-correction-permissions-2) is a property of the permission layer, not of the descriptor; it is covered by the correct tasks. The `ddflow export` documents (BUGS.md, DECISIONS.md ...) are rendered views, not RAG chunks, so they do not count as export.
- Search reaches memory by recall only (not `ddflow search`), and job, schedule, skill and agent by search only (no recall).
