# Re-review of 40 merged items whose passed review had lost findings

Between 2026-10-18 and 2026-11-05 a review round passed although one of its reviewers, who had read only
a part of the change, had findings: they were neither counted nor recorded
(B-review-passes-over-partial-peer-findings). The code was corrected in 467b06f2be. The operator chose to
review all 40 items again (Q356a1c187b, Q0c12c7523d). No gate record of these items was changed.

## How

Each landed change was sent whole to two readers on 2027-01-01: kimi-k3.1-pro as critic and kimi-k3 as
rubber duck. Every finding was then judged against main 2184a574be, by a probe in a throwaway clone or by
reading the code. From item 21 on, the readers were asked to leave out points of the architecture
checklist, which guard tests check.

## Result

678 requests, 339 to each reader, and one trial. 114 findings; 32 hold, in 15 bugs.

| items | findings | hold | bugs |
|---|---|---|---|
| 1-10 | 70 | 16 | 7 |
| 11-20 | 8 | 1 | 1 |
| 21-30 | 14 | 5 | 2 |
| 31-40 | 22 | 10 | 5 |

Of the HIGH findings one holds: the doc check lets a merge through that names a removed function
(B-doc-check-on-merge-misses-removed-name, filed as low). The one bug filed as medium is
B-hooks-install-deletes-own-lines-of-old-hook; the others are low.

Bugs from items 1-10: B-archifaces-misses-six-forms, B-chore-record-reads-the-tree-again,
B-grok-delta-says-nothing-persists, B-mcp-server-edge-cases, B-reclaim-returns-the-old-note,
B-append-hooks-changed-while-read, B-size-baseline-short-line-crashes.

## Items

"Requests" are the pieces a change was sent in, by reader.

| # | item | kimi-k3.1-pro | kimi-k3 | findings | bugs of items 11-40 |
|---|---|---|---|---|---|
| 1 | ADP-census-v2 | 18 | 18 | 12 | listed above |
| 2 | DX-chore-completed-event | 3 | 3 | 4 | listed above |
| 3 | DX-grok-hook-descriptor | 4 | 4 | 1 | listed above |
| 4 | DX-lease-yield-doctor-status | 1 | 1 | 3 | listed above |
| 5 | DX-review-round-count | 6 | 6 | 0 |  |
| 6 | DX-split-leases-package | 37 | 37 | 20 | listed above |
| 7 | PS-restamp-own | 2 | 2 | 4 | listed above |
| 8 | RF-mcp-split | 48 | 48 | 19 | listed above |
| 9 | SW-pull | 13 | 13 | 3 | listed above |
| 10 | SZ-ratchet | 4 | 4 | 4 | listed above |
| 11 | SZ-split-lifecycle-complete | 20 | 20 | 2 | B-complete-progress-counted-before-umbrella |
| 12 | dx-deferred-imports-reroute | 4 | 4 | 1 |  |
| 13 | fix-B-complete-requires-model-even-when-recorded | 3 | 3 | 1 |  |
| 14 | fix-B-critic-refutation-pass-needs-tree-after-merge | 3 | 3 | 1 |  |
| 15 | fix-B-registry-none-item-reads-as-missing | 1 | 1 | 0 |  |
| 16 | fix-B153d9ac8ae | 2 | 2 | 0 |  |
| 17 | fix-B21ec47765c | 1 | 1 | 0 |  |
| 18 | fix-B2822f97531 | 1 | 1 | 0 |  |
| 19 | fix-B2fc7f7fbba | 2 | 2 | 2 |  |
| 20 | fix-B386e298783 | 1 | 1 | 1 |  |
| 21 | fix-B430dae3a68 | 4 | 4 | 4 |  |
| 22 | fix-B46339c052b | 2 | 2 | 2 |  |
| 23 | fix-B4b1150d89a | 2 | 2 | 0 |  |
| 24 | fix-B4b6bbf2400 | 1 | 1 | 1 |  |
| 25 | fix-B4d97c00907 | 2 | 2 | 1 |  |
| 26 | fix-B4ff804becc | 2 | 2 | 1 |  |
| 27 | fix-B6bcc6ab8f0 | 1 | 1 | 0 |  |
| 28 | fix-Bad4752f936 | 1 | 1 | 1 | B-mcp-heartbeat-other-name-in-own-tree |
| 29 | fix-Bb141cbd8d8 | 1 | 1 | 0 |  |
| 30 | fix-Bbaff1ffa9a | 2 | 2 | 4 | B-dead-knob-check-mixes-up-short-names |
| 31 | fix-Bbbc9b5d341 | 1 | 1 | 1 |  |
| 32 | fix-Bbd67278144 | 66 | 66 | 1 |  |
| 33 | fix-Bce3d42a4ab | 1 | 1 | 1 |  |
| 34 | fix-Bci-ruff-check-ci-lint-28f149cf83-efc1714 | 1 | 1 | 0 |  |
| 35 | fix-Bci-ruff-format-check-ci-lint-71de8acaec-1e9ea40 | 1 | 1 | 0 |  |
| 36 | fix-Bdcd7fb0810 | 1 | 1 | 0 |  |
| 37 | fix-Bf03dc5a256 | 9 | 9 | 3 | B-waves-stamp-race-loses-the-report |
| 38 | fix-Bf0a1039f9f | 2 | 2 | 0 |  |
| 39 | fix-Bfc43dae5b9 | 3 | 3 | 0 |  |
| 40 | refactor-enforce-package | 62 | 62 | 16 | B-hooks-install-deletes-own-lines-of-old-hook, B-doc-check-on-merge-misses-removed-name, B-precommit-config-reader-four-forms, B-commit-checks-three-edge-cases |

## The findings that were lost

An earlier audit read the lost findings themselves, without a new review. All rated HIGH were judged
(R16979b0b35, R62b34c9a34), except 198 that cite the architecture checklist; a sample of those held
nothing. It filed 9 bugs.

## Not checked

- 510 lost findings rated MEDIUM or LOW were not read.
- Two claims of the new reviews were not tested and count as not holding: a wrong hint on Windows paths
  (item 40), and imported tasks without a title (item 32).
