"""The completion ledger: what a task REQUIRED, what was DONE, and what changed after.

`item.completed` carries a `ledger` of git facts that exist nowhere else in the log (files
the landing commit changed, which of them are tests, a digest of the requirement text).
Everything else is rebuilt from the log itself: the requirement as the item stood when it
was completed, every gate's outcome including skips and their reasons, and each later
`task.updated` as an amendment -- recorded, never overwritten. A completion that predates
the ledger is rebuilt from the log alone and says so (`reconstructed`).

Nothing here copies diffs or text: digests, short lists and counts, so it stays cheap to
store and to show. Judging a ledger against the repository is the next task (B-verify-check).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ..core.bookkeeping import QUEUE_STATE
from ..core.digest import content_digest
from ..core.events import Event
from ..core.model import Item, fold
from ..infra.worktree import git_paths

MAX_FILES = 100
_TEST = re.compile(
    r"(^|/)(tests?|spec)/|(^|/)test_[^/]*$|_test\.[a-z]+$|\.(test|spec)\.[cm]?[jt]sx?$"
)


def requirement_digest(title: str, body: str, globs: Sequence[str]) -> str:
    """12 hex digits over what the task asked for: its title, body and declared files."""
    text = "\x00".join([title, body, *sorted(globs)])
    return content_digest(text, errors="surrogatepass", length=12)


def item_digest(it: Item) -> str:
    return requirement_digest(it.title, it.body, it.globs)


def git_facts(repo: Path, sha: str, it: Item) -> dict[str, Any]:
    """The ledger written at completion: requirement digest + what the landing changed.

    `files` is empty (and `files_known` false) when there is no sha or git could not list
    it: a missing fact is recorded as missing, never as "no files changed".
    """

    facts: dict[str, Any] = {"req": item_digest(it), "files_known": False}
    if not sha:
        return facts
    # `git_paths` reads -z bytes: plain `--name-only` C-quotes a non-ASCII name into text
    # that names no file, and the log cannot be corrected afterwards.
    listed = git_paths(repo, "show", "--name-only", "--format=", "-m", "--first-parent", sha)
    if listed is None:
        return facts
    # The queue's own bookkeeping (event shards, the derived index, machine-local state)
    # rides along in almost every landing and is not the work. Config, rules and prompts
    # under `.ddflow/` ARE deliverables a task may own, so they stay.
    files = sorted({f for f in listed if f.strip() and not f.startswith(QUEUE_STATE)})
    facts.update(
        files_known=True,
        files_total=len(files),
        files=files[:MAX_FILES],
        tests=[f for f in files if _TEST.search(f)][:MAX_FILES],
    )
    return facts


def _gate_rows(it) -> dict[str, dict[str, Any]]:
    return {
        g: {"outcome": r.outcome, **({"reason": r.reason[:200]} if r.reason else {})}
        for g, r in sorted(it.gates.items())
    }


def _amendments(later: Sequence[Event], item_id: str) -> list[dict[str, Any]]:
    """The edits made to the item after it was completed."""
    return [
        {"at": ev.ts, "by": ev.agent, "fields": sorted(k for k in ev.data if k != "id")}
        for ev in later
        if ev.subject == item_id and ev.kind.endswith(".updated")
    ]


def _done_rows(stored: dict[str, Any]) -> dict[str, Any]:
    """What was done, from the ledger stored with the completion."""
    return {
        "files_known": bool(stored.get("files_known")),
        "files_total": stored.get("files_total", 0),
        "files": list(stored.get("files") or []),
        "tests": list(stored.get("tests") or []),
    }


def _na_of(raw: Any) -> dict[str, str]:
    """The `not_applicable` {gate: why} an `item.completed` carries; {} for none or a shape
    this reader does not know (an additive key must never break an older or newer log)."""
    return {str(g): str(w) for g, w in raw.items()} if isinstance(raw, dict) else {}


def override_by(stamp: dict[str, Any]) -> str:
    """Who set a completion's unmet conditions aside, in words (B650483d96e): the standing
    rule that answered (and its ask), the operator approval that was spent, or --force.
    ``stamp`` is a mapping holding the approval under ``"approval"`` -- the completion
    event's data, or the stamp `complete` builds; no ``approval`` there means --force."""
    a = stamp.get("approval") or {}
    if not a:
        return "--force"
    ask = f" ({a['ask']})" if a.get("ask") else ""
    if a.get("via") == "policy" and a.get("policy"):
        return f"standing rule {a['policy']}{ask}"
    return f"approval{ask} by {a.get('approved_by') or 'an approver'}"


