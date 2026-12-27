"""Onboarding, in the layer the surfaces call.

Dependency direction: surfaces -> api -> services. `onboard` dispatches by stage name,
so the CLI and the MCP tool offer the same six without either parsing the other's
output. Every acting stage PROPOSES unless `apply` says otherwise, and an unapplied
stage still returns its report -- that report is the product.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from ..adapters.env import DEFAULT as ENV
from ..config import Config
from ..core import outcome as O
from ..services import adopt as AD
from ..services import file_consent as FC
from ..services import harness as HS
from ..services import harness_suspend as HSU
from ..services import harnessreg as HR
from ..services import importer_harness as MH
from ..services import legacy as LG
from ..services import onboard as ON
from ..services import onboard_tests as OT
from ..services import onboard_verify as OV
from ..services.adopt import Refused
from ..services.enforce import NEWER_HINT
from ._base import _load
from .harness import best_level

#: The stages that probe the project through `ddflow` itself and so need a git repository.
_NEEDS_GIT = ("status", "preflight", "verify")
#: The stages in the prompt's own order; the CLI choices and MCP enum come from here.
STAGES = ("status", "preflight", "legacy", "memory", "test-gate", "verify", "harness")


def preflight(
    repo: Path, *, apply: bool = False, only: Sequence[str] = (), agent: str = ""
) -> O.Outcome:
    """Report leftover worktrees, branches and stashes; `apply` removes the merged ones.

    The report IS the product when `apply` is false: an unmerged branch is not ours to
    delete, and the operator decides whether to land it, import it (`ddflow_import`
    proposes unmerged branches) or leave it. With `apply`, `only` is the operator's
    approval: empty removes everything the report marked `remove`; a list removes
    exactly those names (a name not marked remove is refused, never acted on). A
    removal that failed is a FAILED outcome, not a success line to parse.
    """
    leftovers = ON.preflight(repo)
    data = {"leftovers": [item.to_dict() for item in leftovers], "text": ON.render(leftovers)}
    if not leftovers:
        return O.nothing("onboard.preflight", str(data["text"]), **data)
    if not apply:
        return O.ok("onboard.preflight", **data)
    results = ON.apply(repo, list(only) if only else None, agent=agent)
    removed = [r for r in results if r["outcome"] == "removed"]
    refused = [r for r in results if r["outcome"] == "refused"]
    failed = [r for r in results if r["outcome"] == "failed"]
    remaining = [item.to_dict() for item in ON.preflight(repo)]
    if failed:
        return O.failed(
            "onboard.preflight",
            "; ".join(str(r.get("detail", r["name"])) for r in failed),
            **data,
            removed=removed,
            refused=refused,
            failed=failed,
            remaining=remaining,
        )
    if refused:
        # An approval naming nothing, or a tree someone holds, is not done: exit 3 with
        # the rows, never 0 (B32be97b560). What was removed is still reported.
        return O.refused(
            "onboard.preflight",
            "; ".join(f"{r['name']}: {r.get('detail', '')}" for r in refused),
            **data,
            removed=removed,
            refused=refused,
            failed=[],
            remaining=remaining,
        )
    return O.ok(
        "onboard.preflight",
        **data,
        removed=removed,
        refused=[],
        failed=[],
        remaining=remaining,
    )


def _verification(kind: str, *, suite: bool, repo: Path) -> O.Outcome:
    """`status` and `verify` are one report over the same checks; only whether the suite
    runs and the outcome's kind differ."""
    report = OV.verify(repo, suite=suite)
    text = report.render()
    data = {
        "checks": [
            {"name": c.name, "outcome": c.outcome, "detail": c.detail} for c in report.checks
        ],
        "text": text,
    }
    if report.passed:
        return O.ok(kind, **data)
    return O.failed(kind, "; ".join(c.name for c in report.problems), **data)


def status(repo: Path) -> O.Outcome:
    """The standing drift report: every check, none of the suite, none of the writes."""
    return _verification("onboard.status", suite=False, repo=repo)


