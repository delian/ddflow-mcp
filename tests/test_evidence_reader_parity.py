"""PS-evidence-readers-resolve (D-evidence-blobs-on): the readers that the first audit
(`test_evidence_key_readers.py`) did not reach. With `reviewed_paths`, `ci_scope`, `note` and
`baseline` out of line the shard holds `{"$blob": ..., "bytes": n}` where the value was, so a
reader that does not read the blob back sees a stub: a dict with none of the keys it asks for.
One test per reader, each asserting what the reader returns when the value is the real one."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from ddflow.config import Config, LogConfig
from ddflow.core import blobref as B
from ddflow.core.model import fold
from ddflow.infra import blobstore as BS
from ddflow.infra.log import EventLog

KEYS = ["reviewed_paths", "ci_scope", "note", "baseline"]
ON = LogConfig(evidence_blobs=True, evidence_blob_keys=KEYS, evidence_blob_min_bytes=1)


@pytest.fixture(autouse=True)
def _only_this_tests_projects():
    BS._KNOWN_ROOTS.clear()
    yield
    BS._KNOWN_ROOTS.clear()


def _log(repo) -> EventLog:
    log = EventLog(repo, "a", log_cfg=ON)
    log.append("task.added", "T1", {"title": "t", "globs": ["a.py"]})
    return log


def _gate(log: EventLog, gate: str, outcome: str, **evidence):
    ev = log.append(f"gate.{outcome}", "T1", {"gate": gate, "reason": "r", "evidence": evidence})
    stubs = {k for k, _ in B.stubs(ev.data["evidence"])}
    assert stubs == set(evidence) & set(KEYS), "the fixture must really move the keys out"
    return ev


def _item(repo, gate: str, outcome: str, **evidence):
    log = _log(repo)
    _gate(log, gate, outcome, **evidence)
    return fold(log.read_all(), strict=False).items["T1"]


def test_approval_request_shows_the_recorded_baseline_comparison(repo):
    """The person reads the baseline line of an approval ask as ddflow's own words: a stub
    printed 'baseline -: 0 new listed' for a comparison that was never made."""
    from ddflow.services.approvals import evidence as AE
    from ddflow.services.approvals.canon import Canon

    log = _log(repo)
    _gate(log, "ci", "partial", baseline={"compared": False, "why": "base not measurable"})
    st = fold(log.read_all(), strict=False)
    text = "\n".join(AE.lines(st, Canon(verb="complete.force", agent="a", item="T1"), 300))
    assert "baseline not compared (base not measurable)" in text


def test_ci_admission_reads_the_rate_of_a_run_whose_ci_scope_is_out_of_line(repo):
    """`measured_rates` feeds the selected-run slot decision; a stub made every run unmeasured."""
    from ddflow.services.ci import admission as AD

    scope = {
        "scope": "selected",
        "selected": 10,
        "always_s": 1.0,
        "workers": {"selected": {"n": 2}},
        "ran": {"selected": True},
    }
    log = _log(repo)
    _gate(log, "ci", "passed", ci_scope=scope, elapsed_s=100.0, waited_s=0.0, exit=0)
    assert AD.measured_rates(log.read_all(), Config.load(repo)) == [pytest.approx(19.8)]


def test_metrics_outcome_carries_the_note_of_a_gate_whose_note_is_out_of_line(repo):
    """The metrics paths print each step's note; a stub would be printed as a dict."""
    from ddflow.services.metrics import facts as F

    log = _log(repo)
    ev = _gate(log, "docs", "passed", note="README section X")
    out = F._outcome(1.0, ev)
    assert out is not None and out.note == "README section X"


def test_completion_report_row_shows_the_note_of_a_hand_recorded_gate(repo):
    from ddflow.services import report_gates as RG

    it = _item(repo, "docs", "passed", note="README section X")
    row = RG._row("docs", it.gates["docs"], Config.load(repo))
    assert row["by_hand"] is True and row["note"] == "README section X"


