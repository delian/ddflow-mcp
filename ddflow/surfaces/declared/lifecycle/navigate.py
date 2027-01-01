"""The loop's find-and-lease commands: next, brief, claim, heartbeat, release, wait."""

from __future__ import annotations

import importlib
from shlex import quote

from ....core import outcome as O
from ....views.output_caps import from_args as _cap
from ....views.output_caps import lane_token as _lane_token
from ..capflags import capped
from ._shared import (
    AB,
    DEFAULT_CHECK_RECOVERY,
    DEFAULT_NEXT_KIND,
    DEFAULT_WAIT_TIMEOUT_S,
    GLOBS_HELP,
    MCP_WAIT_DEFAULT_S,
    MCP_WAIT_MAX_S,
    NOTHING,
    OK,
    OVERRIDE_EXEMPT,
    CliPolicy,
    Command,
    L,
    Param,
    _api,
    _Globs,
    _wait_timeout,
)
from .next_lanes_text import asked as _lanes_asked
from .next_lanes_text import text as _lanes_text
from .next_state_view import STATES, _state_answer, _state_text, _state_token


def _tags(a) -> tuple[str, ...]:
    """The `--tag` values plus `--wave N` as the ``wave:N`` tag (NV-next-tag-filter)."""
    tags = [str(t) for t in (a.get("tag") or ())]
    wave = a.get("wave")
    if wave is not None and wave != "":
        tags.append(f"wave:{int(wave)}")
    return tuple(tags)


def _next(repo, a, agent):
    """`next`, or with `--lane` the pull answer for that lane, or with `--state` the list
    of items in one report state."""
    kind, phase = a.get("kind") or _api().DEFAULT_NEXT_KIND, a.get("phase", "") or ""
    phase_only = bool(a.get("phase_only", False))
    tags = _tags(a)
    state = a.get("state", "") or ""
    if _lanes_asked(a):
        return _plan_next(repo, a, agent, kind, phase, phase_only, tags)
    if lane := a.get("lane", ""):
        out = _api().next_lane(
            repo,
            lane=lane,
            kind=kind,
            phase=phase,
            phase_only=phase_only,
            agent=agent,
            tags=tags,
        )
        token = _lane_token(
            lane, "" if kind == _api().DEFAULT_NEXT_KIND else kind, phase, phase_only
        )
        return _cap(repo, out, token, a)  # its footer names the lane call
    out = _api().next_item(
        repo,
        kind=kind,
        phase=phase,
        agent=agent,
        phase_only=phase_only,
        tags=tags,
        ignore_cap=bool(a.get("ignore_cap", False)),
    )
    if state:
        token = _state_token(
            state,
            "" if kind == _api().DEFAULT_NEXT_KIND else kind,
            phase,
            phase_only,
            tags,
        )
        return _cap(repo, _state_answer(out, state, phase, tags), token, a)
    token = (
        "next"
        + (f" --kind {kind}" if kind != _api().DEFAULT_NEXT_KIND else "")
        + (f" --phase {phase}" if phase else "")
        + (" --phase-only" if phase_only else "")
        + "".join(f" --tag {t}" for t in tags)
    )
    return _cap(repo, out, token, a)


def _plan_next(repo, a, agent, kind, phase, phase_only, tags):
    """`next --related / --independent-of / --lanes` (NX-next-lanes): read only, bounded."""
    if clash := [f"--{k.replace('_', '-')}" for k in ("state", "lane", "blocked") if a.get(k)]:
        return O.failed("next", f"{' and '.join(clash)} cannot combine with a lane plan view")
    ind = a.get("independent_of") or ""
    targets = [t.strip() for t in (ind.split(",") if isinstance(ind, str) else ind) if t.strip()]
    lanes = a.get("lanes")
    return importlib.import_module("ddflow.api.next_lanes").plan_next(
        repo,
        related=a.get("related", "") or "",
        independent_of=targets,
        lanes=None if lanes in (None, "") else int(lanes),
        per_lane=int(a.get("per_lane") or 0),
        kind=kind,
        phase=phase,
        phase_only=phase_only,
        tags=tags,
        ignore_cap=bool(a.get("ignore_cap", False)),
        full=bool(a.get("full", False)),
        agent=agent,
    )


def _next_notes(out, a, ctx):
    """A pull answer says everything in its text; the queue's notes read its plan."""
    if a.get("state") or _lanes_asked(a):
        return ()
    return () if a.get("lane") else L.next_notes(out, a, ctx)


