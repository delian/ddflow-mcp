"""`ddflow review` and `ddflow reviewers ...` — the human surface for `api.review`.

The CLI passes `print` as the progress callback, so a review that takes two minutes says
what it is doing while it does it. The MCP tool collects the same lines and returns them
as the body, which is what its PROSE_TOOLS entry has always promised.

`reviewers presets`, `add` and `test` stay here: they are configuration authoring and a
live probe, neither of which has an MCP tool, and `test` deliberately runs a canned diff
rather than the project's.
"""

from __future__ import annotations

import json
import re
import shlex
import sys
from pathlib import Path

# The SUBMODULE. `from ...api import review` would bind the re-exported function; this
# form reads `ddflow.api.review` out of sys.modules and cannot be shadowed.
import ddflow.api.review as A
import ddflow.api.review_findings as RS
import ddflow.api.review_status as RSt

from ...api import jobs as AJ
from ...api import surf_setup as SS
from ...api._base import _load
from ...api.review.triaging_batch import MAX_BATCH
from ...config import csv_list
from ..context import FAIL, NOTHING, OK, REFUSED, Ctx

ST = A


def _triage(a, c: Ctx, item: str) -> int:
    """`ddflow review triage <id> --gate G --finding N --refuted|--confirmed --probe ...`."""
    if a.refuted and a.confirmed:
        print("--refuted and --confirmed are exclusive: one verdict per finding", file=sys.stderr)
        return FAIL
    out = ST.triage(
        c.repo,
        item,
        gate=a.gate or "",
        finding=a.finding or 0,
        verdict="refuted" if a.refuted else "confirmed" if a.confirmed else "",
        probe=a.probe or "",
        replace=bool(getattr(a, "replace", False)),
        agent=c.requested_agent,
    )
    if out.exit != OK:
        print(out.reason, file=sys.stderr)
        return out.exit
    print(out.data["text"])
    return OK


def _triage_batch(a, c: Ctx, item: str) -> int:
    """`review triage <id> --gate G --batch FILE`: many verdicts, one process."""
    if (
        a.finding is not None
        or a.refuted
        or a.confirmed
        or (a.probe or "")
        or getattr(a, "replace", False)
    ):
        print(
            '--batch carries its own finding/verdict/probe: drop the single-verdict flags (an entry may carry "replace": true)',
            file=sys.stderr,
        )
        return FAIL
    try:
        if a.batch == "-":
            raw = getattr(sys.stdin, "buffer", sys.stdin).read()
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
        else:
            raw = Path(a.batch).read_text(encoding="utf-8")
        entries = json.loads(raw)
    except (OSError, ValueError) as exc:
        print(f"--batch {a.batch}: cannot read a JSON list of entries ({exc})", file=sys.stderr)
        return FAIL
    if not isinstance(entries, list):
        print(f"--batch {a.batch}: expected a JSON list of entries", file=sys.stderr)
        return FAIL
    out = ST.triage_batch(
        c.repo,
        item,
        gate=a.gate or "",
        entries=entries,
        limit=MAX_BATCH if a.batch_limit is None else a.batch_limit,
        agent=c.requested_agent,
    )
    print(out.data.get("text") or out.reason, file=sys.stdout if out.exit == OK else sys.stderr)
    return out.exit


def _detach_refused(a) -> str:
    """The refusal for `--detach` on a verb that runs no review, or "" when it is not set.

    `review triage` and `review show` only read or record a verdict; silently accepting
    `--detach` there would promise a durable detached run that never happens (rubber-duck
    finding 21ddfbf787532f59)."""
    return (
        "--detach reviews an item's diff; `review triage` and `review show` run no review"
        if getattr(a, "detach", False)
        else ""
    )


def _triage_verb(a, c: Ctx, ids: list[str]) -> int:
    """`review triage <id>`: a verb, not an item named "triage"."""
    if message := _detach_refused(a):
        print(message, file=sys.stderr)
        return FAIL
    if len(ids) != 2:  # noqa: PLR2004 -- the verb and the item
        print("usage: ddflow review triage <id> --gate G --finding N ...", file=sys.stderr)
        return FAIL
    if a.chunk:
        print("--chunk re-reviews; `review triage` only records a verdict", file=sys.stderr)
        return FAIL
    if getattr(a, "batch", None):
        return _triage_batch(a, c, ids[1])
    if (
        a.finding is None
        and not a.refuted
        and not a.confirmed
        and not (a.probe or "")
        and not getattr(a, "replace", False)
    ):
        return _list_verb(a, c, ids[1])
    return _triage(a, c, ids[1])


