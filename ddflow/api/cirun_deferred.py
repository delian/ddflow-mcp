"""What the deferred whole-suite run records: each covered item's `ci` gate, why a run could not
tell, and the bug of each failing test file (split from `api.cirun`, which runs it)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..services import deferred as D
from ..services import repro_facts as RF
from ..services.ci import deferred_report as DRP
from ..services.gates.deferred_outcome import awaits_deferred_run
from ..services.gates.handrecord import CI_RUN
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

    def keep(self, outcome: str, ev: dict, output: str) -> None:
        """Hold ``output`` and, per `[ci].keep_log`, write it to its durable log."""
        self.output = output
        if outcome == "passed" and self.runner and self.runner.ran_nothing(output):
            outcome = "unavailable"  # `run_full` will not take a run of no test for a pass
        self.log = DRP.keep(self.repo, self.cfg, outcome, output)
        ev["output_log"] = self.log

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
            evidence=DRP.evidence(
                self.cfg,
                head=self.head,
                log=self.log,
                output=self.output,
                ids=plan.ids,
                load=RF.machine(self.repo)["load_avg"],
            ),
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
