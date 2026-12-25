"""Main as a first-class state: ``green``, ``red`` or ``unknown`` (DX-main-red-state).

Nothing is stored here (r-derive-dont-store): the state is read off what already records main's
health, and every reader (`ddflow main`, status, the brief, the digest, `merge`) calls the one
function.

* **Suite evidence**: the newest COMPLETE whole-suite record of `baseline_store` for main's head
  or an ancestor at most ``[baseline].max_behind`` commits back. The failing ids of that record
  are split against the newest complete record before it: an id failing in both is *known red*,
  an id failing only in the newer record is *new*. The first record of a history is its own
  baseline (everything in it is known red). Main is red when an id is new.
* **Check evidence**: the streak of failed post-merge checks (`ci.result` of stage ``merge`` or
  ``schedule``, the check `ddflow merge` runs, which files `Bci-*` bugs). A pass counts as
  *green* only when the post-merge command runs the tests (``[ci].on_merge = "full"``): a lint
  pass says nothing about the suite, and "green" must not claim it.
* A red main stays red until the bug filed for it is closed (a fix claims a regression test) or
  a later check passes; ``unknown`` is the honest answer when nothing speaks for the head.

``merge_verdict`` is what ``[merge].when_main_red`` makes of that for one landing.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..core.digest import content_digest
from ..infra import worktree as W
from . import baseline_store as BS
from . import ci as CI
from .ci import deferred_run as DR
from .gates.defs import load_gates

GREEN = "green"
RED = "red"
UNKNOWN = "unknown"

#: The `ci.result` stages that speak for main itself (a gate's or a pre-push run does not).
#: "github" is the live/read-back remote workflow result for the exact main head.
MAIN_STAGES = ("merge", "schedule", "github")
#: What `[merge].when_main_red` may say.
WHEN_MAIN_RED = ("hold", "warn", "allow", "promiscuous")
#: The suspects named for a red main: a short blame list wins (CL-failure-packet).
SUSPECTS_SHOWN = 3
UNIT_TESTS = "unit_tests"

Loader = Callable[[str], "BS.Baseline | None"]


@dataclass(frozen=True)
class MainState:
    state: str
    head: str = ""
    branch: str = ""
    #: The newest sha known to have been green ("" when none is known).
    verified: str = ""
    #: What speaks for the state: "suite" (a whole-suite record), "check" or "none".
    evidence: str = "none"
    #: The whole-suite record read, how far behind head it is, and the record it was split against.
    record: str = ""
    behind: int = 0
    reference: str = ""
    failing: tuple[str, ...] = ()
    known_red: tuple[str, ...] = ()
    new: tuple[str, ...] = ()
    #: Post-merge checks that failed, the open bugs filed for the red, and their fix tasks.
    checks: tuple[str, ...] = ()
    bugs: tuple[str, ...] = ()
    fix_tasks: tuple[str, ...] = ()
    #: The item whose merge broke main (one only when the evidence names exactly one) and the
    #: short list of suspects (items merged between the two records).
    owner: str = ""
    suspects: tuple[str, ...] = ()
    since: str = ""
    why: str = ""

    @property
    def red(self) -> bool:
        return self.state == RED

    def line(self) -> str:
        """One line for status, the brief and a refusal."""
        branch = self.branch or "working branch"
        if self.state != RED:
            tail = f", last verified {self.verified[:12]}" if self.verified else ""
            return (
                f"{branch} is {self.state}{tail}: {self.why}"
                if self.why
                else f"{branch} is {self.state}{tail}"
            )
        what = []
        if self.new:
            what.append(f"{len(self.new)} new failing test(s)")
        if self.checks:
            what.append("failed post-merge check " + ", ".join(self.checks))
        text = f"{branch} is RED at {self.head[:12]}: {'; '.join(what) or self.why}"
        if self.owner:
            text += f"; owner {self.owner}"
        elif self.suspects:
            text += "; suspects " + ", ".join(self.suspects)
        if self.fix_tasks:
            text += "; fix task " + ", ".join(self.fix_tasks)
        elif self.bugs:
            text += "; bug " + ", ".join(self.bugs)
        return text

    def as_dict(self, cfg: Any = None, *, full: bool = False) -> dict[str, Any]:
        """The wire form: ids cut to ``[output].max_rows`` with ``*_more`` counts (``full`` lifts)."""
        cap = int(getattr(getattr(cfg, "output", None), "max_rows", 0) or 0)
        out: dict[str, Any] = {
            "state": self.state,
            "head": self.head,
            "branch": self.branch or "unknown",
            "verified": self.verified,
            "evidence": self.evidence,
            "record": self.record,
            "behind": self.behind,
            "reference": self.reference,
            "failing_count": len(self.failing),
            "checks": list(self.checks),
            "bugs": list(self.bugs),
            "fix_tasks": list(self.fix_tasks),
            "owner": self.owner,
            "suspects": list(self.suspects),
            "since": self.since,
            "why": self.why,
            "line": self.line(),
        }
        for key in ("new", "known_red"):
            ids = getattr(self, key)
            shown = ids if full or cap <= 0 else ids[:cap]
            out[key] = list(shown)
            out[f"{key}_more"] = len(ids) - len(shown)
        return out

    def compact(self, cfg: Any = None) -> dict[str, Any]:
        """The fields status carries (also over MCP, where `ddflow main` has no tool of its own):
        the state, what names the red and, while red, the new failing ids (bounded as `as_dict`).
        The shas stay out: a sha in status would change with every commit of a pinned fixture."""
        out: dict[str, Any] = {
            "state": self.state,
            "branch": self.branch or "unknown",
            "evidence": self.evidence,
            "new_count": len(self.new),
            "owner": self.owner,
            "bugs": list(self.bugs),
            "fix_tasks": list(self.fix_tasks),
            "line": self.line(),
        }
        if self.red:
            wire = self.as_dict(cfg)
            out.update(new=wire["new"], new_more=wire["new_more"])
        return out

    def lines(self, cfg: Any = None, *, full: bool = False) -> list[str]:
        d = self.as_dict(cfg, full=full)
        rows = [self.line()]
        if self.record:
            at = (
                f"{self.record[:12]} ({self.behind} commit(s) behind head)"
                if self.behind
                else self.record[:12]
            )
            ref = (
                f", split against {self.reference[:12]}"
                if self.reference
                else ", the first record: all known red"
            )
            rows.append(f"  suite record: {at}{ref}")
        for key, label in (("new", "new failing"), ("known_red", "known red")):
            if d[key] or d[f"{key}_more"]:
                more = f" (+{d[f'{key}_more']} more; --full)" if d[f"{key}_more"] else ""
                rows.append(f"  {label}: " + ", ".join(d[key]) + more)
        for key, label in (("checks", "failed checks"), ("bugs", "bug"), ("fix_tasks", "fix task")):
            if d[key]:
                rows.append(f"  {label}: " + ", ".join(d[key]))
        if self.owner or self.suspects:
            rows.append(
                f"  owner: {self.owner or 'unknown'}"
                + (f" (suspects: {', '.join(self.suspects)})" if self.suspects else "")
            )
        if self.since:
            rows.append(f"  red since: {self.since}")
        if self.verified and self.state == RED:
            rows.append(f"  last verified: {self.verified}")
        return rows


# ---- the evidence, pure --------------------------------------------------------------------


def _failed_ids(result: dict[str, Any]) -> list[str]:
    """The failing check ids of one `ci.result` (a check is a dict or, in old data, a name)."""
    out: list[str] = []
    for c in result.get("checks") or ():
        if isinstance(c, dict):
            if not c.get("ok", False):
                out.append(str(c.get("id", "")))
        elif c:
            out.append(str(c))
    return [i for i in out if i]


def _older_attributed_failure(records: list[dict], index: int, scope) -> bool:
    return any(r.get("sha") and not r.get("ok") and scope(r) is not False for r in records[:index])


def _streak(
    st: Any,
    history: Sequence[str] | Callable[[str], bool | None] | None = None,
    remote: Any = None,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """The failed streak and newest pass on THIS branch, newest evidence first.

    ``history`` is a sequence for pure evaluation or an exact per-sha ancestry predicate with no
    suite-window truncation. False means another branch; None from the predicate means indeterminate
    and keeps failures visible. A legacy pass cannot hide an OLDER attributed MAIN_STAGES failure.
    A live remote FAILURE is newest evidence. A remote success is deliberately absent: the
    workflows that passed may run no tests, so it neither proves main green nor ends a streak.
    """
    branch_shas = set(history) if history is not None and not callable(history) else None
    cached: dict[str, bool | None] = {}
    records = [
        r
        for r in st.ci_results
        if r.get("stage") in MAIN_STAGES and r.get("status") != "unavailable"
    ]
    if remote is not None and not remote.ok:
        records.append(
            {
                "stage": "github",
                "ok": False,
                "status": remote.status,
                "sha": remote.sha,
                "subject": "github",
                "checks": [{"id": c.id, "ok": c.ok, "detail": c.detail} for c in remote.checks],
            }
        )

    def scope(record: dict) -> bool | None:
        sha = str(record.get("sha") or "")
        if not sha:
            return True
        if sha not in cached:
            cached[sha] = (
                history(sha)
                if callable(history)
                else sha in branch_shas
                if branch_shas is not None
                else True
            )
        return cached[sha]

    streak: list[dict[str, Any]] = []
    for index in range(len(records) - 1, -1, -1):
        r = records[index]
        belongs = scope(r)
        if belongs is False:
            continue
        sha = str(r.get("sha") or "")
        if r.get("ok"):
            uncertain = bool(sha) and belongs is None
            hides = not sha and _older_attributed_failure(records, index, scope)
            if history is not None and (uncertain or hides):
                continue
            return streak, r
        streak.append(r)
    return streak, None


def suite_check_id(new: Sequence[str]) -> str:
    """The check id a red suite is filed under: one per set of new ids, stable across shas."""
    return "main-red " + content_digest(",".join(sorted(new)), "sha1", length=10)


@dataclass(frozen=True)
class BugScope:
    """The current branch and the repository default for interpreting old red-state bug IDs."""

    branch: str = ""
    default: str = ""

    def _owns_legacy(self, st: Any, bug: Any) -> bool:
        if not self.branch:  # a pure caller without repository context
            return True
        owner = st.items.get(bug.item)
        branch = bug.test_base or getattr(owner, "base", "") or self.default
        return branch.removeprefix("refs/heads/") == self.branch

    def filings(self, st: Any, cfg: Any, check: str) -> list[str]:
        legacy = CI.bug_id(check, cfg)
        scoped = CI.bug_id(check, cfg, branch=self.branch)
        found = []
        for bid, bug in st.bugs.items():
            if CI.is_filing_of(bid, legacy, cfg):
                if self._owns_legacy(st, bug):
                    found.append(bid)
            elif CI.is_filing_of(bid, scoped, cfg):
                found.append(bid)
        return found

    def filing_id(self, st: Any, cfg: Any, check: str, sha: str) -> str:
        legacy = CI.bug_id(check, cfg)
        stored = st.bugs.get(legacy)
        use_legacy = self.branch == self.default and (
            stored is None or self._owns_legacy(st, stored)
        )
        base = legacy if use_legacy else CI.bug_id(check, cfg, branch=self.branch)
        return CI.refile_id(base, sha) if base in st.bugs else base


def _bugs_of(
    st: Any, cfg: Any, check_ids: Sequence[str], bug_scope: BugScope
) -> tuple[list[str], bool]:
    """``(open bugs, cleared)`` for the checks: ``cleared`` when every check has a filing and
    none is open (the fix closed them)."""
    open_ids: list[str] = []
    cleared = bool(check_ids)
    for check in check_ids:
        filings = bug_scope.filings(st, cfg, check)
        live = [k for k in filings if st.bugs[k].open]
        open_ids += live
        cleared = cleared and bool(filings) and not live
    return open_ids, cleared


def _classify(
    history: Sequence[str], load: Loader, max_behind: int
) -> tuple[int, BS.Baseline | None, int, BS.Baseline | None]:
    """``(index, record, ref index, reference)``: the newest complete record within
    ``max_behind`` commits of head, and the newest complete one at most ``max_behind`` commits
    behind that (B2df34b5d9c: the same bound, so 0 reads no reference at all)."""
    found: tuple[int, BS.Baseline] | None = None
    for i, sha in enumerate(history[: max_behind + 1]):
        rec = load(sha)
        if rec is not None and rec.complete:
            found = (i, rec)
            break
    if found is None:
        return -1, None, -1, None
    i, rec = found
    for j in range(i + 1, min(len(history), i + max_behind + 1)):
        ref = load(history[j])
        if ref is not None and ref.complete:
            return i, rec, j, ref
    return i, rec, -1, None


def _split(rec: BS.Baseline, ref: BS.Baseline | None) -> tuple[tuple[str, ...], tuple[str, ...]]:
    failing = sorted(rec.failing)
    if ref is None:
        return tuple(failing), ()
    seen = set(ref.failing)
    return tuple(i for i in failing if i in seen), tuple(i for i in failing if i not in seen)


def _last_clean(history: Sequence[str], load: Loader, start: int, max_behind: int) -> str:
    """The newest record from ``start`` on that has no new id against the record behind it."""
    for i in range(start, len(history)):
        rec = load(history[i])
        if rec is None or not rec.complete:
            continue
        ref = next(
            (
                r
                for j in range(i + 1, min(len(history), i + max_behind + 1))
                if (r := load(history[j])) is not None and r.complete
            ),
            None,
        )
        if not _split(rec, ref)[1]:
            return history[i]
    return ""


_ANY_BUG_SCOPE = BugScope()


@dataclass(frozen=True)
class _Checks:
    """What the failed post-merge checks say (pure)."""

    ids: tuple[str, ...] = ()
    bugs: tuple[str, ...] = ()
    red: bool = False
    culprit: str = ""
    since: str = ""
    last_ok: dict[str, Any] | None = None


def _check_evidence(
    st: Any,
    cfg: Any,
    history: Sequence[str] | Callable[[str], bool | None] | None = None,
    *,
    bug_scope: BugScope = _ANY_BUG_SCOPE,
    remote: Any = None,
) -> _Checks:
    streak, last_ok = _streak(st, history, remote=remote)
    ids = sorted({c for r in streak for c in _failed_ids(r)})
    bugs, cleared = _bugs_of(st, cfg, ids, bug_scope)
    first = streak[-1] if streak else {}
    who = str(first.get("subject", ""))
    # A live remote failure speaks for THIS head: a bug closed earlier does not clear it.
    live_red = remote is not None and not remote.ok
    return _Checks(
        tuple(ids), tuple(bugs), bool(streak) and (live_red or not cleared),
        "" if who in ("ci", "github") else who, str(first.get("at", "")), last_ok,
    )  # fmt: skip


@dataclass(frozen=True)
class _Suite:
    """What the whole-suite records say (pure)."""

    rec: BS.Baseline | None = None
    ref: BS.Baseline | None = None
    index: int = 0
    ref_index: int = -1
    known: tuple[str, ...] = ()
    new: tuple[str, ...] = ()
    suspects: tuple[str, ...] = ()
    bugs: tuple[str, ...] = ()
    red: bool = False


def _suite_evidence(
    st: Any, cfg: Any, history: Sequence[str], load: Loader, max_behind: int, bug_scope: BugScope
) -> _Suite:
    i, rec, j, ref = _classify(history, load, max_behind)
    if rec is None:
        return _Suite()
    known, new = _split(rec, ref)
    if not new:
        return _Suite(rec, ref, i, j, known)
    bugs, cleared = _bugs_of(st, cfg, [suite_check_id(new)], bug_scope)
    span = set(history[i : j if j > i else len(history)])
    merged = {it.merged_sha: it.id for it in st.items.values() if it.merged_sha in span}
    suspects = tuple(merged[s] for s in history[i:] if s in merged)[:SUSPECTS_SHOWN]
    return _Suite(rec, ref, i, j, known, new, suspects, tuple(bugs), not cleared)


def _common(st: Any, head: str, chk: _Checks, suite: _Suite) -> dict[str, Any]:
    """The fields every state carries, whatever its colour."""
    rec, ref = suite.rec, suite.ref
    bugs = tuple(dict.fromkeys([*chk.bugs, *suite.bugs]))
    fixes = tuple(
        dict.fromkeys(st.bugs[b].fix_task for b in bugs if b in st.bugs and st.bugs[b].fix_task)
    )
    return {
        "head": head, "record": rec.sha if rec else "", "behind": suite.index if rec else 0,
        "reference": ref.sha if ref else "", "failing": tuple(sorted(rec.failing)) if rec else (),
        "known_red": suite.known, "new": suite.new,
        "checks": chk.ids if chk.red else (), "bugs": bugs, "fix_tasks": fixes,
    }  # fmt: skip


def _red_state(
    chk: _Checks, suite: _Suite, common: dict[str, Any], history: Sequence[str], load: Loader,
    max_behind: int,
) -> MainState:  # fmt: skip
    verified = ""
    if suite.rec is not None:
        start = max(suite.ref_index, suite.index) if suite.red else 0
        verified = _last_clean(history, load, start, max_behind)
    owner = chk.culprit or (suite.suspects[0] if len(suite.suspects) == 1 else "")
    why = "a failed post-merge check" if chk.red else "an id fails that passed before"
    return MainState(
        RED, verified=verified, evidence="suite" if suite.red else "check", owner=owner,
        suspects=suite.suspects if suite.red else (), since=chk.since, why=why, **common,
    )  # fmt: skip


def _quiet_state(
    cfg: Any, head: str, chk: _Checks, suite: _Suite, common: dict[str, Any], max_behind: int
) -> MainState:
    """Green when something that ran the tests says so, else unknown."""
    if suite.rec is not None:
        why = f"{len(suite.known)} known red" if suite.known else ""
        return MainState(GREEN, verified=suite.rec.sha, evidence="suite", why=why, **common)
    if chk.last_ok is not None and chk.last_ok.get("sha") == head and _runs_tests(cfg):
        return MainState(GREEN, verified=head, evidence="check", **common)
    ran = "the post-merge check passed but does not run the tests ([ci].on_merge)"
    why = ran if chk.last_ok else f"no whole-suite record within {max_behind} commit(s) of head"
    return MainState(UNKNOWN, why=why, **common)


def evaluate(
    st: Any,
    cfg: Any,
    *,
    head: str,
    history: Sequence[str],
    load: Loader,
    branch: str = "",
    check_scope: Callable[[str], bool | None] | None = None,
    bug_scope: BugScope = _ANY_BUG_SCOPE,
    remote: Any = None,
) -> MainState:
    """Evaluate local branch evidence and an optional remote result for the exact head.

    Pure: no git, no file and no network. Branch ancestry comes only from the supplied history.
    """
    max_behind = max(0, int(getattr(getattr(cfg, "baseline", None), "max_behind", 0) or 0))
    scope = check_scope if check_scope is not None else history if branch else None
    live_remote = remote if remote is not None and remote.sha == head else None
    chk = _check_evidence(st, cfg, scope, bug_scope=bug_scope, remote=live_remote)
    suite = _suite_evidence(st, cfg, history, load, max_behind, bug_scope)
    common = _common(st, head, chk, suite)
    common["branch"] = branch
    if chk.red or suite.red:
        return _red_state(chk, suite, common, history, load, max_behind)
    return _quiet_state(cfg, head, chk, suite, common, max_behind)


def _runs_tests(cfg: Any) -> bool:
    return getattr(getattr(cfg, "ci", None), "on_merge", "") == "full"


# ---- the repository ------------------------------------------------------------------------


def suite_command(repo: Path, cfg: Any) -> str:
    """The command `baseline_store` keys a whole-suite record by: the unit_tests gate's."""
    gate = load_gates(repo, cfg).get(UNIT_TESTS)
    return gate.command if gate is not None else ""