def _list_verb(a, c: Ctx, item: str) -> int:
    """`review triage <id>` with no triage flag: the listing -- the READ.

    Prints the recorded round's numbered findings first and the recipe a triage takes
    after them; it records nothing (no round, no triage) and never touches a reviewer
    (bug Bdd43b55a2a: the read attempts that gave this bug its name spent live review
    rounds against the budget).
    """
    out = RS.show(c.repo, item, gate=a.gate or "", agent=c.requested_agent)
    if out.exit != OK:
        print(out.reason, file=sys.stderr)
        return out.exit
    read_gate = out.data.get("gate", "")  # the gate, or comma-joined gates, the listing read
    if "," in read_gate:  # per-finding numbers are per gate: naming just one would misdirect
        triage_line = (
            f"  ddflow review triage {item} --gate <its gate> --finding N "
            '--refuted|--confirmed --probe "..."'
        )
    else:
        # a listing that succeeds read at least one gate, so `read_gate` is never empty
        triage_line = (
            f"  ddflow review triage {item} --gate {read_gate} --finding N "
            '--refuted|--confirmed --probe "..."'
        )
    recipe = f"\nrecord a verdict:\n{triage_line}"
    c.out(
        out.data["text"] + recipe,
        {k: out.data[k] for k in ("id", "gate", "findings", "unreadable")},
    )
    return OK


def _show_verb(a, c: Ctx, ids: list[str]) -> int:
    """`review show <id> [--gate G]`: the recorded round's numbered findings."""
    if message := _detach_refused(a):
        print(message, file=sys.stderr)
        return FAIL
    if len(ids) != 2:  # noqa: PLR2004 -- the verb and the item
        print("usage: ddflow review show <id> [--gate G]", file=sys.stderr)
        return FAIL
    out = RS.show(c.repo, ids[1], gate=a.gate or "", agent=c.requested_agent)
    if out.exit != OK:
        print(out.reason, file=sys.stderr)
        return out.exit
    c.out(
        out.data["text"],
        {k: out.data[k] for k in ("id", "gate", "findings", "unreadable")},
    )
    return OK


def _status_verb(a, c: Ctx, ids: list[str]) -> int:
    """`review status <id>`: the chunk lines the item's latest detached review has printed."""
    if message := _detach_refused(a):
        print(message, file=sys.stderr)
        return FAIL
    if len(ids) != 2:  # noqa: PLR2004 -- the verb and the item
        print("usage: ddflow review status <id>", file=sys.stderr)
        return FAIL
    out = RSt.status(c.repo, ids[1])
    if out.exit != OK:
        print(out.reason, file=sys.stderr)
        return out.exit
    c.out(out.data["text"], {k: out.data[k] for k in ("id", "log", "state", "chunks")})
    return OK


def _review_argument_hint(a, c: Ctx, ids: list[str]) -> str:
    """Help for a misplaced verb or for triage flags given without the verb.

    The triage flags are accepted by this parser (it is the verb's parser too) but mean
    nothing to a review. Ignoring them started a 25-minute reviewer run the caller never
    asked for (bug B3531d304ec), so refuse BEFORE any reviewer is contacted.
    """
    if len(ids) == _ITEM_AND_GATE and ids[0] != "show" and ids[1] in ("triage", "show"):
        item, verb = ids
        if A.review_gate_refusal(c.repo, item, verb) is not None:
            return f"did you mean `ddflow review {verb} {shlex.quote(item)}`?"
    stray = [
        flag
        for flag, given in (
            ("--finding", a.finding),
            ("--refuted", a.refuted),
            ("--confirmed", a.confirmed),
            ("--probe", a.probe),
            ("--replace", getattr(a, "replace", False)),
        )
        if given is not None and given is not False  # `--finding 0`, `--probe ""` still count
    ]
    if not stray:
        return ""
    item = ids[0] if len(ids) == 1 else "<id>"
    return (
        f"{', '.join(stray)} record a verdict on a finding and need the `triage` verb; "
        "without it this would start a full re-review. Did you mean:\n"
        f"  ddflow review triage {item} --gate {a.gate or 'critic'} --finding N "
        '--refuted|--confirmed --probe "..."'
    )