def test_triage_compares_the_files_the_round_reviewed_not_the_stub(repo, monkeypatch, tmp_path):
    """`_filtered_moved` (reviewed_other_tree, the triage/sync stale check) hands the round's
    `reviewed_paths` to `snapshot_differing`: the stub's own keys would read as moved paths."""
    from ddflow.api.review import triaging as T

    it = _item(repo, "critic", "failed", reviewed_paths={"a.py": "h1"})
    seen = []
    monkeypatch.setattr(T, "changed_paths", lambda r, i: ["a.py"])
    monkeypatch.setattr(T.RP, "snapshot_differing", lambda rec, wt, now: seen.append(rec) or [])
    cfg = Config.load(repo)
    moved = T._filtered_moved(repo, it, tmp_path, it.gates["critic"].evidence, cfg)
    assert seen == [{"a.py": "h1"}] and moved == []


def test_a_deferred_ci_whose_ci_scope_is_out_of_line_still_awaits_the_scheduled_run(repo):
    """`awaits_deferred_run` reads `ci_scope` off the recorded ci: a stub hid `deferred`, so the
    deferred partial never asked for its whole-suite run (B7d4e2b3b4d)."""
    from ddflow.services.gates.deferred_outcome import awaits_deferred_run

    it = _item(repo, "ci", "partial", ci_scope={"scope": "selected", "deferred": True})
    assert awaits_deferred_run(it, "ci") is True


def test_a_deferred_ci_whose_scope_blob_is_gone_is_not_read_as_deferred_and_does_not_raise(repo):
    """The reader hands back `Unavailable` (a str) for a lost blob: not a mapping, so not deferred."""
    from ddflow.services.gates.deferred_outcome import awaits_deferred_run, is_deferred

    it = _item(repo, "ci", "partial", ci_scope={"scope": "selected", "deferred": True})
    for blob in (repo / ".ddflow" / "blobs").rglob("*.json"):
        blob.unlink()
    assert awaits_deferred_run(it, "ci") is False
    assert is_deferred(B.Unavailable("x", "is missing")) is False


def test_a_settled_red_proof_whose_ci_scope_is_out_of_line_is_not_asked_for_again(repo):
    """`awaits_red_proof_run` reads the settling run's `ci_scope` off the recorded ci: a stub made
    every settled red-proof look unsettled and rebuilt its whole-suite request (B7d4e2b3b4d)."""
    from ddflow.services.gates.deferred_outcome import RED_PROOF_GATE, awaits_red_proof_run

    log = _log(repo)
    _gate(log, RED_PROOF_GATE, "partial", red_proof=True, sha="abc123")
    _gate(log, "ci", "passed", ci_scope={"scope": "deferred-run", "sha": "abc123"})
    it = fold(log.read_all(), strict=False).items["T1"]
    assert awaits_red_proof_run(it) is False


# Structural guard (PS-evidence-readers-resolve). A line that reads one of these evidence keys off a
# RECORDED gate must read the blob back (`LB.full` / `LB.value`). The sites below read something that
# is not a recorded gate, or a value that is read through `LB` before it gets there.
_READ = re.compile(
    r"""\.get\((?:["'](?:ci_scope|baseline|reviewed_paths)["']|RP\.REVIEWED_PATHS_FIELD)\s*[,)]"""
    r"""|\b(?:evidence|ev)\.get\(["']note["']\s*[,)]"""
)
_NOT_A_RECORD = {
    "ddflow/api/gate_baseline.py": "the evidence of the run being recorded now, not yet written",
    "ddflow/api/gates/_execute.py": "the evidence of the run being recorded now, not yet written",
    # Leased by another lane when this landed; PS-evidence-approval-baseline reads `baseline.unmeasured`
    # through LB there and removes this line (a stub hides `unmeasured`, so a gate whose comparison with
    # the base never ran could be auto-answered; reachable only with evidence_blobs on and `baseline` listed).
    "ddflow/api/lifecycle/complete/approval.py": "KNOWN GAP, fixed by PS-evidence-approval-baseline",
    "ddflow/api/review/scope.py": "`last` is `_last_review`, which reads through LB.full",
    "ddflow/services/perf/suitewaste.py": "truthiness only, and a stub is non-empty as the value was",
    "ddflow/surfaces/declared/arch_deps.py": "an architecture-check argument, not gate evidence",
}


