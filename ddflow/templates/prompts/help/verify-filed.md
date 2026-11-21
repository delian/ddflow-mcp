# Verifying what a report says was filed

A report is a claim (rule `r-never-trust-reports`): "I filed 15 tasks and a phase" is true
only if the state says so. `ddflow verify-filed` reads the state back (the same fold every
command uses) and answers each expected record `OK`, `MISSING` or `WRONG` (the field, what
was expected, what is there).

    ddflow verify-filed T1 T2 T3 --phase P1 --kind task --tag wave:1
    ddflow verify-filed --manifest docs/ddflow/verify-filed-manifest.toml

Exit 0 every record is OK, 1 some are MISSING or WRONG, 2 it could not run (an unreadable
log or manifest, an unknown manifest field), 3 refused (ids and `--manifest` together or
neither; more records than `[verify].filed_max_records`). A missing id is never OK, and a
record of another kind than expected (a bug id given as a task) is WRONG.

## The manifest (TOML or JSON)

    [defaults]            # fields every record inherits; a record's own field replaces it
    phase = "P-x"
    kind = "task"
    [[record]]
    id = "T1"
    needs = ["T0"]        # compared as a set; [verify].filed_needs_match = "superset" allows more
    tags = ["wave:1"]     # every listed tag must be present

Wave stamps and `no-deps` are derived, not hand-expected: run `ddflow waves --check` beside the
manifest (a hand-written wave tag in a manifest goes stale; the derivation does not).

Fields: `kind` (task, doc, research, job, phase, bug, lesson, decision, rule), `phase`,
`needs`, `tags`, `state`. JSON: an object with `defaults` and `records`, or a bare list.

## Agents and coordinators

An agent writes records in the foreground, one command per call, and ends with the output of
this check; an agent that stops "waiting on background work" has made no claim, and
`ddflow lanes` shows it as `no claim made` unless the live-run registry holds a live pid for
its item. A coordinator that dispatched filing runs the check before relaying "filed".

## Configure it (the same result four ways)

- Config file, any layer: `[verify] filed_needs_match = "superset"`, `filed_max_records`,
  `no_claim_phrases = ["background", ...]` (empty turns the lanes view off).
- CLI: `ddflow config verify.filed_max_records 200`.
- MCP: `ddflow_doctor` with `action=verify_filed` (`ids`, `manifest`, `kind`, `phase`, `tag`);
  `ddflow_configure` for the knobs.
- Prompt: "check that T1 to T5 exist under P1 with wave 1" -> `ddflow verify-filed T1 T2 T3 T4 T5
  --phase P1 --tag wave:1`; "stop flagging 'in progress' in lane summaries" -> edit
  `[verify] no_claim_phrases`.

Seam: the end-of-run report (`DX-agent-final-report-rounds`) and `ddflow complete` for filing
work do not yet quote this output; quote it by hand until that follow-up lands.
