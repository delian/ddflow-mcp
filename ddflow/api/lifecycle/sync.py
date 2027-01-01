"""`sync`: bring an item's branch up to date with its recorded base, safely.

Part of `ddflow.api.lifecycle` by file, not by import: the declared command calls this
module, so no registry names it. The calculation is `services.branchsync`."""

from __future__ import annotations

from pathlib import Path

from ...core import outcome as O
from ...infra import worktree as W
from ...services import autosync as AS
from ...services import branchsync as BS
from ...services import testscope as TSC
from ...services.completion import changed_paths
from ...services.completion import review_fresh as RF
from ...services.gates import load_gates
from ...services.gates import outcomes as GO
from ...services.pipeline_diff import effective_pipeline
from .._base import _load


def sync(
    repo: Path,
    *,
    item: str = "",
    check: bool = False,
    keep_local: bool = False,
    agent: str = "",
    called_from=None,
) -> O.Outcome:
    _log, cfg, st = _load(repo, agent)
    if item:
        it = st.items.get(item)
        if it is None or it.removed:
            return O.failed("sync", f"no such item {item!r}")
    else:
        it = BS.tree_item(st, repo, _here(called_from))
        if it is None:
            return O.failed(
                "sync", "this is not an item's worktree: name the item, `ddflow sync ITEM`"
            )
    if not it.worktree:
        return O.failed("sync", f"{it.id} has no worktree to bring up to date")
    return _sync_item(_log, cfg, st, repo, it, check=check, keep_local=keep_local)


def auto_sync(repo: Path, item: str, when: str, *, agent: str = "") -> O.Outcome | None:
    """The automatic sync (`[worktree] auto_sync`) of ``item``'s own worktree, or None when it
    does not apply: switched off or the wrong moment, no live tree, or the primary checkout.
    Otherwise the `sync` outcome: ``merged``/``rebased`` brought the base in, ``conflict`` and
    ``refused`` left the tree as it was and say why; ``current`` is nothing to do."""
    _log, cfg, st = _load(repo, agent)
    it = st.items.get(item)
    if it is None or it.removed or not it.worktree or not AS.wanted(cfg, when):
        return None
    tree = W.load_path(repo, it.worktree)
    if not AS.usable(repo, tree):
        return None
    return _sync_item(
        _log,
        cfg,
        st,
        repo,
        it,
        check=False,
        keep_local=False,
        strategy=cfg.worktree.auto_sync_strategy,
    )


def note_on_claim(repo: Path, item: str, wt, agent: str) -> None:
    """At a claim, bring a bound, EXISTING tree up to its base once (`[worktree] auto_sync`); a
    conflict or a refusal leaves the tree as it was and is told in the claim's `sync_warn`."""
    if wt is None or wt.created:
        return
    got = auto_sync(repo, item, "claim", agent=agent)
    if got is not None and got.data.get("status") in ("conflict", "refused"):
        wt.sync_note = f"auto-sync: {got.reason or got.data.get('text', '')}"


def _sync_item(
    _log, cfg, st, repo: Path, it, *, check: bool, keep_local: bool, strategy: str = "merge"
) -> O.Outcome:
    tree = W.load_path(repo, it.worktree)
    r = BS.sync(
        repo,
        cfg,
        tree,
        it.base,
        list(it.globs),
        check=check,
        keep_local=keep_local,
        strategy=strategy,
    )
    data = {
        "item": it.id,
        "base": r.base,
        "status": r.status,
        "behind": r.behind,
        "code_behind": r.code_behind,
        "touching_globs": r.relevant,
        "pin_files": r.merged_pins,
        "conflicts": r.conflicts,
        "dirty": r.dirty,
        "detail": r.detail,
        "aborted": r.aborted,
        "kept_copy": r.kept_copy,
        "kept_files": r.kept_files,
        "merged_files": r.merged_files,
        "left_over": r.left_over,
        "merge_back": r.merge_back,
    }
    if r.status in ("merged", "rebased"):
        notes = GO.stale_evidence_detail(st, cfg, it.id, tree, landed="HEAD")
        # a judged gate is stale only when the item's OWN files moved, not for main's work
        own = changed_paths(repo, it)
        notes = RF.refine_item_notes(repo, cfg, it, tree, "HEAD", own, notes)
        unverified = {n.gate for n in notes if n.unverified}
        stale = {n.gate for n in notes if not n.unverified and not n.reused}
        recorded = {g for g, rec in it.gates.items() if rec.outcome == "passed"}
        data["gates_valid"] = sorted(recorded - stale - unverified)
        data["gates_stale"] = sorted(recorded & stale)
        # A gate recorded failed/unavailable/partial/skipped was never green: not "valid".
        data["gates_not_passing"] = sorted(g for g, r in it.gates.items() if r.outcome != "passed")
        data["gates_unverified"] = sorted(recorded & unverified)
        _log.append(
            "branch.synced",
            it.id,
            {
                "base_sha": r.base_sha,
                "commits": r.commits,
                "relevant": r.relevant,
                "gates_valid": data["gates_valid"],
                "gates_stale": data["gates_stale"],
            },
        )
    text = _text(r, data)
    if "ci" in data.get("gates_valid", ()) and _unit_tests_need_ci(repo, cfg, st, it, tree):
        text += f" Run `ddflow gate run {it.id} ci` before `unit_tests` to check the synced head."
    if r.left_over:
        text += f"\nYour uncommitted work is back, but {r.left_over}."
    if r.kept_copy:
        text += _kept(r, cfg.worktree.salvage_keep_days)
    if r.status in ("refused", "conflict"):
        return O.refused("sync", text, **data)
    if r.status in ("unknown", "current"):
        return O.nothing("sync", text, **data)
    return O.ok("sync", text=text, **data)