def _progress_stream(c: Ctx):
    """Under --json stdout is the one JSON body, so progress goes to stderr."""
    return sys.stderr if c.json else sys.stdout


def _report_refusal(a, c: Ctx, out) -> None:
    """The refusal text on stderr, and under --json the one body on stdout."""
    # A refusal (exit 3) with no reviewer behind it -- a `--chunk` re-review that
    # cannot merge -- has printed nothing else (roborev 991).
    if out.exit == FAIL or (out.exit in (NOTHING, REFUSED) and not out.data.get("reviewer")):
        print(out.reason, file=sys.stderr)
    if c.json and out.exit != OK:
        c.out(
            out.reason,
            {"refusal": {"reason": out.reason, "exit": out.exit}, "gate": a.gate or "critic"},
        )


#: `review <id> <gate>`: the item and the gate, both positional.
_ITEM_AND_GATE = 2


def _one_item_and_gate(a, ids: list[str]) -> tuple[list[str], str] | None:
    """One item and the gate, or None with the refusal printed. `review <id> <gate>` spells
    the gate positionally; giving it twice names it twice."""
    gate = a.gate or ""
    raw = list(getattr(a, "_argv", []) or [])
    after_dash = set(raw[raw.index("--") + 1 :]) if "--" in raw else set()
    bad = next(
        (
            tok
            for i, tok in enumerate(ids)
            if tok.startswith("-") and (i > 0 or tok not in after_dash)
        ),
        None,
    )
    if bad is not None:
        print(
            f"{bad!r} looks like a flag, not an item or gate name; "
            "pass options like `--agent NAME` before `review` (e.g. `ddflow --agent NAME review ...`)",
            file=sys.stderr,
        )
        return None
    if gate.startswith("-"):
        print(
            f"{gate!r} looks like a flag, not a gate name; "
            "pass options like `--agent NAME` before `review` (e.g. `ddflow --agent NAME review ...`)",
            file=sys.stderr,
        )
        return None
    if len(ids) == _ITEM_AND_GATE:
        if gate and gate != ids[1]:
            print(f"the gate is given twice: {ids[1]!r} and --gate {gate!r}", file=sys.stderr)
            return None
        return ids[:1], ids[1]
    if len(ids) > 1:
        print(f"review takes one item id (and an optional gate); got {ids}", file=sys.stderr)
        return None
    return ids, gate


def _relaunch_argv(raw: list[str]) -> list[str]:
    """`raw` (the typed argv) without the `--detach` FLAG. argparse consumed the flag before
    any `--`, so only tokens before the first `--` are stripped; a positional `--detach` past
    `--` (an item by that name) is not the flag and stays."""
    cut = raw.index("--") if "--" in raw else len(raw)
    return [x for x in raw[:cut] if x != "--detach"] + raw[cut:]


def _detach_argv(raw: list[str], agent: str) -> list[str]:
    """`_relaunch_argv`, with the RESOLVED identity re-declared as `--agent=<agent>` so the
    detached review runs -- and therefore heartbeats -- as the lease's HOLDER, not as a
    freshly derived id that holds no lease to renew (bug B-lease-ttl-expires-during-review:
    a 90-minute TTL lapsed during four long rounds, and the agent lost its claim because the
    detached round never renewed it). A `raw` that names nothing to relaunch is `[]` still,
    so `_detach`'s "needs its own arguments" refusal fires before the agent is added: the
    guard reads `_relaunch_argv`'s answer, exactly the pre-fix empty test. An already-typed
    `--agent` (either the `--agent <v>` pair or the `--agent=<v>` form) is replaced by the
    resolved id; a positional `--detach` or `--agent` past `--` is an item name, not a flag,
    and stays. The value is attached because an identity may start with a dash: as a separate
    token argparse reads it as an option and the relaunch dies before reviewing anything."""
    stripped = _relaunch_argv(raw)
    if not stripped:  # nothing to relaunch: only the `--detach` flag was typed
        return []
    cut = raw.index("--") if "--" in raw else len(raw)
    kept: list[str] = []
    skip = False
    for t in raw[:cut]:
        if skip:
            skip = False
            continue
        if t == "--agent":
            skip = True
            continue
        if t.startswith("--agent="):
            continue
        if t != "--detach":
            kept.append(t)
    return ["--agent=" + agent, *kept, *raw[cut:]]


