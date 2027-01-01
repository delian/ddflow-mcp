"""What the deferred whole-suite run records: each covered item's `ci` gate, why a run could not
tell, and the bug of each failing test file (split from `api.cirun`, which runs it)."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ..adapters import fsio
from ..adapters.clock import DEFAULT as CLOCK
from ..adapters.entropy import DEFAULT as ENTROPY
from ..core.records.content import STOPPED_FAILING
from ..infra import worktree as W
from ..services import deferred as D
from ..services import repro_facts as RF
from ..services.ci import bug_passes as BP
from ..services.ci import deferred_report as DRP
from ..services.ci import flaky_rerun as FR
from ..services.ci import member_probe as MP
from ..services.ci.alone import Look, Runs, Spent, looker
from ..services.ci.landing_order import landings
from ..services.ci.member_probe import FOUND, Culprit
from ..services.ci.scratch import merge_tree
from ..services.gates import runner as GR
from ..services.gates.deferred_outcome import gates_to_settle
from ..services.gates.defs import GateDef
from ..services.gates.handrecord import CI_RUN
from ..services.logview import transaction_state
from ..services.redact_report import redactor
from ._base import _load
from ._dedupe import Answer
from .gates import Evidence, record
from .knowledge import bug_file_tasks, bug_found, close_stopped

#: The least time, in seconds, a search may take, however short the suite is.
SEARCH_S = 600


def open_failures(st: Any) -> dict[str, dict[str, str]]:
    """Each open bug's last failure, by bug id (`SuiteRun.before`)."""
    return {b.id: b.failure for b in st.bugs.values() if b.open}


def tested_head(repo: Path, store: D.Store, tip: str) -> tuple[str, dict[str, Any]]:
    """The commit a run judges, and the run that tested it already: one that ended and is not on
    record is recorded now, as long as main holds its commit and a merge in it still waits; else
    main's ``tip`` is tested, and that run is dropped: it must not stand before the next."""
    if not tip or not (saved := store.finished()):
        return tip, {}

    def within(sha: str, commit: str) -> bool:
        return W.git(repo, "merge-base", "--is-ancestor", sha, commit).ok

    head = saved["head"]
    if within(head, tip) and any(within(r.sha, head) for r in store.requests()):
        return head, saved
    store.drop_finished()
    return tip, {}


