"""What the deferred whole-suite run records: each covered item's `ci` gate, why a run could not
tell, and the bug of each failing test file (split from `api.cirun`, which runs it)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from ..services import deferred as D
from ..services import repro_facts as RF
from ..services.ci import deferred_report as DRP
from ..services.ci.member_probe import FOUND, Culprit
from ..services.gates.deferred_outcome import awaits_deferred_run
from ..services.gates.handrecord import CI_RUN
from ..services.logview import transaction_state
from ..services.redact_report import redactor
from ._base import _load
from ._dedupe import Answer
from .gates import Evidence, record
from .knowledge import bug_found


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

    def keep(self, outcome: str, ev: dict, output: str) -> None:
        """Hold ``output`` and, per `[ci].keep_log`, write it to its durable log."""
        self.output = output
        if outcome == "passed" and self.runner and self.runner.ran_nothing(output):
            outcome = "unavailable"  # `run_full` will not take a run of no test for a pass
        self.log = DRP.keep(self.repo, self.cfg, outcome, output)
        ev["output_log"] = self.log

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
        (B20cd96b7d1) and return the ids of the files that have none."""
        by_file: dict[str, list[str]] = {}
        for test_id in failing:
            by_file.setdefault(self.runner.file_of(test_id), []).append(test_id)
        log, _cfg, st = _load(self.repo, agent)
        found: dict[str, list[str]] = {}
        for name, ids in by_file.items():
            if bug := D.open_bug_of(name, st.bugs.values(), self.runner.file_of):
                found.setdefault(bug.id, []).extend(ids)
        seen = f"seen again; suspects: {', '.join(suspects) or 'unknown'}\n"
        texts = {bid: seen + self._evidence(ids) for bid, ids in found.items()}
        done: set[str] = set()
        with transaction_state(log) as now:
            for bid, ids in found.items():
                bug = now.bugs.get(bid)
                if bug is None or not bug.open:
                    continue  # closed while the run was reported: this failure is a new one
                data: dict = {"found_evidence": texts[bid]}
                if bug.test_ids:
                    data["test_ids"] = list(dict.fromkeys([*bug.test_ids, *ids]))
                log.append("bug.found", bid, data)
                self.sighted.append(bid)
                done.update(ids)
        return [i for i in failing if i not in done]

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
            # a bundle would describe the filing process's last commands, never the failed suite
            repro_capture="off",
        )


def record_deferred_outcome(
    repo: Path, item: str, state: str, verdict, agent: str = "", sha: str = ""
) -> None:
    """Record what the scheduled run settled for ``item``: its `ci` gate becomes passed or failed
    (it was a deferred partial), on evidence only a ddflow run can write (`ran_by`). An item still
    awaiting keeps its partial. ``sha`` is the landing the run settled (its request's), stamped
    into the scope so a re-landing is never read as settled by a run of the earlier one."""
    if state not in (D.PASSED, D.FAILED):
        return
    note = f"deferred whole-suite run: {verdict.why or state}"
    if state == D.FAILED and verdict.failing:
        note += f"; failing: {', '.join(verdict.failing[:8])}"
    if log := (getattr(verdict, "evidence", None) or {}).get("output_log"):
        note += f"; full output: {log}"
    gates = ["ci"]
    held = _load(repo, agent)[2].items.get(item)
    if held is not None and awaits_deferred_run(held, "unit_tests"):
        gates.append("unit_tests")  # the gate that left its whole suite to this run too
    for gate in gates:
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