def _next_text(out, a, ctx):
    if _lanes_asked(a):
        return _lanes_text(out)
    if a.get("lane"):
        if out.exit == OK:
            d = out.data
            return (
                f"{d['lane']}: take {d['item']}\n"
                f"  ddflow claim {quote(d['item'])} --note {quote(d['note'])}"
            )
        return f"{a['lane']}: {out.reason}"
    if a.get("state"):
        return _state_text(out, a, ctx)
    return L.next_text(out, a, ctx)


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("next",),
        summary="what may start now (exit 2 = nothing ready or held, exit 1 = unknown --phase)",
        tool="ddflow_next",
        description="What may be started RIGHT NOW, and why the rest may not. Independent "
        "ready items can run in parallel worktrees. ready=[] is a result, not an error: "
        "it never means 'pick something anyway'.",
        call=_next,
        payload="",
        cli=CliPolicy(notes=_next_notes, human=_next_text),
        params=(
            Param(
                "phase",
                help="Restrict to one phase; its ready blocking-dependencies come too, labelled.",
                cli_help="limit to this phase; exit 1 if it names no phase or item",
                default="",
            ),
            Param(
                "phase_only",
                type="boolean",
                help="With phase: hide its upstream blocking-dependencies.",
                cli_help="with --phase: the phase's own ready items only (skip its ready "
                "blocking-dependencies)",
                default=False,
            ),
            Param(
                "tag",
                repeat=True,
                help="Only items with this tag, e.g. wave:3; repeat: all must match.",
                cli_help="only items carrying this tag (repeatable: all must match); "
                "exit 1 if no item carries it",
                default=None,
            ),
            Param(
                "wave",
                type="integer",
                help="Shorthand for tag wave:N.",
                cli_help="shorthand for --tag wave:N",
                default=None,
            ),
            Param(
                "ignore_cap",
                type="boolean",
                help="Treat cap-held items as ready.",
                cli_help="treat items held only by the parallelism cap as ready for this call",
                default=False,
            ),
            Param(
                "blocked",
                type="boolean",
                help="List every blocked item.",
                cli_help="list every blocked item, dependency-blocked ones too (text view)",
                default=False,
            ),
            Param(
                "state",
                help="One state: interrupted, running, blocked, ready, merged, held, review, blocking_deps.",
                cli_help="list the items in one report state: interrupted, running, "
                "blocked, ready, merged, held, review or blocking_deps",
                default="",
                choices=STATES,
            ),
            Param(
                "kind",
                help="'task' (default) or 'phase'.",
                cli_help="",
                default=DEFAULT_NEXT_KIND,
                choices=("task", "phase"),
            ),
            Param(
                "lane",
                help="Answer this idle lane.",
                cli_help="answer this idle lane: its best item and a note for claim",
                default="",
            ),
            Param(
                "related",
                help="Items tied to this id by needs or globs.",
                cli_help="items with a dependency path to/from ITEM or overlapping its globs "
                "(what the same lane does next); read only",
                default="",
            ),
            Param(
                "independent_of",
                help="Ready items free of these ids (comma list).",
                cli_help="ready items with no dependency path to/from these ids "
                "(comma-separated), no glob overlap with them or a live lease",
                default="",
            ),
            Param(
                "lanes",
                type="integer",
                help="Split ready work into N conflict-free lanes.",
                cli_help="partition the ready work into N conflict-free lanes "
                "(needs/glob-linked items share a lane, in dependency order)",
                default=None,
            ),
            Param(
                "per_lane",
                type="integer",
                help="Items per lane.",
                cli_help="with --lanes: most items per lane (default [next] per_lane)",
                default=None,
            ),
            *capped(True),
        ),
    ),
    Command(
        path=("brief",),
        summary="budgeted session-start pack",
        tool="ddflow_brief",
        description=(
            "START HERE every session. Return a budgeted recovery, queue and lesson pack "
            "instead of reading project lesson or rule files."
        ),
        kind="brief",
        prose=True,
        prose_reason="a budgeted reading pack — rules, decisions and lessons as text to read",
        call=AB.call,
        payload="text",
        cli=CliPolicy(
            notes=L.brief_notes,
            body=AB.brief_body,
            human=L.brief_text,
            call_kwargs=L.merge_kwargs,
        ),
        wants_called_from=True,
        flag_exempt={
            "--note": "with --for-agent, a coordinator's note: CLI only (tools/list bytes)"
        },
        params=(
            Param(
                "item", help="Focus on this phase or task id (optional).", cli_help="", default=""
            ),
            Param(
                "phase",
                help="Restrict the ready set to this phase (optional).",
                cli_help="",
                default="",
            ),
            Param(
                "check_recovery",
                type="boolean",
                help="Scan for crashed agents' worktrees and lead with them: know it BEFORE new work.",
                cli_help="",
                default=DEFAULT_CHECK_RECOVERY,
            ),
            Param(
                "for_agent",
                help="Render this subagent's launch brief for item.",
                cli_help="render the standard launch brief of subagent NAME for the item "
                "(`--item` or the positional id)",
                default="",
            ),
            Param(
                "role",
                help="Rules for this role (phase-closer, fixer, researcher, reviewer) instead of the session pack; with for_agent, appended to the launch brief.",
                cli_help="the project's rules for a role: phase-closer, fixer, researcher or reviewer (with --for-agent: appended to the launch brief)",
                default="",
            ),
            Param(
                "note",
                help="",
                cli_help="with --for-agent: the coordinator's note for this item",
                default="",
                cli_only=True,
            ),
            Param(
                "target",
                help="",
                cli_help="the item id (as --item; required with --for-agent)",
                positional=True,
                nargs="?",
                default="",
                cli_only=True,
            ),
        ),
    ),
    Command(
        path=("claim",),
        summary="lease an item + create its worktree (exit 3 = refused)",
        tool="ddflow_claim",
        description="Lease an item and create its isolated git worktree. Refuses (exit 3) if "
        "another agent holds it or an overlapping item, and names what you could take "
        "instead. NEVER steals an expired lease: a crashed agent's tree often holds "
        "finished work.",
        call=L.claim_via_bug,
        # `rebound`/`here`: the item kept its OWN tree from an earlier claim, and whether
        # the caller is standing in it -- over MCP the payload is the only way an agent
        # learns it has to move there.
        payload=(
            "item",
            "holder",
            "worktree",
            "branch",
            "base",
            "rebound",
            "here",
            "tree",
            "port",
            "port_advice",
            "broke",
            "bug",
            "claim_notes",
            # A paused item's note (B-hy-stop-protocol), as the CLI claim shows it: over MCP the
            # payload is the only place an agent that read no brief learns it (DX-claim-paused-mcp).
            "paused",
        ),
        # `claim` is the one operation that needs to know WHERE THE CALLER IS, not just
        # which repo: adoption turns on whether the caller was already standing in a
        # worktree. The dispatcher passes it only to tools that ask.
        cli=CliPolicy(shown=(OK,), human=L.claim_text, body=L.claim_body, one_load=True),
        wants_called_from=True,
        params=(
            Param(
                "id",
                help="Item id to claim, or an open bug id (its fix task is claimed, filed first if none).",
                cli_help="item id, or an open bug id: its fix task is claimed (filed first if it has none)",
                positional=True,
            ),
            Param(
                "globs",
                help="Comma-separated path globs this work will write.",
                cli_help="what this claim writes (recorded on the item too); " + GLOBS_HELP,
                action=_Globs,
            ),
            Param("note", help="What you intend to do.", cli_help=""),
            Param(
                "force",
                type="boolean",
                help="Override a refusal -- a person's route; an agent's `force` is dropped: file `approval=request` instead. Past a dependency or live lease it lets two agents write one file. Recorded.",
                cli_help="",
            ),
            Param(
                "no_worktree",
                type="boolean",
                help="Lease the item without a worktree. For a research or review task, not a code change.",
                cli_help="",
            ),
            Param(
                "resources",
                help="Physical resources this claim holds, e.g. 'gpu:2'; they REPLACE the item's declared ones. Refused (exit 3) when live claims use the capacity ([schedule] resources).",
                cli_help="the resources this claim reserves, e.g. 'gpu:2' (recorded on the item too)",
                default="",
            ),
            Param(
                "queue",
                type="boolean",
                help="Queue a refused request (FIFO per file).",
                cli_help="keep a refused claim in the first-in-first-out line for its files",
            ),
            Param(
                "break",
                type="boolean",
                help="Break a contended, idle lease (work kept).",
                cli_help="break a contended lease idle for [lease].hold_max_s (its work is kept)",
            ),
            Param(
                "approval",
                help="An agent's way past a refusal --force would override: 'request' asks the operator, then the approval id they answered.",
                cli_help="an agent: 'request' files an approval request for taking the item over a refusal --force would override (the operator answers in chat), then the approval id",
                default="",
            ),
        ),
        tool_order=(
            "id",
            "globs",
            "note",
            "no_worktree",
            "resources",
            "queue",
            "break",
            "force",
            "approval",
        ),
    ),
    Command(
        path=("heartbeat",),
        summary="renew a lease",
        tool="ddflow_heartbeat",
        description="Renew the lease on an item. Call periodically during long work, "
        "or the lease expires and another agent may take the item.",
        call=L.heartbeat_call,
        payload=(
            "renewed",
            "waiters",
            "globs_withheld",
            "yield_requested",
            "recall",
            "wake",
            "drift",
        ),
        render=L.heartbeat_text,
        cli=CliPolicy(
            notes=L.heartbeat_notes,
            body=lambda out, a: out.body(
                ("renewed", "waiters", "globs_withheld", "new_reports", "recall", "drift")
            ),
            call_kwargs=L.heartbeat_kwargs,
            one_load=True,
        ),
        # The item's own tree renews its lease whoever claimed it -- the CLI may resolve a
        # DIFFERENT identity than the holder (a harness declaration, `as_agent`), so the
        # tree check must answer from where the caller actually stands. `heartbeat_kwargs`
        # passes that raw start past the owner-check redirect (`Ctx.called_from`), which
        # answered "no lease held" from exactly the tree `claim` made (Bad4752f936).
        wants_called_from=True,
        params=(
            Param(
                "id",
                help="Item id.",
                cli_help="",
                positional=True,
                nargs="?",
                default="",
            ),
        ),
    ),
    Command(
        path=("release",),
        summary="give up a lease",
        tool="ddflow_release",
        description="Give up a lease without completing the item — when you are handing off, "
        "stopping, or recovering someone else's abandoned work after inspecting it. "
        "The note is recorded in the log and is often the only lasting explanation "
        "of why a claim was broken.",
        call=lambda repo, a, agent: _api().release_item(
            repo,
            a["id"],
            note=a.get("note", "") or "",
            agent=agent,
            force=bool(a.get("force")),
            reason=a.get("reason", "") or "",
        ),
        payload=("released", "woke", "wake"),
        flag_exempt=OVERRIDE_EXEMPT,
        render=L.release_text,
        # A refusal (another clone's live lease) says why on stderr, not "no lease on".
        cli=CliPolicy(shown=(OK, NOTHING), one_load=True),
        params=(
            Param("id", help="Item id.", cli_help="", positional=True),
            Param("note", help="Why you are releasing it.", cli_help=""),
            Param("reason", cli_only=True, cli_help="why --force is needed (recorded)", default=""),
            Param(
                "force",
                type="boolean",
                cli_only=True,
                cli_help="override ANOTHER CLONE's live lease on the item (needs --reason; recorded on the event)",
            ),
        ),
    ),
    Command(
        path=("wait",),
        summary="sleep until an item (or anything) can be claimed; exit 2 = deadline, or waiting cannot help",
        tool="ddflow_wait",
        flag_exempt={
            "--max-s": "a hard cap for a shell caller; over MCP the call is already bounded by "
            "`timeout` (at most MCP_WAIT_MAX_S) and the client re-asks",
        },
        description="Sleep until an item can be claimed (or, with no item, until anything is ready) and return the moment it can. Use it instead of polling or asking the operator when a claim was refused for another agent's lease or overlapping files, or an unfinished dependency someone is working on. Exit 0: claim now (it says what freed it). Exit 2: deadline passed, or waiting cannot help (done, cycle, operator hold, a dependency nobody works on) and it says what to do. The holder is told you wait. With no item and no lease it returns the first ready item AT ONCE, whatever it is: to wait for a held file, an item's holder or an agent's leases give `lease`.",
        call=lambda repo, a, agent: _api().wait_item(
            repo,
            item=a.get("item", "") or "",
            phase=a.get("phase", "") or "",
            kind=a.get("kind") or _api().DEFAULT_NEXT_KIND,
            globs=a.get("globs") or None,
            lease=a.get("lease", "") or "",
            token=a.get("token", "") or "",
            approval=a.get("approval", "") or "",
            job=a.get("job", "") or "",
            asks=a.get("asks", "") or "",
            notify=a.get("notify", "") or "",
            timeout_s=_wait_timeout(a, repo),
            poll_s=a.get("poll"),
            max_s=a.get("max_s"),
            agent=agent,
        ),
        payload="",
        params=(
            Param(
                "item",
                help="The item to wait for (default: anything ready).",
                cli_help="the item to wait for (default: anything ready)",
                default="",
            ),
            Param(
                "phase",
                help="With no item: anything ready in this phase.",
                cli_help="with no --item: anything ready in this phase",
                default="",
            ),
            Param(
                "kind",
                help="'task' (default) or 'phase'.",
                cli_help="",
                default=DEFAULT_NEXT_KIND,
                choices=("task", "phase"),
            ),
            Param(
                "globs",
                help="With item: the globs you will claim with (comma-separated or a JSON array), so ready means that claim will not be refused for them.",
                cli_help="with --item: the globs you will claim with, so READY means that claim will succeed; "
                + GLOBS_HELP,
                action=_Globs,
            ),
            Param(
                "lease",
                help="Agent id (until it holds nothing), item id (until its holder releases), or "
                "path/glob (no other live lease covers it, as `claim` judges; shared globs are "
                "free). Holder > live glob > item id on collision; waits name holders. Free "
                "items/unknown literals are READY; no claim. Own agent id is refused; own item "
                "is refused unless another live holder/glob wins. `lease=ITEM` watches its "
                "holder; `item=ITEM` waits for claimability.",
                cli_help="wait for a lease instead of an item: an agent id (until it holds nothing), "
                "an item id (until its holder releases), or a path/glob (until no other agent's "
                "live lease covers it, as claim judges cover: a shared glob overlaps nothing); "
                "precedence is holder, then live glob, then item id. A blocked wait names its "
                "holder. A free item or unknown literal is READY and names the target; nothing "
                "is claimed. Your own agent id is refused, and an item you hold is also refused "
                "unless a live holder/glob collision takes precedence. An item-id lease waits "
                "only for the holder, unlike an item wait, which waits until the item can be "
                "claimed. A bare wait returns the first ready item at once",
                default="",
            ),
            Param(
                "approval",
                help="Wait for an APPROVAL or a QUESTION instead of an item or lease: its id, until the person answers. Ready then means re-run the gated command with --approval ID; a question's answer is in `answer`, handed over once.",
                cli_help="wait for an operator-approval request id until it is answered; ready then means "
                "re-run the gated command with --approval ID. With a question's id: until a person "
                "answered it, then print the answer (handed over once)",
                default="",
            ),
            Param(
                "asks",
                help="Control session: return when a lane you started (`mine`) or any agent (`all`) has a new question or approval for the operator. Resume with the token it returns.",
                cli_help="a control session's watch: return when a lane you started (mine) or any agent "
                "(all) has a new question or approval for the operator; run it in the background, "
                "its exit is the wake",
                default="",
                choices=("mine", "all"),
            ),
            Param(
                "job",
                help="Wait for a JOB instead of an item, lease or approval, until it is over: the run handle a detached review (`ddflow review --detach`) returns, which is ready once its round is recorded, or any other job id, whatever its exit code. next_actions names the round or the log to read.",
                cli_help="wait for a job instead of an item, lease or approval, until it is over: a detached "
                "review's run handle (ready once its round is recorded) or any other job id",
                default="",
            ),
            Param(
                "token",
                help="The resume token a bounded wait returned (`wake.token`): asks the same question again; item, phase, lease and globs given with it win.",
                cli_help="resume token from an earlier wait",
                default="",
            ),
            Param(
                "notify",
                help="Register how to reach this waiter when its wake fires, surfaced to the holder's release/complete (`woke`): '' = it polls `ddflow wait`; `send_message:<session-id>` = the harness session to resume (SendMessage); `watch:<url>` = an inbound URL to POST the wake to.",
                cli_help="how to reach this waiter when its wake fires: empty (poll ddflow wait), "
                "`send_message:<session-id>` (harness session to resume) or `watch:<url>` (inbound URL to post to)",
                default="",
            ),
            Param(
                "timeout",
                type="number",
                help=f"Seconds to wait (default {MCP_WAIT_DEFAULT_S}, at most {MCP_WAIT_MAX_S}: "
                "a client may time a tool call out, so call again to keep waiting). 0 asks "
                "without waiting.",
                cli_help=f"seconds to wait (default {DEFAULT_WAIT_TIMEOUT_S}; 0 asks without waiting)",
            ),
            Param(
                "poll",
                type="number",
                help="Seconds between log checks (default 2).",
                cli_help="seconds between log checks",
            ),
            Param(
                "max_s",
                type="number",
                cli_only=True,
                cli_help="never wait longer than this many seconds: exit 2 naming the live holder "
                "and how long it has held (a holder that keeps renewing is not a reason to wait on)",
            ),
        ),
    ),
)
