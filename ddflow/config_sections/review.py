"""The `[review]` section: its dataclass, the values it accepts and its knob docs.

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, knob

#: The shipped generated-class exclusion (the `[review].exclude_globs` default):
#: generated and pinned content -- lockfiles, golden snapshots, transcripts. `review_exclude`
#: reads this same list to tell GENERATED content (a review of nothing is not silence) from a
#: project's own exclusion (a privacy pattern like `*.pem`), the class that never waives the
#: reviewer-independence rule (B-lockfile-only-item-cannot-complete).
GENERATED_EXCLUDE_DEFAULTS = ["tests/golden/**", "*transcript*.json", "uv.lock", "*.ambr"]

#: The shipped high-risk files (the `[review].risk_globs` default), by the operator's four words of
#: Q168f14431a: guards (what enforces, approves and gates belongs to them), hooks, leases, merge.
RISK_DEFAULTS = [
    "*guard*",
    "*enforce*",
    "*approv*",
    "**/enforce/**",
    "**/approvals/**",
    "**/gates/**",
    "*hook*",
    "**/hooks/**",
    "lease*",
    "*_lease*",
    "*merge*",
]


@declare("review")
@dataclass
class ReviewConfig:
    """The review-round budget (decision D-review-budget): a shipped default for every
    project, so a review loop is bounded without anyone writing a config line."""

    max_rounds: int = knob(
        2,
        doc='How many cross-family review rounds one gate (rubber_duck, critic) may have on one item, full and delta alike (default 2; 0 = unlimited; decision D-gate-economy 2 -- a delta after the cap was the way around it). The cap counts the gate\'s recorded rounds from the one fold every view uses (`gate status`, `review show` and `review triage` all report it) -- always the full and delta rounds that reached a reviewer. Later rounds each find fewer defects than the one before, so after the cap the way forward is `ddflow review triage` (refute each remaining finding with the run that shows it false, or confirm it with the test that now passes; always allowed), then recording the gate on that triage or asking the operator. A re-review of named chunks (--chunk) repeats part of a recorded round and is not counted. `--force --reason "..."` runs one more round and records why. Change it for the project (`ddflow config --set review.max_rounds 3`), for this machine (add --local), per run (DDFLOW_REVIEW_MAX_ROUNDS), or over MCP with `ddflow_configure` (the operator is told when an agent does).',
    )
    partial_min_share: float = knob(
        0.5,
        doc="The share of a round's chunks a PARTIAL review must have reviewed to charge a round of [review].max_rounds (default 0.5; 0 = every partial round is charged, as before). A round whose reviewers spent their tokens reasoning (TRUNCATED), ran out of quota or were killed reviewed little or nothing yet used a round of the budget (bug B-review-rounds-wasted-on-truncated-output); below this share the round is recorded as partial with `round_uncharged` and each lost chunk's reason, and charges nothing, for at most [review].max_rounds such rounds per gate (so a reviewer that is always cut short cannot loop without the budget moving). A round that reviewed no chunk is unavailable and never charged. The gate stays partial, never passed. Change it for the project (`ddflow config --set review.partial_min_share 0.75`), for this machine (add --local), per run (DDFLOW_REVIEW_PARTIAL_MIN_SHARE), or over MCP with `ddflow_configure`.",
        check=lambda v: (
            ""
            if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 1
            else "must be a number from 0 to 1"
        ),
    )
    retry_unreviewed: bool = knob(
        True,
        doc="Whether the chunks one reviewer could not review (truncated, off contract, quota, timeout) are retried ONCE on another reviewer of the gate's chain before the round ends (default true). Only the files of the lost chunks are sent; the retry's findings join the round in the first reviewer's chunk numbering, and the record's `chunk_retry` names the reviewer, why each chunk was lost the first time and which it recovered. false = the round ends partial as soon as the first reviewer answers. Change it for the project (`ddflow config --set review.retry_unreviewed false`), for this machine (add --local), per run (DDFLOW_REVIEW_RETRY_UNREVIEWED), or over MCP with `ddflow_configure`.",
    )
    settle_all_refuted: bool = knob(
        True,
        doc="Whether the `ddflow review triage` that gives the LAST open finding of a failed review round its verdict, when every finding of the round was refuted, records the gate passed on refutation (flagged, with each refutation's probe as evidence) at once, instead of leaving it failed until the round budget is spent -- which sent agents to re-record the gate passed by hand. A round with a confirmed finding is never settled by triage alone. false = the gate stays failed until the budget settles it.",
    )
    on_exceed: str = knob(
        "refuse",
        doc="What a round beyond [review].max_rounds does: 'refuse' (default; exit 3, naming `review triage`, --force --reason and how to change the cap) or 'warn' (run it and say the budget is spent). `review triage` is never refused either way; a delta counts against the cap like any round.",
        choices=("refuse", "warn"),
        strictest=("refuse", "a round past the budget is refused"),
    )
    converge_floor: str = knob(
        "HIGH",
        doc="The severity floor that makes reviews converge (bug Bf797745b5a): the FIRST full round blocks on every finding, but a LATER full re-review -- which re-sends the whole diff the author has already seen -- blocks only on findings at or above this floor, so once a diff's HIGH findings are fixed a reviewer that keeps raising a new MEDIUM or LOW nit (often against a file unchanged since the last review or a stale head) does not re-open the gate. A delta or fix round shows only NEW code, so its finding is a real defect of the change and still blocks at any severity. Combines with the re-review prompt, which tells the reviewer to report a new below-floor finding only against the newly changed lines. `HIGH` (default) = the strongest convergence (later full re-reviews only re-open on new HIGH findings); `MEDIUM` blocks later full re-reviews on HIGH and MEDIUM; `LOW` keeps a later full re-review blocking on every new finding, as it did before convergence existed (a nit still re-opens). The below-floor findings are still recorded on the gate and triageable -- they just do not hold the pass on their own. Change it for the project (`ddflow config --set review.converge_floor MEDIUM`), for this machine (add --local), per run (DDFLOW_REVIEW_CONVERGE_FLOOR), or over MCP with `ddflow_configure` (the operator is told when an agent does).",
        choices=("HIGH", "MEDIUM", "LOW"),
        strictest=(
            "LOW",
            "a later full re-review blocks on every new finding, as before convergence existed",
        ),
    )
    delta_default: bool = knob(
        False,
        doc="Whether `ddflow review <id> --gate G` on a gate that already has a recorded review rechecks ONLY the commits since the head that review covered, instead of the whole diff. Default false (decision D-gate-economy 3): a re-review sends the item's WHOLE diff against its base together with the previous findings and the author's triage of each, so the reviewer confirms each one against the current code and looks for new issues -- a delta that saw only the follow-up commit kept reporting the fix as absent. A re-review is a full round (counted against review.max_rounds). true = the automatic delta: the delta's findings and coverage are merged into the gate's record (earlier findings keep their triage when byte-identical), it is not a full round but counts against review.max_rounds, and the output says 'delta review of N commits since <sha>'; a rebased branch or a partial prior review falls back to a full round and says why. `--delta` asks for one delta whatever the default (for a very large diff); `--full` forces a full round. Change it for the project (`ddflow config review.delta_default true`), for this machine (add --local), per run (DDFLOW_REVIEW_DELTA_DEFAULT=1), or over MCP with `ddflow_configure` (the operator is told when an agent does).",
    )
    fix_round_free: bool = knob(
        True,
        doc="Whether a pure fix round is free: when commits since the head the last review covered rewrote at least one cited line and every finding of that round is rewritten or settled by the author, the next `ddflow review` is a delta over just those changes (prior findings whose cited lines were rewritten are marked superseded, not re-raised) and is not counted against review.max_rounds, nor refused past it. Default true; false counts it like any round. Change it for the project (`ddflow config --set review.fix_round_free false`), for this machine (add --local), per run (DDFLOW_REVIEW_FIX_ROUND_FREE), or over MCP with `ddflow_configure` (the operator is told when an agent does).",
    )
    require_new_work: bool = knob(
        True,
        doc="Whether a review round must be justified (decision D-review-rounds-4). With true (default) a plain `ddflow review <id> --gate G` after a recorded round runs a reviewer only when the item's reviewed paths (the files it changes, as the last round recorded them) differ now, or a finding of that round is still untriaged; otherwise it says 'nothing new to review since round N (reviewed paths unchanged, all findings triaged)', exits 2, calls no reviewer and counts no round. A merge of main or an edit that leaves every one of the item's files as the last round saw it is not new work (a merge that changes one of them is). `--full` and `--force --reason` still run a round; false runs every plain review as before. Every review prints a one-line 'rounds used n/cap, justified: ...' report. Change it for the project (`ddflow config --set review.require_new_work false`), for this machine (add --local), per run (DDFLOW_REVIEW_REQUIRE_NEW_WORK=0), or over MCP with `ddflow_configure` (the operator is told when an agent does).",
    )
    combined_under_lines: int = knob(
        150,
        doc="`ddflow review <id> --gate rubber_duck,critic` on a change with fewer changed lines than this (default 150; 0 = never) sends ONE review request whose prompt carries both gates' lenses and records its outcome for each gate, with a shared `review_id` in their evidence (decision D-gate-economy 2: a small fix spent 2.9 rounds of each gate, most failing on findings later refuted). A larger change keeps one review per gate, one after the other. Not for --chunk, --delta, --commit or --base, nor when either gate is out of rounds, the two are served by different reviewers, a gate is not rubber_duck or critic, or the change touches a high-risk file ([review].risk_globs); the combined review is a full round of each gate. Change it for the project (`ddflow config review.combined_under_lines 100`), for this machine (add --local), per run (DDFLOW_REVIEW_COMBINED_UNDER_LINES), or over MCP with `ddflow_configure`.",
    )
    risk_globs: list[str] = knob(
        factory=lambda: list(RISK_DEFAULTS),
        doc="Globs of high-risk files: a change that touches one always gets a review of its own for each gate, however small it is, never one combined review for rubber_duck and critic (see [review].combined_under_lines). A bare pattern matches at any depth; the old and the new name of a renamed file both count, and so does a deleted file. Default: files that guard, enforce or approve, hooks, leases, merges and gates, by name. An empty list makes no file high-risk. It decides how a gate is judged, so an agent's change of it needs a person's approval. Change it for the project (`ddflow config review.risk_globs ...`), for this machine (add --local), per run (DDFLOW_REVIEW_RISK_GLOBS), or over MCP with `ddflow_configure`.",
    )
    triage_ignore_globs: list[str] = knob(
        factory=lambda: ["tests/**", "**/test_*.py", "**/*_test.py", "**/conftest.py"],
        doc="Globs of files whose change after a review round does not void a triage pass (bugs B-review-pass-on-refutation-invalidated-by-test-only-commit, B4ab42dbedb): answering a refuted finding with a regression test used to change the item's reviewed paths, so the settled round 'held other content now' and cost another round. A path that moved since the round and matches one of these is not new work; any other moved path still blocks the pass and is named. Default: tests and conftest files. An empty list makes every moved path block. Change it for the project (`ddflow config review.triage_ignore_globs ...`), for this machine (add --local), or over MCP with `ddflow_configure`.",
    )
    doc_globs: list[str] = knob(
        factory=lambda: ["docs/**", "README*", "CHANGELOG*"],
        doc="Documentation directories and changelogs: wording, not code. A documentation file the review round reviewed whose wording changed later never voids a triage pass or a gate's freshness at `complete` (bug Bb89ff23f21): a one-line doc edit after triage invalidated refuted gates and cost a second 8-15 min review round, and a wording-only edit after the final pass still triggered 'different tree' warnings. Unlike [review].triage_ignore_globs (tests), a reviewed documentation file keeps the exemption if it still exists: the review judged the code, so clarified wording is not new work, while a reviewed code file that changed still blocks, and a reviewed doc that was deleted still blocks. One the round did NOT review is not exempt by name alone. An empty list exempts no documentation. Change it for the project (`ddflow config review.doc_globs ...`), for this machine (add --local), per run (DDFLOW_REVIEW_DOC_GLOBS), or over MCP with `ddflow_configure`.",
    )
    exclude_globs: list[str] = knob(
        factory=lambda: list(GENERATED_EXCLUDE_DEFAULTS),
        doc="Globs of generated and pinned files (golden snapshots, transcripts, lockfiles) that `ddflow review` leaves out of the diff it sends reviewers: a re-pinned transcript turned a 3 KB change into an 11-chunk review that took 7 minutes and judged generated text. A bare pattern matches at any depth. The review output and the gate's evidence say how many files and bytes were left out and name them, so a skipped file is never silent. Change it for the project (`ddflow config review.exclude_globs ...`), for this machine (add --local), or over MCP with `ddflow_configure`; an empty list leaves out no glob-matched file (the files pins.toml owns are governed by [review].exclude_pin_files, which must be turned off as well to send every file).",
    )
    manifest_max_files: int = knob(
        40,
        doc="How many files the manifest of the whole change lists in every review chunk's prompt (default 40; 0 = no manifest). A chunk is judged alone otherwise, and reviewers reported 'no templates' or 'nothing adds the guard' about facts a sibling chunk answered. Each row gives a file's added/removed lines and a one-line summary; the new files and the files left out by [review].exclude_globs are named; files past the cap are counted. Change it for the project (`ddflow config review.manifest_max_files 80`), for this machine (add --local), per run (DDFLOW_REVIEW_MANIFEST_MAX_FILES), or over MCP with `ddflow_configure`.",
    )
    exclude_pin_files: bool = knob(
        True,
        doc="Whether the files `.ddflow/pins.toml` owns (README regions, golden snapshots, the setup transcript: regenerated, never read) are left out of review chunks as well as [review].exclude_globs. Default true; false sends them.",
    )
    pin_evidence: bool = knob(
        True,
        doc="Whether the reviewers of `ddflow review` are told what changed in the pin files that were left out of the diff (golden snapshots, transcripts, README tables): a bounded summary, the diffstat per file and the first changed lines (`[pins].evidence_lines`, `[pins].evidence_files`), added to the context of every chunk, so a re-record cannot hide a regression. Default true; false sends only the one line naming the excluded files.",
    )
    chunk_max_tokens: int = knob(
        0,
        doc="A cap on the tokens ONE review chunk's request may spend, below the reviewer's own `max_tokens` (default 0 = the reviewer's own). A reasoning model sampled cold can loop until its whole budget is gone (lesson Lf3feebf5d3); a chunk that does so is halved and retried (`[review].split_rounds`), so a lower cap finds out sooner. It never raises a reviewer's `max_tokens`.",
    )
    split_rounds: int = knob(
        2,
        doc="How many times a review chunk that never came back -- out of tokens (`TRUNCATED`) or out of time (`DID NOT CONVERGE`, a request cut at the reviewer's `timeout_s`) on every copy -- is split in halves and sent again (default 2; 1 = once, and a value below 1 is read as 1; each half that is lost again is halved in the next round; all inside the reviewer's `total_budget_s`). A chunk some halves of which still never came back is recorded as unreviewed with how many parts were, and the findings of the parts that were are kept (bug B587e607ad9: a ~4.5k-char chunk got no answer in 1800 s twice).",
    )
    retry_min_answered: float = knob(
        0.5,
        doc="The share of the chunks one reviewer was sent that it must have answered on its first pass for its chunks lost to size (TRUNCATED, DID NOT CONVERGE) to be halved and retried (default 0.5; 0 = always retry). Below it the reviewer has shown it cannot answer: it is dropped for the round, its lost chunks stay NOT reviewed with why, and the round moves on to the next reviewer. Measured on this project's logs over a week: a reviewer that answered under half its chunks recovered 6-34% of them on the retry, for 20+ hours, one that answered most recovered 96% (B-review-retry-exceeds-request-cut-and-truncates-2026-12-09). A review of a single chunk is exempt: its chunk is still halved and retried when it splits. Change it for the project (`ddflow config --set review.retry_min_answered 0.25`), for this machine (add --local), per run (DDFLOW_REVIEW_RETRY_MIN_ANSWERED), or over MCP with `ddflow_configure`.",
        check=lambda v: (
            ""
            if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 1
            else "must be a number from 0 to 1"
        ),
    )
    enough_reviews: int = knob(
        1,
        doc="How many reviewers from outside the author's family must have reviewed EVERY chunk before a gate's round stops calling its remaining reviewers (default 1, what `complete` requires; 0 = every reviewer of the gate runs, as before). A reviewer that answered only part of the diff, could not answer, or is of the author's own family does not count, and nothing counts when the author's family is unknown. The reviewers not called are named in the output and in the record's `round_stopped`. A week of this project's logs spent 240 of 264 reviewer-hours on reviewers called after such a review was already in. Change it for the project (`ddflow config --set review.enough_reviews 2`), for this machine (add --local), per run (DDFLOW_REVIEW_ENOUGH_REVIEWS), or over MCP with `ddflow_configure`.",
        check=int_at_least(0),
    )
    degraded_cooldown_s: int = knob(
        3600,
        doc="How many seconds a reviewer marked degraded by a quota/exhaustion wall (an HTTP 403/429, a vendor quota or rate limit) stays shed from its gates before it is re-probed (default 3600, one hour). One transient rate-limit used to disable a cross-family reviewer forever (bug B066719c493): the mark would never clear, so grok/gemini/kimi stayed shed and every `complete` refused on reviewer-independence. A degraded reviewer is dropped from the gate's pool only while this mark is younger than this many seconds; once it is older, the reviewer is re-attempted for the next gate (and re-marked if the wall is still up). 0 re-probes a degraded reviewer on every review (the mark blocks no run); a negative value also re-probes on every review. Change it for the project (`ddflow config review.degraded_cooldown_s 1800`), for this machine (add --local), per run (DDFLOW_REVIEW_DEGRADED_COOLDOWN_S), or over MCP with `ddflow_configure`.",
    )
    priority_default: list[str] = knob(
        factory=list,
        doc="The project's ordered reviewer priority (DX-reviewer-failover): reviewer names, first = tried first. For a gate with no `gate_order` entry (an entry replaces all of this for that gate), a reviewer joins an ordered CHAIN when it is named here. They are tried in order and the first that ANSWERS is the review; one that is unavailable (HTTP 401/403/429/5xx, quota, a key reported as leaked, a missing key, a timeout, unreachable) is skipped for `failover_cooldown_s` and the next tried, and the chain is tried again after the cool-down (`failover_retries`). A reviewer that answered with findings is never failed over. This list empty AND no `gate_order` entry names the gate = no chain: every reviewer of the gate runs, as before (a reviewer's `priority` field does not place it in the chain -- it only orders the gate's pool within its cross-family tier). Change it for the project (`ddflow config --set review.priority_default ...`), for this machine (add --local), per run (DDFLOW_REVIEW_PRIORITY_DEFAULT), or over MCP with `ddflow_configure`.",
    )
    gate_order: list[str] = knob(
        factory=list,
        doc="A per-gate reviewer order that replaces `priority_default` for that gate: entries `gate=name,name` (e.g. `critic=kimi,qwen,deepseek`). The named reviewers form the chain, and they are the ONLY reviewers the gate runs: its other reviewers are stopped, so a `gate_order` entry that names just `critic=kimi` reviews with kimi alone. A gate with no entry keeps its other reviewers running as usual.",
    )
    failover_cooldown_s: int = knob(
        300,
        doc="Seconds a reviewer that was unavailable is skipped (kept in .ddflow/local/reviewer-cooldown.json, so a later gate run skips it too) before it is tried again and returned to its place in the order. It is also the wait before the chain is retried when every reviewer failed.",
        check=int_at_least(0),
    )
    failover_retries: int = knob(
        1,
        doc="How many times the whole chain is retried, after `failover_cooldown_s`, when every reviewer in it was unavailable (0 = never; each retry waits the cool-down).",
        check=int_at_least(0),
    )