def _detach_stop(pid: int, item: str = "") -> str:
    """The command that stops the WHOLE detached review. For an ``item`` its lock names the run:
    `ddflow gate cancel ITEM review`, which an agent may use too. Else `kill -TERM -{pid}`.

    `pid` is the detached SESSION leader the job launcher reported -- a `/bin/sh -c` wrapper
    under `setsid` (bug B-review-detach-prints-launcher-pid). A plain `kill <pid>` stops only
    that wrapper and leaves the python review running; killing the process GROUP (a negative
    pid, signal named so `--` is not needed and no shell reads `-{pid}` as an option) reaches
    the review itself. The group kill is correct only on the `setsid` path (the Linux this
    project runs on); `services/jobs._LAUNCH` falls back to `nohup` where `setsid` is absent,
    and there the reported pid leads no group, so a group kill would stop nothing.
    """
    return f"ddflow gate cancel {item} review" if item else f"kill -TERM -{pid}"


def _detach_note(pid: int, log: str, item: str = "") -> str:
    """What `--detach` tells the operator: how to STOP the review, not just a pid to `kill`."""
    whole = (
        "ends the whole review; what reviewers finished stays"
        if item
        else "kills the whole detached review, not just its /bin/sh launcher"
    )
    return (
        f"review detached as process group {pid}; it runs in its own session and outlives "
        f"this command\n"
        f"  stop it: {_detach_stop(pid, item)}   ({whole})\n"
        f"  its progress streams to {log}  (read it: tail -f {log})"
    )


#: The progress line a review prints when its first reviewer starts (`api/review/run.py`): past it,
#: every guard that could refuse the round has passed.
REVIEW_STARTED = re.compile(r"^→ .+? \(\S*\) reviewing \d+ chars from ", re.M)


def _detach(a, c: Ctx) -> int:
    """`--detach`: this review in its OWN session, streamed to a job log (bug Be927e56fb6).

    A harness gives its foreground command a time limit and then SIGKILLs it; a review of a
    large diff against remote reviewers outlasts the limit, so only "[killed]" ever showed.
    Relaunching through the job launcher (`setsid`) means the cut reaches only this command,
    which has already returned: the review runs on, and every line it says lands in a log a
    killed process cannot lose. The relaunch re-declares the resolved identity so the long
    rounds renew the holder's lease (`_detach_argv`).
    """
    argv = _detach_argv(list(getattr(a, "_argv", [])), c.log.agent_id)
    if not argv:
        print("--detach needs the review's own arguments to relaunch", file=sys.stderr)
        return FAIL
    item = a.id[0] if a.id else ""
    refused = A.review_gate_refusal(c.repo, item, getattr(a, "gate", "") or "critic")
    if refused is not None:
        _report_refusal(a, c, refused)
        return refused.exit
    busy = A.review_in_flight(c.repo, item)
    if busy is not None:
        # A live review of the item refuses its twin: say so here, not in a job log (B6fc5db6a69).
        print(busy.reason, file=sys.stderr)
        return busy.exit
    out = AJ.job_detach(
        c.repo,
        item,
        shlex.join([sys.executable, "-P", "-m", "ddflow", *argv]),
        cwd=str(c.called_from),
        agent=c.log.agent_id,
        role=AJ.J.REVIEW_ROLE,
    )
    if out.exit != OK:
        print(out.reason, file=sys.stderr)
        return out.exit
    pid, log = out.data["pid"], out.data["log"]
    data = {"id": out.data["id"], "pid": pid, "log": log, "stop": _detach_stop(pid, item)}
    seen = AJ.watch_detached(pid, log, REVIEW_STARTED)
    if seen.state == "died" or (seen.state == "exited" and seen.code != OK):
        # It refused (or failed, or was killed) before reviewing: say it HERE, with its exit
        # code, not only in a log the caller may never read (B48e878f20c).
        code = seen.code if seen.state == "exited" else FAIL
        why = (f"exited {code}" if seen.state == "exited"
               else "died without an exit mark (killed?)")  # fmt: skip
        tail = AJ.log_tail(log)
        human = f"{tail}\n(the detached review {why} before it started reviewing; log: {log})"
        if c.json:
            outcome = {REFUSED: "refused", NOTHING: "unavailable"}.get(code, "failed")
            if seen.state == "died":
                outcome = "died"
            c.out(human, {**data, "outcome": outcome, "refused": code == REFUSED and seen.state == "exited",
                          "exit": code, "state": seen.state, "tail": tail})  # fmt: skip
        else:
            print(human, file=sys.stderr)
        return code
    note = _detach_note(pid, log, item)
    if seen.state == "exited":
        note += "\n  it already finished (exit 0)"
    elif seen.state == "waiting":
        note += (
            f"\n  it had not started reviewing after {seen.waited_s:.0f} s (still preparing): "
            "a refusal from here on lands only in its log"
        )
    c.out(note, {**data, "state": seen.state})
    return OK


