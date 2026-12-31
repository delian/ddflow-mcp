"""The advisory notes of a completion verdict: stale notes, the README report, unmerged branches and coverage (split out of `rules.py`, r-small-files)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from ...config import Config
from ...core.admission import is_shared
from ...core.model import Item, State
from ...infra import worktree as W
from .. import logblobs as LB
from ..gates.evidence import commit_tree_entries, worktree_entries
from ..gates.reviewed_paths import ignorable
from ..gates.stale_why import StaleNote
from ..gates.testcmd import coverage_of
from ..review_reuse import DELTA, classify, own_patch_id, shown_names
from ._changed import changed_paths


def _reuse_note(
    note: StaleNote,
    recorded: dict,
    changed: list[str],
    entries,
    own_id: str,
    ignore: Sequence[str],
    docs: Sequence[str],
) -> StaleNote:
    """A review gate's note under `[locks].review_reuse` = disjoint: kept (``reused`` carries the
    reason), narrowed to the overlapping files (a delta), or the note as it was when git cannot
    tell (fail closed). Extracted so `refine_stale_notes` stays under the complexity ratchet."""
    decision = classify(recorded, changed, entries, own_id, ignore, docs)
    if decision.verdict in (DELTA, "stale"):
        return replace(note, why=decision.why)
    if decision.verdict != "keep":
        return note
    return StaleNote(note.gate, "", reused=decision.why)


def _refine_disjoint(
    notes: list,
    it: Item,
    cwd: Path,
    landed: str,
    changed: list[str] | None,
    ignore: Sequence[str],
    docs: Sequence[str],
) -> list:
    """The `[locks].review_reuse` = disjoint classification of the stale notes: kept (``reused``
    carries why), narrowed to the overlapping files (a delta), or the note as it was when git
    cannot tell (fail closed). A separate function so `refine_stale_notes` stays below the
    complexity ratchet."""
    tip = landed if landed and landed != "HEAD" else (getattr(it, "branch", "") or "HEAD")
    own_id = own_patch_id(cwd, getattr(it, "base", "") or W.default_branch(cwd), tip, changed or [])
    entries = None
    out = []
    for note in notes:
        rec = it.gates.get(note.gate)
        recorded = (LB.full(rec.evidence or {}).get("reviewed_paths") if rec else None) or None
        if note.unverified or not isinstance(recorded, dict):
            out.append(note)
            continue
        if entries is None:
            entries = commit_tree_entries(cwd, landed) if landed else worktree_entries(cwd)
        if entries is None:
            out.append(note)
            continue
        out.append(_reuse_note(note, recorded, changed, entries, own_id, ignore, docs))
    return out


def _review_candidates(it: Item, covered: set[str], changed: list[str] | None) -> list[StaleNote]:
    """Passed review gates with a usable input snapshot and changed set to compare."""
    if changed is None:
        return []
    return [
        StaleNote(gate, "")
        for gate, rec in it.gates.items()
        if gate not in covered
        and rec
        and rec.outcome == "passed"
        and LB.full(rec.evidence or {}).get("review_kind")
        and isinstance(LB.full(rec.evidence or {}).get("reviewed_paths"), dict)
        and LB.full(rec.evidence or {}).get("reviewed_paths")
    ]


def _drop_unchanged_candidates(notes: list, candidates: list[StaleNote]) -> list[StaleNote]:
    """Drop synthetic candidates disjoint classified as unchanged, never as reuse evidence."""
    synthetic = {note.gate for note in candidates}
    return [note for note in notes if note.gate not in synthetic or note.why or note.unverified]


def refine_stale_notes(
    notes: list,
    it: Item,
    cwd: Path,
    landed: str,
    changed: list[str] | None,
    ignore: Sequence[str] = (),
    docs: Sequence[str] = (),
    reuse: str = "off",
):
    """Narrow the "passed on a different tree" notes of review gates to the item's own paths
    (B-complete-different-tree-note-noisy). A round records `reviewed_paths` -- the content of
    the files the item changed -- so a merge of main, an event-log commit or an edit to a file
    the item never touched is not a different tree FOR THE REVIEW: its note is dropped, and one
    that stays names the paths that moved. Anything not comparable (no snapshot, the changed
    set or the tree unreadable, an unverified note) keeps its note as it was. A file the round
    did not review that matches ``ignore`` (`[review].triage_ignore_globs`: tests) and a file
    matching ``docs`` (`[review].doc_globs`: wording, bug Bb89ff23f21) are not a difference, as
    they are not at triage.

    ``reuse`` is `[locks].review_reuse` (default `off`): `disjoint` also classifies a dropped
    note as a reuse -- the item's own change is unchanged (`git patch-id --stable`) and the
    files main changed are disjoint from the reviewed files, so the review is KEPT and returned
    as a note with ``reused`` set (record why); an overlap returns the note narrowed to the
    overlapping files (a delta); anything git cannot tell keeps the note whole (fail closed)."""
    # A matching whole-tree digest produces no generic note even when a commit landed
    # mid-review. Seed usable passed review candidates before either refinement policy;
    # legacy records without reviewed_paths and unknown changed sets stay as they were.
    covered = {note.gate for note in notes}
    candidates = _review_candidates(it, covered, changed)
    notes = [*notes, *candidates]
    if reuse == "disjoint":
        refined = _refine_disjoint(notes, it, cwd, landed, changed, ignore, docs)
        return _drop_unchanged_candidates(refined, candidates)
    entries = None
    out = []
    for note in notes:
        rec = it.gates.get(note.gate)
        recorded = (LB.full(rec.evidence or {}).get("reviewed_paths") if rec else None) or None
        if note.unverified or not isinstance(recorded, dict) or changed is None:
            out.append(note)
            continue
        if entries is None:
            entries = commit_tree_entries(cwd, landed) if landed else worktree_entries(cwd)
        if entries is None:
            out.append(note)
            continue
        candidates = recorded.keys() | set(changed)
        gone = {p for p in candidates if p not in entries}
        moved = sorted(
            p
            for p in candidates
            if recorded.get(p) != (" ".join(entries[p]) if p in entries else "")
            and not ignorable(p, recorded, ignore, docs, gone)
        )
        if moved:
            out.append(
                replace(
                    note,
                    why=f"the files it reviewed or this item changes differ: {shown_names(moved)}",
                )
            )
    return out


#: Sits in the blocker `_own_branch_unmerged` writes: what `flow.pre_merge_blockers` drops.
UNMERGED_BLOCKER = "has commits not merged into"


def unlanded_branch(cfg: Config, it: Item, repo: Path) -> tuple[str, str]:
    """(branch, base) when the item's branch holds commits its base lacks and no landing carried,
    else two "". The branch is its own, or for an item claimed without a worktree the one `merge`
    landed it from (on the merge gate's record). Git unable to answer is treated as unmerged: a
    conservative answer, so an unreadable tree cannot silently drop work."""
    landed = it.gates.get("merge")
    branch = it.branch or (landed.evidence.get("branch", "") if landed and it.merged_sha else "")
    if it.kind == "phase" or not branch or it.promote_to:
        return "", ""
    base = (
        it.base
        if it.base and W.git(repo, "rev-parse", "--verify", "--quiet", it.base).ok
        else (cfg.worktree.base_ref or W.default_branch(repo))
    )
    if not W.branch_exists(repo, branch) or W.is_merged(repo, branch, base):
        return "", ""
    return ("", "") if _carried(it, repo, branch, base) else (branch, base)


def _carried(it: Item, repo: Path, branch: str, base: str) -> bool:
    """Whether a landing carried what ``branch`` holds although ancestry does not say so: a branch
    still at the tip `merge` (or the forge) landed is merged, as a squash leaves no ancestry, while
    the base still holds what landed; so is a borrowed one moved back inside that tip. A commit
    added since, or a base rewound past the landing, speaks again."""
    tip = W.rev(repo, branch)
    if it.pr and it.pr.state == "merged" and tip == it.pr.head_sha:
        return True  # the forge's word: its base may be a stack, and not fetched here
    head = it.merged_head
    if not (it.merged_sha and head and W.is_merged(repo, it.merged_sha, base)):
        return False
    return tip == head or (not it.branch and W.is_merged(repo, branch, head))


def _own_branch_unmerged(state: State, cfg: Config, it: Item, repo: Path) -> list[str]:
    """Completing an item whose branch holds unlanded commits (`unlanded_branch`) records the work
    done while those commits never reached the base: a partial land that drops them without notice
    (Bd59dded6a4). The branchless phase is backstopped by `_unmerged_branches`; this is each task's
    own guard."""
    branch, base = unlanded_branch(cfg, it, repo)
    if not branch:
        return []
    borrowed = "" if it.branch else f" --branch {branch}"
    return [
        f"branch {branch} {UNMERGED_BLOCKER} {base}: `ddflow merge {it.id}{borrowed}` "
        f"first, so completing it does not drop them (or `ddflow abandon {it.id} --force` "
        f"to drop them deliberately)"
    ]


README_UNKNOWN = (
    "README check could not run: git could not report this task's diff (no worktree, "
    "branch or landed commit to read, or its base is unreadable), so whether the README "
    "moved is unknown."
)


README_REMEDY = (
    "README not updated: record the section you changed, or "
    "`ddflow gate skip <id> docs --reason ...`"
)


README_KNOBS = (
    "(Fired because a changed path matches [enforce] readme_code_globs and no [enforce] "
    "readme_files moved; internal code that is no user-visible surface is quieted with "
    "`ddflow config --set enforce.readme_code_globs ...` to narrow the paths, or "
    "`enforce.readme_with_code` warn|block|off for the severity. A section you did update "
    "is recorded with `ddflow gate record <id> docs --outcome passed --evidence <section>`.)"
)


def readme_report(
    state: State, cfg: Config, item_id: str, *, repo: Path, cache: dict | None = None
) -> str:
    """The "README not updated" report when a task's diff changed code and not the README;
    `README_UNKNOWN` when git cannot say what changed; else "".

    Decision D-readme-current: a change a user or agent can see updates README.md in the
    same task. A completion CHECK rather than a pipeline gate: a gate in `task_pipeline`
    would be demanded of every task (test-only, docs-only, housekeeping) and its only
    evidence would be an assertion, while whether the README moved is a fact about the
    diff. The recorded reason is the existing `docs` gate outcome -- `gate skip <id> docs
    --reason` or `gate record <id> docs --outcome passed --evidence <section>`.

    Silent when the mode is `off`, the item is not a task, or a `docs` outcome with a
    reason is on record. When git cannot say what changed it returns `README_UNKNOWN`
    (the caller makes that a warning, never a blocker): "nobody looked" is not "no".
    """
    mode = cfg.enforce.readme_with_code
    it = state.items.get(item_id)
    if mode == "off" or it is None or it.removed or it.kind != "task" or it.promote_to:
        return ""
    docs = it.gates.get("docs")
    if docs and (
        (docs.outcome == "skipped" and docs.reason)
        or (docs.outcome == "passed" and LB.full(docs.evidence or {}).get("note"))
    ):
        return ""
    changed = changed_paths(repo, it, cache=cache)
    if changed is None:
        return README_UNKNOWN
    code = [
        p
        for p in changed
        if is_shared(p, cfg.enforce.readme_code_globs) and not _is_test_or_doc_path(p)
    ]
    readmes = _root_anchored(cfg.enforce.readme_files)
    if not code or any(is_shared(p, readmes) for p in changed):
        return ""
    more = f" (+{len(code) - 3} more)" if len(code) > 3 else ""  # noqa: PLR2004
    return (
        f"{README_REMEDY.replace('<id>', item_id)}. Changed: {', '.join(code[:3])}{more}. "
        f"{README_KNOBS.replace('<id>', item_id)}"
    )


def _root_anchored(files: list[str]) -> list[str]:
    """``files`` as root-anchored patterns: git's slashless pattern matches at any depth,
    which made `docs/README.md` count as the project's README."""
    return [f if f.startswith("/") else f"/{f}" for f in files]


_DOC_SUFFIXES = (".md", ".rst", ".adoc", ".txt")


_TEST_DOC_DIRS = ("tests", "test", "__tests__", "spec", "specs", "docs", "doc")


def _is_test_or_doc_path(path: str) -> bool:
    """Never user-visible code, even inside a code glob: a test file (`pkg/tests/x.py`,
    `__tests__/`, `foo.test.ts`, `foo_spec.rb`, conftest.py) or documentation (a docs/ or
    doc/ directory, or a .md/.rst/.adoc/.txt file)."""
    parts = path.split("/")
    name = parts[-1]
    stem = name.rsplit(".", 1)[0]
    return (
        any(d.lower() in _TEST_DOC_DIRS or d.endswith("_tests") for d in parts[:-1])
        or name.startswith("test_")
        or stem.endswith(("_test", "_spec", "_tests"))
        or re.search(r"[a-z0-9](Test|Tests|Spec)$", stem) is not None  # FooTest.java, widgetSpec.js
        or ".test." in name
        or ".spec." in name
        or name == "conftest.py"
        or name.lower().endswith(_DOC_SUFFIXES)
    )


def _coverage_note(it, gaps: list[str]) -> str:
    """Say what each gap IS. ``gaps`` holds `unavailable`, `partial` and `skipped` gates
    (Verdict.coverage_gaps), and one sentence for all of them called a critic that
    reviewed 3 of 6 chunks one that "never ran" -- erasing the half it did
    (B72dd4dde17). A reviewer's partial evidence carries its `coverage`; a
    `partial_exits` gate has none, and its runner's own counts (from the summary lines)
    stand in for it (bug B-gate-status-partial-did-not-run). A skipped gate is named a
    skip, never a run (Bb67dc543b6)."""
    never = [g for g in gaps if it.gate_outcome(g) not in ("partial", "skipped")]
    skipped = [g for g in gaps if it.gate_outcome(g) == "skipped"]
    parts = [f"{', '.join(never)} never ran"] if never else []
    parts += [f"{', '.join(skipped)} skipped"] if skipped else []
    for g in gaps:
        if it.gate_outcome(g) == "partial":
            # `is None`/`== ""`, not falsiness: a coverage of 0 is a figure, and the
            # most important one to show.
            coverage = it.gates[g].evidence.get("coverage")
            if coverage is None or coverage == "":
                coverage = coverage_of(it.gates[g].evidence or {})
            figure = " unknown" if coverage is None or coverage == "" else f": {coverage}"
            parts.append(f"{g} ran only partially (coverage{figure})")
    return "; ".join(parts) + " — recorded as a coverage gap, not as a pass."