def red_digests(repo: Path, cfg: Any, state: MainState) -> dict[str, str]:
    """The failure digest of each id the record behind ``state`` names red ({} when none is
    stored): what a failure of a standalone run is compared with."""
    command = suite_command(repo, cfg)
    rec = (
        BS.load(repo, state.record, command, keep_days=int(cfg.baseline.keep))
        if state.record and command
        else None
    )
    return dict(rec.failing) if rec is not None else {}


def base_branch(repo: Path, cfg: Any, target: str = "") -> str:
    return target or cfg.worktree.base_ref or W.default_branch(W.repo_root(repo))


def _default_branch(repo: Path) -> str:
    return W.default_branch(W.repo_root(repo))


def bug_scope(repo: Path, branch: str, default: str = "") -> BugScope:
    """Keep unowned historical filings on the default and recognize known owners' branches.
    ``default``: the default branch when the caller already resolved it (each resolution is
    three git processes, and `status` calls this once per call)."""
    default = (default or _default_branch(repo)).removeprefix("refs/heads/")
    return BugScope(branch.removeprefix("refs/heads/"), default)


def current(
    repo: Path,
    cfg: Any,
    st: Any,
    branch: str = "",
    *,
    live_remote: bool = True,
    remote_branch: str = "",
    scope_branch: str = "",
) -> MainState:
    """Evaluate ``branch`` (occasionally a tip SHA); remote queries and bugs have their own names.
    Never raises for a missing git ref/store. Bounded read-only views may disable live lookup."""
    default = ""
    if not (branch or cfg.worktree.base_ref):
        default = branch = _default_branch(repo)  # resolved once: it is also the bug scope's
    branch = base_branch(repo, cfg, branch)
    head = W.rev(repo, branch)
    if not head:
        return MainState(UNKNOWN, branch=branch, why="the working branch does not resolve")
    max_behind = max(0, int(cfg.baseline.max_behind))
    found = W.git(repo, "rev-list", f"--max-count={2 * max_behind + 2}", head)
    history = found.out.split() if found.ok and found.out else [head]
    command = suite_command(repo, cfg)
    stored = set(BS.stored_shas(repo, command)) if command else set()
    keep = int(cfg.baseline.keep)

    def load(sha: str) -> BS.Baseline | None:
        return BS.load(repo, sha, command, keep_days=keep) if sha in stored else None

    def check_scope(sha: str) -> bool | None:
        result = W.git(repo, "merge-base", "--is-ancestor", sha, head)
        return result.ok if result.code in (0, 1) else None

    def evaluate_branch(*, remote: Any = None) -> MainState:
        return evaluate(
            st,
            cfg,
            head=head,
            history=history,
            load=load,
            branch=branch,
            check_scope=check_scope,
            bug_scope=bug_scope(repo, scope_branch or branch, default),
            remote=remote,
        )

    local = evaluate_branch()
    if local.red or not live_remote:
        return _awaiting_run(repo, cfg, local)
    remote = CI.remote_result(repo, cfg, head=head, branch=remote_branch or branch)
    if remote is None:
        return _awaiting_run(repo, cfg, local)
    return _awaiting_run(repo, cfg, evaluate_branch(remote=remote))


