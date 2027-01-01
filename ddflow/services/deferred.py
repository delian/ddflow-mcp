"""The deferred whole-suite run (CI-main-deferred-full, D-deferred-full-suite-2026-12-01).

Merges stay fast and do not wait for the whole suite. Each merge that skipped it leaves a
`Request`; one scheduled run tests the head once for every merge awaiting it, at the first idle
moment (`[ci].full_suite_interval_s` since the last run, the suite slot free) and at the latest
`[ci].full_suite_max_wait_s` after the oldest request. A pass settles every covered merge (one
that changed a flaky test excepted); a
failure that passes twice alone at the same commit is flaky, and up to `[ci].full_suite_flaky_max` of
those let the merges settle; a real one is attributed to a merge only by the walk through main's
history (`ci.history_walk`); anything the run
or the search could not say leaves the merges awaiting and names every suspect: nobody is passed
on a guess.

Nothing here assumes a language. The suite is the project's configured test command, read through
the `TestRunner` port (`ddflow.adapters.test_runner`): whether the full run may stop at its first
failure, which test ids failed and whether the runner can narrow a run by id are the adapter's
answers. The run itself and the member search come in as functions (`execute`, `search`), so the
rule is pure and tests drive it without a process; `history_search` is the real one.

Ports and adapters: the test runner port, the command-gate runner (`execute`, built by the
caller), the history walk, and one local JSON store (`Store`) written atomically.
"""

from __future__ import annotations

import contextlib
import json
import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..adapters.fsio import atomic_write, file_lock
from ..infra import worktree as W
from .ci import landing_order as LO
from .ci import member_probe as MP
from .ci.alone import Look
from .ci.flaky_rerun import Rerun
from .ci.history_walk import TreeOf, Walk, walk
from .ci.member_probe import FOUND, Culprit
from .ci.member_report import UNRUN, Probe

PASSED = "passed"
FAILED = "failed"
UNAVAILABLE = "unavailable"
AWAITING = "awaiting"

#: A run that came back unavailable is retried after this share of the interval.
RETRY_SHARE = 0.25
#: The most failing test files one run files a bug for (the rest are named in the first).
DEFAULT_BUG_CAP = 5
#: How often a run that ended is taken up again to be recorded.
FINISHED_TRIES = 3
#: How the title of a bug the deferred run files starts; the failing file follows.
BUG_TITLE = "deferred full run: "

Execute = Callable[[str, Mapping[str, str]], "tuple[str, dict[str, Any], str]"]
Search = Callable[[list[str]], Culprit]


@dataclass(frozen=True)
class Request:
    """One merge that landed without the whole suite: its item and the commit that landed it."""

    item: str
    sha: str
    at: float


@dataclass(frozen=True)
class Verdict:
    """What one run settled. ``items`` maps each covered item to passed / failed / awaiting."""

    state: str
    items: dict[str, str]
    failing: tuple[str, ...] = ()
    culprits: tuple[str, ...] = ()
    suspects: tuple[str, ...] = ()
    why: str = ""
    evidence: Mapping[str, Any] | None = None
    #: The member search's probes (`member_report.Probe`); `why` names the blocked ones.
    probes_run: tuple[Any, ...] = ()
    #: Failing tests that passed twice alone at the same commit: named and filed, never hidden.
    flaky: tuple[str, ...] = ()


@dataclass(frozen=True)
class BugPlan:
    """One bug to file: a failing test file, its failing ids and the merges that may be to blame."""

    file: str
    ids: tuple[str, ...]
    suspects: tuple[str, ...]
    title: str


# --- when ---------------------------------------------------------------------------------


def backoff_of(interval_s: float, backoff_s: float = 0.0) -> float:
    """The wait after a run that settled nothing: ``backoff_s`` when set, else a quarter of the
    interval. One answer for ``due`` and the retry guard."""
    return backoff_s if backoff_s > 0 else interval_s * RETRY_SHARE