def legacy(repo: Path, *, apply: bool = False, accept: Sequence[str] = ()) -> O.Outcome:
    """Rulebook cutover proposals; `apply` freezes the imported files the operator approved.

    The report names the freeze CANDIDATES (the files the import consumed): with no
    `accept`, apply approves that whole list; with names, only those, and a name that is
    not an imported file is refused rather than silently dropped (reviews on 2130b17).
    """
    _log, _cfg, state = _load(repo)
    imported = LG.imported_files(state)
    proposals = LG.scan(repo, imported)
    text = LG.render(proposals)
    if imported:
        text = f"{text}\nfreeze candidates ({len(imported)}): {', '.join(imported)}"
    data = {
        "proposals": [p.__dict__ for p in proposals],
        "freeze_candidates": imported,
        "text": text,
    }
    if not apply:
        if not proposals and not imported:
            return O.nothing("onboard.legacy", text, **data)
        return O.ok("onboard.legacy", **data)
    chosen, unmatched = ON.select_accepted(imported, accept, lambda n: (n,))
    refused = [
        {"name": n, "kind": "file", "outcome": "refused", "detail": "not an imported file"}
        for n in unmatched
    ]
    if not chosen:
        if not refused:
            return O.nothing("onboard.legacy", "nothing was imported to freeze", **data)
        return O.refused("onboard.legacy", "nothing approved to freeze", **data, refused=refused)
    actions = LG.freeze(repo, chosen)
    refused_actions = [str(a) for a in actions if isinstance(a, Refused)]
    if refused_actions:
        # freeze() can REFUSE to arm the ratchet (a malformed marker block, YAML that
        # will not parse, a foreign generated test). That is a failure, not a success
        # line to mix into the actions (roborev on c61278a4).
        # ... unless the refusal is a block a NEWER ddflow wrote: exit 3, upgrade (D-compat 2).
        kind = O.refused if any(NEWER_HINT in a for a in refused_actions) else O.failed
        return kind(
            "onboard.legacy", "; ".join(refused_actions), **data, actions=actions, refused=refused
        )
    return O.ok("onboard.legacy", **data, actions=actions, refused=refused)


def memory(
    repo: Path, *, apply: bool = False, accept: Sequence[str] = (), agent: str = ""
) -> O.Outcome:
    """Harness-memory facts: the offer; `apply` records the approved ones, once.

    `accept` matches a fact's ident or its source file; a name that matches nothing is
    refused and, when that leaves nothing approved, the outcome is REFUSED -- a typo
    must not read as a successful import (reviews on 2130b17).
    """
    log, cfg, state = _load(repo, agent)
    scan, kept, duplicates = MH.propose(repo, state=state, cfg=cfg)
    text = MH.render(scan, kept, duplicates)
    data = {
        "kept": [
            {"ident": f.ident, "title": f.title, "source": f.source, "body": f.body} for f in kept
        ],
        "duplicates": [
            {"ident": d.found.ident, "of": d.of, "identical": d.identical} for d in duplicates
        ],
        "problems": list(scan.problems),
        "text": text,
    }
    if not apply:
        if not kept and not duplicates and not scan.problems:
            return O.nothing("onboard.memory", text, **data)
        return O.ok("onboard.memory", **data)
    matched, unmatched = ON.select_accepted(kept, accept, lambda f: (f.ident, f.source))
    refused = [
        {"name": n, "kind": "fact", "outcome": "refused", "detail": "no offered fact has this name"}
        for n in unmatched
    ]
    if accept and not matched:
        return O.refused("onboard.memory", "nothing approved to record", **data, refused=refused)
    # no `state`: `apply` judges by the log as it is under its lock, not by the offer's read
    actions = MH.apply(log, matched, cfg=cfg)
    return O.ok(
        "onboard.memory",
        **data,
        approved=[f.ident for f in matched],
        actions=actions,
        refused=refused,
    )


def test_gate(repo: Path) -> O.Outcome:
    """How the project tests itself, measured in a detached clean tree; propose only."""
    report = OT.propose(repo)
    text = OT.render(report)
    data = {
        "text": text,
        "notes": list(report.notes),
        "known_failures": list(report.known_failures),
    }
    if report.runner is None:
        return O.nothing("onboard.test-gate", text, **data)
    return O.ok("onboard.test-gate", **data)


def verify(repo: Path) -> O.Outcome:
    """Every probe including the suite; a check that could not run is not a pass."""
    return _verification("onboard.verify", suite=True, repo=repo)


def _without_suspended(repo: Path, named: list[str]) -> tuple[list[str], list[str]]:
    """`(agents to onboard, notes)`: a SUSPENDED harness (`[harness].suspended`) is neither
    offered nor changed, it is said."""
    # Only a KNOWN harness is held back: an unknown name stays in `want`, so it is still
    # refused as "no harness" and a typo in the knob hides nothing.
    off = {w for w in HSU.suspended_ids(Config.load(repo)) if HR.get(w) is not None}
    return [w for w in named if w not in off], HSU.notes([w for w in named if w in off])