#: `review show` / `review status`: the read-only verbs.
_READ_VERBS = {"show": _show_verb, "status": _status_verb}


def cmd_review(a, c: Ctx) -> int:
    ids = list(a.id or [])
    if ids[:1] == ["triage"]:
        return _triage_verb(a, c, ids)
    if message := _review_argument_hint(a, c, ids):
        print(message, file=sys.stderr)
        return FAIL
    if ids[:1] and ids[0] in _READ_VERBS:
        return _READ_VERBS[ids[0]](a, c, ids)
    resolved = _one_item_and_gate(a, ids)
    if resolved is None:
        return FAIL
    ids, gate = resolved
    a.gate = gate  # Use the resolved gate for detached preflight and refusal output.
    if getattr(a, "detach", False):
        return _detach(a, c)
    out = A.review(
        c.repo,
        gate=gate or "critic",
        item=ids[0] if ids else "",
        intent=a.intent or "",
        context=a.context or "",
        base=a.base or "",
        commit=a.commit or "",
        branch=a.branch or "",
        called_from=c._start,
        # Streamed as it happens. Silence for two minutes reads as a hang, and an agent
        # watching a hung tool kills it.
        on_progress=lambda line: print(line, file=_progress_stream(c), flush=True),
        agent=c.requested_agent,
        chunks=a.chunk or None,
        delta=bool(a.delta),
        full=bool(getattr(a, "full", False)),
        exclude=getattr(a, "exclude", "") or "",
        include_pinned=bool(getattr(a, "include_pinned", False)),
        force=bool(a.force),
        reason=a.reason or "",
        approval=getattr(a, "approval", "") or "",
    )
    _report_refusal(a, c, out)
    return out.exit


def _reviewers_detect(a, c: Ctx) -> int:
    out = A.reviewers_detect(
        c.repo,
        write=a.write,
        shared=bool(getattr(a, "shared", False)),
        agent=c.requested_agent,
        where=c.called_from,
    )
    if out.exit in (NOTHING, FAIL, REFUSED):
        print(out.reason, file=sys.stderr)
        c.out(out.reason, {"refusal": {"reason": out.reason, "exit": out.exit}, "text": ""})
        return out.exit
    c.out(out.data["text"], {"text": out.data["text"]})
    return OK


def _reviewers_list(a, c: Ctx) -> int:
    out = A.reviewers_list(c.repo, agent=c.requested_agent)
    if out.exit == NOTHING:
        c.out(out.reason, {"reviewers": [], "message": out.reason})
        return NOTHING
    c.out(out.data["text"], {"text": out.data["text"]})
    return OK


def _reviewers_presets(_a, c: Ctx) -> int:
    rows = [
        (name, spec["kind"], spec.get("base_url") or spec.get("command", ""))
        for name, spec in sorted(SS.reviewer_presets().items())
    ]
    hint = "Add one with:  ddflow reviewers add --preset <name> [--model M]"
    text = "\n".join(f"  {n:<12} {k:<9} {w}" for n, k, w in rows) + f"\n\n{hint}"
    c.out(text, {"hint": hint, "presets": [{"name": n, "kind": k, "where": w} for n, k, w in rows]})
    return OK


def _reviewers_add(a, c: Ctx) -> int:
    """Append a `[[reviewer]]` block (`api.review.reviewers_add`)."""
    # A command reviewer only from a person (decision D-reviewer-trust): nothing about
    # this invocation may say it is an agent's.
    why = SS.reviewer_agent_marker(c.requested_agent)
    out = A.reviewers_add(
        c.repo,
        preset=a.preset or "",
        name=a.name or "",
        model=a.model or "",
        base_url=a.base_url or "",
        gates=csv_list(a.gates) if a.gates else (),
        no_launch=bool(a.no_launch),
        shared=bool(getattr(a, "shared", False)),
        person=not why,
        agent=c.cfg.agent.id,
        where=c.called_from,
    )
    if out.exit != OK:
        print(out.reason, file=sys.stderr)
        if out.data.get("reviewer_refused") and why:
            print(f"  (this command runs as an agent: {why}; a person runs it)", file=sys.stderr)
        return out.exit
    d = out.data
    c.out(out.data["text"], {"name": d["name"], "path": d["path"], "shared": d["shared"]})
    return OK