_CADENCE_FILE = "ddflow/services/schedule.py"


def _binding_before(function: ast.FunctionDef, name: str, use_line: int) -> ast.expr | None:
    """Return a single direct assignment to a local before its read."""
    targets = [
        node
        for node in ast.walk(function)
        if isinstance(node, ast.Name) and node.id == name and not isinstance(node.ctx, ast.Load)
    ]
    if len(targets) != 1 or targets[0].lineno >= use_line:
        return None
    return next(
        (
            stmt.value
            for stmt in function.body
            if isinstance(stmt, ast.Assign) and stmt.targets == targets
        ),
        None,
    )


def _reads_cadence_evidence(function: ast.FunctionDef, evidence: str, use_line: int) -> bool:
    assignment = _binding_before(function, evidence, use_line)
    match assignment:
        case ast.Call(
            func=ast.Attribute(value=ast.Name(id=last), attr="get"),
            args=[ast.Constant(value="evidence")],
            keywords=[],
        ):
            last_run = _binding_before(function, last, assignment.lineno)
        case _:
            return False
    match last_run:
        case ast.Subscript(value=ast.Name(id=runs), slice=index) if ast.unparse(index) == "-1":
            recorded = _binding_before(function, runs, last_run.lineno)
        case _:
            return False
    args = (*function.args.posonlyargs, *function.args.args)
    if recorded is None or len(args) < 2:
        return False
    state, name = args[:2]
    return ast.unparse(recorded) == f"{state.arg}.cadences.get({name.arg}, [])"


def _inline_cadence_line(function: ast.FunctionDef) -> int | None:
    reads = []
    for stmt in function.body:
        match stmt:
            case ast.Assign(
                value=ast.IfExp(
                    body=ast.Call(
                        func=ast.Attribute(value=ast.Name(id=evidence), attr="get"),
                        args=[ast.Constant(value="baseline")],
                        keywords=[],
                    ) as read
                )
            ) if _reads_cadence_evidence(function, evidence, read.lineno):
                reads.append(read.lineno)
    return reads[0] if len(reads) == 1 else None


def _bare_evidence_reads(rel: str, source: str) -> list[str]:
    lines = source.splitlines()
    inline_cadence = None
    # cadence.ran stays inline. Trace the count reader back to that source before exempting it.
    if rel == _CADENCE_FILE and "cadence.ran" not in B.KINDS:
        for node in ast.parse(source).body:
            if isinstance(node, ast.FunctionDef) and node.name == "count_at_last_run":
                inline_cadence = _inline_cadence_line(node)
                break
    return [
        f"{rel}:{n}: {line.strip()}"
        for n, line in enumerate(lines, 1)
        if _READ.search(line)
        and "LB." not in line
        and "_blob_value" not in line
        and (n != inline_cadence or len(_READ.findall(line)) > 1)
    ]


def test_every_read_of_a_blob_able_key_off_a_recorded_gate_reads_the_blob_back():
    root = Path(__file__).resolve().parents[1] / "ddflow"
    bare = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root.parent).as_posix()
        if rel not in _NOT_A_RECORD:
            bare.extend(_bare_evidence_reads(rel, path.read_text(encoding="utf-8")))
    assert not bare, "reads a possible blob stub as the value:\n" + "\n".join(bare)