def due(
    *,
    now: float,
    requests: Sequence[Request],
    last_start: float,
    interval_s: float,
    max_wait_s: float,
    idle: bool,
    last_unavailable: float = 0.0,
    last_end: float = 0.0,
    backoff_s: float = 0.0,
) -> tuple[bool, str]:
    """``(due, why)``: a run is due when something awaits one and the knob is on, and either the
    suite slot is idle and ``interval_s`` has passed since the last run, or the oldest request has
    waited ``max_wait_s`` (a busy slot does not hold that one back). A run that came back
    unavailable, or that ended without settling every merge (``last_end``: failed or undecided), is
    not rerun before ``backoff_s`` (0: a quarter of the interval) has passed since it ended, the
    max wait included: an overdue request must not start the next suite back to back."""
    if not requests:
        return False, "no merge awaits a full run"
    if interval_s <= 0:
        return False, "[ci].full_suite_interval_s = 0: the deferred run is off"
    backoff = backoff_of(interval_s, backoff_s)
    share = "a quarter of the interval" if backoff_s <= 0 else f"the configured {int(backoff_s)} s"
    if last_unavailable and now - last_unavailable < backoff:
        return False, f"the last run was unavailable; retrying after {share}"
    if last_end and 0 <= now - last_end < backoff:
        return False, f"the last run ended {int(now - last_end)} s ago without settling every merge"
    oldest = min(r.at for r in requests)
    if max_wait_s > 0 and now - oldest >= max_wait_s:
        return True, f"the oldest request has waited {int(now - oldest)} s (max {int(max_wait_s)})"
    if not idle:
        return False, "the suite slot is busy"
    if now - last_start < interval_s:
        return False, f"the last run started {int(now - last_start)} s ago"
    return True, "idle, and the interval has passed"


def covered(requests: Sequence[Request], is_ancestor: Callable[[str], bool]) -> list[Request]:
    """The requests a run of some head covers: those whose merge commit is in its history."""
    return [r for r in requests if is_ancestor(r.sha)]


# --- the run ------------------------------------------------------------------------------


def _awaiting(reqs: Sequence[Request]) -> dict[str, str]:
    return {r.item: AWAITING for r in reqs}


def _unavailable(
    items: dict[str, str],
    why: str,
    *,
    suspects: tuple[str, ...] = (),
    evidence: Mapping[str, Any] | None = None,
) -> Verdict:
    """A run that could not tell: every covered merge stays awaiting, nobody is blamed or cleared.
    The reason the run itself gave (``evidence['reason']``: a temp folder over its cap, a scratch
    tree that could not be made, ...) is part of ``why``, so a log or event never says only that
    it was unavailable."""
    reason = str((evidence or {}).get("reason") or "").strip()
    if reason and reason not in why:
        why = f"{why}: {reason}"
    return Verdict(UNAVAILABLE, items, why=why, suspects=suspects, evidence=evidence)


def run_full(
    *,
    command: str,
    env: Mapping[str, str],
    requests: Sequence[Request],
    runner: Any,
    execute: Execute,
    search: Search,
    rerun: Callable[[list[str]], Rerun] | None = None,
    touched: Callable[[Sequence[str]], set[str]] | None = None,
) -> Verdict:
    """Run the whole suite once for ``requests`` (oldest first) and say what each merge got.

    ``runner`` is the `TestRunner` that reads ``command`` (None: no adapter does, so nothing is
    run). ``execute(command, env)`` runs it once and answers ``(outcome, evidence, output)``;
    ``rerun(failing_ids)`` tells the flaky ones from the real (None: every failure is real),
    ``search(failing_ids)`` finds the merges that broke the real ones, and ``touched(test_ids)`` the
    items whose merge added or changed one of those tests: they do not settle on its flakiness."""
    items = _awaiting(requests)
    names = tuple(items)
    if runner is None:
        return _unavailable(items, "no test runner reads the test command", suspects=names)
    lifted = runner.lift_fail_fast(command, env)
    unlifted = lifted is None and runner.stops_early(command)
    run_command, run_env = lifted if lifted is not None else (command, dict(env))
    outcome, evidence, output = execute(run_command, run_env)
    if outcome == "passed":
        if not (output or "").strip() or runner.ran_nothing(output):
            return _unavailable(items, "the run passed but ran no test", evidence=evidence)
        return Verdict(PASSED, {r.item: PASSED for r in requests}, evidence=evidence)
    if outcome != "failed":
        return _unavailable(items, f"the run was {outcome}", suspects=names, evidence=evidence)
    failing = tuple(dict.fromkeys(row["id"] for row in runner.failures(output)))
    if unlifted:
        why = "the runner stops at its first failure and cannot be told not to"
        return _unavailable(items, why, suspects=names, evidence=evidence)
    if not failing:
        why = "the failure names no test the runner can read"
        return _unavailable(items, why, suspects=names, evidence=evidence)
    if not runner.caps.can_narrow_by_id:
        return Verdict(
            FAILED, items, failing=failing, suspects=names, evidence=evidence,
            why="the runner cannot narrow a run by test id, so no merge can be cleared or blamed",
        )  # fmt: skip
    said = rerun(list(failing)) if rerun else Rerun(again=failing)
    held = touched(said.flaky) if touched and said.flaky and not said.why else set()
    return _judged(items, failing, said, held, search, evidence)


