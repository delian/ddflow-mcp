"""How `split` and `resolve` read on the command line. The operations are `api.items`; the
executor (`surfaces/cliexec.py`) prints what these return. (`phase add` and `task add` keep
their commands: they answer the duplicate check on a terminal, `surfaces/dedupe_flags.py`.)
It imports nothing that loads the api (tests/test_declared_commands.py)."""

from __future__ import annotations

import shlex


def phase_close_text(out, a) -> str:
    """What `phase close` did: the imported door, or the worked door's check/close/dry-run.

    The evidence is the point of the command: it is what a reader (and `ddflow verify`) is
    given instead of a phase pipeline that never could have run for this work.
    """
    d = out.data
    if d.get("dry_run"):
        head = f"{d['id']} [dry-run]"
        if d.get("problems"):
            return (
                head
                + " cannot close:\n"
                + "\n".join(f"  {i}. {p}" for i, p in enumerate(d["problems"], 1))
            )
        return head + f": {d.get('evidence') or 'the check passes'}"
    return (
        f"{d['id']} closed: {d['evidence']}\n"
        f"  {d['tasks']} task(s) under it keep their state -- `ddflow show {d['id']}` "
        f"carries the evidence."
    )


def release_line(d: dict) -> str:
    """One optional human line for a B175 local release or the reason it was skipped."""
    rel = d.get("release")
    if not rel:
        return ""
    if rel.get("tag"):
        return f"\n  local release {rel['tag']} at {rel['sha'][:12]}; pushed=false"
    return f"\n  release skipped: {rel.get('skipped', 'no version was cut')}; pushed=false"


def phase_complete_text(out, a) -> str:
    """What `phase complete` did: the deliberate retire, with the evidence.

    The evidence is the point of the command: it is what a reader (and `ddflow verify`) is
    given instead of a phase pipeline that never ran for this retire.
    """
    d = out.data
    return (
        f"{d['id']} completed: {d['evidence']}\n"
        f"  {d['tasks']} task(s) under it keep their state, and the gate pipeline did not "
        f"run -- `ddflow show {d['id']}` carries the evidence." + release_line(d)
    )


def split_text(out, a) -> str:
    created = out.data["created"]
    tail = ""
    if out.data["inherited_globs"]:
        tail = (
            f"\n  Give each its own --globs with `ddflow update <id> --globs ...` if they "
            f"write different files — they inherited {a['id']}'s, so they cannot run in "
            f"parallel until they differ."
        )
    return (
        f"{a['id']} split into {len(created)} sub-task(s): {', '.join(created)}\n"
        f"  It keeps its id and history, and now completes when they do.{tail}"
    )


def resolved_text(out, a) -> str:
    """What `resolve` kept, and -- for each definition it did not -- how to get it back."""
    d = out.data
    lines = []
    if d["kept_definition"]:
        k = d["kept_definition"]
        lines.append(f"{d['id']}: kept definition {k['event']} by {k['agent']} ({k['title']!r})")
    if d["kept_holder"]:
        lines.append(f"{d['id']}: {d['kept_holder']} keeps the lease")
        lines += [f"  released {h}'s claim" for h in d["released"]]
    refiled = d["refiled"] or [""] * len(d["lost"])
    for lost, new in zip(d["lost"], refiled, strict=True):
        if new:
            lines.append(f"  re-filed {lost['agent']}'s definition {lost['title']!r} as {new}")
            continue
        body = f" --body {shlex.quote(lost['body'])}" if lost["body"] else ""
        lines.append(f"  NOT kept: {lost['event']} by {lost['agent']}")
        lines.append(f"    title {lost['title']!r}")
        lines += [f"    | {ln}" for ln in (lost["body"] or "").splitlines()]
        lines.append(
            f"    re-file it under a new id (or resolve with --refile-as <new-id>):\n"
            f"    ddflow {d['item_kind']} add <new-id> --title {shlex.quote(lost['title'])}{body}"
        )
    return "\n".join(lines)
