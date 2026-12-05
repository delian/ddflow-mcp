"""`ddflow ci ...` -- the human surface for `api.ci`."""

from __future__ import annotations

import sys

from ...api import ci as A
from ...api import cirun as AR
from ...api import surf_setup as SS
from ..context import Ctx
from ..render import emit_json


def _print_markers(d: dict) -> None:
    """The wait, scope, run and details lines, for the ci gate that records them from the output."""
    for line in (
        d.get("wait_line"),
        d.get("scope_line"),
        d.get("run_line"),
        d.get("details_line"),
    ):
        if line:
            print(line)


def _cmd_list_guards(c: Ctx) -> int:
    """`ddflow ci run --list-guards`: the guard tier of the checkout the caller stands in."""
    where = SS.caller_tree(
        c.repo, c.called_from, bool(c.tree_owner), c.log.agent_id, c.log.read_all()
    )
    out = A.guards(c.repo, where=where)
    if c.json:
        emit_json(out.body(""))
    else:
        print("\n".join(out.data["lines"]))
    return out.exit


def cmd_ci(a, c: Ctx) -> int:
    if getattr(a, "list_guards", False):
        return _cmd_list_guards(c)
    if a.verb == "record":
        if not a.result:
            print("ci record needs --result passed|failed", file=sys.stderr)
            return 1
        out = A.record(c.repo, stage=a.stage, ok=a.result == "passed", sha=a.sha, report=a.report)
        if c.json:
            emit_json(out.body(""))
        elif out.exit:
            print(out.reason, file=sys.stderr)
        else:
            print(f"ci: recorded {a.stage} {out.data['status']}")
        return out.exit
    if a.verb == "status":
        out = A.status(c.repo)
        if c.json:
            emit_json(out.body(""))
            return out.exit
        d = out.data
        print(f"command:   {d['command'] or '(none)'}")
        print(f"base:      {d['base']}")
        print(f"timeout:   {d['timeout_s']}s")
        print(f"available: {'yes' if d['available'] else 'NO -- ' + d['why']}")
        return out.exit
    if a.verb == "deferred":
        return _cmd_deferred(a, c)
    if a.verb in ("failed-first", "log"):
        return (_cmd_failed_first if a.verb == "failed-first" else _cmd_log)(a, c)
    # The default is the HEAD of the tree the command runs in: as a gate it runs in the
    # item's worktree, while c.repo is the primary checkout (whose HEAD is main).
    # A tree another identity works in (a subagent in its parent's) is not the caller's:
    # `called_from` is then the primary (B0c245a07a1). An explicit --repo makes it the
    # primary too, so the shell's directory still decides when it is the caller's own tree.
    where = SS.caller_tree(
        c.repo, c.called_from, bool(c.tree_owner), c.log.agent_id, c.log.read_all()
    )
    # Standing in no item's tree (a session's own checkout), the default is the branch of the
    # one item the caller holds (Be81c39acb8), not the primary's HEAD.
    ref = (
        a.ref or AR.held_item(c.repo, c.log.agent_id, where) or SS.head_here_or_repo(c.repo, where)
    )
    out = AR.run(c.repo, ref=ref, agent=c.log.agent_id, base=a.base, command=a.command, called_from=where,
                 full=bool(getattr(a, "full", False)),
                timeout_s=getattr(a, "timeout", None),
                record_full=bool(a.ref))  # fmt: skip
    return _print_run(out, c)


def _print_run(out, c: Ctx) -> int:
    """What a `ci run` says: the command, each check, the markers, the verdict and, on a
    failure, the output's end after the path of the whole of it."""
    if c.json:
        emit_json(out.body(""))
        return out.exit
    d = out.data
    if d.get("command"):
        merged = f" merged with {d['merged_with']}" if d.get("merged_with") else ""
        print(f"ci: {d['command']}  on {d.get('sha', '')[:10]}{merged}")
    for ch in d.get("checks", []):
        print(
            f"  [{'ok  ' if ch['ok'] else 'FAIL'}] {ch['id']}"
            + (f"  {ch['detail']}" if ch["detail"] else "")
        )
    _print_markers(d)
    full = f"ci: full output: {d['output_log']}" if d.get("output_log") else ""
    if out.exit == 0:
        print("ci: passed")
        if full:
            print(full)
        return 0
    print(out.reason, file=sys.stderr)
    if full:  # in the failure message itself, with the reason, not only on stdout
        print(full, file=sys.stderr)
    if out.exit == 1:
        _print_failure(d)
    return out.exit


def _cmd_log(a, c: Ctx) -> int:
    """`ddflow ci log [item]`: the newest kept full-output logs of a ci run."""
    out = AR.output_logs(c.repo, ref=a.ref, agent=c.log.agent_id, where=c.called_from)
    if c.json:
        emit_json(out.body(""))
        return out.exit
    if out.exit:
        print(out.reason, file=sys.stderr)
        return out.exit
    d = out.data
    if not d["logs"]:
        print(
            f"ci log: none kept for {d['item'] or 'the runs of no item'} ([ci].keep_log = {d['keep_log']})"
        )
    for row in d["logs"]:
        print(f"{row['path']}  {row['bytes']} bytes")
    return 0


def _cmd_deferred(a, c: Ctx) -> int:
    """`ddflow ci deferred [--run]`: the merges awaiting the scheduled whole-suite run, and with
    --run (or when one is due) the run."""
    out = AR.deferred(c.repo, run=bool(a.run), agent=c.log.agent_id)
    if c.json:
        emit_json(out.body(""))
        return out.exit
    d = out.data
    print(d.get("line") or "no merge awaits a full run")
    if d.get("ran"):
        print(f"ran: {d.get('state')} -- {d.get('why')}")
        for item, state in sorted(d.get("items", {}).items()):
            print(f"  {item}: {state}")
        for title in d.get("bugs", []):
            print(f"  bug: {title}")
    elif out.reason:
        print(out.reason)
    return out.exit


def _cmd_failed_first(a, c: Ctx) -> int:
    """`ddflow ci failed-first`: the ids the next run of the item puts first."""
    out = AR.failed_first(c.repo, ref=a.ref, agent=c.log.agent_id)
    if c.json:
        emit_json(out.body(""))
        return out.exit
    if out.exit:
        print(out.reason, file=sys.stderr)
        return out.exit
    d = out.data
    state = "on" if d["enabled"] else "off ([suites].failed_first)"
    print(f"failed-first for {d['item']}: {state}, at most {d['max_ids']} ids")
    for i in d["ids"]:
        print(f"  first  {i}")
    for f in d["files"]:
        print(f"  then   tests of {f}")
    return 0


def _print_failure(d: dict) -> None:
    """The output's end (`[ci].tail_chars`), then the failing tests read from ALL of it; the
    whole output is in the log the `ci: full output:` line names."""
    for key in ("output_tail", "failure_text", "failing_ids_note"):
        if d.get(key):
            print(d[key], file=sys.stderr)
