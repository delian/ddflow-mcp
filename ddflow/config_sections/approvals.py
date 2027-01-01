"""The `[approvals]` section: how an agent's request for an operator-gated command is filed
and how long an answer stays usable (P-remote-approvals, D-RA-Q9, D-RA-Q12).

Re-exported from `ddflow.config`, which assembles `Config` from every section. The request
window is `[agent].ask_ttl_s` (the ask engine's)."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, knob

#: The standing auto-approve window's ceiling: `standing_window_s` above it is refused.
STANDING_WINDOW_MAX_S = 24 * 3600

#: The retry-threshold's ceiling: `auto_approve_after_retries` above it is refused.
AUTO_APPROVE_RETRIES_MAX = 1000


@declare("approvals")
@dataclass
class ApprovalsConfig:
    """Remote approvals: an operator-gated command an agent may run with a person's recorded,
    single-use, expiring approval (`ddflow approvals`)."""

    use_ttl_s: int = knob(
        3600,
        doc="How many seconds after a person answered an approval it can still be spent (default 3600, one hour; D-RA-Q9). A later use is refused and the agent files a new request. The window to ANSWER is `[agent].ask_ttl_s`.",
    )
    auto_request: bool = knob(
        True,
        doc="When true (default; D-RA-Q12), a gated command refused to an agent files the approval request itself and names its id in the refusal, so the operator sees exactly what to approve. When false the refusal only names the route and the agent files the request.",
    )
    reason_chars: int = knob(
        300,
        doc="How many characters of an agent's own reason are shown to the person in an approval request (default 300; the rest is cut with an ellipsis). The reason is quoted as untrusted text and is never part of what is approved.",
    )
    min_digest_chars: int = knob(
        8,
        doc="How many leading characters of a request's digest the person types back to approve or deny it (default 8): `ddflow approvals approve ID --digest XXXXXXXX`. It proves they read which request, so it cannot be answered blind.",
    )
    accept_harness: bool = knob(
        True,
        doc="Accept an approval answered in the agent's own chat (default true; D-RA-Q5): the agent puts `ddflow approvals ask ID` to the person with AskUserQuestion and `ddflow approvals attest ID` reads the answer from the transcript the harness wrote, never from the agent's word. Tier T2 only. It cannot show that a person (not a script holding the session) answered or that the transcript was not edited by the agent's own user; `ddflow doctor` says so.",
    )
    transcript_dirs: list[str] = knob(
        factory=list,
        doc="Extra session-transcript paths the harness channel reads for an approval answer, added to each harness descriptor's `[transcripts].root` (the directories of session transcripts and SQLite stores the harness writes; Kilo's default store is read when it exists). Only transcripts modified since the request was filed are read.",
    )
    stale_after_s: int = knob(
        21600,
        check=lambda v: (
            ""
            if isinstance(v, int) and not isinstance(v, bool) and v >= 0
            else "must be an integer of 0 or more (0 turns it off)"
        ),
        doc="How many seconds a request may wait for a person before `ddflow approvals relay` expires it as stale, with the reason recorded (default 21600, six hours; 0 turns it off). Only an approval whose lane no longer runs is expired so, never a question. The window to ANSWER stays `[agent].ask_ttl_s`: this is the shorter tidy-up for a control agent's relay, so a request nobody answered does not linger in the person's batch. The relay also withdraws a request that an identical approved command or an identical newer request made moot; it never approves one.",
    )
    expiry_warn_s: int = knob(
        600,
        doc="How many seconds before the end of its use window `ddflow approvals log` starts to say an approved-but-unspent request will expire unused (default 600).",
    )
    policy: list[str] = knob(
        factory=lambda: ["skip_exhausted_rounds_triaged"],
        doc="Standing auto-approval rules switched ON (default `[\"skip_exhausted_rounds_triaged\"]`; D-RA-Q8, D-RA-4, D-skip-at-round-cap-default). Each id names a rule registered in code (`ddflow approvals log` lists what fired): `skip_exhausted_rounds_triaged` (on by default: an agent may skip a FAILED review gate -- recorded `skipped`, never passed -- only when ddflow verifies that the gate's review rounds used equal `[review].max_rounds` (a positive cap), no finding of the latest round is untriaged, every confirmed finding is fixed (a later delta round, or a commit named `fixed in <sha>` with a test node in its triage probe and a pass of `policy_test_gate` recorded at a head that contains it) or filed as a live bug or task, no confirmed finding of a `policy_unfixed_severities` severity is left unfixed, and the skip gives a reason; every use notifies the operator), `skip_after_unavailable` (an agent may skip a failed review gate whose reviewer was recorded unavailable `policy_unavailable_runs` times), `accept_baseline_red` (an agent may accept a partial that ddflow measured baseline-red), `complete_unavailable` (an agent may complete an item whose unmet condition is an unavailable tool/gate) `claim_unavailable` (an agent may claim an item held by a vanished holder) `pins_snapshot` (an agent may re-record ONE behavioural pin recipe when the preview diff is within `[pins].snapshot_max_lines`, inside the globs of the item it holds and it gave `--why`; the pin diff reaches the reviewers; it also needs `pins.regenerate` in `standing_verbs`, and never answers `--approval request`) and `pins_regenerate` (an agent may re-record ONE generated pin recipe named in `policy_pin_recipes`, once per recipe and work item; it also needs `pins.regenerate` in `standing_verbs`, which is off by default, and it never answers `--approval request`) and `review_delta_triaged` (an agent may run one more DELTA review round, `ddflow review <id> --gate G --delta --force`, of a gate whose `[review].max_rounds` are used up, only when ddflow finds that every finding of every round has a verdict, a later commit of the item changed the file each confirmed one cites, the round covers exactly what changed since the gate's last review, and every reviewer that may answer is of another family than the author; at most `policy_review_delta_rounds` times per item and gate; it grants a review, never a pass, notifies the operator and never answers `--approval request`; it also needs `review.force` in `standing_verbs`, which is off by default). Every rule auto-approves only while the standing window `standing_window_s` is open, at most `policy_max_uses` times per item and target, and every use is recorded as an approval answered by `policy:<id>`, never by a person. Every automatic skip of a review gate files one bug per confirmed finding nobody fixed or filed and one task per group of untriaged findings, deduplicated and linked to the gate's re-run follow-up. Upgrade-safe: a project or machine layer that sets this list explicitly keeps exactly its own list (an empty list turns every rule off). An agent's edit of this knob, of any other `[approvals]` setting, or one that lowers `[review].max_rounds`, needs a person's approval.",
    )
    policy_max_uses: int = knob(
        1,
        doc="How many times one standing rule may approve the SAME item and target (default 1): the cap is counted per item+target, so a backlog of DISTINCT items is not limited by it -- each item gets its own use, and a completed item needs no more approvals (the standing `complete_unavailable` use completes it once and it is done). A rule past its cap falls back to asking a person. An explicit `--approval request` is ALWAYS reserved for a person (never answered by a standing rule, never counted against this cap), whatever the window or the cap say.",
    )
    policy_pin_recipes: list[str] = knob(
        factory=lambda: ["readme-knobs", "default-toml", "golden-snapshots", "result-schemas"],
        doc="The pin recipes the standing rule `pins_regenerate` may answer for (default the four generated-file recipes: readme-knobs, default-toml, golden-snapshots, result-schemas), by the name in `[pins].recipes_file`: an agent's `ddflow pins regenerate --only <recipe>` is then approved without a person, once per recipe and work item. Nothing else is covered: not a recipe missing here, not a bare `pins regenerate` (every recipe), not a recipe with a file outside `[lease].shared_globs`, not one whose definition in the working tree differs from the primary checkout's. Never list a recipe that rewrites hand-written files. The rule itself must be switched on (`policy`) and `pins.regenerate` added to `standing_verbs`, both by the operator in the machine-local layer; an agent's edit of this knob is a `config.set`, which needs a person's approval.",
    )
    policy_review_delta_rounds: int = knob(
        1,
        check=lambda v: (
            ""
            if isinstance(v, int) and not isinstance(v, bool) and v >= 0
            else "must be an integer of 0 or more (0: the rule grants nothing)"
        ),
        doc="How many extra delta review rounds the standing rule `review_delta_triaged` may ever grant the SAME item and gate (default 1; 0 = none); after that a person is asked. Every grant counts, also one whose reviewer did not reply. `policy_max_uses` applies beside it: the smaller of the two is the limit. An agent's edit of this knob needs a person's approval.",
    )
    policy_unavailable_runs: int = knob(
        3,
        doc="How many recorded `unavailable` runs of a review gate the rule `skip_after_unavailable` needs before it lets an agent skip that gate's failure (default 3).",
    )
    policy_unfixed_severities: list[str] = knob(
        factory=lambda: ["high", "critical"],
        doc="The finding severities the standing rule `skip_exhausted_rounds_triaged` never lets a skip leave unfixed (default high and critical, lower case): a confirmed finding of one of these must be fixed -- a later delta round, or a commit named `fixed in <sha>` with a test in its triage probe and a pass of `policy_test_gate` recorded at a head that contains it -- and filing it as a bug or task is not enough. Adding a severity tightens the rule; an agent's edit of this knob needs a person's approval.",
    )
    policy_test_gate: str = knob(
        "unit_tests",
        doc="The gate whose recorded PASS shows the test named in a confirmed finding's triage probe passing, for the standing rule `skip_exhausted_rounds_triaged` (default `unit_tests`): a fix commit counts only while this gate passed on the item at a head that contains that commit. An agent's edit of this knob needs a person's approval.",
    )
    auto_approve_after_retries: int = knob(
        0,
        check=lambda v: (
            ""
            if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= AUTO_APPROVE_RETRIES_MAX
            else f"must be an integer between 0 and {AUTO_APPROVE_RETRIES_MAX} (0 turns it off)"
        ),
        doc="Retry threshold (default 0 = off): after the SAME generic T2 verb (`complete.force`, `claim.force`, `gate.skip.failed_review`, `approve.partial`) has been filed and refused this many times for the same item -- each time the operator was asked and did not answer, counted across EVERY agent -- ddflow AUTO-ANSWERS the next filing as a standing rule recorded `policy:auto-after-retries` (the request's digest preserved) and NOTIFIES the operator, surfaced in `ddflow approvals log` and `ddflow doctor`, rather than asking a person again. Distinct from `standing_window_s`, which is TIME-based and carries no per-use notification: this is COUNT-based and always notifies. Not gated by the standing window nor `policy_max_uses`: the threshold is the whole condition, and every auto-answer above it is on the record so `doctor` and `approvals log` show each one. Once armed, it stays armed: the refusals are asks the log keeps for its life (an expired ask was still asked and left unanswered), so later filings of that verb for that item keep auto-approving with a notification until the operator lowers this knob. 0 turns it off. An agent's edit of this knob is a `config.set`, which needs a person's approval.",
    )
    standing_window_s: int = knob(
        3600,
        check=lambda v: (
            ""
            if isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= STANDING_WINDOW_MAX_S
            else f"must be an integer between 1 and {STANDING_WINDOW_MAX_S} (24 hours)"
        ),
        doc="How long, in seconds, the STANDING AUTO-APPROVE WINDOW stays open (default 3600, one hour; capped at 86400, 24 hours -- a value above it is refused). Only the operator opens it, by the choice `Approve <id> + standing window` in a chat answer (`ddflow approvals attest` or `settle`), and it ends this long after that choice: an automatic approval neither opens nor extends it, so until you open it every standing rule is silent, the one that is on by default included. The operator pre-authorises the generic T2 class for this bounded time so overnight pile-ups proceed unattended: every standing rule (`skip_exhausted_rounds_triaged`, `skip_after_unavailable`, `accept_baseline_red`, `complete_unavailable`, `claim_unavailable`) auto-approves only while the window is outstanding, and the instant it lapses auto-approval stops and a person is asked again. `standing_verbs` scopes which generic verbs the window covers. An agent's edit of this knob is a `config.set`, which needs a person's approval.",
    )
    standing_verbs: list[str] = knob(
        factory=lambda: [
            "complete.force",
            "claim.force",
            "gate.skip.failed_review",
            "approve.partial",
        ],
        doc="The generic T2 verbs the standing window pre-authorises (default the whole generic T2 class: complete.force, claim.force, gate.skip.failed_review, approve.partial). Scopes which verbs a standing rule may cover: a standing rule whose verb is not listed never fires. Every standing rule is window-gated -- `skip_exhausted_rounds_triaged`, `skip_after_unavailable`, `accept_baseline_red`, `complete_unavailable` and `claim_unavailable` all fire only while the window is outstanding, so auto-approval of the whole class stops the instant it lapses. `pins.regenerate` is also accepted here, off by default: it scopes the standing rule `pins_regenerate` (inside the same window, which your choice on a generic request opens). So is `review.force`, off by default too, for the standing rule `review_delta_triaged`. A site without a standing rule has none, so listing one of its verbs here does nothing. An agent's edit of this knob is a `config.set`, which needs a person's approval.",
    )
    accept_chat_for_t3: bool = knob(
        False,
        doc="Let a person approve a tier-3 act (such as trusting a command reviewer) by TYPING `approve ID DIGEST` in the agent's chat (default false; D-RA-T3-chat). Honest rating: no stronger than L2 -- the transcript is writable by the agent's own user, so this suits a solo operator who accepts that; every use is recorded as an approval of grade `L2-typed` and `ddflow approvals log` and `doctor` warn on each. An AskUserQuestion answer never satisfies a tier-3 act. Read ONLY from the machine-local layer (`.ddflow/local/config.toml`): the committed file and the environment cannot turn it on, and no agent surface may write it or any chat answer enable it. It cannot be switched on remotely the first time; the operator sets it on the host.",
    )
    forbid_chat_for_t3: bool = knob(
        False,
        doc="Forbid tier-3 acts over typed chat whatever `accept_chat_for_t3` says (default false). Tighten-only: true in any layer (a project or company file, the machine file, the environment) wins over the opt-in; nothing a chat answer says can undo it.",
    )
    require_approval: list[str] = knob(
        factory=list,
        doc="Verbs whose RELAYED consent (an agent's `--yes --reason`, 'the operator said so in chat') is no longer accepted (default none; D-RA-Q2). `upgrade.self` and `plan.confirm` may be listed: an agent then needs `--approval ID`, a person's recorded approval. Until a verb is listed, a relayed use still works and every one is warned about by `ddflow approvals log` and `doctor`. `skew.override` cannot be listed: the version guard refuses the approval engine's own writes, so it has no approval route. A person at a terminal is unaffected. An agent's edit of this knob is a `config.set`, which needs a person's approval.",
    )