def _awaiting_run(repo: Path, cfg: Any, state: MainState) -> MainState:
    """An unknown main with a deferred whole-suite run pending says so (status, doctor, brief):
    the run is what will settle it. Never raises; a store that cannot be read says nothing."""
    if state.state != UNKNOWN or cfg.ci.full_suite_interval_s <= 0:
        return state
    try:
        store = DR.store_for(repo)
        line = DR.awaiting_line(
            store.requests(),
            now=CLOCK.wall(),
            max_wait_s=float(cfg.ci.full_suite_max_wait_s),
            last=store.last_result(),
        )
    except (OSError, ValueError, OverflowError) as exc:
        # unreadable (or a row no time can be made of) is not "nothing pending": say so
        note = f"the deferred-run store cannot be read now ({type(exc).__name__}): a full run may be pending"
        return replace(state, why="; ".join(filter(None, (state.why, note))))
    return replace(state, why=line) if line else state


# ---- what `merge` does with it -------------------------------------------------------------


def fixes_main(state: MainState, item: str) -> bool:
    """Whether ``item`` is the work that gets main green: a fix task of the red's bugs, or the
    item whose merge broke it (its follow-up fix)."""
    return item in state.fix_tasks or (bool(state.owner) and item == state.owner)


def merge_verdict(cfg: Any, state: MainState, item: str, *, proof: Any = None) -> tuple[str, str]:
    """``(refusal, warning)`` for landing ``item`` under ``[merge].when_main_red``. ``proof``
    is the standalone run (`red_proof.Proof`) promiscuous decides by; without one it holds."""
    mode = getattr(getattr(cfg, "merge", None), "when_main_red", "")
    if mode in WHEN_MAIN_RED and state.state == UNKNOWN and not state.head:
        text = f"{state.line()} (`ddflow main`)"
        return (
            f"cannot merge {item}: {text}. The target branch does not resolve, so whether it is "
            f"red is unknown; [merge].when_main_red = {mode} never treats that as green.",
            "",
        )
    if mode not in WHEN_MAIN_RED or not state.red or fixes_main(state, item):
        return "", ""
    text = f"{state.line()} (`ddflow main`)"
    if mode == "warn":
        return "", f"{text}: landing {item} anyway ([merge].when_main_red = warn)"
    if mode == "allow":
        return "", (
            f"{text}: landing {item} under the explicit operator policy "
            "([merge].when_main_red = allow)"
        )
    if mode == "promiscuous":
        if proof is not None and proof.ok:
            return "", (
                f"{text}: landing {item} after its standalone check "
                f"([merge].when_main_red = promiscuous); {proof.text()}"
            )
        said = proof.text() if proof is not None else "no standalone run was made"
        return (
            f"cannot merge {item}: {text}. The change's tests did not pass standalone "
            f"([merge].when_main_red = promiscuous): {said}",
            "",
        )
    fix = f" Land {', '.join(state.fix_tasks)} first." if state.fix_tasks else ""
    return (
        f"cannot merge {item}: {text}.{fix} Merges that do not fix main are held "
        f"([merge].when_main_red = hold); a person sets it to warn to allow them.",
        "",
    )


def brief_block(repo: Path, cfg: Any, st: Any) -> str:
    """The first thing an agent reads while main is RED, "" otherwise: green and unknown say
    nothing in the brief (`ddflow main`, `ddflow status`)."""
    state = current(repo, cfg, st, live_remote=False)
    if not state.red:
        return ""
    mode = cfg.merge.when_main_red
    held = {
        "hold": " Merges that do not fix it are held ([merge].when_main_red = hold).",
        "warn": " Merges still land, with a warning ([merge].when_main_red = warn).",
        "allow": " Merges still land under the explicit allow policy ([merge].when_main_red = allow).",
        "promiscuous": " A merge lands when its own tests pass standalone ([merge].when_main_red = promiscuous).",
    }.get(mode, "")
    return f"## Working branch is red\n\n{state.line()}.{held} `ddflow main` has the failing tests.\n\n"