def harness(
    repo: Path, *, apply: bool = False, accept: Sequence[str] = (), agent: str = ""
) -> O.Outcome:
    """Onboard the named agents (default: every one this project was adopted for): report
    whether the server is registered (``ddflow adopt`` registers it), approve it where the
    agent needs that, install hooks at the best ladder level the agent supports, and say
    which level that is. Proposes unless ``apply``; ``apply`` fails while any step is open."""
    adopted = set(AD.adopted_agents(repo))
    named = list(accept) or [h.id for h in HR.load() if h.id in adopted]
    want, paused = _without_suspended(repo, named)
    unknown = [w for w in want if HR.get(w) is None]
    if unknown:
        return O.failed(
            "onboard.harness", f"no harness {', '.join(unknown)}; known: {', '.join(HR.ids())}"
        )
    if not want and paused:
        return O.ok("onboard.harness", harnesses=[], text="\n".join(paused))
    if not want:
        return O.nothing("onboard.harness", "no agent adopted here: name one with --accept <id>")
    files = FC.hook_files(want) + FC.approval_files(want) if apply else []
    consent = FC.begin(repo, repo, files, agent)
    if consent.why:
        return O.refused("onboard.harness", consent.why, harnesses=[], text=consent.why)
    rows, lines = [], []
    for w in want:
        h = HR.get(w)
        steps = HS.onboard_steps(repo, h, apply=apply)
        level = best_level(h)
        rows.append({"id": w, "level": level, "steps": steps})
        lines.append(f"{w}: best level {level}")
        lines += [f"  {s['step']:<8} {s['status']:<8} {s['detail']}" for s in steps]
    data = {"harnesses": rows, "text": "\n".join([*lines, *paused, *consent.record()])}
    open_ = [s for r in rows for s in r["steps"] if s["status"] in ("todo", "refused", "unknown")]
    if apply and open_:
        return O.failed("onboard.harness", f"{len(open_)} step(s) not done", **data)
    return O.ok("onboard.harness", **data)


def _not_a_repository(repo: Path) -> bool:
    """True when neither a ``.git`` nor a bare repository (``HEAD``, ``objects`` and ``refs``,
    which is what git itself requires of a git directory) exists at or above ``repo``.

    The filesystem, not a `git` call: a call would be one more program invocation to
    guard, git's message changes with the locale, and a repository git merely refuses to
    open (dubious ownership, a permissions error) HAS a ``.git``, so it is not told to
    `git init`: the stage runs and reports what its probes find."""
    here = repo.resolve()
    # git does not look in or above a GIT_CEILING_DIRECTORIES entry; neither does this (the
    # project's temp folder is one, so a fixture below it is not "in" the project's repository)
    ceilings = {
        str(Path(c).resolve()) for c in (ENV.get("GIT_CEILING_DIRECTORIES") or "").split(":") if c
    }
    seen = []
    for d in (here, *here.parents):
        if str(d) in ceilings:
            break
        seen.append(d)
    return not any(
        (d / ".git").exists()
        or ((d / "HEAD").is_file() and (d / "objects").is_dir() and (d / "refs").is_dir())
        for d in seen
    )


def onboard(
    repo: Path,
    *,
    stage: str = "status",
    apply: bool = False,
    accept: Sequence[str] = (),
    agent: str = "",
) -> O.Outcome:
    """`stage` -> its report; unknown stages are refused with the list, never guessed."""
    if stage in _NEEDS_GIT and _not_a_repository(repo):
        # Before any probe: the probes run `ddflow brief` underneath, which writes
        # .ddflow/local state and then fails with a raw GitError.
        msg = f"{repo} is not a git repository: run `git init` there first, then onboard"
        return O.failed(f"onboard.{stage}", msg, text=msg)
    if stage == "status":
        return status(repo)
    if stage == "preflight":
        return preflight(repo, apply=apply, only=accept, agent=agent)
    if stage == "legacy":
        return legacy(repo, apply=apply, accept=accept)
    if stage == "memory":
        return memory(repo, apply=apply, accept=accept, agent=agent)
    if stage == "test-gate":
        return test_gate(repo)
    if stage == "verify":
        return verify(repo)
    if stage == "harness":
        return harness(repo, apply=apply, accept=accept, agent=agent)
    return O.refused(
        "onboard",
        f"unknown stage {stage!r}; one of: {', '.join(STAGES)}",
        text=f"unknown stage {stage!r}; one of: {', '.join(STAGES)}",
    )