@dataclass
class SuiteRun:
    """What the one suite run of a tick printed, for everything it records afterwards."""

    repo: Path
    cfg: Any
    head: str
    runner: object = None
    output: str = ""
    log: str = ""
    #: Why the member search could not decide (blocked probes, next step), "" when it did.
    search_why: str = ""
    #: The open bugs this run added a sighting to instead of filing anew.
    sighted: list[str] = field(default_factory=list)
    #: What the run is called in the records of the bugs it saw fail or pass.
    run_id: str = field(default_factory=lambda: f"deferred-{ENTROPY.uuid4()}")
    #: The last failure of each open bug as the run began (`open_failures`): a bug that failed
    #: again meanwhile is not credited with a pass that began before that failure.
    before: dict[str, dict[str, str]] = field(default_factory=dict)
    #: The runner's per-test results file (`TestRunner.report_env`), "" when it wrote none.
    report: str = ""
    #: Bugs reopened, closed as stopped failing, ready but held by work on their fix task (why),
    #: and those whose tests this run did not see pass (why).
    reopened: list[str] = field(default_factory=list)
    closed: list[str] = field(default_factory=list)
    held: dict[str, str] = field(default_factory=dict)
    #: The run that ended before and is recorded now (`D.Store.finished`), {} for a new one.
    saved: dict[str, Any] = field(default_factory=dict)
    #: Where the result is kept as soon as the suite ends (`kept`); None: nowhere.
    store: D.Store | None = None
    #: Seconds the whole suite took: the search may take as long, no longer.
    took_s: float = 0.0
    #: Failing tests that pass on today's main: repaired since, so nobody is asked about them.
    repaired: list[str] = field(default_factory=list)
    uncredited: dict[str, str] = field(default_factory=dict)

    def keep(self, outcome: str, ev: dict, output: str) -> None:
        """Hold ``output`` and, per `[ci].keep_log`, write it to its durable log."""
        self.output = output
        if outcome == "passed" and self.runner and self.runner.ran_nothing(output):
            outcome = "unavailable"  # `run_full` will not take a run of no test for a pass
        self.log = DRP.keep(self.repo, self.cfg, outcome, output)
        ev["output_log"] = self.log

    def take_up(self, store: D.Store) -> tuple[str, dict, str]:
        """The outcome of the ``saved`` run, as `execute` gave it then."""
        row = self.saved
        store.keep_finished({**row, "tries": int(row.get("tries", 0)) + 1})
        self.output, self.report, self.log = row["output"], row["report"], row["log"]
        self.run_id, self.before = row["run_id"], row["before"]  # as they were when it began
        self.took_s = float(row["took_s"])
        return row["outcome"], dict(row["evidence"]), self.output

    def ended(self, outcome: str, evidence: dict, output: str) -> None:
        """Keep how the whole suite ended (`D.Store.keep_finished`), so that whatever this process
        does next can fail and the next run still records it."""
        if self.store is None or outcome not in (D.PASSED, D.FAILED):
            return  # nothing to record later: the suite is to run again
        plain = {k: v for k, v in evidence.items() if isinstance(v, str | int | float | bool)}
        self.store.keep_finished(
            {
                "head": self.head, "at": CLOCK.wall(), "took_s": self.took_s, "outcome": outcome,
                "run_id": self.run_id, "before": self.before, "evidence": plain, "output": output, "report": self.report, "log": self.log,
            }
        )  # fmt: skip

    def kept(self, store: D.Store, run: D.Execute) -> D.Execute:
        """``run``, which calls `execute`, with its outcome kept as soon as the suite ends and said
        in main's status before the search for the merges begins; the ``saved`` one instead."""

        def execute(command: str, env: Any) -> tuple[str, dict, str]:
            if self.saved:
                return self.take_up(store)
            self.store = store
            got = run(command, env)
            if got[0] in (D.PASSED, D.FAILED):
                self.say(store, "its result is being recorded")
            return got

        return execute

    def say(self, store: D.Store, doing: str) -> None:
        """Main's status line while this run is at work after its suite ended."""
        failures = self.runner.failures(self.output) if self.runner else []
        n = len({row["id"] for row in failures})
        store.note_result(CLOCK.wall(), f"{f'failed, {n} failing' if n else 'ended'}; {doing}")

    def execute(self, gate: GateDef, tree: Path) -> tuple[str, dict, str]:
        """Run the suite once in ``tree``, keeping its output and the runner's per-test report. The
        result is kept before anything is cleaned up or logged: those steps can fail, at the latest
        when ddflow's own files were replaced while the suite ran (B02399d6b5e)."""
        outputs: list[str] = []  # of this run of the command alone
        with fsio.TemporaryDirectory(prefix="ddflow-deferred-") as tmp:
            report = Path(tmp) / "report"  # outside the tree: the suite must not see it
            extra = self.runner.report_env(gate.env, report) if self.runner else {}
            began = CLOCK.monotonic()
            outcome, ev = GR.run_command_gate(
                replace(gate, env={**gate.env, **extra}),
                tree,
                cfg=self.cfg,
                keep_output=lambda out: outputs.append(out) or "",
            )
            self.took_s = CLOCK.monotonic() - began
            self.ended(outcome, ev, "".join(outputs))
            if report.is_file():
                self.report = report.read_text(encoding="utf-8", errors="replace")
                self.ended(outcome, ev, "".join(outputs))  # again, with its report
        self.keep(outcome, ev, "".join(outputs))
        self.ended(outcome, ev, self.output)  # and with its log
        return outcome, ev, self.output

    def _evidence(self, ids: Sequence[str]) -> str:
        load = RF.machine(self.repo)["load_avg"]
        said = DRP.evidence(
            self.cfg, head=self.head, log=self.log, output=self.output, ids=ids, load=load
        )
        return f"member search: {self.search_why}\n{said}" if self.search_why else said

    def _tree(self, commit: str) -> Any:
        return merge_tree(self.repo, commit, "")

    def _still_failing(self, failing: list[str], look: Look, tip: str) -> list[str]:
        """The tests of ``failing`` that today's main (``tip``) does not pass; the others go to
        ``repaired``. When main cannot be asked, all of them."""
        if not tip or tip == self.head:
            return failing
        with self._tree(tip) as (tree, _why):
            seen = look(tree, failing) if tree is not None else None
        if seen is None or seen.why:
            return failing
        self.repaired = [i for i in failing if i in seen.passed]
        return [i for i in failing if i not in self.repaired]

    def history_search(
        self, suite: Any, covered: Sequence[D.Request], tip: Callable[[], str], store: D.Store
    ) -> D.Search:
        """The search for the merges of ``covered`` that broke a failing test: the project's own test
        command on commits of main, at most `[ci].full_suite_probe_max` runs and as long as the
        suite took. ``tip()`` is asked first: a test that passes on main by now needs no search."""

        def search(failing: list[str]) -> Culprit:
            cap = self.cfg.ci.full_suite_probe_max
            if cap <= 0:
                why = "no search: [ci].full_suite_probe_max is 0"
                return self.searched(Culprit(MP.UNAVAILABLE, why, suspects=()))
            doing = f"looking for the merge that broke them, test run {{}} of at most {cap}"
            runs = Runs(
                cap, max(self.took_s, SEARCH_S), taken=lambda n: self.say(store, doing.format(n))
            )
            look = looker(suite.command, suite.env, self.cfg, runs)
            now = tip()
            try:
                left = self._still_failing(failing, look, now)
            except Spent:
                left = failing  # the search says so itself
            said = f"repaired on main since, they pass at {now[:12]}: {', '.join(self.repaired)}"
            if not left:
                return self.searched(Culprit(MP.UNDECIDED, said, suspects=()))
            find = D.history_search(self.repo, self.head, covered, look, self._tree)
            found = find(left)
            return self.searched(
                replace(found, why=f"{found.why}; {said}") if self.repaired else found
            )

        return search

    def flaky_rerun(self, suite: Any) -> Callable[[list[str]], FR.Rerun]:
        """Which failing tests of the run pass by themselves at the very commit it tested."""

        def again(failing: list[str]) -> FR.Rerun:
            red = redactor("log", self.cfg)
            limit = self.cfg.ci.full_suite_flaky_max
            look = looker(suite.command, suite.env, self.cfg, Runs(FR.runs_needed(limit)))
            with self._tree(self.head) as (tree, why):
                if tree is None:
                    lost = red.text(str(why)).text  # reaches the committed event log
                    return FR.Rerun(why=f"the failing tests could not be run again: {lost}")
                got = FR.rerun(tree, failing, look, limit)
            return replace(got, why=red.text(got.why).text)

        return again

    def touched(self, ids: Sequence[str], covered: Sequence[D.Request]) -> set[str]:
        """The items of ``covered`` whose merge added or changed one of the tests ``ids``."""
        files = {self.runner.file_of(i) for i in ids}
        return D.touched_by(self.repo, self.head, covered, files)

    def file_flaky(self, ids: Sequence[str], agent: str) -> None:
        """A bug for each flaky test, or a sighting on the open bug that already names it, whoever
        filed that. It failed in this run and passed alone at the same commit: recorded so, which is
        what marks a bug flaky (`bug.run_passed`), when the test is all the bug is about."""
        for one in ids:
            log, _cfg, st = _load(self.repo, agent)
            about = [b for b in st.bugs.values() if one in b.test_ids]
            naming = [b for b in about if b.open]
            if not naming and any(b.failed_run == self.run_id for b in about):
                continue  # this very run told it before it died, and it was closed since
            held = next((b for b in naming if b.test_ids == [one]), naming[0] if naming else None)
            if held is None:
                file = self.runner.file_of(one)
                title = f"{D.BUG_TITLE}{file} fails (flaky): {one}"
                self.file_bug(D.BugPlan(file, (one,), (), title), agent)
                bugs = _load(self.repo, agent)[2].bugs.values()
                held = next((b for b in bugs if b.open and b.title == title), None)
            elif held.failed_run != self.run_id:  # not told by this very run before it died
                said = f"flaky again\n{self._evidence([one])}"
                log.append("bug.found", held.id, {"found_evidence": said, "suite_run": self.facts})
            if held is None:
                continue  # not filed ([bugs] refused it): the run's own record still names it
            self.sighted.append(held.id)
            if held.test_ids == [one]:
                failure = _load(self.repo, agent)[2].bugs[held.id].failure
                alone = {"sha": self.head, "run": f"{self.run_id}-alone"}
                log.append("bug.run_passed", held.id, {**alone, **failure})

    def searched(self, found: Culprit) -> Culprit:
        """``found`` with its report and probe reasons redacted (they reach the committed event
        log), and the report of an undecided search kept for the bugs."""
        red = redactor("log", self.cfg)
        probes = tuple(replace(p, reason=red.text(p.reason).text) for p in found.probes_run)
        found = replace(found, why=red.text(found.why).text, probes_run=probes)
        self.search_why = "" if found.state == FOUND else found.why
        return found

    def _by_file(
        self, failing: Sequence[str], bugs: Iterable[Any]
    ) -> tuple[list[str], dict[str, list[str]]]:
        """The failing tests to tell, and the same by their file: not those main has repaired
        since, nor those this very run told before it died, whatever became of their bug."""
        told = [b for b in bugs if b.failed_run == self.run_id]
        self.sighted += [b.id for b in told if b.open]
        # a bug filed before the ids were a field names its file only
        known = {*self.repaired, *(i for b in told for i in b.test_ids or [BP.file_named(b)])}
        left = [i for i in failing if known.isdisjoint((i, self.runner.file_of(i)))]
        by_file: dict[str, list[str]] = {}
        for test_id in left:
            by_file.setdefault(self.runner.file_of(test_id), []).append(test_id)
        return left, by_file

    def absorb(self, failing: Sequence[str], suspects: Sequence[str], agent: str) -> Sequence[str]:
        """Record a sighting on the open bug of each failing file that already has one
        (B20cd96b7d1), reopening the one closed as stopped failing (Bab89950626), and return the
        ids of the files that have neither."""
        log, cfg, st = _load(self.repo, agent)
        failing, by_file = self._by_file(failing, st.bugs.values())
        found: dict[str, list[str]] = {}
        for name, ids in by_file.items():
            bugs = st.bugs.values()
            if bug := D.open_bug_of(name, bugs, self.runner.file_of) or BP.stopped_bug_of(
                name, bugs
            ):
                found.setdefault(bug.id, []).extend(ids)
        seen = f"seen again; suspects: {', '.join(suspects) or 'unknown'}\n"
        texts = {bid: seen + self._evidence(ids) for bid, ids in found.items()}
        done: set[str] = set()
        taskless: list[str] = []
        with transaction_state(log) as now:
            for bid, ids in found.items():
                bug = now.bugs.get(bid)
                if bug is None or bug.resolution not in ("", STOPPED_FAILING):
                    continue  # closed while the run was reported: this failure is a new one
                data: dict = {"found_evidence": texts[bid], "suite_run": self.facts}
                if bug.test_ids:
                    data["test_ids"] = list(dict.fromkeys([*bug.test_ids, *ids]))
                was_open = bug.open
                if BP.filed_by_run(bug) and not (was_open and bug.fix_task):
                    taskless.append(bid)  # the closure dropped it, or a run died before filing it
                log.append("bug.found", bid, data)  # before the reopen, which forgets the passes
                if not was_open:
                    why = f"its tests fail again at {self.head[:12]}"
                    log.append(
                        "bug.reopened", bid,
                        {"reason": why, "was": STOPPED_FAILING, "fix_task": ""},
                    )  # fmt: skip
                    self.reopened.append(bid)
                self.sighted.append(bid)
                done.update(ids)
        self._file_tasks(cfg, taskless, agent)
        return [i for i in failing if i not in done]

    def _file_tasks(self, cfg: Any, bugs: Iterable[str], agent: str) -> None:
        for bid in bugs if cfg.bugs.file_task else ():
            bug_file_tasks(self.repo, bug_id=bid, agent=agent)

    @property
    def facts(self) -> dict[str, str]:
        """This run as a bug's record names it."""
        return {"sha": self.head, "run": self.run_id}

    def _passed(self, bugs: Iterable[Any]) -> list[str]:
        """The ids of ``bugs`` whose tests all passed in this run; why each other's did not is
        kept in ``uncredited``."""
        wanted = {b.id: BP.tests_of(b) for b in bugs}
        every = list(dict.fromkeys(i for ids in wanted.values() for i in ids))
        missed = self.runner.unpassed(self.output, self.report, every) if every else {}
        for bid, ids in wanted.items():
            if not_passed := [i for i in ids if i in missed]:
                more = f" (+{len(not_passed) - 1})" if len(not_passed) > 1 else ""
                self.uncredited[bid] = f"{not_passed[0]}: {missed[not_passed[0]]}{more}"
        return [bid for bid in wanted if bid not in self.uncredited]

    def credit(self, agent: str) -> None:
        """Record a pass on every open bug a deferred run filed whose tests all passed in this
        run (green or red), and close those with enough of them (`[bugs].close_after_passes`)."""
        log, cfg, st = _load(self.repo, agent)
        needed = BP.runs_needed(cfg.bugs.close_after_passes)
        ours = [b for b in st.bugs.values() if b.open and BP.filed_by_run(b)]
        # reopened by another clone's failure after this one dropped its task
        self._file_tasks(cfg, [b.id for b in ours if not b.fix_task], agent)
        passed = self._passed(b for b in ours if b.id not in self.sighted)
        with transaction_state(log) as now:
            for bid in passed:
                bug = now.bugs.get(bid)
                if bug is None or not bug.open or bug.failure != self.before.get(bid):
                    self.uncredited[bid] = "it was filed, closed or failed again during the run"
                elif len(bug.passes) < needed:  # enough proves no more
                    log.append("bug.run_passed", bid, {**self.facts, **bug.failure})
        passed = [bid for bid in passed if bid not in self.uncredited]
        for bid in passed if cfg.bugs.close_after_passes else ():
            out = close_stopped(log, cfg, bid)
            if out.ok:
                self.closed.append(bid)
            elif out.data.get("held"):
                self.held[bid] = out.data["held"]

    def file_bug(self, plan: D.BugPlan, agent: str) -> None:
        """File the bug of one failing test file, with what the output said about it."""
        bug_found(
            self.repo,
            id="",
            title=plan.title,
            summary=f"{plan.title}. Failing ids: {', '.join(plan.ids)}",
            severity="high",
            answer=Answer(relation="new"),
            agent=agent,
            item=plan.suspects[0] if len(plan.suspects) == 1 else "",
            evidence=self._evidence(plan.ids),
            test_ids=list(plan.ids),
            suite_run=self.facts,
            # a bundle would describe the filing process's last commands, never the failed suite
            repro_capture="off",
        )