def test_guard_exempts_only_the_inline_cadence_count_read(monkeypatch):
    source = """\
def count_at_last_run(st, name, gate):
    runs = st.cadences.get(name, [])
    last = runs[-1]
    cadence_evidence = last.get("evidence")
    raw = (
        cadence_evidence.get("baseline")
        if isinstance(cadence_evidence, dict)
        else last.get("result", "0")
    )
    later = gate.evidence.get("baseline")
    return raw, later
def read_gate_evidence(record):
    return record.evidence.get("ci_scope")
"""
    cadence_read = f'{_CADENCE_FILE}:6: cadence_evidence.get("baseline")'
    inside = f'{_CADENCE_FILE}:10: later = gate.evidence.get("baseline")'
    outside = f'{_CADENCE_FILE}:13: return record.evidence.get("ci_scope")'
    assert _bare_evidence_reads(_CADENCE_FILE, source) == [inside, outside]

    monkeypatch.setattr(B, "KINDS", B.KINDS | {"cadence.ran"})
    assert _bare_evidence_reads(_CADENCE_FILE, source) == [cadence_read, inside, outside]


def test_guard_reports_baseline_read_when_its_value_comes_from_gate_evidence():
    source = """\
def count_at_last_run(st, name, gate):
    runs = st.cadences.get(name, [])
    last = runs[-1]
    ev = last.get("evidence")
    ev = gate.evidence
    raw = (
        ev.get("baseline") if isinstance(ev, dict) and "baseline" in ev else last.get("result", "0")
    )
    return raw
"""
    lookup = source.splitlines()[6].strip()
    assert _bare_evidence_reads(_CADENCE_FILE, source) == [f"{_CADENCE_FILE}:7: {lookup}"]


def test_the_guard_pattern_sees_a_read_with_a_default_and_a_note_read():
    for line in (
        'x = ev.get("baseline", None)',
        'x = rec.evidence.get("ci_scope", {})',
        'x = ev.get("note")',
        "x = last.get(RP.REVIEWED_PATHS_FIELD)",
    ):
        assert _READ.search(line), line
    assert not _READ.search('x = d.get("note", "")')


def test_triage_cannot_compare_when_the_reviewed_paths_blob_is_missing(repo, monkeypatch, tmp_path):
    """A blob that cannot be read is `Unavailable` (a string), which `_moved_paths` reads as
    "cannot compare" (None), never as an empty snapshot or a list of moved paths."""
    from ddflow.api.review import triaging as T

    log = _log(repo)
    ev = _gate(log, "critic", "failed", reviewed_paths={"a.py": "h1"})
    ((_key, ref),) = list(B.stubs(ev.data["evidence"]))
    BS.BlobStore(Path(repo)).remove(ref)
    it = fold(log.read_all(), strict=False).items["T1"]
    monkeypatch.setattr(T, "changed_paths", lambda r, i: ["a.py"])
    cfg = Config.load(repo)
    assert T._filtered_moved(repo, it, tmp_path, it.gates["critic"].evidence, cfg) is None


def test_metrics_note_of_a_missing_blob_says_it_is_unavailable(repo):
    from ddflow.services.metrics import facts as F

    log = _log(repo)
    ev = _gate(log, "docs", "passed", note="README section X")
    ((_key, ref),) = list(B.stubs(ev.data["evidence"]))
    BS.BlobStore(Path(repo)).remove(ref)
    out = F._outcome(1.0, ev)
    assert out is not None and "evidence unavailable" in out.note


def test_logblobs_value_reads_one_key_and_only_that_one(repo):
    from ddflow.services import logblobs as LB

    log = _log(repo)
    ev = _gate(log, "ci", "partial", baseline={"red": True}, note="n")
    evidence = ev.data["evidence"]
    assert LB.value(evidence, "baseline") == {"red": True}
    assert LB.value(evidence, "absent") is None
    assert LB.value({"note": "inline"}, "note") == "inline"
    assert LB.value(None, "note") is None
    # only the asked key is read: remove the other blob, `baseline` still resolves
    ((_k, ref),) = [(k, r) for k, r in B.stubs(evidence) if k == "note"]
    BS.BlobStore(Path(repo)).remove(ref)
    assert LB.value(evidence, "baseline") == {"red": True}
    assert isinstance(LB.value(evidence, "note"), B.Unavailable)