def _reviewers_test(a, c: Ctx) -> int:
    """A reading probe, then a live review of a CANNED diff. Exit 1 when text was lost, 2 when
    a reviewer could not be asked or copied nothing back.

    Deliberately not the project's diff: this answers "does this endpoint answer at all",
    and running it over real work would make a connectivity check look like a review.
    """
    targets = SS.reviewers_named(c.repo, a.name)
    if not targets:
        msg = f"no reviewer named {a.name!r}; `ddflow reviewers list`"
        print(msg, file=sys.stderr)
        c.out(msg, {"refusal": {"reason": msg, "exit": FAIL}, "reviewers": []})
        return FAIL
    worst, lost = OK, False
    lines: list[str] = []
    rows: list[dict] = []
    for r in targets:
        res, probe = SS.probe_reviewer(
            r,
            "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n"
            "@@ -1,3 +1,3 @@\n def f(items):\n-    return sum(items) / len(items)\n"
            "+    return sum(items) / len(items) if items else 0\n",
            intent="guard the empty-list case in the mean helper",
            repo=c.repo,
        )
        lines.append(
            f"  {r.name}: {res.label} ({res.coverage()}, {res.elapsed_s:.1f}s)"
            + (f" — {res.reason}" if res.reason else "")
        )
        lines += [f"      [{f.severity}] {f.title[:90]}" for f in res.findings[:3]]
        rows.append(
            {
                "name": r.name,
                "label": res.label,
                "coverage": res.coverage(),
                "elapsed_s": round(res.elapsed_s, 1),
                "reason": res.reason or "",
                "reading": probe.state if probe else "not asked",
                "findings": [
                    {"severity": f.severity, "title": f.title[:90]} for f in res.findings[:3]
                ],
            }
        )
        worst = max(worst, 0 if res.status == SS.REVIEWED else res.status)
        if probe:
            lines.append(f"      {probe.line()}")
            lost = lost or probe.lost
            worst = max(worst, NOTHING if probe.unclear else OK)
        else:  # a reading that was not asked for is no pass
            worst = max(worst, NOTHING)
    c.out("\n".join(lines), {"reviewers": rows})
    return FAIL if lost else worst


def _reviewers_approve(a, c: Ctx) -> int:
    """A PERSON vouches for a tool-written reviewer entry (decision D-reviewer-trust).

    CLI only and refused under an agent identity, like `ddflow approve`: an agent that
    could approve the reviewer it wrote would make the record decorative. With no name,
    lists the entries waiting for approval.
    """
    if not getattr(a, "name", ""):
        _log, _cfg, st = _load(c.repo, c.requested_agent)
        rows = SS.reviewers_pending(c.repo, st)
        if not rows:
            c.out("No tool-written reviewer is waiting for approval.", {"pending": []})
            return NOTHING
        lines = [
            f"  {r['name']:<24} {r['kind']:<8} written by {r['agent'] or '?'} at {r['at'][:19]}"
            for r in rows
        ]
        c.out(
            "Written by a tool, not counted until approved:\n"
            + "\n".join(lines)
            + "\n\nCheck each entry, then: ddflow reviewers approve <name>",
            {"pending": rows},
        )
        return OK
    try:
        line = SS.approve_reviewer(
            c.repo,
            a.name,
            requested_agent=c.requested_agent,
            note=a.note or "",
            approval=getattr(a, "approval", "") or "",
        )
    except SS.ReviewerRefused as exc:
        print(str(exc), file=sys.stderr)
        return REFUSED
    c.out(line, {"name": a.name, "approved": True, "line": line})
    return OK


def cmd_reviewers(a, c: Ctx) -> int:
    """A dispatcher. Each subcommand is its own function — they share nothing but the
    config file they read, and the chain of `if` arms was 18 branches."""
    return {
        "detect": _reviewers_detect,
        "list": _reviewers_list,
        "presets": _reviewers_presets,
        "add": _reviewers_add,
        "test": _reviewers_test,
        "approve": _reviewers_approve,
    }.get(a.reviewers_cmd or "list", _reviewers_list)(a, c)