def _another_landing(it: Any, sha: str) -> bool:
    """Whether ``it``'s gates are of another landing than ``sha``: it landed again, or was reopened
    for rework, while the run of ``sha`` was going (Bd0c8c45346)."""
    if it is None or not sha:
        return False
    return it.merged_sha != sha if it.merged_sha else bool(it.reopened_merge)


def record_deferred_outcome(
    repo: Path, item: str, state: str, verdict, agent: str = "", sha: str = ""
) -> str:
    """Record what the scheduled run settled for ``item``: each gate left to it (`gates_to_settle`)
    becomes passed or failed (it was a deferred partial), on evidence only a ddflow run can write
    (`ran_by`), on a completed item too. An item still awaiting keeps its partial. ``sha`` is the
    landing the run settled (its request's), stamped into the scope. Gates of another landing are
    left alone: the newer landing has a request of its own. "" when everything there was to record is
    recorded, else why it is not: the caller keeps the request."""
    if state not in (D.PASSED, D.FAILED):
        return ""
    held = _load(repo, agent)[2].items.get(item)
    if held is None or _another_landing(held, sha):  # removed, or not this landing's gates
        return ""
    note = f"deferred whole-suite run: {verdict.why or state}"
    if state == D.FAILED and verdict.failing:
        note += f"; failing: {', '.join(verdict.failing[:8])}"
    if log := (getattr(verdict, "evidence", None) or {}).get("output_log"):
        note += f"; full output: {log}"
    refused: list[str] = []
    for gate in gates_to_settle(held):
        got = record(
            repo,
            item,
            gate,
            outcome=state,
            reason="" if state == D.PASSED else note,
            evidence=Evidence(
                note=note,
                ran_by=CI_RUN,
                ci_scope={
                    "scope": "deferred-run",
                    "covered": True,
                    **({"sha": sha} if sha else {}),
                },
                exit_code=0 if state == D.PASSED else 1,
            ),
            agent=agent,
        )
        if not got.ok:
            refused.append(f"{gate}: {got.reason}")
    return "; ".join(refused)