def overrider(data: dict[str, Any]) -> str:
    """A completion event's ``override_by``; for an event recorded before the field existed,
    the same words derived from its approval stamp ("" when it set nothing aside)."""
    if not data.get("forced"):
        return ""
    return str(data.get("override_by") or override_by(data))


def completion_sha(done: Event, now: Item | None, events: Sequence[Event], item_id: str) -> str:
    """The completion's current SHA: corrections win, otherwise explicit sha or landing."""
    corrected = any(
        ev.kind == "record.corrected"
        and ev.subject == item_id
        and isinstance(ev.data.get("fields"), dict)
        and "sha" in ev.data["fields"]
        for ev in events
    )
    completed = str(done.data.get("sha") or "")
    current = str(now.merged_sha if now is not None else "")
    return current if corrected else (completed or current)


def build(events: Sequence[Event], item_id: str) -> dict[str, Any] | None:
    """The ledger of one completed item, or None when it was never completed."""
    # Only this item's own events: its state at completion depends on nothing else, another
    # item's reopen or completion must not move this one's, and a sweep over hundreds of
    # items must not fold the whole log twice for each of them.
    events = [ev for ev in events if ev.subject == item_id]
    idx = max(
        (i for i, ev in enumerate(events) if ev.kind == "item.completed"),
        default=-1,
    )
    if idx < 0:
        return None
    if any(ev.kind == "item.reopened" for ev in events[idx + 1 :]):
        return None  # sent back by verification: not completed until it is completed again
    done = events[idx]
    it = fold(events[: idx + 1], strict=False).items.get(item_id)
    if it is None:
        return None
    stored = done.data.get("ledger") if isinstance(done.data.get("ledger"), dict) else {}
    gates = _gate_rows(it)
    amendments = _amendments(events[idx + 1 :], item_id)
    now = fold(events, strict=False).items.get(item_id)
    at_completion = stored.get("req") or item_digest(it)  # the folded item IS completion-time
    drifted = bool(now and item_digest(now) != at_completion)
    sha = completion_sha(done, now, events[idx + 1 :], item_id)
    return {
        "completed_at": done.ts,
        "completed_by": done.agent,
        # Read the corrected item projection: the original completion event stays append-only,
        # so ``correct --field sha`` must be visible here without rewriting that event.
        "sha": sha,
        "forced": bool(done.data.get("forced")),
        # B650483d96e: who set the conditions aside; older events carry none (said "forced").
        "override_by": overrider(done.data),
        "imported": bool(done.data.get("imported")),
        "import_evidence": str(done.data.get("evidence") or "")[:200],
        "overridden": list(done.data.get("overridden") or []),
        "requirement": {
            "title": it.title,
            "digest": at_completion,
            "globs": list(it.globs),
            "needs": list(it.needs),
            "body": it.body,
            "body_chars": len(it.body),
        },
        "done": _done_rows(stored),
        "gates": gates,
        "skipped": sorted(g for g, v in gates.items() if v["outcome"] == "skipped"),
        "changelog": done.data.get("changelog") or {},
        "not_applicable": _na_of(done.data.get("not_applicable")),
        "amendments": amendments,
        "requirement_changed_after": drifted,
        "reconstructed": not stored,
    }


def summary(ledger: dict[str, Any], files_shown: int = 8) -> dict[str, Any]:
    """The compact form `show` carries: counts and the first few files, not the lists."""
    d = ledger["done"]
    return {
        "completed_at": ledger["completed_at"],
        "sha": ledger["sha"],
        "requirement": ledger["requirement"]["digest"],
        "files_known": d["files_known"],
        "files_total": d["files_total"],
        "files": d["files"][:files_shown],
        "tests": len(d["tests"]),
        "skipped_gates": ledger["skipped"],
        "forced": ledger["forced"],
        "amendments": len(ledger["amendments"]),
        "requirement_changed_after": ledger["requirement_changed_after"],
        "reconstructed": ledger["reconstructed"],
        # Only when something was excused: a completion with nothing excused shows exactly
        # what it always did.
        **({"not_applicable": ledger["not_applicable"]} if ledger["not_applicable"] else {}),
    }