def _judged(
    items: dict[str, str],
    failing: tuple[str, ...],
    said: Rerun,
    held: set[str],
    search: Search,
    evidence: Any,
) -> Verdict:
    """The verdict of a run that failed on ``failing``, once ``said`` told the flaky ones from the
    real. The merges in ``held`` do not settle as passed."""
    if said.why:
        return Verdict(
            FAILED, items, failing=said.again or tuple(i for i in failing if i not in said.flaky),
            suspects=tuple(items), evidence=evidence, why=said.why, flaky=said.flaky,
        )  # fmt: skip
    if not said.again:
        settled = {i: AWAITING if i in held else PASSED for i in items}
        note = _flaky_note(said.flaky, sorted(held & set(items)))
        return Verdict(PASSED, settled, evidence=evidence, why=note, flaky=said.flaky)
    return _attributed(items, said, search(list(said.again)), held, evidence)


def _flaky_note(flaky: Sequence[str], held: Sequence[str]) -> str:
    """What the records of a run say of its flaky tests ("" for none)."""
    if not flaky:
        return ""
    note = (
        f"{len(flaky)} flaky test(s) failed in the run and passed twice alone: {', '.join(flaky)}"
    )
    return note + (f"; still waiting, for changing one of them: {', '.join(held)}" if held else "")


def _attributed(
    items: dict[str, str], said: Rerun, found: Culprit, held: set[str], evidence: Any
) -> Verdict:
    """The verdict of a run with real failures: what the search for their merges found."""
    decided = found.state == FOUND
    verdicts = dict(items)
    for name in found.cleared if decided else ():
        if name in verdicts and name not in held:
            verdicts[name] = PASSED
    for name in found.culprits if decided else ():
        if name in verdicts:
            verdicts[name] = FAILED
    note = _flaky_note(said.flaky, sorted(i for i in held if verdicts.get(i) == AWAITING))
    why = found.why if decided else f"{found.state}: {found.why}"
    return Verdict(
        FAILED,
        verdicts,
        failing=said.again,
        culprits=tuple(found.culprits) if decided else (),
        suspects=found.suspects or (() if decided else tuple(items)),
        evidence=evidence,
        why="; ".join(filter(None, [why, note])),
        probes_run=found.probes_run,
        flaky=said.flaky,
    )


def bug_plans(
    failing: Sequence[str],
    runner: Any,
    *,
    suspects: Sequence[str],
    cap: int = DEFAULT_BUG_CAP,
) -> list[BugPlan]:
    """One bug per failing test file (deduplicated by file), at most ``cap``, each naming the
    merges that may be to blame. The file is the runner's own notion (`file_of`)."""
    by_file: dict[str, list[str]] = {}
    for test_id in failing:
        by_file.setdefault(runner.file_of(test_id), []).append(test_id)
    plans = []
    kept = list(by_file.items())[: max(cap, 0)]
    rest = [i for f, ids in list(by_file.items())[max(cap, 0) :] for i in ids]
    for n, (file, own) in enumerate(kept):
        names = ", ".join(suspects) or "unknown"
        # the cap leaves files out: the first bug names their failures
        ids = [*own, *rest] if n == 0 else own
        plans.append(
            BugPlan(
                file=file,
                ids=tuple(ids),
                suspects=tuple(suspects),
                title=f"{BUG_TITLE}{file} fails ({len(ids)} test(s)); suspects: {names}"
                + (
                    f" (+{len(rest)} failure(s) in {len(by_file) - len(kept)} more file(s))"
                    if n == 0 and rest
                    else ""
                ),
            )
        )
    return plans


def open_bug_of(file: str, bugs: Iterable[Any], file_of: Callable[[str], str]) -> Any:
    """The open bug that already is about the failing ``file``, the oldest first, or None: one
    this run's kind filed for it (its title names the file), else one naming a failing id in it
    (`test_ids`: a red base, a hand filing). The other ids a capped run's first bug names are
    other files' failures and make it no bug of theirs."""
    held = sorted((b for b in bugs if b.open), key=lambda b: (b.found_at, b.id))
    for bug in held:
        if bug.title.startswith(f"{BUG_TITLE}{file} fails "):
            return bug
    for bug in held:
        if not bug.title.startswith(BUG_TITLE) and any(file_of(i) == file for i in bug.test_ids):
            return bug
    return None