def item_recorder(
    repo: Path, head: str, requests: Sequence[D.Request], agent: str
) -> Callable[[str, str, D.Verdict], str]:
    """`record_deferred_outcome` for the landing of each item that the run of ``head`` holds: its
    last one there, when it landed more than once."""
    in_order = [r for at in landings(repo, head, requests)[0] for r in at.requests]
    landed = {r.item: r.sha for r in [*requests, *in_order]}

    def one(item: str, state: str, verdict: D.Verdict) -> str:
        if item not in landed:  # asked for after this run read its requests
            return "this run does not know which landing of it was tested"
        return record_deferred_outcome(repo, item, state, verdict, agent, landed[item])

    return one


def record_unavailable(log, why: str, output_log: str) -> None:
    """Record why a deferred run could not tell (a `ci.result` of stage ``deferred``, status
    ``unavailable``, never a main-red record): without it the reason lived in one process's output."""
    detail = (why or "")[:300]
    if output_log:
        detail += f"; full output: {output_log}"
    try:
        log.append(
            "ci.result",
            "ci",
            {
                "stage": "deferred",
                "status": "unavailable",
                "ok": False,
                "checks": [{"id": "deferred_full", "ok": False, "detail": detail}],
                **({"output_log": output_log} if output_log else {}),
            },
        )
    except (OSError, ValueError):  # a record is a convenience; the run's verdict is the act
        return
