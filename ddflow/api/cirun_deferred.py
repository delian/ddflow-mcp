"""What the deferred whole-suite run records: each covered item's `ci` gate, why a run could not
tell, and the bug of each failing test file (split from `api.cirun`, which runs it)."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ..adapters import fsio
from ..adapters.entropy import DEFAULT as ENTROPY
from ..core.records.content import STOPPED_FAILING
from ..services import deferred as D
from ..services import repro_facts as RF
from ..services.ci import bug_passes as BP
from ..services.ci import deferred_report as DRP
from ..services.ci.member_probe import FOUND, Culprit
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


def failure_of(bug: Any) -> tuple[str, str]:
    """Which recorded failure is ``bug``'s last."""
    return bug.failed_sha, bug.failed_run


def open_failures(st: Any) -> dict[str, tuple[str, str]]:
    """Each open bug's last failure, by bug id (`SuiteRun.before`)."""
    return {b.id: failure_of(b) for b in st.bugs.values() if b.open}


@dataclass
class SuiteRun:
    """What the one suite run of a tick printed, for everything it records afterwards."""

    repo: Path
    cfg: object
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
    before: dict[str, tuple[str, str]] = field(default_factory=dict)
    #: The runner's per-test results file (`TestRunner.report_env`), "" when it wrote none.
    report: str = ""
    #: Bugs reopened, closed as stopped failing, ready but held by work on their fix task (why),
    #: and those whose tests this run did not see pass (why).
    reopened: list[str] = field(default_factory=list)
    closed: list[str] = field(default_factory=list)
    held: dict[str, str] = field(default_factory=dict)
    uncredited: dict[str, str] = field(default_factory=dict)

    def keep(self, outcome: str, ev: dict, output: str) -> None:
        """Hold ``output`` and, per `[ci].keep_log`, write it to its durable log."""
        self.output = output
        if outcome == "passed" and self.runner and self.runner.ran_nothing(output):
            outcome = "unavailable"  # `run_full` will not take a run of no test for a pass
        self.log = DRP.keep(self.repo, self.cfg, outcome, output)
        ev["output_log"] = self.log

    def execute(self, gate: GateDef, tree: Path) -> tuple[str, dict, str]:
        """Run the suite once in ``tree``, keeping its output and the runner's per-test report."""
        outputs: list[str] = []  # of this run of the command alone
        with fsio.TemporaryDirectory(prefix="ddflow-deferred-") as tmp:
            report = Path(tmp) / "report"  # outside the tree: the suite must not see it
            extra = self.runner.report_env(gate.env, report) if self.runner else {}
            outcome, ev = GR.run_command_gate(
                replace(gate, env={**gate.env, **extra}),
                tree,
                cfg=self.cfg,
                keep_output=lambda out: outputs.append(out) or "",
            )
            if report.is_file():
                self.report = report.read_text(encoding="utf-8", errors="replace")
        self.keep(outcome, ev, "".join(outputs))
        return outcome, ev, self.output

    def _evidence(self, ids: Sequence[str]) -> str:
        load = RF.machine(self.repo)["load_avg"]
        said = DRP.evidence(
            self.cfg, head=self.head, log=self.log, output=self.output, ids=ids, load=load
        )
        return f"member search: {self.search_why}\n{said}" if self.search_why else said

    def searched(self, found: Culprit) -> Culprit:
        """``found`` with its report and probe reasons redacted (they reach the committed event
        log), and the report of an undecided search kept for the bugs."""
        red = redactor("log", self.cfg)
        probes = tuple(replace(p, reason=red.text(p.reason).text) for p in found.probes_run)
        found = replace(found, why=red.text(found.why).text, probes_run=probes)
        self.search_why = "" if found.state == FOUND else found.why
        return found

    def absorb(self, failing: Sequence[str], suspects: Sequence[str], agent: str) -> Sequence[str]:
        """Record a sighting on the open bug of each failing file that already has one
        (B20cd96b7d1), reopening the one closed as stopped failing (Bab89950626), and return the
        ids of the files that have neither."""
        by_file: dict[str, list[str]] = {}
        for test_id in failing:
            by_file.setdefault(self.runner.file_of(test_id), []).append(test_id)
        log, cfg, st = _load(self.repo, agent)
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
                if bug is None or not bug.open or failure_of(bug) != self.before.get(bid):
                    self.uncredited[bid] = "it was filed, closed or failed again during the run"
                elif len(bug.passes) < needed:  # enough proves no more
                    failed_sha, failed_run = failure_of(bug)
                    answers = {"failed_sha": failed_sha, "failed_run": failed_run}
                    log.append("bug.run_passed", bid, {**self.facts, **answers})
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


def record_deferred_outcome(
    repo: Path, item: str, state: str, verdict, agent: str = "", sha: str = ""
) -> None:
    """Record what the scheduled run settled for ``item``: each gate left to it (`gates_to_settle`)
    becomes passed or failed (it was a deferred partial), on evidence only a ddflow run can write (`ran_by`). An item still
    awaiting keeps its partial. ``sha`` is the landing the run settled (its request's), stamped
    into the scope so a re-landing is never read as settled by a run of the earlier one."""
    if state not in (D.PASSED, D.FAILED):
        return
    note = f"deferred whole-suite run: {verdict.why or state}"
    if state == D.FAILED and verdict.failing:
        note += f"; failing: {', '.join(verdict.failing[:8])}"
    if log := (getattr(verdict, "evidence", None) or {}).get("output_log"):
        note += f"; full output: {log}"
    for gate in gates_to_settle(_load(repo, agent)[2].items.get(item)):
        record(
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