def history_search(
    repo: Path, head: str, requests: Sequence[Request], look: Look, tree_of: TreeOf
) -> Search:
    """The search for the merges that broke a failing test: `ci.history_walk` over the landings of
    ``requests`` in the first-parent history of ``head``. The merges before the first failure are
    cleared, the ones a test starts to fail at are blamed, the rest are suspects and wait."""

    def search(failing: list[str]) -> Culprit:
        everyone = tuple(dict.fromkeys(r.item for r in requests))
        line, lost = LO.landings(repo, head, requests)
        if lost or not line:
            who = ", ".join(r.item for r in lost)
            why = f"{who} cannot be placed in the history of the tested commit"
            return Culprit(MP.UNAVAILABLE, why, suspects=everyone, failing=tuple(failing))
        got = walk(head, [at.sha for at in line], failing, look, tree_of)
        probes = tuple(Probe((commit,), UNRUN, why) for commit, why in got.lost)
        if not got.decided:
            return Culprit(
                MP.UNDECIDED, got.why, suspects=everyone, failing=tuple(failing), probes_run=probes
            )
        blamed, cleared = _by_item(line, got)
        waiting = tuple(i for i in everyone if i not in blamed and i not in cleared)
        return Culprit(
            FOUND, got.why, culprits=blamed, cleared=cleared, suspects=waiting,
            failing=tuple(failing), probes_run=probes,
        )  # fmt: skip

    return search


def _by_item(line: Sequence[LO.Landing], got: Walk) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """``(blamed items, cleared items)`` of a walk over ``line``. An item is cleared only when every
    landing of it is. A guilty commit that landed several items cannot say which of them it was:
    they are neither."""

    def items(ats: Iterable[LO.Landing]) -> list[str]:
        return list(dict.fromkeys(r.item for at in ats for r in at.requests))

    blamed = [i for n in got.guilty if len(own := items([line[n]])) == 1 for i in own]
    late = set(items(line[got.cleared :]))
    cleared = [i for i in items(line[: got.cleared]) if i not in late]
    return tuple(dict.fromkeys(blamed)), tuple(cleared)


def touched_by(repo: Path, head: str, requests: Sequence[Request], files: set[str]) -> set[str]:
    """The items of ``requests`` whose merge added or changed one of ``files``; one whose changes git
    cannot list counts as having done so."""
    line, lost = LO.landings(repo, head, requests)
    out = {r.item for r in lost}
    for at in line:
        got = W.git_paths(repo, "diff", "--name-only", "--no-renames", f"{at.sha}^1", at.sha)
        if got is None or files & set(got):
            out |= {r.item for r in at.requests}
    return out


# --- the store ----------------------------------------------------------------------------


