# Kilo and opencode: where they differ for ddflow (OC-kilo-diff-check, 2026-12-16)

Kilo is a fork of opencode and ddflow launches both with one lane extension (transport
`opencode-process`). A trial of one therefore says something about the other only where the two
agree. This note says where the list of differences lives and how to read it. The list itself is
data, not this page:

- `ddflow/templates/harness_family_differences.toml`: one `[[difference]]` row per difference,
  with what each member has, a verdict and why.
- `ddflow/services/harness_family.py`: derives the descriptor differences from the shipped
  descriptors (`differences`) and compares them with the file (`problems`).
- `tests/test_harness_family_differences.py`: fails when the descriptors differ somewhere the file
  does not list, when a listed difference is gone, and when a listed value is no longer the
  descriptor's. Each row that is not a descriptor value has a test of its own there.

No harness is named in the comparison. The families are read from the lane-extension registry, so
a third harness registered with the same transport is compared with the others from that day, and
its unlisted differences fail the test.

## Reading a row

| key | meaning |
|---|---|
| `kind` | `descriptor`: a value of `ddflow/harnesses/<id>.toml` (`field` is `section.key`, or the section's name when only some members give that section). `behaviour`: something ddflow's own code or stores do for one member and not the other. |
| `values` | what each member has today; for a descriptor row exactly what the comparison derives |
| `verdict` | `intended`: the products differ and ddflow handles each. `gap`: ddflow does less for one member; `owner` is the item that closes it. `unverified`: the value of one member was not read; `probe` says what settles it. |

Two values that differ only by the member's own name (`.kilo/skills` and `.opencode/skills`,
`KILO_DB` and `OPENCODE_DB`) are one convention and not a difference. `.kilo/plugin/` and
`.opencode/plugins/` are not the same convention and are a row.

## What the list said when it was written

Kilo 7.8.40 and opencode 2.4.1, descriptors as shipped on 2026-12-16.

Gaps, each with a filed item:

- An opencode lane cannot be resumed in its session and gets no effort setting: the descriptor
  names neither flag (`OC-descriptor-resume-effort-flags`).
- A person's answer in the harness's own question tool is attested from Kilo's store only
  (`OC-question-answer-store`). A lane may not use that tool, so this concerns a session a person
  runs.
- The local token and cost meter reads Kilo's store only (`OC-usage-meter-store`). A lane's usage
  comes from its run stream.

Unverified, and settled only by a run against a model (`OC-supervised-trials`): the shape of
opencode 2.x's `run --format json` stream (the rules were read on Kilo), whether its plugin fires
the pre-tool event and blocks on a throw, the MCP client name it sends, whether it re-reads the
tool list after a change, and which of its tools wait or schedule.

Unverified, and settled without a model: the variables that move opencode's files, opencode's
`acp` flags and worktree place, Kilo's native subagent behaviour, and Kilo's own updater policy.

Intended: the directory and file names each product uses, the absence of `--dir` in opencode 2.x,
and the background server only opencode 2.x has (`--standalone` and its end-of-lane command, see
`opencode-install-probe.md`).

Self-update: the operator decided on 2026-12-16 (Q1dca95bf9f) that ddflow detects and does not
pin. A lane's private config carries no `autoupdate` key for either member; the report of a
version other than the one the facts were read on is `OC-fact-version-drift-note`.

## When the test fails

- "unlisted difference": a descriptor changed. Add a row with a verdict; for a gap file the item
  first and name it as `owner`.
- "is gone": the two members now agree. Remove the row.
- "is listed as": the value moved. Update `values` and check the verdict still holds.