#: the files an answer names before it only counts them
_SHOWN = 20


def _named(files: list[str]) -> str:
    more = f"\n  and {len(files) - _SHOWN} more" if len(files) > _SHOWN else ""
    return "".join(f"\n  {p}" for p in files[:_SHOWN]) + more


def _kept(r: BS.SyncResult, days: int) -> str:
    """Where the uncommitted work is that did not go back as it was, and what to do with it."""
    text = ""
    if r.kept_files:
        text += (
            "\nNOT PUT BACK: your uncommitted work on these files, which changed here meanwhile, do "
            "not merge, or could not be staged again. The tree has the other version, or yours "
            f"without what was staged:{_named(r.kept_files)}\nTake over from "
            f"{r.kept_copy} what is still needed: `files/` as it was in the tree, `staged/` what "
            "was staged, `met/` what was written to the tree's version meanwhile; one that is in "
            "none of them you had deleted."
        )
    if r.merged_files:
        text += (
            f"\nYour uncommitted work on these files was merged with `{r.base}`'s change without a "
            f"conflict, so check them:{_named(r.merged_files)}\nAs they were: "
            f"{r.kept_copy}/files/, and what was staged of them in staged/."
        )
    rule = f"; `ddflow cleanup --apply` does it after {days} days" if days else ""
    return f"{text}\nRemove that folder when you need it no more{rule}."


def _unit_tests_need_ci(repo: Path, cfg, st, it, tree: Path) -> bool:
    if "unit_tests" not in effective_pipeline(repo, cfg, it):
        return False
    gate = load_gates(repo, cfg).get("unit_tests")
    return gate is not None and TSC.unit_tests_scope(cfg, st, it, gate.command, tree).needs_ci


def _here(called_from) -> Path:
    """The checkout the caller stands in (a linked worktree, not the primary)."""
    start = Path(called_from) if called_from else Path.cwd()
    top = W.git(start, "rev-parse", "--show-toplevel")
    return Path(top.out) if top.ok and top.out else start


def _text(r: BS.SyncResult, d: dict) -> str:
    if r.status == "current" and r.behind:
        return (
            f"{d['item']} is up to date with `{r.base}` in code: behind by {r.behind} commit(s) "
            f"({r.code_behind} touch code); {r.detail}."
        )
    if r.status == "current":
        return f"{d['item']} is up to date with `{r.base}`."
    if r.status == "unknown":
        return f"could not tell how far {d['item']} is behind `{r.base}`: {r.detail}"
    if r.status == "refused":
        files = "".join(f"\n  {p}" for p in r.dirty[:20])
        return f"not synced: {r.detail}{files}"
    if r.status == "conflict":
        lines = "".join(
            f"\n  {p}  (last changed on `{r.base}` by {w})" for p, w in r.conflicts.items()
        )
        return (
            f"merge of `{r.base}` conflicts; "
            + (
                f"aborted, {d['item']}'s branch is as it was. "
                if r.aborted
                else f"ABORT FAILED, the tree may be mid-merge: {r.detail.splitlines()[-1]} "
            )
            + f"Conflicting files:{lines}"
        )
    head = (
        f"{d['item']} is {r.behind} commit(s) behind `{r.base}` ({r.code_behind} touch code); "
        f"{r.relevant} touch its globs."
    )
    if r.status == "behind":
        note = BS.merge_back_note(r.merge_back)
        tail = f" `ddflow sync {d['item']}` merges them."
        if note:
            tail = f" {note}." + tail
        return head + tail
    pins = f" Pin files settled: {', '.join(r.merged_pins)}." if r.merged_pins else ""
    valid, stale = d.get("gates_valid", []), d.get("gates_stale", [])
    unver = d.get("gates_unverified", [])
    extra = f"; could not be checked: {', '.join(unver)}" if unver else ""
    return (
        f"{'rebased ' + d['item'] + ' onto' if r.status == 'rebased' else 'merged'} `{r.base}`"
        f"{'' if r.status == 'rebased' else ' into ' + d['item']}: {r.behind} commit(s) "
        f"({r.code_behind} touch code), {r.relevant} touching its globs."
        f"{pins} Recorded gates still valid: {', '.join(valid) or 'none'}; stale: {', '.join(stale) or 'none'}{extra}."
    )