class Store:
    """The pending requests and the last run's times, in one small JSON file. Every change is a
    read-modify-write under an exclusive file lock (a merge adds while the detached run settles).
    A damaged file is moved aside to ``<name>.corrupt`` and read as empty: a lost request is
    rediscovered from the awaiting gates, and a crash here must not stop a merge."""

    LOCK_WAIT_S = 10.0
    FILING_WAIT_S = 120.0

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def _read(self, *, repair: bool = False) -> dict[str, Any]:
        """The file's data. Not JSON reads as empty; only a writer under the lock (``repair``)
        moves such a file aside, so a reader never races a writer's half-written view."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except ValueError:  # an OSError is not corruption: it propagates
            if repair:
                with contextlib.suppress(OSError):
                    self.path.replace(self.path.with_name(self.path.name + ".corrupt"))
            return {}
        return data if isinstance(data, dict) else {}

    def _peek(self) -> dict[str, Any]:
        """`_read` for the readers: an OSError (a transient error, no damage of the content) is
        raised, never read as an empty store: "nothing awaits a run" would be a wrong answer."""
        return self._read()

    def _change(self, edit: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(self.path.with_name(self.path.name + ".lock"), self.LOCK_WAIT_S):
            atomic_write(self.path, json.dumps(edit(self._read(repair=True)), sort_keys=True))

    @staticmethod
    def _rows(data: Mapping[str, Any]) -> list[dict[str, Any]]:
        return [r for r in data.get("requests", []) if isinstance(r, dict)]

    def requests(self) -> list[Request]:
        out = []
        for row in self._rows(self._peek()):
            try:
                at = float(row["at"])
                if not math.isfinite(at):  # no time to wait from: a damaged row, not a request
                    continue
                out.append(Request(str(row["item"]), str(row["sha"]), at))
            except (KeyError, TypeError, ValueError):
                continue
        return sorted(out, key=lambda r: r.at)

    def add(self, request: Request) -> None:
        def edit(data: dict[str, Any]) -> dict[str, Any]:
            rows = self._rows(data)
            if any(r.get("item") == request.item and r.get("sha") == request.sha for r in rows):
                return data  # the same merge: one request
            rows.append({"item": request.item, "sha": request.sha, "at": request.at})
            return {**data, "requests": rows}

        self._change(edit)

    def add_missing(self, requests: Sequence[Request]) -> int:
        """Add the requests of landings the store holds none for, in one locked change; how many. An
        older landing's request does not stand for a newer one."""
        added = 0

        def edit(data: dict[str, Any]) -> dict[str, Any]:
            nonlocal added
            rows = self._rows(data)
            held = {(r.get("item"), r.get("sha")) for r in rows}
            for request in requests:
                if (request.item, request.sha) not in held:
                    rows.append({"item": request.item, "sha": request.sha, "at": request.at})
                    held.add((request.item, request.sha))
                    added += 1
            return {**data, "requests": rows} if added else data

        self._change(edit)
        return added

    def settle(self, requests: Iterable[Request]) -> None:
        """Remove ``requests``, each by its item AND its landing: an item that landed again while the
        run was going keeps the request of the landing that run did not hold (Bd0c8c45346)."""
        gone = {(r.item, r.sha) for r in requests}
        self._change(
            lambda data: {
                **data,
                "requests": [
                    r for r in self._rows(data) if (r.get("item"), r.get("sha")) not in gone
                ],
            }
        )

    def last_start(self) -> float:
        return float(self._peek().get("last_start", 0.0) or 0.0)

    def last_unavailable(self) -> float:
        return float(self._peek().get("last_unavailable", 0.0) or 0.0)

    def last_end(self) -> float:
        return float(self._peek().get("last_end", 0.0) or 0.0)

    def last_result(self) -> tuple[float, str]:
        """When the last run that said something ended, and what it said ("" for none yet)."""
        row = self._peek().get("last_result")
        try:
            at = float(row["at"])
            return (at, str(row["said"])) if math.isfinite(at) else (0.0, "")
        except (KeyError, TypeError, ValueError):  # none yet, or a damaged row
            return 0.0, ""

    def note_result(self, at: float, said: str) -> None:
        self._change(lambda data: {**data, "last_result": {"at": at, "said": said}})

    def _finished_path(self) -> Path:
        return self.path.with_name(self.path.stem + ".finished.json")

    def keep_finished(self, row: Mapping[str, Any]) -> None:
        """Keep what a whole-suite run ended with, before anything is made of it: the search for the
        merges can take hours and the run may not live to record it (another ddflow version by then,
        a restart). The next run records this one instead of testing again."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(self._finished_path(), json.dumps(dict(row), sort_keys=True))

    def finished(self) -> dict[str, Any]:
        """The run that ended and is not on record yet, {} for none, or when it was taken up
        `FINISHED_TRIES` times already: what breaks its recording would break it again."""
        try:
            row = json.loads(self._finished_path().read_text(encoding="utf-8"))
            tries = int(row.get("tries", 0))
        except (OSError, ValueError, TypeError, AttributeError):
            return {}
        return row if row.get("head") and tries < FINISHED_TRIES else {}

    def drop_finished(self) -> None:
        with contextlib.suppress(OSError):
            self._finished_path().unlink(missing_ok=True)

    def note_end(self, at: float) -> None:
        """A run that did not settle every merge ended at ``at``: the backoff counts from here."""
        self._change(lambda data: {**data, "last_end": at})

    def note_start(self, at: float) -> None:
        self._change(lambda data: {**data, "last_start": at})

    def filing(self) -> Any:
        """The lock under which one run at a time looks for a file's open bug and files one."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        return file_lock(self.path.with_name(self.path.name + ".filing.lock"), self.FILING_WAIT_S)

    def note_unavailable(self, at: float) -> None:
        self._change(lambda data: {**data, "last_unavailable": at})
