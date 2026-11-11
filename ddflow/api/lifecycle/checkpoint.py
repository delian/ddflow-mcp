"""`checkpoint`: commit the event shards alone, mid-task (B189).

The doors (merge, complete, release, stop) commit the log when an item changes state; an agent
in the middle of a long task has leased, claimed and recorded things no clone can see. This
commits `.ddflow/events` and the blobs they name, and only those (`services.eventcommit`), and
optionally pushes. The push is the operator's knob (`[log] checkpoint_push`, off): with it off
the commit still happens and the result says the push did not."""

from __future__ import annotations

from pathlib import Path

from ...core import outcome as O
from ...infra import worktree as W
from ...services import eventcommit as EC
from .._base import _load


def _push(repo: Path, cfg) -> str:
    """The note on the push: what was pushed, or why not. Never forced, never raises."""
    log = cfg.log
    if not log.checkpoint_push:
        return "not pushed: pushing is the operator's word (`[log] checkpoint_push` is off)"
    branch = W.git(repo, "rev-parse", "--abbrev-ref", "HEAD").out.strip()
    if not branch or branch == "HEAD":
        return "not pushed: HEAD is not on a branch"
    if branch in {W.default_branch(repo), cfg.worktree.base_ref} and not log.checkpoint_push_main:
        return (
            f"not pushed: {branch} is the default branch and `[log] checkpoint_push_main` is off"
        )
    done = W.push(repo, log.checkpoint_remote, branch)
    if not done.ok:
        return f"not pushed: {(done.err or done.out).strip()[-300:]}"
    return f"pushed {branch} to {log.checkpoint_remote}"


def checkpoint(repo: Path, *, push: bool = False, agent: str = "") -> O.Outcome:
    log, cfg, _st = _load(repo, agent)
    sha, note = EC.commit_shards(
        log.root, "checkpoint", cfg.log.commit_events_message, hold=log.transaction
    )
    if not sha:
        if note and "not committed" in note:
            return O.failed("checkpoint", note, committed="", note=note, pushed="")
        return O.nothing(
            "checkpoint", note or "the event log has nothing uncommitted", committed="", note=note
        )
    pushed = _push(log.root, cfg) if push else ""
    text = f"event log committed ({sha[:12]})" + (f"; {pushed}" if pushed else "")
    if note:
        text += f"; {note}"
    return O.ok("checkpoint", committed=sha, note=note, pushed=pushed, text=text)
